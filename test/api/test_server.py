import asyncio
import json
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
import tornado.gen
import tornado.httpclient
import tornado.testing
import tornado.websocket

import jukebox.plugs as plugs
import jukebox.publishing.server as publishing_server
from jukebox.api.server import (
    ApiServer,
    EventBroker,
    MAX_MESSAGE_SIZE,
    _uses_spotify_executor,
    make_application,
)
from jukebox.library import LibraryError, MusicLibrary


class FakeClient:
    def __init__(self):
        self.subscriptions = set()
        self.messages = []

    def write_message(self, message):
        self.messages.append(message)
        return None


class FakeSpotifyOAuth:
    def __init__(self):
        self.completed = []
        self.disconnected = False

    def authorization_url(self):
        return 'https://accounts.spotify.test/authorize'

    def complete(self, code, state):
        self.completed.append((code, state))

    def complete_from_redirect(self, redirect_url):
        from components.player.spotify import SpotifyError

        if 'code=' not in redirect_url:
            raise SpotifyError('No authorization values.', status=400, code='invalid_redirect_url')
        self.completed.append(redirect_url)

    def disconnect(self):
        self.disconnected = True


class FakeSpotifyService:
    def __init__(self):
        self.oauth = FakeSpotifyOAuth()
        self.library = FakeSpotifyLibrary()

    def status(self):
        return {
            'enabled': True,
            'configured': True,
            'connected': False,
            'redirect_uri': 'https://box.example/api/v1/spotify/oauth/callback',
            'device_name': 'Phoniebox',
        }


class FakeSpotifyLibrary:
    def __init__(self):
        self.mode = 'account'
        self.items = []

    def status(self):
        return {'mode': self.mode, 'items': self.items}

    def set_mode(self, mode):
        self.mode = mode
        return self.status()

    def add(self, link):
        item = {
            'album': 'Quiet Time',
            'content_uri': 'spotify:playlist:playlist-id',
            'source_link': link,
        }
        self.items.append(item)
        return item

    def remove(self, uri):
        self.items = [
            item for item in self.items
            if item['content_uri'] != uri
        ]
        return self.status()

    def remove_many(self, uris):
        self.items = [
            item for item in self.items
            if item['content_uri'] not in uris
        ]
        return self.status()


def test_broker_uses_prefix_matching_and_per_client_snapshots():
    broker = EventBroker()
    player = FakeClient()
    core = FakeClient()
    broker.publish([b'player.status', b'{"playing": true}'])
    broker.publish([b'core.version', b'"3.0"'])

    broker.register(player)
    broker.register(core)
    broker.subscribe(player, ['player'])
    broker.subscribe(core, ['core.version'])

    assert player.messages == [{
        'type': 'event',
        'topic': 'player.status',
        'data': {'playing': True},
        'replay': True,
    }]
    assert core.messages == [{
        'type': 'event',
        'topic': 'core.version',
        'data': '3.0',
        'replay': True,
    }]


def test_broker_subscribe_all_unsubscribe_and_revoke():
    broker = EventBroker()
    client = FakeClient()
    broker.register(client)
    broker.subscribe(client, [''])

    broker.publish([b'volume.level', b'12'])
    broker.publish([b'volume.level', b''])
    broker.unsubscribe(client, [''])
    broker.publish([b'volume.level', b'13'])

    assert client.messages == [
        {'type': 'event', 'topic': 'volume.level', 'data': 12},
        {'type': 'revoke', 'topic': 'volume.level'},
    ]
    assert broker.cache['volume.level'] == 13


def test_api_server_thread_lifecycle_and_stable_subscription():
    port_socket = socket.socket()
    port_socket.bind(('127.0.0.1', 0))
    port = port_socket.getsockname()[1]
    port_socket.close()

    while not publishing_server._inbox.empty():
        publishing_server._inbox.get_nowait()
    publish_server = publishing_server.PublishServer()
    publish_server.start()
    publisher = publishing_server.Publisher()
    server = ApiServer(bind_address='127.0.0.1', port=port)
    try:
        server.start_and_wait()
        with urllib.request.urlopen(
            f'http://127.0.0.1:{port}/api/v1/health',
            timeout=2,
        ) as response:
            assert json.load(response) == {'status': 'ok'}

        deadline = time.monotonic() + 2
        while not publish_server.subscriptions and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(publish_server.subscriptions) == 1
        assert publish_server.subscriptions[0].topics == (b'',)

        publisher.send('core.version', 'test-version')
        deadline = time.monotonic() + 2
        while 'core.version' not in server.broker.cache and time.monotonic() < deadline:
            time.sleep(0.01)

        async def read_snapshot():
            websocket = await tornado.websocket.websocket_connect(
                f'ws://127.0.0.1:{port}/api/v1/events',
            )
            websocket.write_message(json.dumps({
                'type': 'subscribe',
                'topics': ['core'],
            }))
            message = await tornado.gen.with_timeout(
                timedelta(seconds=2),
                websocket.read_message(),
            )
            websocket.close()
            return json.loads(message)

        assert asyncio.run(read_snapshot()) == {
            'type': 'event',
            'topic': 'core.version',
            'data': 'test-version',
            'replay': True,
        }
        # Browser subscriptions are served from the API's cache, not by subscribing the bus again
        assert len(publish_server.subscriptions) == 1
    finally:
        server.terminate()
        publisher.close_server()
        publish_server.join(2)

    assert not server.is_alive()
    assert not publish_server.is_alive()
    # The API server ended its subscription when stopping
    assert publish_server.subscriptions == []


class ApiHandlerTest(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.library_executor = ThreadPoolExecutor(max_workers=1)
        self.spotify_executor = ThreadPoolExecutor(max_workers=1)
        self.rpc_processor = lambda request: {
            'result': request['kwargs']['value'],
            'id': request.get('id'),
        }
        self.broker = EventBroker()
        self.library_directory = tempfile.TemporaryDirectory()
        self.library_updates = []
        self.library = MusicLibrary(
            lambda: self.library_directory.name,
            lambda: self.library_updates.append('update') or 'update-1',
        )
        self.spotify_service = FakeSpotifyService()
        return make_application(
            self.broker,
            self.executor,
            self.rpc_processor,
            library=self.library,
            library_executor=self.library_executor,
            spotify_service=self.spotify_service,
            spotify_executor=self.spotify_executor,
        )

    def tearDown(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.library_executor.shutdown(wait=True, cancel_futures=True)
        self.spotify_executor.shutdown(wait=True, cancel_futures=True)
        self.library_directory.cleanup()
        super().tearDown()

    def test_health(self):
        response = self.fetch('/api/v1/health')

        assert response.code == 200
        assert json.loads(response.body) == {'status': 'ok'}

    def test_spotify_status_authorization_callback_and_disconnect(self):
        status = self.fetch('/api/v1/spotify')
        assert status.code == 200
        assert json.loads(status.body)['device_name'] == 'Phoniebox'

        start = self.fetch(
            '/api/v1/spotify/oauth/start',
            method='POST',
            body=b'',
        )
        assert json.loads(start.body) == {
            'authorization_url': 'https://accounts.spotify.test/authorize',
        }

        callback = self.fetch(
            '/api/v1/spotify/oauth/callback?code=code-value&state=state-value',
        )
        assert callback.code == 200
        assert b'Spotify connected' in callback.body
        assert self.spotify_service.oauth.completed == [('code-value', 'state-value')]

        disconnected = self.fetch(
            '/api/v1/spotify',
            method='DELETE',
            body=None,
        )
        assert disconnected.code == 204
        assert self.spotify_service.oauth.disconnected

    def test_spotify_authorization_completes_with_pasted_redirect(self):
        pasted = 'http://127.0.0.1:3000/api/v1/spotify/oauth/callback?code=c&state=s'
        completed = self.fetch(
            '/api/v1/spotify/oauth/complete',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'redirect_url': pasted}),
        )
        assert completed.code == 200
        assert json.loads(completed.body)['device_name'] == 'Phoniebox'
        assert self.spotify_service.oauth.completed == [pasted]

        rejected = self.fetch(
            '/api/v1/spotify/oauth/complete',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'redirect_url': 'http://127.0.0.1:3000/'}),
        )
        assert rejected.code == 400
        assert json.loads(rejected.body)['error']['code'] == 'invalid_redirect_url'

        not_json = self.fetch(
            '/api/v1/spotify/oauth/complete',
            method='POST',
            headers={'Content-Type': 'text/plain'},
            body=pasted,
        )
        assert not_json.code == 400
        assert json.loads(not_json.body)['error']['code'] == 'invalid_content_type'
        assert self.spotify_service.oauth.completed == [pasted]

    def test_spotify_library_mode_and_curated_items(self):
        initial = self.fetch('/api/v1/spotify/library')
        assert json.loads(initial.body) == {'mode': 'account', 'items': []}

        mode = self.fetch(
            '/api/v1/spotify/library',
            method='PUT',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'mode': 'curated'}),
        )
        assert json.loads(mode.body)['mode'] == 'curated'

        added = self.fetch(
            '/api/v1/spotify/library/items',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({
                'link': 'https://open.spotify.com/playlist/playlist-id',
            }),
        )
        assert added.code == 201
        assert json.loads(added.body)['item']['content_uri'] == (
            'spotify:playlist:playlist-id'
        )

        removed = self.fetch(
            '/api/v1/spotify/library/items',
            method='DELETE',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'uri': 'spotify:playlist:playlist-id'}),
            allow_nonstandard_methods=True,
        )
        assert json.loads(removed.body) == {'mode': 'curated', 'items': []}

        self.spotify_service.library.items = [
            {'content_uri': 'spotify:album:one'},
            {'content_uri': 'spotify:playlist:two'},
        ]
        removed_many = self.fetch(
            '/api/v1/spotify/library/items',
            method='DELETE',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({
                'uris': [
                    'spotify:album:one',
                    'spotify:playlist:two',
                ],
            }),
            allow_nonstandard_methods=True,
        )
        assert json.loads(removed_many.body) == {
            'mode': 'curated',
            'items': [],
        }

    def test_http_rpc(self):
        response = self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Content-Type': 'application/json; charset=utf-8'},
            body=json.dumps({'kwargs': {'value': 7}, 'id': 'request'}),
        )

        assert response.code == 200
        assert json.loads(response.body) == {'result': 7, 'id': 'request'}

    def test_http_rpc_failure_uses_envelope_with_status_200(self):
        self._app.settings['rpc_processor'] = lambda request: {
            'error': {'code': -1, 'message': 'plugin failed'},
            'id': request.get('id'),
        }
        response = self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'id': 'request'}),
        )

        assert response.code == 200
        assert json.loads(response.body) == {
            'error': {'code': -1, 'message': 'plugin failed'},
            'id': 'request',
        }

    def test_http_rpc_rejects_invalid_content(self):
        invalid_requests = [
            ('{', 'application/json'),
            ('[]', 'application/json'),
            ('{}', 'text/plain'),
        ]
        for body, content_type in invalid_requests:
            response = self.fetch(
                '/api/v1/rpc',
                method='POST',
                headers={'Content-Type': content_type},
                body=body,
                raise_error=False,
            )

            assert response.code == 400

    def test_http_rpc_rejects_oversized_body(self):
        response = self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=' ' * (MAX_MESSAGE_SIZE + 1),
            raise_error=False,
        )

        assert response.code == 413

    def test_library_upload_create_delete_and_refresh(self):
        folder_response = self.fetch(
            '/api/v1/library/folders',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'parent': '.', 'name': 'Album'}),
        )
        assert folder_response.code == 201
        assert json.loads(folder_response.body) == {'path': 'Album'}

        query = urllib.parse.urlencode({'folder': 'Album', 'name': 'track.mp3'})
        upload_response = self.fetch(
            f'/api/v1/library/files?{query}',
            method='PUT',
            headers={'Content-Type': 'audio/mpeg'},
            body=b'audio data',
        )
        assert upload_response.code == 201
        assert json.loads(upload_response.body) == {
            'path': 'Album/track.mp3',
            'size': 10,
        }
        assert (
            Path(self.library_directory.name) / 'Album' / 'track.mp3'
        ).read_bytes() == b'audio data'

        list_response = self.fetch(
            '/api/v1/library/entries?folder=Album',
        )
        assert list_response.code == 200
        assert json.loads(list_response.body) == {
            'entries': [{
                'name': 'track.mp3',
                'relpath': 'Album/track.mp3',
                'type': 'file',
            }],
        }

        duplicate_response = self.fetch(
            f'/api/v1/library/files?{query}',
            method='PUT',
            body=b'replacement',
            raise_error=False,
        )
        assert duplicate_response.code == 409
        assert json.loads(duplicate_response.body)['error']['code'] == 'duplicate_name'

        refresh_response = self.fetch(
            '/api/v1/library/refresh',
            method='POST',
            body=b'',
        )
        assert refresh_response.code == 200
        assert json.loads(refresh_response.body) == {'update_id': 'update-1'}
        assert self.library_updates == ['update']

        delete_response = self.fetch(
            '/api/v1/library/entries',
            method='DELETE',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'paths': ['Album']}),
            allow_nonstandard_methods=True,
        )
        assert delete_response.code == 200
        assert json.loads(delete_response.body) == {'deleted': ['Album']}
        assert not (Path(self.library_directory.name) / 'Album').exists()

    def test_library_endpoints_reject_invalid_types_and_paths(self):
        unsupported_query = urllib.parse.urlencode({'folder': '.', 'name': 'archive.zip'})
        unsupported = self.fetch(
            f'/api/v1/library/files?{unsupported_query}',
            method='PUT',
            body=b'archive',
            raise_error=False,
        )
        assert unsupported.code == 415
        assert json.loads(unsupported.body)['error']['code'] == 'unsupported_file_type'

        traversal_query = urllib.parse.urlencode({'folder': '..', 'name': 'track.mp3'})
        traversal = self.fetch(
            f'/api/v1/library/files?{traversal_query}',
            method='PUT',
            body=b'audio',
            raise_error=False,
        )
        assert traversal.code == 400
        assert json.loads(traversal.body)['error']['code'] == 'invalid_path'

        delete_root = self.fetch(
            '/api/v1/library/entries',
            method='DELETE',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'paths': ['.']}),
            allow_nonstandard_methods=True,
            raise_error=False,
        )
        assert delete_root.code == 400
        assert json.loads(delete_root.body)['error']['code'] == 'invalid_path'

    def test_library_json_requests_remain_limited_to_one_mebibyte(self):
        response = self.fetch(
            '/api/v1/library/folders',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=b' ' * (MAX_MESSAGE_SIZE + 1),
            raise_error=False,
        )

        assert response.code == 413
        assert json.loads(response.body)['error']['code'] == 'request_too_large'

    @tornado.testing.gen_test
    async def test_websocket_origin_is_rejected(self):
        request = tornado.httpclient.HTTPRequest(
            self.get_url('/api/v1/events').replace('http:', 'ws:'),
            headers={'Origin': 'http://not-the-jukebox.invalid'},
        )

        with pytest.raises(tornado.httpclient.HTTPClientError) as error:
            await tornado.websocket.websocket_connect(request)

        assert error.value.code == 403

    @tornado.testing.gen_test
    async def test_websocket_snapshot_updates_unsubscribe_and_reconnect(self):
        self.broker.publish([b'player.status', b'{"playing": false}'])
        url = self.get_url('/api/v1/events').replace('http:', 'ws:')
        first = await tornado.websocket.websocket_connect(url)
        first.write_message(json.dumps({
            'type': 'subscribe',
            'topics': ['player'],
        }))

        snapshot = json.loads(await first.read_message())
        assert snapshot == {
            'type': 'event',
            'topic': 'player.status',
            'data': {'playing': False},
            'replay': True,
        }

        self.broker.publish([b'player.status', b'{"playing": true}'])
        update = json.loads(await first.read_message())
        assert update == {
            'type': 'event',
            'topic': 'player.status',
            'data': {'playing': True},
        }

        first.write_message(json.dumps({
            'type': 'unsubscribe',
            'topics': ['player'],
        }))
        await tornado.gen.sleep(0.01)
        self.broker.publish([b'player.status', b''])
        with pytest.raises(asyncio.TimeoutError):
            await tornado.gen.with_timeout(
                timedelta(milliseconds=20),
                first.read_message(),
            )
        first.close()

        second = await tornado.websocket.websocket_connect(url)
        second.write_message(json.dumps({
            'type': 'subscribe',
            'topics': ['player'],
        }))
        with pytest.raises(asyncio.TimeoutError):
            await tornado.gen.with_timeout(
                timedelta(milliseconds=20),
                second.read_message(),
            )
        second.close()

    @tornado.testing.gen_test
    async def test_blocking_rpc_does_not_block_health(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def blocking_processor(request):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(tornado.testing.get_async_test_timeout()):
                raise TimeoutError('Health check did not complete while the RPC was blocked')
            return {'result': 'done', 'id': request.get('id')}

        self._app.settings['rpc_processor'] = blocking_processor
        request = tornado.httpclient.HTTPRequest(
            self.get_url('/api/v1/rpc'),
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'id': 'request'}),
        )
        rpc_future = self.http_client.fetch(request)
        try:
            await started.wait()
            health = await self.http_client.fetch(self.get_url('/api/v1/health'))
            assert health.code == 200
            assert not rpc_future.done()
        finally:
            release.set()

        rpc = await rpc_future
        assert json.loads(rpc.body)['result'] == 'done'

    def test_library_upload_and_list_preserve_trailing_spaces(self):
        folder_path = Path(self.library_directory.name) / 'Album '
        folder_path.mkdir()
        query = urllib.parse.urlencode({'folder': 'Album ', 'name': 'track.mp3 '})
        upload = self.fetch(
            f'/api/v1/library/files?{urllib.parse.urlencode({"folder": "Album ", "name": " track.mp3"})}',
            method='PUT',
            body=b'audio',
        )
        assert upload.code == 201
        assert json.loads(upload.body)['path'] == 'Album / track.mp3'
        assert (folder_path / ' track.mp3').read_bytes() == b'audio'

        # Trailing space on filename is also preserved (fails extension check rather than stripping to .mp3).
        trailing_name = self.fetch(
            f'/api/v1/library/files?{query}',
            method='PUT',
            body=b'audio',
            raise_error=False,
        )
        assert trailing_name.code == 415

        listed = self.fetch(
            f'/api/v1/library/entries?{urllib.parse.urlencode({"folder": "Album "})}',
        )
        assert listed.code == 200
        assert [entry['relpath'] for entry in json.loads(listed.body)['entries']] == ['Album / track.mp3']

    @tornado.testing.gen_test
    async def test_library_upload_runs_off_event_loop(self):
        loop = asyncio.get_running_loop()
        write_started = asyncio.Event()
        release_write = threading.Event()
        threads = {}
        loop_thread = threading.current_thread()
        real_start_upload = self.library.start_upload

        def wrapped_start_upload(folder, name):
            threads['start'] = threading.current_thread()
            session = real_start_upload(folder, name)
            real_write = session.write
            real_finish = session.finish

            def wrapped_write(chunk):
                threads['write'] = threading.current_thread()
                loop.call_soon_threadsafe(write_started.set)
                assert release_write.wait(tornado.testing.get_async_test_timeout())
                return real_write(chunk)

            def wrapped_finish():
                threads['finish'] = threading.current_thread()
                return real_finish()

            session.write = wrapped_write
            session.finish = wrapped_finish
            return session

        self.library.start_upload = wrapped_start_upload
        query = urllib.parse.urlencode({'folder': '.', 'name': 'slow.mp3'})
        upload_future = self.http_client.fetch(
            self.get_url(f'/api/v1/library/files?{query}'),
            method='PUT',
            body=b'payload',
        )
        try:
            await write_started.wait()
            health = await self.http_client.fetch(self.get_url('/api/v1/health'))
            assert health.code == 200
            assert not upload_future.done()
        finally:
            release_write.set()

        response = await upload_future
        assert response.code == 201
        assert all(thread is not loop_thread for thread in threads.values())

    @tornado.testing.gen_test
    async def test_slow_spotify_rpc_does_not_block_regular_rpc(self):
        loop = asyncio.get_running_loop()
        spotify_started = asyncio.Event()
        release_spotify = threading.Event()

        def processor(request):
            if request.get('kwargs', {}).get('provider') == 'spotify':
                loop.call_soon_threadsafe(spotify_started.set)
                assert release_spotify.wait(tornado.testing.get_async_test_timeout())
                return {'result': 'spotify-done', 'id': request.get('id')}
            return {'result': 'local-done', 'id': request.get('id')}

        self._app.settings['rpc_processor'] = processor
        spotify_future = self.http_client.fetch(
            self.get_url('/api/v1/rpc'),
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'id': 'sp', 'kwargs': {'provider': 'spotify'}}),
        )
        try:
            await spotify_started.wait()
            local = await self.http_client.fetch(
                self.get_url('/api/v1/rpc'),
                method='POST',
                headers={'Content-Type': 'application/json'},
                body=json.dumps({'id': 'loc', 'kwargs': {'value': 1}}),
            )
            assert json.loads(local.body)['result'] == 'local-done'
            assert not spotify_future.done()
        finally:
            release_spotify.set()

        spotify_resp = await spotify_future
        assert json.loads(spotify_resp.body)['result'] == 'spotify-done'

    def test_spotify_disconnect_stops_before_and_resets_after_clearing_tokens(self):
        events = []

        class FailingPlayer:
            def stop(self):
                events.append(('stop', self_service.oauth.disconnected))
                raise RuntimeError('pause failed')

            def reset_state(self):
                events.append(('reset', self_service.oauth.disconnected))

        self_service = self.spotify_service
        self_service.player = FailingPlayer()

        response = self.fetch('/api/v1/spotify', method='DELETE', body=None)
        assert response.code == 204
        assert self_service.oauth.disconnected is True
        assert events == [('stop', False), ('reset', True)]


def test_plugs_call_releases_global_lock_during_execution(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    second_finished = threading.Event()

    worker_ok = threading.Event()

    def slow():
        entered.set()
        assert release.wait(2)
        worker_ok.set()
        return 'slow'

    def fast():
        second_finished.set()
        return 'fast'

    monkeypatch.setattr(
        plugs,
        'dereference',
        lambda pkg, plugin_name, method=None, args=None, kwargs=None: (
            slow if plugin_name == 'slow' else fast,
            (),
            {},
        ),
    )

    worker = threading.Thread(target=plugs.call, args=('player', 'slow'), daemon=True)
    worker.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        assert plugs.call('volume', 'fast') == 'fast'
        assert time.monotonic() - started < 0.5
        assert second_finished.is_set()
    finally:
        release.set()
        worker.join(1)
    assert worker_ok.is_set()


def test_exit_gracefully_saves_config_when_player_stop_hangs(monkeypatch):
    import jukebox.daemon as daemon_mod

    stop_started = threading.Event()
    release_stop = threading.Event()
    saved = []

    box = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    box.api_server = None
    box.nvm = type('Nvm', (), {'save_all': lambda self: saved.append('nvm')})()

    monkeypatch.setattr(daemon_mod.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(daemon_mod.cfg, 'save', lambda **kwargs: saved.append('cfg'))
    monkeypatch.setattr(daemon_mod.plugin, 'close_down', lambda **kwargs: [])

    def hanging_stop(package, plugin_name, method=None, **kwargs):
        stop_started.set()
        release_stop.wait(5)

    monkeypatch.setattr(daemon_mod.plugin, 'call_ignore_errors', hanging_stop)

    started = time.monotonic()
    try:
        box.exit_gracefully(15, timeout=0.4)
    finally:
        release_stop.set()
    elapsed = time.monotonic() - started

    assert stop_started.is_set()
    assert saved == ['nvm', 'cfg']
    assert elapsed < 1.5


def test_stalled_spotify_play_does_not_block_controls_or_mpd(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.coordinator import PlayerCoordinator

    started = threading.Event()
    release = threading.Event()

    def slow_play(*args, **kwargs):
        started.set()
        release.wait(2.0)

    spotify = SimpleNamespace(
        set_active=lambda a: None,
        play_album=slow_play,
        pause=lambda state=1: 'paused',
        stop=lambda: 'stopped',
        playerstatus=lambda: {'state': 'play'},
        library_source=lambda: {'id': 'spotify'},
    )
    mpd = SimpleNamespace(
        set_active=lambda a: None,
        stop=lambda: 'mpd_stopped',
        pause=lambda state=1: 'mpd_paused',
        play_folder=lambda folder, recursive=False: folder,
        playerstatus=lambda: {'state': 'play'},
        list_albums=lambda: [{'album': 'Local'}],
        list_library_items=lambda ct=None: [{'album': 'Local'}],
        library_source=lambda: {'id': 'mpd'},
    )
    coord = PlayerCoordinator()
    coord.register_backend('mpd', mpd, make_active=True)
    coord.register_backend('spotify', spotify)

    for method_name in ('play_album', 'play_single', 'play_card', 'play_folder', 'list_library_sources'):
        assert getattr(getattr(PlayerCoordinator, method_name), 'plugs_concurrent', False) is True

    worker = threading.Thread(
        target=coord.play_album,
        args=('', '', 'spotify:album:1', 'spotify'),
        daemon=True,
    )
    worker.start()
    try:
        assert started.wait(1.0)
        for label, fn in (
            ('pause', lambda: coord.pause(1)),
            ('stop', coord.stop),
            ('playerstatus', coord.playerstatus),
            ('list_albums', lambda: coord.list_albums('mpd')),
            ('list_library_items', lambda: coord.list_library_items('mpd')),
            ('list_library_sources', coord.list_library_sources),
            ('play_folder', lambda: coord.play_folder('kids')),
        ):
            done = threading.Event()
            threading.Thread(target=lambda f=fn, d=done: (f(), d.set()), daemon=True).start()
            assert done.wait(0.25), f'{label} blocked while Spotify play_album was stalled'
        assert coord.get_active_backend() == 'mpd'
    finally:
        release.set()
        worker.join(2.0)


def test_uses_spotify_executor_covers_folder_lists_and_active_controls():
    assert _uses_spotify_executor({'kwargs': {'folder': 'spotify:album:1'}}) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_library_items', 'kwargs': {},
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_albums',
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_library_items', 'kwargs': {'provider': 'mpd'},
    }) is False
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'select_backend', 'kwargs': {'name': 'spotify'},
    }) is True
    assert _uses_spotify_executor(
        {'package': 'player', 'plugin': 'ctrl', 'method': 'pause'},
        active_backend='spotify',
    ) is True
    assert _uses_spotify_executor(
        {'package': 'player', 'plugin': 'ctrl', 'method': 'pause'},
        active_backend='mpd',
    ) is False
    assert _uses_spotify_executor(
        {'package': 'player', 'plugin': 'ctrl', 'method': 'playerstatus'},
        active_backend='spotify',
    ) is False
    assert _uses_spotify_executor(
        {'package': 'volume', 'plugin': 'ctrl', 'method': 'get_volume'},
        active_backend='spotify',
    ) is False


def test_player_pauses_do_not_starve_volume_rpc_when_spotify_is_active():
    from types import SimpleNamespace

    release = threading.Event()
    pauses_started = threading.Event()
    count = {'n': 0}

    def processor(req):
        if req.get('package') == 'volume':
            return {'result': 42, 'id': req.get('id')}
        count['n'] += 1
        if count['n'] >= 2:
            pauses_started.set()
        release.wait(2.0)
        return {'result': 'paused', 'id': req.get('id')}

    async def run_check():
        rpc_ex = ThreadPoolExecutor(max_workers=2)
        player_ex = ThreadPoolExecutor(max_workers=2)
        spotify_ex = ThreadPoolExecutor(max_workers=2)
        svc = SimpleNamespace(player=SimpleNamespace(_active=True))
        app = make_application(
            EventBroker(),
            rpc_ex,
            rpc_processor=processor,
            player_executor=player_ex,
            spotify_service=svc,
            spotify_executor=spotify_ex,
        )
        srv = app.listen(0, address='127.0.0.1')
        port = next(iter(srv._sockets.values())).getsockname()[1]
        client = tornado.httpclient.AsyncHTTPClient()
        url = f'http://127.0.0.1:{port}/api/v1/rpc'
        hdrs = {'Content-Type': 'application/json'}
        pauses = [
            client.fetch(url, method='POST', headers=hdrs, body=json.dumps({
                'package': 'player', 'plugin': 'ctrl', 'method': 'pause', 'id': i,
            }))
            for i in range(4)
        ]
        await asyncio.to_thread(pauses_started.wait, 1.0)
        try:
            vol = await asyncio.wait_for(
                client.fetch(url, method='POST', headers=hdrs, body=json.dumps({
                    'package': 'volume', 'plugin': 'ctrl', 'method': 'get_volume', 'id': 99,
                })),
                timeout=0.5,
            )
            assert json.loads(vol.body)['result'] == 42
        finally:
            release.set()
            await asyncio.gather(*pauses, return_exceptions=True)
            srv.stop()
            rpc_ex.shutdown(wait=False)
            player_ex.shutdown(wait=False)
            spotify_ex.shutdown(wait=False)

    asyncio.run(run_check())


def test_spotify_reset_state_clears_last_playback_body(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from components.player.backends.spotify import SpotifyPlayer

    player = SpotifyPlayer.__new__(SpotifyPlayer)
    player._lock = threading.RLock()
    player._active = False
    player._poll_seq = 0
    player._applied_seq = 0
    player._published_seq = 0
    player._state_epoch = 0
    player._reset_epoch = 0
    player._device_id = 'dev-1'
    player._last_playback_body = {'context_uri': 'spotify:album:prev'}
    player._status = {'state': 'play'}

    player.reset_state()
    assert player._reset_epoch == 1
    assert player._device_id is None
    assert player._last_playback_body is None
    assert player._status['state'] == 'stop'


def test_upload_session_write_and_finish_after_abort_raise_library_error(tmp_path):
    lib = MusicLibrary(lambda: str(tmp_path), lambda: None)
    session = lib.start_upload('.', 'song.mp3')
    session.abort()
    with pytest.raises(LibraryError) as write_err:
        session.write(b'data')
    assert write_err.value.code == 'upload_closed'
    with pytest.raises(LibraryError) as finish_err:
        session.finish()
    assert finish_err.value.code == 'upload_closed'


def test_superseded_spotify_switch_does_not_clobber_newer_mpd_play(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from unittest.mock import Mock
    from components.player.coordinator import PlayerCoordinator

    stop_started = threading.Event()
    release_stop = threading.Event()

    def slow_stop():
        stop_started.set()
        release_stop.wait(2.0)

    mpd = SimpleNamespace(
        set_active=Mock(),
        stop=Mock(side_effect=slow_stop),
        play_folder=Mock(return_value='kids'),
    )
    spotify = SimpleNamespace(
        set_active=Mock(),
        stop=Mock(),
        play_album=Mock(),
    )
    coord = PlayerCoordinator()
    coord.register_backend('mpd', mpd, make_active=True)
    coord.register_backend('spotify', spotify)

    worker = threading.Thread(
        target=coord.play_album,
        args=('', '', 'spotify:album:1', 'spotify'),
        daemon=True,
    )
    worker.start()
    try:
        assert stop_started.wait(1.0)
        assert coord.play_folder('kids') == 'kids'
    finally:
        release_stop.set()
        worker.join(2.0)

    spotify.play_album.assert_not_called()
    assert coord.get_active_backend() == 'mpd'


def test_generic_timer_close_honors_timeout():
    from jukebox.multitimer import GenericTimerClass

    entered = threading.Event()
    release = threading.Event()
    timer = GenericTimerClass(None, 0.01, lambda: (entered.set(), release.wait(5.0)))
    timer.start()
    try:
        assert entered.wait(1.0)
        started = time.monotonic()
        timer.close(timeout=0.05)
        assert time.monotonic() - started < 0.5
        assert timer._closed is True
    finally:
        release.set()
    timer.close(timeout=1.0)
    assert timer.is_alive() is False


def test_exit_gracefully_bounds_stalled_spotify_poller_and_atexit_threads(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    import jukebox.daemon as daemon_mod
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.coordinator import PlayerCoordinator

    entered = threading.Event()
    release = threading.Event()
    api = SimpleNamespace(
        get=lambda path, **kw: (entered.set(), release.wait(5.0), None)[2] if path == '/me/player' else None,
    )
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    spotify = SpotifyPlayer(service, poll_interval=0.05)
    spotify._active = True
    assert entered.wait(2.0)

    mpd_exited = threading.Event()
    stuck_thread = threading.Thread(target=release.wait, args=(5.0,), daemon=True, name='StuckAtexit')
    stuck_thread.start()
    mpd = SimpleNamespace(set_active=lambda a: None, stop=lambda: None, exit=lambda: (mpd_exited.set(), stuck_thread)[1])

    coord = PlayerCoordinator()
    coord.register_backend('mpd', mpd, make_active=True)
    coord.register_backend('spotify', spotify)

    saved = []
    box = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    box.api_server = None
    box.nvm = SimpleNamespace(save_all=lambda: saved.append('nvm'))

    monkeypatch.setattr(daemon_mod.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(daemon_mod.cfg, 'save', lambda **kwargs: saved.append('cfg'))
    monkeypatch.setattr(daemon_mod.plugin, 'call_ignore_errors', lambda *a, **kw: None)
    monkeypatch.setattr(daemon_mod.plugin, 'close_down', lambda **kw: [coord.exit()])

    started = time.monotonic()
    try:
        box.exit_gracefully(15, timeout=0.8)
    finally:
        release.set()
    elapsed = time.monotonic() - started

    assert mpd_exited.is_set()
    assert saved == ['nvm', 'cfg']
    assert elapsed < 1.0


def test_uses_spotify_executor_handles_positional_provider_and_active_switches():
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_albums', 'args': ['spotify'],
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_library_items', 'args': ['spotify'],
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_library_items', 'args': 'spotify',
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'list_albums', 'args': ['mpd'],
    }) is False
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'get_song_by_url', 'args': ['id', 'spotify'],
    }) is True
    assert _uses_spotify_executor({
        'package': 'player', 'plugin': 'ctrl', 'method': 'play_card', 'args': ['f', False, 'spotify'],
    }) is True
    for method in ('play_folder', 'play_card', 'play_album', 'play_single'):
        assert _uses_spotify_executor(
            {'package': 'player', 'plugin': 'ctrl', 'method': method, 'kwargs': {'folder': 'kids'}},
            active_backend='spotify',
        ) is True
        assert _uses_spotify_executor(
            {'package': 'player', 'plugin': 'ctrl', 'method': method, 'kwargs': {'folder': 'kids'}},
            active_backend='mpd',
        ) is False


def test_mpd_switches_from_stalled_spotify_do_not_starve_player_executor(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.coordinator import PlayerCoordinator

    async def run_check():
        entered = threading.Event()
        release = threading.Event()

        class StalledSpotify:
            _active = True

            def set_active(self, active):
                self._active = active

            def stop(self):
                entered.set()
                release.wait(3.0)

            def playerstatus(self):
                return {'state': 'play'}

        mpd = SimpleNamespace(
            set_active=lambda a: None,
            stop=lambda: None,
            play_folder=lambda folder, recursive=False: folder,
            list_albums=lambda: [{'album': 'Local'}],
            playerstatus=lambda: {'state': 'stop'},
        )
        spotify = StalledSpotify()
        coord = PlayerCoordinator()
        coord.register_backend('mpd', mpd)
        coord.register_backend('spotify', spotify, make_active=True)
        svc = SimpleNamespace(player=spotify)

        def proc(req):
            if req['package'] == 'volume':
                return {'result': 40, 'id': req.get('id')}
            method = getattr(coord, req['method'])
            return {'result': method(*req.get('args', ()), **req.get('kwargs', {})), 'id': req.get('id')}

        ex = ThreadPoolExecutor(max_workers=2)
        pex = ThreadPoolExecutor(max_workers=2)
        sex = ThreadPoolExecutor(max_workers=2)
        app = make_application(
            EventBroker(),
            ex,
            rpc_processor=proc,
            spotify_executor=sex,
            player_executor=pex,
            spotify_service=svc,
        )
        srv = app.listen(0, address='127.0.0.1')
        port = next(iter(srv._sockets.values())).getsockname()[1]
        client = tornado.httpclient.AsyncHTTPClient()
        url = f'http://127.0.0.1:{port}/api/v1/rpc'
        hdrs = {'Content-Type': 'application/json'}
        switches = [
            client.fetch(url, method='POST', headers=hdrs, body=json.dumps({
                'package': 'player', 'plugin': 'ctrl', 'method': 'play_folder', 'kwargs': {'folder': f'k{i}'}, 'id': i,
            }))
            for i in range(4)
        ]
        await asyncio.to_thread(entered.wait, 1.0)
        try:
            mpd_list = await asyncio.wait_for(client.fetch(url, method='POST', headers=hdrs, body=json.dumps({
                'package': 'player', 'plugin': 'ctrl', 'method': 'list_albums', 'kwargs': {'provider': 'mpd'}, 'id': 10,
            })), timeout=0.5)
            status = await asyncio.wait_for(client.fetch(url, method='POST', headers=hdrs, body=json.dumps({
                'package': 'player', 'plugin': 'ctrl', 'method': 'playerstatus', 'id': 11,
            })), timeout=0.5)
            assert json.loads(mpd_list.body)['result'] == [{'album': 'Local'}]
            assert json.loads(status.body)['result']['state'] in ('play', 'stop')
        finally:
            release.set()
            await asyncio.gather(*switches, return_exceptions=True)
            srv.stop()
            ex.shutdown(wait=False)
            pex.shutdown(wait=False)
            sex.shutdown(wait=False)

    asyncio.run(run_check())


def test_coordinator_bounds_stalled_stop_and_reconciles_activation_races(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.coordinator import PlayerCoordinator

    # Bounded stop on switch.
    release_stop = threading.Event()
    slow_spotify = SimpleNamespace(set_active=lambda a: None, stop=lambda: release_stop.wait(5.0))
    fast_mpd = SimpleNamespace(set_active=lambda a: None, stop=lambda: None, play_folder=lambda f, r=False: f)
    coord = PlayerCoordinator()
    coord.STOP_ON_SWITCH_TIMEOUT = 0.08
    coord.register_backend('mpd', fast_mpd)
    coord.register_backend('spotify', slow_spotify, make_active=True)
    started = time.monotonic()
    try:
        assert coord.play_folder('kids') == 'kids'
        assert time.monotonic() - started < 0.5
        assert coord.get_active_backend() == 'mpd'
    finally:
        release_stop.set()

    # ABA race: mpd -> spotify -> mpd while mpd.set_active(False) is stalled.
    for block_on_deactivate in (True, False):
        hit = threading.Event()
        go = threading.Event()
        state = {'mpd': True, 'spotify': False}

        class Backend:
            def __init__(self, name, should_block):
                self.name = name
                self.should_block = should_block

            def set_active(self, active):
                if self.should_block and active is (not block_on_deactivate):
                    hit.set()
                    go.wait(2.0)
                state[self.name] = active

            def stop(self):
                pass

        race = PlayerCoordinator()
        race.register_backend('mpd', Backend('mpd', block_on_deactivate), make_active=True)
        race.register_backend('spotify', Backend('spotify', not block_on_deactivate))
        worker = threading.Thread(target=race.select_backend, args=('spotify',), daemon=True)
        worker.start()
        assert hit.wait(1.0)
        race.select_backend('mpd')
        go.set()
        worker.join(2.0)
        assert race.get_active_backend() == 'mpd'
        assert state == {'mpd': True, 'spotify': False}


def test_spotify_disconnect_clears_coordinator_last_played(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jukebox.api.server import SpotifyStatusHandler

    cleared = []
    fake_ctrl = SimpleNamespace(clear_last_played=lambda name=None: cleared.append(name))
    fake_pack = SimpleNamespace(plugins={'ctrl': fake_ctrl})
    monkeypatch.setitem(plugs._PLUGINS, 'player', fake_pack)

    handler = SpotifyStatusHandler.__new__(SpotifyStatusHandler)
    handler.spotify_service = SimpleNamespace(
        player=SimpleNamespace(stop=Mock(), reset_state=Mock()),
        oauth=SimpleNamespace(disconnect=Mock()),
    )
    handler._disconnect()
    assert cleared == ['spotify']


def test_stale_spotify_stop_does_not_overwrite_newer_playback(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer

    pause_started = threading.Event()
    release_pause = threading.Event()

    def fake_put(path, params=None, json_body=None):
        if path == '/me/player/pause':
            pause_started.set()
            release_pause.wait(2.0)

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            return {'devices': [{'id': 'd1', 'name': 'Phoniebox', 'is_active': True}]}
        return None

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_put),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    player._device_id = 'd1'
    player._status = {'state': 'play', 'title': 'Old'}
    try:
        stopper = threading.Thread(target=player.stop, daemon=True)
        stopper.start()
        assert pause_started.wait(1.0)
        player._start_playback({'context_uri': 'spotify:album:new'})
        player._status = {'state': 'play', 'title': 'New'}
        release_pause.set()
        stopper.join(2.0)
        assert player.playerstatus() == {'state': 'play', 'title': 'New'}
    finally:
        release_pause.set()
        player.exit()


def test_exit_gracefully_terminates_api_server_and_saves_state(monkeypatch):
    import jukebox.daemon as daemon_mod
    from types import SimpleNamespace

    events = []
    terminate_timeouts = []

    class FakeApiServer:
        def terminate(self, timeout=5):
            terminate_timeouts.append(timeout)
            events.append('api')

    box = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    box.api_server = FakeApiServer()
    box.nvm = SimpleNamespace(save_all=lambda: events.append('nvm'))

    monkeypatch.setattr(daemon_mod.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(daemon_mod.cfg, 'save', lambda **kwargs: events.append('cfg'))
    monkeypatch.setattr(
        daemon_mod.plugin,
        'call_ignore_errors',
        lambda *args, **kwargs: events.append(('stop', args)),
    )
    monkeypatch.setattr(daemon_mod.plugin, 'close_down', lambda **kwargs: (events.append('close'), [])[1])

    box.exit_gracefully(15, timeout=1.0)

    assert len(terminate_timeouts) == 1
    assert 0.05 <= terminate_timeouts[0] <= 1.0
    assert events == ['api', ('stop', ('player', 'ctrl', 'stop')), 'close', 'nvm', 'cfg']


def test_exit_gracefully_continues_when_api_server_terminate_hangs(monkeypatch):
    import jukebox.daemon as daemon_mod
    from types import SimpleNamespace

    terminate_started = threading.Event()
    release_terminate = threading.Event()
    events = []

    class HangingApiServer:
        def terminate(self, timeout=5):
            terminate_started.set()
            release_terminate.wait(5.0)

    box = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    box.api_server = HangingApiServer()
    box.nvm = SimpleNamespace(save_all=lambda: events.append('nvm'))

    monkeypatch.setattr(daemon_mod.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(daemon_mod.cfg, 'save', lambda **kwargs: events.append('cfg'))
    monkeypatch.setattr(daemon_mod.plugin, 'call_ignore_errors', lambda *args, **kwargs: events.append('stop'))
    monkeypatch.setattr(daemon_mod.plugin, 'close_down', lambda **kwargs: (events.append('close'), [])[1])

    started = time.monotonic()
    try:
        box.exit_gracefully(15, timeout=0.6)
    finally:
        release_terminate.set()
    elapsed = time.monotonic() - started

    assert terminate_started.is_set()
    assert events == ['stop', 'close', 'nvm', 'cfg']
    assert elapsed < 1.2


def test_signal_handler_exits_zero_with_api_server_and_nonzero_on_exception(monkeypatch, caplog):
    import logging
    import signal
    import jukebox.daemon as daemon_mod
    from types import SimpleNamespace

    saved = []
    terminated = []
    box = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    box._signal_cnt = 0
    box.api_server = SimpleNamespace(terminate=lambda timeout=5: terminated.append(timeout))
    box.nvm = SimpleNamespace(save_all=lambda: saved.append('nvm'))

    monkeypatch.setattr(daemon_mod.cfg, 'getn', lambda *keys, default=None: default)
    monkeypatch.setattr(daemon_mod.cfg, 'save', lambda **kwargs: saved.append('cfg'))
    monkeypatch.setattr(daemon_mod.plugin, 'call_ignore_errors', lambda *args, **kwargs: None)
    monkeypatch.setattr(daemon_mod.plugin, 'close_down', lambda **kwargs: [])

    with pytest.raises(SystemExit) as ok_exit:
        box.signal_handler(signal.SIGTERM, None)
    assert ok_exit.value.code == 0
    assert len(terminated) == 1
    assert saved == ['nvm', 'cfg']

    failing = daemon_mod.JukeBox.__new__(daemon_mod.JukeBox)
    failing._signal_cnt = 0

    def boom(esignal, timeout):
        raise RuntimeError('boom during shutdown')

    failing.exit_gracefully = boom
    with caplog.at_level(logging.ERROR, logger='jb.daemon'):
        with pytest.raises(SystemExit) as err_exit:
            failing.signal_handler(signal.SIGTERM, None)
    assert err_exit.value.code == 1
    assert 'boom during shutdown' in caplog.text


def test_concurrent_reset_state_prevents_stale_device_id_and_playback_body(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.spotify import SpotifyError

    devices_entered = threading.Event()
    release_devices = threading.Event()
    play_entered = threading.Event()
    release_play = threading.Event()
    puts = []
    block_devices = True

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            if block_devices:
                devices_entered.set()
                release_devices.wait(2.0)
                return {'devices': [{'id': 'dev_stale', 'name': 'Phoniebox', 'is_active': False}]}
            return {'devices': [{'id': 'dev_ok', 'name': 'Phoniebox', 'is_active': True}]}
        return None

    def fake_put(path, params=None, json_body=None):
        puts.append((path, params, json_body))
        if path == '/me/player/play':
            play_entered.set()
            release_play.wait(2.0)

    def run_capturing(target, *args):
        errors = []

        def _worker():
            try:
                target(*args)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return thread, errors

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_put),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    try:
        # Case 1: reset_state() runs while _ensure_device() awaits /me/player/devices.
        t1, err1 = run_capturing(player._ensure_device)
        assert devices_entered.wait(1.0)
        player.reset_state()
        release_devices.set()
        t1.join(2.0)
        assert not t1.is_alive()
        assert len(err1) == 1 and isinstance(err1[0], SpotifyError) and err1[0].code == 'spotify_state_reset'
        assert player._device_id is None
        assert not any(path == '/me/player' for path, _, _ in puts)

        # Case 2: reset_state() runs while _start_playback() awaits /me/player/play.
        block_devices = False
        t2, err2 = run_capturing(player._start_playback, {'context_uri': 'spotify:album:old'})
        assert play_entered.wait(1.0)
        player.reset_state()
        release_play.set()
        t2.join(2.0)
        assert not t2.is_alive()
        assert len(err2) == 1 and isinstance(err2[0], SpotifyError) and err2[0].code == 'spotify_state_reset'
        assert player._device_id is None
        assert player._last_playback_body is None
    finally:
        release_devices.set()
        release_play.set()
        player.exit()


def test_concurrent_reset_state_prevents_stale_refresh_status(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer

    poll_entered = threading.Event()
    release_poll = threading.Event()

    def fake_get(path, params=None):
        if path == '/me/player':
            poll_entered.set()
            release_poll.wait(2.0)
            return {
                'is_playing': True,
                'device': {'id': 'dev_stale', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Song', 'duration_ms': 1000, 'album': {}, 'artists': []},
            }
        return None

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=lambda *a, **kw: None),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    try:
        t = threading.Thread(target=player._refresh_status, daemon=True)
        t.start()
        assert poll_entered.wait(1.0)
        player.reset_state()
        release_poll.set()
        t.join(2.0)
        assert not t.is_alive()
        assert player._device_id is None
        assert player.playerstatus()['state'] == 'stop'
    finally:
        release_poll.set()
        player.exit()


def test_set_active_does_not_discard_inflight_playback_state(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer

    play_entered = threading.Event()
    release_play = threading.Event()

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            return {'devices': [{'id': 'dev_keep', 'name': 'Phoniebox', 'is_active': True}]}
        return None

    def fake_put(path, params=None, json_body=None):
        if path == '/me/player/play':
            play_entered.set()
            release_play.wait(2.0)

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_put),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    try:
        t = threading.Thread(
            target=player._start_playback,
            args=({'context_uri': 'spotify:album:keep'},),
            daemon=True,
        )
        t.start()
        assert play_entered.wait(1.0)
        player.set_active(True)
        release_play.set()
        t.join(2.0)
        assert not t.is_alive()
        assert player._device_id == 'dev_keep'
        assert player._last_playback_body == {'context_uri': 'spotify:album:keep'}
    finally:
        release_play.set()
        player.exit()


@pytest.mark.parametrize('stage', ['devices', 'play', 'poll'])
@pytest.mark.parametrize('method_name,args', [
    ('play', ()),
    ('play_single', ('spotify:track:old',)),
    ('play_album', ('Artist', 'Album', 'spotify:album:old')),
])
def test_public_playback_methods_abort_without_polling_on_reset(monkeypatch, stage, method_name, args):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.spotify import SpotifyError

    entered = threading.Event()
    release = threading.Event()
    poll_calls = []

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            if stage == 'devices':
                entered.set()
                release.wait(2.0)
            return {'devices': [{'id': 'dev_stale', 'name': 'Phoniebox', 'is_active': True}]}
        if path == '/me/player':
            poll_calls.append(path)
            if stage == 'poll':
                entered.set()
                release.wait(2.0)
            return {
                'is_playing': True,
                'device': {'id': 'dev_stale', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Old', 'duration_ms': 1000, 'album': {}, 'artists': []},
            }
        return None

    def fake_put(path, params=None, json_body=None):
        if path == '/me/player/play' and stage == 'play':
            entered.set()
            release.wait(2.0)

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_put),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    errors = []

    def _run():
        try:
            getattr(player, method_name)(*args)
        except BaseException as exc:
            errors.append(exc)

    try:
        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        worker.join(2.0)
        assert not worker.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert poll_calls == (['/me/player'] if stage == 'poll' else [])
        assert player._device_id is None
        assert player._last_playback_body is None
        assert player.playerstatus()['state'] == 'stop'
    finally:
        release.set()
        player.exit()


@pytest.mark.parametrize('action', [
    lambda p: p.pause(1),
    lambda p: p.prev(),
    lambda p: p.next(),
    lambda p: p.seek(5),
    lambda p: p.shuffle('enable'),
    lambda p: p.repeat('toggle'),
])
def test_public_control_methods_skip_poll_on_concurrent_reset(monkeypatch, action):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer

    entered = threading.Event()
    release = threading.Event()
    poll_calls = []

    def fake_get(path, params=None):
        if path == '/me/player':
            poll_calls.append(path)
        return None

    def fake_cmd(path, params=None, json_body=None):
        entered.set()
        release.wait(2.0)

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_cmd, post=fake_cmd),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    player._device_id = 'dev_1'
    try:
        worker = threading.Thread(target=action, args=(player,), daemon=True)
        worker.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        worker.join(2.0)
        assert not worker.is_alive()
        assert poll_calls == []
        assert player._device_id is None
        assert player.playerstatus()['state'] == 'stop'
    finally:
        release.set()
        player.exit()


def test_disconnect_interleaving_blocks_racing_poll_and_resets_on_oauth_error(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from unittest.mock import Mock
    import jukebox.api.server as srv_mod
    from components.player.backends.spotify import SpotifyPlayer

    poll_started = threading.Event()
    release_poll = threading.Event()
    poll_thread = []

    def fake_get(path, params=None):
        if path == '/me/player':
            poll_started.set()
            release_poll.wait(2.0)
            return {
                'is_playing': True,
                'device': {'id': 'dev_stale', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Old', 'duration_ms': 1000, 'album': {}, 'artists': []},
            }
        return None

    oauth = SimpleNamespace(connected=True)

    def disconnect_oauth():
        # Start a background poll right before tokens are cleared; reset_state() runs after disconnect().
        t = threading.Thread(target=player._refresh_status, daemon=True)
        t.start()
        poll_thread.append(t)
        assert poll_started.wait(1.0)
        oauth.connected = False

    oauth.disconnect = disconnect_oauth
    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=lambda *a, **kw: None),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=oauth,
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    service.player = player
    cleared = []
    monkeypatch.setattr(
        srv_mod,
        '_get_player_controller',
        lambda: SimpleNamespace(clear_last_played=lambda name=None: cleared.append(name)),
    )
    try:
        handler = srv_mod.SpotifyStatusHandler.__new__(srv_mod.SpotifyStatusHandler)
        handler.spotify_service = service
        handler._disconnect()
        assert oauth.connected is False
        release_poll.set()
        poll_thread[0].join(2.0)
        assert player._device_id is None
        assert player.playerstatus()['state'] == 'stop'
        assert cleared == ['spotify']

        # Even if oauth.disconnect() raises, reset_state() and clear_last_played() still execute.
        cleared.clear()
        reset_mock = Mock()
        failing_handler = srv_mod.SpotifyStatusHandler.__new__(srv_mod.SpotifyStatusHandler)
        failing_handler.spotify_service = SimpleNamespace(
            player=SimpleNamespace(stop=Mock(), reset_state=reset_mock),
            oauth=SimpleNamespace(disconnect=Mock(side_effect=OSError('unlink failed'))),
        )
        with pytest.raises(OSError, match='unlink failed'):
            failing_handler._disconnect()
        reset_mock.assert_called_once()
        assert cleared == ['spotify']
    finally:
        release_poll.set()
        player.exit()


def test_play_album_saved_tracks_and_transfer_abort_on_reset(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.spotify import SpotifyCatalog, SpotifyError

    entered = threading.Event()
    release = threading.Event()
    api_calls = []

    def fake_saved():
        entered.set()
        release.wait(2.0)
        return ['spotify:track:1']

    service = SimpleNamespace(
        api=SimpleNamespace(
            get=lambda path, params=None: api_calls.append(('GET', path)) or {
                'devices': [{'id': 'd1', 'name': 'Phoniebox', 'is_active': False}],
            },
            put=lambda path, params=None, json_body=None: (
                api_calls.append(('PUT', path)),
                (entered.set(), release.wait(2.0)) if path == '/me/player' else None,
            ),
        ),
        catalog=SimpleNamespace(saved_track_uris=fake_saved),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    errors = []

    def _run(*args):
        try:
            player.play_album(*args)
        except BaseException as exc:
            errors.append(exc)

    try:
        # Reset during saved_track_uris() skips _ensure_device() and play completely.
        t1 = threading.Thread(target=_run, args=('', '', SpotifyCatalog.SAVED_TRACKS_URI), daemon=True)
        t1.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        t1.join(2.0)
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert api_calls == []

        # Reset during PUT /me/player transfer skips PUT /me/player/play and _poll_status().
        entered.clear()
        release.clear()
        errors.clear()
        t2 = threading.Thread(target=_run, args=('A', 'B', 'spotify:album:1'), daemon=True)
        t2.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        t2.join(2.0)
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert api_calls == [('GET', '/me/player/devices'), ('PUT', '/me/player')]
        assert player._device_id is None
        assert player._last_playback_body is None
    finally:
        release.set()
        player.exit()


def test_refresh_status_publishes_while_holding_lock(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    import components.player.backends.spotify as sp_mod
    from components.player.backends.spotify import SpotifyPlayer

    send_entered = threading.Event()
    release_send = threading.Event()
    events = []

    def fake_send(topic, data):
        if topic != 'playerstatus':
            return
        state = data.get('state') if isinstance(data, dict) else data
        events.append((topic, state))
        if state == 'play' and not send_entered.is_set():
            send_entered.set()
            release_send.wait(2.0)

    monkeypatch.setattr(sp_mod.publishing, 'get_publisher', lambda: SimpleNamespace(send=fake_send))
    service = SimpleNamespace(
        api=SimpleNamespace(
            get=lambda path, params=None: {
                'is_playing': True,
                'device': {'id': 'd1', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Song', 'duration_ms': 1000, 'album': {}, 'artists': []},
            },
            put=lambda *a, **kw: None,
        ),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    try:
        t = threading.Thread(target=player._refresh_status, daemon=True)
        t.start()
        assert send_entered.wait(1.0)
        # Another thread cannot acquire _lock while _refresh_status publishes, keeping publish order serialized.
        acquired = player._lock.acquire(blocking=False)
        if acquired:
            player._lock.release()
        assert acquired is False
        release_send.set()
        t.join(2.0)
        assert events == [('playerstatus', 'play')]
    finally:
        release_send.set()
        player.exit()


@pytest.mark.parametrize('method_name', ['toggle', 'replay_if_stopped'])
def test_toggle_and_replay_if_stopped_abort_without_polling_on_reset(monkeypatch, method_name):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.spotify import SpotifyError

    entered = threading.Event()
    release = threading.Event()
    poll_calls = []

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            entered.set()
            release.wait(2.0)
            return {'devices': [{'id': 'dev_stale', 'name': 'Phoniebox', 'is_active': True}]}
        if path == '/me/player':
            poll_calls.append(path)
        return None

    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=lambda *a, **kw: None),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    player._last_playback_body = {'context_uri': 'spotify:album:prev'}
    errors = []

    def _run():
        try:
            getattr(player, method_name)()
        except BaseException as exc:
            errors.append(exc)

    try:
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        t.join(2.0)
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert poll_calls == []
        assert player._device_id is None
        assert player.playerstatus()['state'] == 'stop'
    finally:
        release.set()
        player.exit()


@pytest.mark.parametrize('action', [
    lambda p: p.pause(1),
    lambda p: p.prev(),
    lambda p: p.next(),
    lambda p: p.seek(5),
    lambda p: p.shuffle('enable'),
    lambda p: p.repeat('toggle'),
])
def test_controls_without_cached_device_abort_before_command_on_reset(monkeypatch, action):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.spotify import SpotifyError

    entered = threading.Event()
    release = threading.Event()
    commands = []
    poll_calls = []

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            entered.set()
            release.wait(2.0)
            return {'devices': [{'id': 'dev_stale', 'name': 'Phoniebox', 'is_active': True}]}
        if path == '/me/player':
            poll_calls.append(path)
        return None

    service = SimpleNamespace(
        api=SimpleNamespace(
            get=fake_get,
            put=lambda path, params=None, json_body=None: commands.append(('PUT', path)),
            post=lambda path, params=None, json_body=None: commands.append(('POST', path)),
        ),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    assert player._device_id is None
    errors = []

    def _run():
        try:
            action(player)
        except BaseException as exc:
            errors.append(exc)

    try:
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert entered.wait(1.0)
        player.reset_state()
        release.set()
        t.join(2.0)
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert commands == []
        assert poll_calls == []
        assert player._device_id is None
    finally:
        release.set()
        player.exit()


def test_apply_polled_playback_cannot_publish_play_after_reset_stop(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    import components.player.backends.spotify as sp_mod
    from components.player.backends.spotify import SpotifyPlayer

    apply_done = threading.Event()
    release_refresh = threading.Event()
    events = []
    monkeypatch.setattr(
        sp_mod.publishing,
        'get_publisher',
        lambda: SimpleNamespace(
            send=lambda topic, data: events.append((topic, data.get('state'))) if topic == 'playerstatus' else None,
        ),
    )
    service = SimpleNamespace(
        api=SimpleNamespace(
            get=lambda path, params=None: {
                'is_playing': True,
                'device': {'id': 'd1', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Song', 'duration_ms': 1000, 'album': {}, 'artists': []},
            },
            put=lambda *a, **kw: None,
        ),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    player._active = True
    orig_apply = player._apply_polled_playback

    def wrapped_apply(seq, playback):
        result = orig_apply(seq, playback)
        apply_done.set()
        release_refresh.wait(2.0)
        return result

    player._apply_polled_playback = wrapped_apply
    try:
        t = threading.Thread(target=player._refresh_status, daemon=True)
        t.start()
        assert apply_done.wait(1.0)
        player.reset_state()
        release_refresh.set()
        t.join(2.0)
        assert events == [('playerstatus', 'play'), ('playerstatus', 'stop')]
    finally:
        release_refresh.set()
        player.exit()


@pytest.mark.parametrize('stage', ['play', 'poll'])
def test_coordinator_play_album_rolls_back_and_clears_last_played_on_disconnect(monkeypatch, stage):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    from types import SimpleNamespace
    import jukebox.api.server as srv_mod
    from components.player.backends.spotify import SpotifyPlayer
    from components.player.coordinator import PlayerCoordinator
    from components.player.spotify import SpotifyError

    entered = threading.Event()
    release = threading.Event()

    def fake_get(path, params=None):
        if path == '/me/player/devices':
            return {'devices': [{'id': 'dev_stale', 'name': 'Phoniebox', 'is_active': True}]}
        if path == '/me/player':
            if stage == 'poll':
                entered.set()
                release.wait(2.0)
            return {
                'is_playing': True,
                'device': {'id': 'dev_stale', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:1', 'name': 'Old', 'duration_ms': 1000, 'album': {}, 'artists': []},
            }
        return None

    def fake_put(path, params=None, json_body=None):
        if path == '/me/player/play' and stage == 'play':
            entered.set()
            release.wait(2.0)

    oauth = SimpleNamespace(connected=True)
    oauth.disconnect = lambda: setattr(oauth, 'connected', False)
    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get, put=fake_put),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=oauth,
    )
    player = SpotifyPlayer(service, poll_interval=3600.0)
    service.player = player
    mpd = SimpleNamespace(set_active=lambda a: None, stop=lambda: None, exit=lambda: None)
    coord = PlayerCoordinator()
    coord.register_backend('mpd', mpd, make_active=True)
    coord.register_backend('spotify', player)
    monkeypatch.setattr(srv_mod, '_get_player_controller', lambda: coord)
    errors = []

    def _run():
        try:
            coord.play_album('Artist', 'Album', 'spotify:album:old', 'spotify')
        except BaseException as exc:
            errors.append(exc)

    try:
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert entered.wait(1.0)
        handler = srv_mod.SpotifyStatusHandler.__new__(srv_mod.SpotifyStatusHandler)
        handler.spotify_service = service
        handler._disconnect()
        assert oauth.connected is False
        release.set()
        t.join(2.0)
        assert len(errors) == 1 and isinstance(errors[0], SpotifyError) and errors[0].code == 'spotify_state_reset'
        assert coord._last_played_key is None
        assert coord.get_active_backend() == 'mpd'
        assert player._device_id is None
        assert player.playerstatus()['state'] == 'stop'
    finally:
        release.set()
        player.exit()
