# -*- coding: utf-8 -*-
"""Tornado HTTP RPC and WebSocket event server."""

import asyncio
import ipaddress
import json
import logging
import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import tornado.httpserver
import tornado.ioloop
import tornado.escape
import tornado.web
import tornado.websocket

import jukebox.cfghandler
import jukebox.publishing.server as publishing
from jukebox.library import (
    LibraryError,
    MAX_UPLOAD_SIZE,
    create_music_library,
)
from jukebox.rpc.processor import process_request

logger = logging.getLogger('jb.api.server')
cfg = jukebox.cfghandler.get_handler('jukebox')

MAX_MESSAGE_SIZE = 1024 * 1024
PING_INTERVAL_SECONDS = 30
PING_TIMEOUT_SECONDS = 30
_HOST_CHARS_RE = re.compile(r'^[a-z0-9.-]+$')


def _is_valid_port(port):
    return bool(port) and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def _extract_bracketed_ipv6(host_header):
    host, sep, rest = host_header[1:].partition(']')
    if not sep or (rest and (not rest.startswith(':') or not _is_valid_port(rest[1:]))):
        return None
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return None
    return host.lower()


def extract_host(host_header):
    """Return the normalized lowercase host without port, or None if invalid."""
    if not isinstance(host_header, str) or not host_header or any(ch.isspace() for ch in host_header):
        return None
    if host_header.startswith('['):
        return _extract_bracketed_ipv6(host_header)
    if '[' in host_header or ']' in host_header or host_header.count(':') > 1:
        return None
    host, sep, port = host_header.partition(':')
    if sep and not _is_valid_port(port):
        return None
    host = host.lower()
    if host.endswith('.') and not host.replace('.', '').isdigit():
        host = host[:-1]
    if not host or host.startswith('.') or host.endswith('.') or '..' in host:
        return None
    if not _HOST_CHARS_RE.match(host):
        return None
    return host


def default_allowed_hosts(extra_hosts=None):
    """Return normalized allowed hostnames including the local hostname and .local."""
    hosts = set()
    hostname = extract_host(socket.gethostname().strip())
    if hostname:
        hosts.add(hostname)
        if not hostname.endswith('.local'):
            hosts.add(f'{hostname}.local')
    if extra_hosts and not isinstance(extra_hosts, str):
        for entry in extra_hosts:
            normalized = extract_host(entry)
            if normalized:
                hosts.add(normalized)
    return frozenset(hosts)


def is_allowed_host(host_header, allowed_hosts=None):
    """Return True when Host is localhost, a literal IP address, or allowlisted."""
    host = extract_host(host_header)
    if host is None:
        return False
    if host == 'localhost':
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if allowed_hosts is None:
        candidates = default_allowed_hosts()
    else:
        candidates = {
            normalized for entry in allowed_hosts
            if (normalized := extract_host(entry)) is not None
        }
    return host in candidates


class _HostValidationMixin:
    def prepare(self):
        super().prepare()
        if self._finished:
            return
        if not is_allowed_host(
            self.request.headers.get('Host'),
            self.settings.get('allowed_hosts'),
        ):
            self.set_status(421, 'Misdirected Request')
            self.finish({'error': {
                'code': 'invalid_host',
                'message': 'Host header is not allowed.',
            }})


class EventBroker:
    """Maintain browser subscriptions and a private last-value cache."""

    def __init__(self):
        self.cache = {}
        self.clients = set()

    def register(self, client):
        self.clients.add(client)

    def unregister(self, client):
        self.clients.discard(client)

    @staticmethod
    def _matches(topic, subscriptions):
        return any(topic.startswith(prefix) for prefix in subscriptions)

    def subscribe(self, client, topics):
        client.subscriptions.update(topics)
        for topic, data in self.cache.items():
            if self._matches(topic, topics):
                self._send(client, {
                    'type': 'event',
                    'topic': topic,
                    'data': data,
                    'replay': True,
                })

    @staticmethod
    def unsubscribe(client, topics):
        client.subscriptions.difference_update(topics)

    def publish(self, message):
        if len(message) != 2:
            logger.warning(f"Ignoring malformed publisher message with {len(message)} parts")
            return

        topic_bytes, payload = message
        try:
            topic = topic_bytes.decode('utf-8')
        except UnicodeDecodeError as error:
            logger.warning(f"Ignoring publisher topic that is not UTF-8: {error}")
            return

        if payload == b'':
            self.cache.pop(topic, None)
            outgoing = {'type': 'revoke', 'topic': topic}
        else:
            try:
                data = json.loads(payload)
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                logger.warning(f"Ignoring malformed publisher payload for '{topic}': {error}")
                return
            self.cache[topic] = data
            outgoing = {'type': 'event', 'topic': topic, 'data': data}

        for client in tuple(self.clients):
            if self._matches(topic, client.subscriptions):
                self._send(client, outgoing)

    def _send(self, client, message):
        try:
            future = client.write_message(message)
        except tornado.websocket.WebSocketClosedError:
            self.unregister(client)
            return

        if future is not None:
            future.add_done_callback(lambda completed: completed.exception())


class HealthHandler(_HostValidationMixin, tornado.web.RequestHandler):
    def get(self):
        self.write({'status': 'ok'})


class JsonErrorHandler(_HostValidationMixin, tornado.web.RequestHandler):
    """Return predictable JSON errors for API handlers."""

    def write_error(self, status_code, **kwargs):
        error = kwargs.get('exc_info', (None, None, None))[1]
        if isinstance(error, tornado.web.HTTPError) and error.reason:
            message = error.reason
        else:
            message = self._reason
        self.finish({'error': {'code': 'http_error', 'message': message}})

    def finish_library_error(self, error):
        self.set_status(error.status)
        self.finish({'error': {'code': error.code, 'message': error.message}})

    def finish_service_error(self, error, default_status=502):
        self.set_status(error.status or default_status)
        self.finish({'error': {'code': error.code, 'message': str(error)}})


PLAYER_PACKAGES = frozenset({'player', 'playermpd'})
MULTI_PROVIDER_LIST_METHODS = frozenset({'list_albums', 'list_library_items'})
PLAY_CONTENT_METHODS = frozenset({'play_folder', 'play_card', 'play_album', 'play_single'})
PROVIDER_ARG_INDEX = {
    'list_albums': 0,
    'list_library_items': 0,
    'play_single': 1,
    'get_single_coverart': 1,
    'get_song_by_url': 1,
    'play_card': 2,
    'get_album_coverart': 3,
    'play_album': 3,
    'list_songs_by_artist_and_album': 3,
}
ACTIVE_BACKEND_CONTROL_METHODS = frozenset({
    'play',
    'stop',
    'pause',
    'prev',
    'next',
    'seek',
    'rewind',
    'replay',
    'toggle',
    'replay_if_stopped',
    'shuffle',
    'repeat',
    'resume',
    'remove',
    'move',
})


def _has_spotify_uri(value):
    return isinstance(value, str) and value.startswith('spotify:')


def _positional_arg(args, index):
    if isinstance(args, str):
        return args if index == 0 else None
    if isinstance(args, (list, tuple)) and len(args) > index:
        return args[index]
    return None


def _targets_spotify_payload(kwargs, args):
    if isinstance(kwargs, dict):
        if kwargs.get('provider') == 'spotify':
            return True
        if any(_has_spotify_uri(kwargs.get(key)) for key in ('content_uri', 'song_url', 'folder')):
            return True
    if isinstance(args, str):
        return _has_spotify_uri(args)
    return isinstance(args, (list, tuple)) and any(_has_spotify_uri(value) for value in args)


def _get_player_controller():
    import jukebox.plugs as plugs
    with plugs._lock_module:
        for package in PLAYER_PACKAGES:
            pack = plugs._PLUGINS.get(package)
            ctrl = pack.plugins.get('ctrl') if pack is not None else None
            if ctrl is not None:
                return ctrl
    return None


def _get_active_player_backend(spotify_service=None):
    player = getattr(spotify_service, 'player', None)
    if player is not None and getattr(player, '_active', False):
        return 'spotify'
    ctrl = _get_player_controller()
    getter = getattr(ctrl, 'get_active_backend', None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        return None


def _uses_spotify_executor(request, active_backend=None):
    kwargs = request.get('kwargs')
    args = request.get('args')
    if _targets_spotify_payload(kwargs, args):
        return True
    package = request.get('package')
    method = request.get('method')
    if package in PLAYER_PACKAGES or package is None:
        provider = kwargs.get('provider') if isinstance(kwargs, dict) else None
        if provider is None and method in PROVIDER_ARG_INDEX:
            provider = _positional_arg(args, PROVIDER_ARG_INDEX[method])
        if provider == 'spotify':
            return True
        if method in MULTI_PROVIDER_LIST_METHODS:
            return not provider
    if package not in PLAYER_PACKAGES:
        return False
    if method == 'select_backend':
        target = kwargs.get('name') if isinstance(kwargs, dict) else None
        if target is None:
            target = _positional_arg(args, 0)
        return target == 'spotify' or active_backend == 'spotify'
    if active_backend == 'spotify':
        return method in ACTIVE_BACKEND_CONTROL_METHODS or method in PLAY_CONTENT_METHODS
    return False


@tornado.web.stream_request_body
class RpcHandler(_HostValidationMixin, tornado.web.RequestHandler):
    def prepare(self):
        self._body = bytearray()
        self._body_too_large = False
        super().prepare()
        if self._finished:
            return
        content_length = self.request.headers.get('Content-Length')
        if content_length is not None:
            try:
                self._body_too_large = int(content_length) > MAX_MESSAGE_SIZE
            except ValueError:
                pass

    def data_received(self, chunk):
        if self._finished or self._body_too_large:
            return
        if len(self._body) + len(chunk) > MAX_MESSAGE_SIZE:
            self._body.clear()
            self._body_too_large = True
            return
        self._body.extend(chunk)

    async def post(self):
        if self._finished:
            return
        if self._body_too_large:
            self.set_status(413)
            self.finish({'error': 'Request body exceeds 1 MiB.'})
            return

        content_type = self.request.headers.get('Content-Type', '')
        media_type = content_type.split(';', 1)[0].strip().lower()
        if media_type != 'application/json':
            self.set_status(400)
            self.finish({'error': 'Content-Type must be application/json.'})
            return

        try:
            request = json.loads(self._body)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            self.set_status(400)
            self.finish({'error': f'Malformed JSON: {error}'})
            return

        if not isinstance(request, dict):
            self.set_status(400)
            self.finish({'error': 'RPC request must be an object.'})
            return

        active_backend = _get_active_player_backend(self.settings.get('spotify_service'))
        if _uses_spotify_executor(request, active_backend=active_backend):
            executor = self.settings['spotify_executor']
        elif request.get('package') in PLAYER_PACKAGES:
            executor = self.settings['player_executor']
        else:
            executor = self.settings['rpc_executor']
        processor = self.settings['rpc_processor']
        response = await tornado.ioloop.IOLoop.current().run_in_executor(
            executor,
            processor,
            request,
        )
        self.write(response)


class StreamingJsonHandler(JsonErrorHandler):
    """Buffer small JSON mutation requests while the server accepts large uploads."""

    def prepare(self):
        self._body = bytearray()
        self._body_too_large = False
        super().prepare()
        if self._finished:
            return
        content_length = self.request.headers.get('Content-Length')
        if content_length is None:
            return
        try:
            self._body_too_large = int(content_length) > MAX_MESSAGE_SIZE
        except ValueError:
            pass

    def data_received(self, chunk):
        if self._finished or self._body_too_large:
            return
        if len(self._body) + len(chunk) > MAX_MESSAGE_SIZE:
            self._body.clear()
            self._body_too_large = True
            return
        self._body.extend(chunk)

    def reject_oversized_body(self):
        if not self._body_too_large:
            return False
        self.set_status(413)
        self.finish({'error': {
            'code': 'request_too_large',
            'message': 'Request body exceeds 1 MiB.',
        }})
        return True

    def json_body(self):
        content_type = self.request.headers.get('Content-Type', '')
        media_type = content_type.split(';', 1)[0].strip().lower()
        if media_type != 'application/json':
            raise LibraryError(400, 'invalid_content_type', 'Content-Type must be application/json.')
        try:
            body = json.loads(self._body)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise LibraryError(400, 'invalid_json', f'Malformed JSON: {error}') from error
        if not isinstance(body, dict):
            raise LibraryError(400, 'invalid_request', 'The request body must be an object.')
        return body


@tornado.web.stream_request_body
class LibraryUploadHandler(JsonErrorHandler):
    def initialize(self, library, executor=None):
        self.library = library
        self.executor = executor or self.settings['rpc_executor']
        self.upload = None
        self._closed = False
        self._op_lock = threading.Lock()

    def _run_locked(self, func, *args):
        with self._op_lock:
            return func(*args)

    def _schedule_abort(self, upload):
        if upload is None:
            return
        try:
            self.executor.submit(self._run_locked, upload.abort)
        except RuntimeError:
            self._run_locked(upload.abort)

    async def prepare(self):
        super().prepare()
        if self._finished or self.request.method != 'PUT':
            return
        content_length = self.request.headers.get('Content-Length')
        if content_length is not None:
            try:
                too_large = int(content_length) > MAX_UPLOAD_SIZE
            except ValueError:
                too_large = False
            if too_large:
                self.set_status(413)
                self.finish({'error': {
                    'code': 'file_too_large',
                    'message': 'Files are limited to 1 GiB.',
                }})
                return

        try:
            folder = self.get_query_argument('folder', strip=False)
            file_name = self.get_query_argument('name', strip=False)
            upload = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._run_locked,
                self.library.start_upload,
                folder,
                file_name,
            )
            if self._closed or self._finished:
                self._schedule_abort(upload)
                return
            self.upload = upload
        except tornado.web.MissingArgumentError as error:
            self.set_status(400)
            self.finish({'error': {
                'code': 'invalid_request',
                'message': f"Missing query parameter '{error.arg_name}'.",
            }})
        except LibraryError as error:
            self.finish_library_error(error)

    async def data_received(self, chunk):
        if self._finished or self._closed or self.upload is None:
            return
        upload = self.upload
        try:
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._run_locked,
                upload.write,
                chunk,
            )
        except LibraryError as error:
            if self.upload is upload:
                self.upload = None
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._run_locked,
                upload.abort,
            )
            if not self._finished and not self._closed:
                self.finish_library_error(error)

    async def put(self):
        if self._finished or self._closed or self.upload is None:
            return
        upload = self.upload
        self.upload = None
        try:
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._run_locked,
                upload.finish,
            )
        except LibraryError as error:
            if not self._finished and not self._closed:
                self.finish_library_error(error)
            return
        if self._finished or self._closed:
            return
        self.set_status(201)
        self.write({'path': upload.relative_path, 'size': upload.size})

    def on_connection_close(self):
        self._closed = True
        upload = self.upload
        self.upload = None
        self._schedule_abort(upload)
        super().on_connection_close()

    def on_finish(self):
        self._closed = True
        upload = self.upload
        self.upload = None
        self._schedule_abort(upload)


@tornado.web.stream_request_body
class LibraryFolderHandler(StreamingJsonHandler):
    def initialize(self, library, executor):
        self.library = library
        self.executor = executor

    async def post(self):
        if self._finished or self.reject_oversized_body():
            return
        try:
            body = self.json_body()
            parent = body.get('parent')
            name = body.get('name')
            path = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.library.create_folder,
                parent,
                name,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        self.set_status(201)
        self.write({'path': path})


@tornado.web.stream_request_body
class LibraryEntriesHandler(StreamingJsonHandler):
    def initialize(self, library, executor):
        self.library = library
        self.executor = executor

    async def get(self):
        if self._finished:
            return
        try:
            folder = self.get_query_argument('folder', strip=False)
            entries = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.library.list_entries,
                folder,
            )
        except tornado.web.MissingArgumentError as error:
            self.set_status(400)
            self.finish({'error': {
                'code': 'invalid_request',
                'message': f"Missing query parameter '{error.arg_name}'.",
            }})
            return
        except LibraryError as error:
            self.finish_library_error(error)
            return
        self.write({'entries': entries})

    async def delete(self):
        if self._finished or self.reject_oversized_body():
            return
        try:
            paths = self.json_body().get('paths')
            deleted = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.library.delete_entries,
                paths,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        self.write({'deleted': deleted})


class LibraryRefreshHandler(JsonErrorHandler):
    def initialize(self, library, executor):
        self.library = library
        self.executor = executor

    async def post(self):
        try:
            update_id = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.library.update,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        self.write({'update_id': update_id})


class SpotifyStatusHandler(JsonErrorHandler):
    def initialize(self, spotify_service, executor=None):
        self.spotify_service = spotify_service
        self.executor = executor or self.settings.get('spotify_executor') or self.settings['rpc_executor']

    async def get(self):
        if self.spotify_service is None:
            self.write({
                'enabled': False,
                'configured': False,
                'connected': False,
                'redirect_uri': None,
                'device_name': None,
            })
            return
        status = await tornado.ioloop.IOLoop.current().run_in_executor(
            self.executor,
            self.spotify_service.status,
        )
        self.write(status)

    def _disconnect(self):
        player = getattr(self.spotify_service, 'player', None)
        if player is not None:
            try:
                player.stop()
            except Exception as error:
                logger.warning('Could not stop Spotify playback before disconnect: %s', error)
        try:
            self.spotify_service.oauth.disconnect()
        finally:
            try:
                reset_state = getattr(player, 'reset_state', None)
                if callable(reset_state):
                    reset_state()
            finally:
                ctrl = _get_player_controller()
                clear_last_played = getattr(ctrl, 'clear_last_played', None)
                if callable(clear_last_played):
                    clear_last_played('spotify')

    async def delete(self):
        if self.spotify_service is not None:
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._disconnect,
            )
        self.set_status(204)
        self.finish()


class SpotifyAuthorizationHandler(JsonErrorHandler):
    def initialize(self, spotify_service):
        self.spotify_service = spotify_service

    def post(self):
        from components.player.spotify import SpotifyError

        if self.spotify_service is None:
            self.finish_service_error(SpotifyError(
                'The Spotify integration is not available.',
                status=503,
                code='spotify_not_available',
            ))
            return
        try:
            authorization_url = self.spotify_service.oauth.authorization_url()
        except SpotifyError as error:
            self.finish_service_error(error, default_status=400)
            return
        self.write({'authorization_url': authorization_url})


@tornado.web.stream_request_body
class SpotifyAuthorizationCompletionHandler(StreamingJsonHandler):
    """Complete an authorization with the redirect address the user pasted into the Web App."""

    def initialize(self, spotify_service, executor):
        self.spotify_service = spotify_service
        self.executor = executor

    async def post(self):
        from components.player.spotify import SpotifyError

        if self._finished or self.reject_oversized_body():
            return
        if self.spotify_service is None:
            self.finish_service_error(SpotifyError(
                'The Spotify integration is not available.',
                status=503,
                code='spotify_not_available',
            ))
            return
        try:
            redirect_url = self.json_body().get('redirect_url')
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.spotify_service.oauth.complete_from_redirect,
                redirect_url,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        except SpotifyError as error:
            self.finish_service_error(error, default_status=400)
            return
        status = await tornado.ioloop.IOLoop.current().run_in_executor(
            self.executor,
            self.spotify_service.status,
        )
        self.write(status)


@tornado.web.stream_request_body
class SpotifyLibraryHandler(StreamingJsonHandler):
    def initialize(self, spotify_service, executor):
        self.spotify_service = spotify_service
        self.executor = executor

    def _library(self):
        from components.player.spotify import SpotifyError

        if self.spotify_service is None:
            raise SpotifyError(
                'The Spotify integration is not available.',
                status=503,
                code='spotify_not_available',
            )
        return self.spotify_service.library

    def get(self):
        if self._finished:
            return
        from components.player.spotify import SpotifyError

        try:
            self.write(self._library().status())
        except SpotifyError as error:
            self.finish_service_error(error)

    async def put(self):
        from components.player.spotify import SpotifyError

        if self._finished or self.reject_oversized_body():
            return
        try:
            mode = self.json_body().get('mode')
            state = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._library().set_mode,
                mode,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        except SpotifyError as error:
            self.finish_service_error(error, default_status=400)
            return
        self.write(state)


@tornado.web.stream_request_body
class SpotifyLibraryItemsHandler(SpotifyLibraryHandler):
    async def post(self):
        from components.player.spotify import SpotifyError

        if self._finished or self.reject_oversized_body():
            return
        try:
            link = self.json_body().get('link')
            item = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self._library().add,
                link,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        except SpotifyError as error:
            self.finish_service_error(error, default_status=400)
            return
        self.set_status(201)
        self.write({'item': item})

    async def delete(self):
        from components.player.spotify import SpotifyError

        if self._finished or self.reject_oversized_body():
            return
        try:
            body = self.json_body()
            content_uris = body.get('uris')
            remove = (
                self._library().remove_many
                if content_uris is not None
                else self._library().remove
            )
            remove_value = (
                content_uris
                if content_uris is not None
                else body.get('uri')
            )
            state = await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                remove,
                remove_value,
            )
        except LibraryError as error:
            self.finish_library_error(error)
            return
        except SpotifyError as error:
            self.finish_service_error(error, default_status=400)
            return
        self.write(state)


class SpotifyCallbackHandler(_HostValidationMixin, tornado.web.RequestHandler):
    def initialize(self, spotify_service, executor):
        self.spotify_service = spotify_service

        self.executor = executor

    async def get(self):
        from components.player.spotify import SpotifyError

        error_description = self.get_query_argument('error_description', default=None)
        oauth_error = self.get_query_argument('error', default=None)
        if oauth_error:
            self.set_status(400)
            self.finish(self._page(
                'Spotify connection failed',
                error_description or oauth_error,
            ))
            return
        if self.spotify_service is None:
            self.set_status(503)
            self.finish(self._page(
                'Spotify connection failed',
                'The Spotify integration is not available.',
            ))
            return
        try:
            code = self.get_query_argument('code')
            state = self.get_query_argument('state')
            await tornado.ioloop.IOLoop.current().run_in_executor(
                self.executor,
                self.spotify_service.oauth.complete,
                code,
                state,
            )
        except tornado.web.MissingArgumentError:
            self.set_status(400)
            self.finish(self._page(
                'Spotify connection failed',
                'The callback did not contain the required authorization values.',
            ))
            return
        except SpotifyError as error:
            self.set_status(error.status or 400)
            self.finish(self._page('Spotify connection failed', str(error)))
            return

        self.finish(self._page(
            'Spotify connected',
            'Return to the Phoniebox web app. This window can be closed.',
        ))

    def _page(self, title, message):
        self.set_header('Content-Type', 'text/html; charset=UTF-8')
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            f'<title>{tornado.escape.xhtml_escape(title)}</title></head>'
            '<body>'
            f'<h1>{tornado.escape.xhtml_escape(title)}</h1>'
            f'<p>{tornado.escape.xhtml_escape(message)}</p>'
            '</body></html>'
        )


class EventsHandler(_HostValidationMixin, tornado.websocket.WebSocketHandler):
    def initialize(self, broker):
        self.broker = broker
        self.subscriptions = set()

    def open(self):
        self.broker.register(self)

    def on_message(self, message):
        try:
            command = json.loads(message)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.close(code=1003, reason='Messages must contain JSON.')
            return

        if not isinstance(command, dict):
            self.close(code=1008, reason='Commands must be objects.')
            return

        command_type = command.get('type')
        topics = command.get('topics')
        if (
            command_type not in ('subscribe', 'unsubscribe')
            or not isinstance(topics, list)
            or any(not isinstance(topic, str) for topic in topics)
        ):
            self.close(code=1008, reason='Invalid subscription command.')
            return

        if command_type == 'subscribe':
            self.broker.subscribe(self, topics)
        else:
            self.broker.unsubscribe(self, topics)

    def on_close(self):
        self.broker.unregister(self)


def make_application(
    broker,
    executor,
    rpc_processor=process_request,
    library=None,
    library_executor=None,
    spotify_service=None,
    spotify_executor=None,
    player_executor=None,
    allowed_hosts=None,
):
    if library is None:
        library = create_music_library()
    if library_executor is None:
        library_executor = executor
    if spotify_executor is None:
        spotify_executor = executor
    if player_executor is None:
        player_executor = executor
    if spotify_service is None:
        from components.player.spotify_plugin import get_spotify_service
        spotify_service = get_spotify_service()
    return tornado.web.Application(
        [
            (r'/api/v1/health', HealthHandler),
            (r'/api/v1/rpc', RpcHandler),
            (r'/api/v1/events', EventsHandler, {'broker': broker}),
            (
                r'/api/v1/library/files',
                LibraryUploadHandler,
                {'library': library, 'executor': library_executor},
            ),
            (
                r'/api/v1/library/folders',
                LibraryFolderHandler,
                {'library': library, 'executor': library_executor},
            ),
            (
                r'/api/v1/library/entries',
                LibraryEntriesHandler,
                {'library': library, 'executor': library_executor},
            ),
            (
                r'/api/v1/library/refresh',
                LibraryRefreshHandler,
                {'library': library, 'executor': library_executor},
            ),
            (
                r'/api/v1/spotify',
                SpotifyStatusHandler,
                {'spotify_service': spotify_service, 'executor': spotify_executor},
            ),
            (
                r'/api/v1/spotify/oauth/start',
                SpotifyAuthorizationHandler,
                {'spotify_service': spotify_service},
            ),
            (
                r'/api/v1/spotify/oauth/complete',
                SpotifyAuthorizationCompletionHandler,
                {'spotify_service': spotify_service, 'executor': spotify_executor},
            ),
            (
                r'/api/v1/spotify/library',
                SpotifyLibraryHandler,
                {'spotify_service': spotify_service, 'executor': spotify_executor},
            ),
            (
                r'/api/v1/spotify/library/items',
                SpotifyLibraryItemsHandler,
                {'spotify_service': spotify_service, 'executor': spotify_executor},
            ),
            (
                r'/api/v1/spotify/oauth/callback',
                SpotifyCallbackHandler,
                {'spotify_service': spotify_service, 'executor': spotify_executor},
            ),
        ],
        rpc_executor=executor,
        player_executor=player_executor,
        spotify_executor=spotify_executor,
        spotify_service=spotify_service,
        rpc_processor=rpc_processor,
        allowed_hosts=default_allowed_hosts(allowed_hosts),
        websocket_max_message_size=MAX_MESSAGE_SIZE,
        websocket_ping_interval=PING_INTERVAL_SECONDS,
        websocket_ping_timeout=PING_TIMEOUT_SECONDS,
    )


class ApiServer(threading.Thread):
    """Run the browser API on an isolated Tornado I/O loop."""

    def __init__(self, bind_address=None, port=None, allowed_hosts=None):
        super().__init__(name='ApiServer', daemon=True)
        self.bind_address = bind_address or cfg.getn('api', 'bind_address', default='127.0.0.1')
        self.port = port if port is not None else cfg.getn('api', 'port', default=5556)
        self.allowed_hosts = (
            cfg.getn('api', 'allowed_hosts', default=[])
            if allowed_hosts is None
            else allowed_hosts
        )
        self.broker = EventBroker()
        self._ready = threading.Event()
        self._startup_error = None
        self._io_loop = None
        self._http_server = None
        self._subscription = None
        self._executor = None
        self._player_executor = None
        self._library_executor = None
        self._spotify_executor = None
        self._stopping = False

    def start_and_wait(self, timeout=5):
        self.start()
        if not self._ready.wait(timeout):
            raise TimeoutError('Timed out while starting API server.')
        if self._startup_error is not None:
            raise RuntimeError('Could not start API server.') from self._startup_error

    def run(self):
        asyncio.set_event_loop(asyncio.new_event_loop())
        self._io_loop = tornado.ioloop.IOLoop.current()
        try:
            self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ApiRpc')
            self._player_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ApiPlayer')
            self._library_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ApiLibrary')
            self._spotify_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ApiSpotify')
            application = make_application(
                self.broker,
                self._executor,
                library_executor=self._library_executor,
                spotify_executor=self._spotify_executor,
                player_executor=self._player_executor,
                allowed_hosts=self.allowed_hosts,
            )
            self._http_server = tornado.httpserver.HTTPServer(
                application,
                max_body_size=MAX_UPLOAD_SIZE,
            )
            self._http_server.listen(self.port, address=self.bind_address)

            self._subscription = publishing.subscribe(self._deliver_event)

            logger.info(f"API server listening on {self.bind_address}:{self.port}")
            self._ready.set()
            self._io_loop.start()
        except Exception as error:
            self._startup_error = error
            logger.exception("API server failed")
            self._ready.set()
        finally:
            self._close_resources()
            self._io_loop.close(all_fds=False)

    def _deliver_event(self, message):
        # Called in the PublishServer thread: hand the message over to this server's I/O loop
        try:
            self._io_loop.add_callback(self.broker.publish, message)
        except RuntimeError:
            # The I/O loop has been closed while shutting down
            pass

    def terminate(self, timeout=5):
        logger.info("Closing API server")
        if not self.is_alive():
            return
        self._ready.wait(timeout)
        if self._io_loop is not None:
            self._io_loop.add_callback(self._stop_server)
        self.join(timeout)
        if self.is_alive():
            logger.warning("API server did not stop within the shutdown timeout")

    def _stop_server(self):
        if self._stopping:
            return
        self._stopping = True
        for client in tuple(self.broker.clients):
            client.close(code=1001, reason='Server shutting down.')
        if self._http_server is not None:
            self._http_server.stop()
        self._io_loop.stop()

    def _close_resources(self):
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None

        if self._http_server is not None:
            self._http_server.stop()
            self._http_server = None

        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        if self._player_executor is not None:
            self._player_executor.shutdown(wait=False, cancel_futures=True)
            self._player_executor = None
        if self._library_executor is not None:
            self._library_executor.shutdown(wait=False, cancel_futures=True)
            self._library_executor = None
        if self._spotify_executor is not None:
            self._spotify_executor.shutdown(wait=False, cancel_futures=True)
            self._spotify_executor = None
