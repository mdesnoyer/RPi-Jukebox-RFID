"""Spotify Web API authentication, catalog access, and playback requests."""

import base64
import hashlib
import json
import logging
import os
import secrets
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit

import requests


logger = logging.getLogger('jb.player.spotify')

SPOTIFY_ACCOUNTS_URL = 'https://accounts.spotify.com'
SPOTIFY_API_URL = 'https://api.spotify.com/v1'
SPOTIFY_SCOPES = (
    'playlist-read-collaborative',
    'playlist-read-private',
    'user-library-read',
    'user-modify-playback-state',
    'user-read-currently-playing',
    'user-read-playback-state',
)
# Upper bound for a pasted redirect address (Spotify's codes and states are far shorter)
MAX_REDIRECT_URL_LENGTH = 4096


class SpotifyError(RuntimeError):
    """An expected Spotify configuration, authentication, or API failure."""

    def __init__(self, message, *, status=None, code='spotify_error', oauth_error=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.oauth_error = oauth_error


class SpotifyJsonStore:
    """Persist Spotify state atomically with owner-only permissions."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def load(self, *, raise_on_error=False, error_code='spotify_state_unreadable'):
        with self._lock:
            try:
                with self.path.open(encoding='utf-8') as stream:
                    value = json.load(stream)
            except FileNotFoundError:
                return None
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                logger.warning("Could not read Spotify state '%s': %s", self.path, error)
                if raise_on_error:
                    raise SpotifyError(
                        f"Could not read Spotify state '{self.path}': {error}",
                        status=500,
                        code=error_code,
                    ) from error
                return None
            if not isinstance(value, dict):
                if raise_on_error:
                    raise SpotifyError(
                        f"Spotify state '{self.path}' must contain a JSON object.",
                        status=500,
                        code=error_code,
                    )
                return None
            return value

    def save(self, tokens):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            file_descriptor, temporary_name = tempfile.mkstemp(
                prefix=f'.{self.path.name}.',
                dir=self.path.parent,
            )
            try:
                os.fchmod(file_descriptor, 0o600)
                with os.fdopen(file_descriptor, 'w', encoding='utf-8') as stream:
                    json.dump(tokens, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary_name, self.path)
                os.chmod(self.path, 0o600)
            except Exception:
                try:
                    os.close(file_descriptor)
                except OSError:
                    pass
                try:
                    os.unlink(temporary_name)
                except FileNotFoundError:
                    pass
                raise

    def clear(self):
        with self._lock:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


class SpotifyTokenStore(SpotifyJsonStore):
    """Persist OAuth tokens atomically with owner-only permissions."""


class SpotifyLibraryStore(SpotifyJsonStore):
    """Persist the selected library mode and curated Spotify items."""

    MODES = ('account', 'curated')

    def state(self):
        value = self.load(
            raise_on_error=True,
            error_code='spotify_library_unreadable',
        )
        if value is None:
            return {'mode': 'account', 'items': []}
        raw_mode = value.get('mode', 'account')
        # Fail closed to curated mode if an existing file has an unrecognized mode.
        mode = raw_mode if raw_mode in self.MODES else 'curated'
        items = value.get('items')
        if items is None:
            items = []
        elif not isinstance(items, list):
            raise SpotifyError(
                f"Spotify state '{self.path}' contains an invalid items list.",
                status=500,
                code='spotify_library_unreadable',
            )
        return {
            'mode': mode,
            'items': [
                item for item in items
                if isinstance(item, dict) and item.get('content_uri')
            ] if isinstance(items, list) else [],
        }

    def set_mode(self, mode):
        if mode not in self.MODES:
            raise SpotifyError(
                f"Unsupported Spotify library mode '{mode}'.",
                status=400,
                code='invalid_spotify_library_mode',
            )
        with self._lock:
            state = self.state()
            state['mode'] = mode
            self.save(state)
            return state

    def upsert(self, item):
        with self._lock:
            state = self.state()
            state['items'] = [
                entry for entry in state['items']
                if entry.get('content_uri') != item['content_uri']
            ]
            state['items'].append(item)
            self.save(state)
            return state

    def remove(self, content_uri):
        return self.remove_many([content_uri])

    def remove_many(self, content_uris):
        with self._lock:
            state = self.state()
            requested = set(content_uris)
            existing = {
                item.get('content_uri')
                for item in state['items']
            }
            if not requested or not requested.issubset(existing):
                raise SpotifyError(
                    'One or more Spotify items are not in the curated library.',
                    status=404,
                    code='spotify_library_item_not_found',
                )
            remaining = [
                item for item in state['items']
                if item.get('content_uri') not in requested
            ]
            state['items'] = remaining
            self.save(state)
            return state


class SpotifyOAuth:
    """Authorization Code with PKCE lifecycle for a user-owned Spotify app."""

    def __init__(
            self,
            client_id,
            redirect_uri,
            token_store,
            *,
            session=None,
            clock=time.time):
        self.client_id = client_id.strip() if isinstance(client_id, str) else ''
        self.redirect_uri = redirect_uri.strip() if isinstance(redirect_uri, str) else ''
        self.token_store = token_store
        self.session = session or requests.Session()
        self.clock = clock
        self._tokens = token_store.load()
        self._pending = {}
        self._token_generation = 0
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()

    @property
    def configured(self):
        return bool(self.client_id and self.redirect_uri)

    @property
    def connected(self):
        with self._lock:
            return bool(self._tokens and self._tokens.get('refresh_token'))

    def status(self):
        return {
            'configured': self.configured,
            'connected': self.connected,
            'redirect_uri': self.redirect_uri or None,
        }

    def authorization_url(self):
        if not self.configured:
            raise SpotifyError(
                'Spotify client_id and redirect_uri must be configured first.',
                code='spotify_not_configured',
            )

        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode('ascii')).digest()
        ).rstrip(b'=').decode('ascii')
        state = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._pending = {
                key: value
                for key, value in self._pending.items()
                if now - value['created_at'] < 600
            }
            self._pending[state] = {
                'created_at': now,
                'verifier': verifier,
            }

        query = urlencode({
            'client_id': self.client_id,
            'response_type': 'code',
            'redirect_uri': self.redirect_uri,
            'scope': ' '.join(SPOTIFY_SCOPES),
            'code_challenge_method': 'S256',
            'code_challenge': challenge,
            'state': state,
        })
        return f'{SPOTIFY_ACCOUNTS_URL}/authorize?{query}'

    def complete(self, code, state):
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or self.clock() - pending['created_at'] >= 600:
            raise SpotifyError(
                'The Spotify authorization request has expired or is invalid.',
                code='invalid_oauth_state',
            )
        tokens = self._token_request({
            'client_id': self.client_id,
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': self.redirect_uri,
            'code_verifier': pending['verifier'],
        })
        self._store_tokens(tokens)

    def complete_from_redirect(self, redirect_url):
        """Complete the authorization with the address Spotify redirected the browser to.

        A loopback redirect URI points to the computer that runs the browser, where nothing
        answers. The Web App then asks the user to paste the address of that page.
        """
        if not isinstance(redirect_url, str) or not redirect_url.strip():
            raise SpotifyError(
                'Paste the complete address of the page Spotify opened.',
                status=400,
                code='invalid_redirect_url',
            )
        redirect_url = redirect_url.strip()
        if len(redirect_url) > MAX_REDIRECT_URL_LENGTH:
            raise SpotifyError(
                'The pasted address is too long.',
                status=400,
                code='invalid_redirect_url',
            )

        expected = urlsplit(self.redirect_uri)
        # Some browsers hide the scheme in the address bar
        if '://' not in redirect_url:
            redirect_url = f'{expected.scheme}://{redirect_url}'
        received = urlsplit(redirect_url)
        if ((received.scheme.lower(), received.netloc.lower(), received.path)
                != (expected.scheme.lower(), expected.netloc.lower(), expected.path)):
            raise SpotifyError(
                f'The pasted address does not start with {self.redirect_uri}. '
                'Paste the address of the page Spotify opened after you approved access.',
                status=400,
                code='redirect_url_mismatch',
            )

        params = parse_qs(received.query)
        if 'error' in params:
            raise SpotifyError(
                f"Spotify did not grant access ({params['error'][0]}).",
                status=400,
                code='spotify_access_denied',
            )
        code = params.get('code', [])
        state = params.get('state', [])
        if len(code) != 1 or len(state) != 1:
            raise SpotifyError(
                'The pasted address does not contain the authorization values. Paste the complete address.',
                status=400,
                code='invalid_redirect_url',
            )
        self.complete(code[0], state[0])

    def disconnect(self):
        with self._lock:
            self._tokens = None
            self._pending.clear()
            self._token_generation += 1
            self.token_store.clear()

    def _clear_if_generation(self, generation):
        with self._lock:
            if self._token_generation == generation:
                self._tokens = None
                self._token_generation += 1
                self.token_store.clear()

    def _current_token_locked(self, *, force_refresh, seen_token=None):
        if not self._tokens:
            raise SpotifyError(
                'Connect a Spotify account before using this feature.',
                status=401,
                code='spotify_not_connected',
            )
        token = self._tokens.get('access_token')
        expires_at = float(self._tokens.get('expires_at', 0))
        fresh = token and expires_at > self.clock()
        if fresh and (not force_refresh or (seen_token is not None and token != seen_token)):
            return token
        return None

    def access_token(self, *, force_refresh=False):
        with self._lock:
            token = self._current_token_locked(force_refresh=force_refresh)
            if token:
                return token
            seen_token = self._tokens.get('access_token')

        # Serialize refresh calls without holding self._lock across HTTP so
        # status(), authorization_url(), and disconnect() stay non-blocking.
        with self._refresh_lock:
            with self._lock:
                token = self._current_token_locked(
                    force_refresh=force_refresh,
                    seen_token=seen_token,
                )
                if token:
                    return token
                refresh_token = self._tokens.get('refresh_token')
                generation = self._token_generation
                if not refresh_token:
                    raise SpotifyError(
                        'Spotify authorization has expired. Connect the account again.',
                        status=401,
                        code='spotify_not_connected',
                    )
            try:
                tokens = self._token_request({
                    'client_id': self.client_id,
                    'grant_type': 'refresh_token',
                    'refresh_token': refresh_token,
                })
            except SpotifyError as error:
                if error.status in (400, 401) and error.oauth_error == 'invalid_grant':
                    self._clear_if_generation(generation)
                raise
            tokens.setdefault('refresh_token', refresh_token)
            with self._lock:
                if self._token_generation != generation:
                    raise SpotifyError(
                        'Connect a Spotify account before using this feature.',
                        status=401,
                        code='spotify_not_connected',
                    )
                self._store_tokens(tokens)
                return self._tokens['access_token']

    def _token_request(self, data):
        try:
            response = self.session.post(
                f'{SPOTIFY_ACCOUNTS_URL}/api/token',
                data=data,
                timeout=15,
            )
        except requests.RequestException as error:
            raise SpotifyError(f'Could not reach Spotify Accounts: {error}') from error
        if not response.ok:
            message = _spotify_error_message(response)
            oauth_error = None
            try:
                payload = response.json()
                if isinstance(payload, dict) and isinstance(payload.get('error'), str):
                    oauth_error = payload['error']
            except ValueError:
                pass
            raise SpotifyError(
                f'Spotify authorization failed: {message}',
                status=response.status_code,
                code='spotify_authorization_failed',
                oauth_error=oauth_error,
            )
        try:
            return response.json()
        except ValueError as error:
            raise SpotifyError('Spotify returned an invalid token response.') from error

    def _store_tokens(self, tokens):
        stored = dict(tokens)
        stored['expires_at'] = self.clock() + int(stored.get('expires_in', 3600)) - 30
        with self._lock:
            self.token_store.save(stored)
            self._tokens = stored
            self._token_generation += 1


class SpotifyWebApiClient:
    """Small authenticated client for the Spotify Web API."""

    CALL_REPORT_INTERVAL_SECONDS = 3600

    def __init__(self, oauth, *, session=None, api_url=SPOTIFY_API_URL, clock=time.monotonic):
        self.oauth = oauth
        self.session = session or requests.Session()
        self.api_url = api_url.rstrip('/')
        self._rate_limited_until = 0.0
        self._clock = clock
        self._call_lock = threading.Lock()
        self._calls_in_window = 0
        self._window_started = clock()

    def _count_call(self):
        with self._call_lock:
            now = self._clock()
            elapsed = now - self._window_started
            if elapsed >= self.CALL_REPORT_INTERVAL_SECONDS:
                logger.info(
                    'Spotify API: %d requests in the last %d min',
                    self._calls_in_window,
                    int(elapsed // 60),
                )
                self._calls_in_window = 0
                self._window_started = now
            self._calls_in_window += 1

    def _check_rate_limit(self):
        # Requests sent during a 429 cooldown extend Spotify's ban, so fail locally instead.
        with self._call_lock:
            remaining = self._rate_limited_until - self._clock()
        if remaining > 0:
            raise SpotifyError(
                f'Spotify rate limit active; retry in {int(remaining) + 1} s',
                status=429,
                code='spotify_rate_limited',
            )

    def _start_rate_limit_cooldown(self, response):
        try:
            retry_after = max(1, int(response.headers.get('Retry-After', 30)))
        except ValueError:
            retry_after = 30
        with self._call_lock:
            # Overlapping requests can receive different Retry-After values.
            self._rate_limited_until = max(self._rate_limited_until, self._clock() + retry_after)
        logger.warning('Spotify rate limit hit; pausing API requests for %s s', retry_after)

    def request(self, method, path, *, params=None, json_body=None, retry=True):
        self._check_rate_limit()
        url = path if path.startswith('http') else f'{self.api_url}/{path.lstrip("/")}'
        headers = {'Authorization': f'Bearer {self.oauth.access_token()}'}
        self._count_call()
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=15,
            )
        except requests.RequestException as error:
            raise SpotifyError(f'Could not reach Spotify: {error}') from error

        if response.status_code == 401 and retry:
            self.oauth.access_token(force_refresh=True)
            return self.request(
                method,
                path,
                params=params,
                json_body=json_body,
                retry=False,
            )
        if response.status_code == 429:
            self._start_rate_limit_cooldown(response)
            raise SpotifyError(_spotify_error_message(response), status=429, code='spotify_rate_limited')
        if not response.ok:
            raise SpotifyError(
                _spotify_error_message(response),
                status=response.status_code,
                code='spotify_api_error',
            )
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as error:
            if method.upper() != 'GET':
                return None
            raise SpotifyError('Spotify returned an invalid API response.') from error

    def get(self, path, **kwargs):
        return self.request('GET', path, **kwargs)

    def put(self, path, **kwargs):
        return self.request('PUT', path, **kwargs)

    def post(self, path, **kwargs):
        return self.request('POST', path, **kwargs)

    def paginate(self, path, *, params=None, item_transform=lambda value: value):
        result = []
        page = self.get(path, params=params)
        while page:
            result.extend(
                item_transform(item)
                for item in page.get('items', [])
                if item is not None
            )
            next_page = page.get('next')
            page = self.get(next_page) if next_page else None
        return result


class SpotifyCatalog:
    """Expose the user's saved Spotify content in the player catalog shape."""

    SAVED_TRACKS_URI = 'spotify:collection:tracks'
    COVER_CACHE_TTL_SECONDS = 300
    COVER_CACHE_MAX_ENTRIES = 512

    def __init__(self, api, library=None, *, clock=time.monotonic):
        self.api = api
        self.library = library
        self._clock = clock
        self._cover_cache = {}
        self._cover_lock = threading.Lock()

    def list_albums(self):
        return self.list_library_items()

    def list_library_items(self, content_types=None):
        selected_types = None if content_types is None else set(content_types)
        library_state = self.library.status() if self.library is not None else None
        if library_state is not None and library_state['mode'] == 'curated':
            return [
                item for item in library_state['items']
                if selected_types is None or item.get('content_type') in selected_types
            ]

        result = []
        if selected_types is None or 'album' in selected_types:
            albums = self.api.paginate(
                '/me/albums',
                params={'limit': 50},
                item_transform=lambda item: item.get('album'),
            )
            result.extend(
                self._album_entry(album)
                for album in albums
                if album and album.get('uri')
            )
        if selected_types is None or 'playlist' in selected_types:
            playlists = self.api.paginate('/me/playlists', params={'limit': 50})
            result.extend(
                self._playlist_entry(playlist)
                for playlist in playlists
                if playlist and playlist.get('uri')
            )
        if selected_types is None or 'collection' in selected_types:
            saved_tracks = self.api.get('/me/tracks', params={'limit': 1})
            if saved_tracks and saved_tracks.get('total', 0):
                result.append({
                    'albumartist': 'Spotify',
                    'album': 'Liked Songs',
                    'provider': 'spotify',
                    'content_uri': self.SAVED_TRACKS_URI,
                    'cover_url': self._first_saved_track_cover(saved_tracks),
                    'content_type': 'collection',
                })
        return result

    def list_songs(self, content_uri, *, albumartist=None, album=None):
        uri_type, spotify_id = _parse_spotify_uri(content_uri)
        if uri_type == 'album':
            metadata = self.api.get(f'/albums/{spotify_id}')
            tracks = self.api.paginate(
                f'/albums/{spotify_id}/tracks',
                params={'limit': 50},
            )
            return [
                self._track_entry(
                    track,
                    album_name=metadata.get('name'),
                    cover_url=_first_image(metadata.get('images')),
                )
                for track in tracks
            ]
        if uri_type == 'playlist':
            items = self.api.paginate(
                f'/playlists/{spotify_id}/items',
                params={'limit': 50, 'additional_types': 'track'},
            )
            return [
                self._track_entry(_playlist_item_track(item))
                for item in items
                if _playlist_item_track(item)
            ]
        if content_uri == self.SAVED_TRACKS_URI:
            items = self.api.paginate('/me/tracks', params={'limit': 50})
            return [
                self._track_entry(item.get('track'))
                for item in items
                if item.get('track')
            ]
        if uri_type == 'track':
            return [self.get_song(content_uri)]
        raise SpotifyError(
            f"Unsupported Spotify library URI '{content_uri}'.",
            code='unsupported_spotify_uri',
        )

    def get_song(self, song_uri):
        uri_type, spotify_id = _parse_spotify_uri(song_uri)
        if uri_type != 'track':
            raise SpotifyError(
                f"Expected a Spotify track URI, got '{song_uri}'.",
                code='unsupported_spotify_uri',
            )
        return self._track_entry(self.api.get(f'/tracks/{spotify_id}'))

    def get_cover_url(self, content_uri):
        """Return a cover image URL without paginating entire collections."""
        if not content_uri:
            return None
        now = self._clock()
        with self._cover_lock:
            cached = self._cover_cache.get(content_uri)
            if cached is not None and cached[1] > now:
                return cached[0]

        cover_url = self._fetch_cover_url(content_uri)
        with self._cover_lock:
            if len(self._cover_cache) >= self.COVER_CACHE_MAX_ENTRIES:
                self._cover_cache.clear()
            self._cover_cache[content_uri] = (
                cover_url,
                self._clock() + self.COVER_CACHE_TTL_SECONDS,
            )
        return cover_url

    def _fetch_cover_url(self, content_uri):
        if content_uri == self.SAVED_TRACKS_URI:
            saved_tracks = self.api.get('/me/tracks', params={'limit': 1})
            return self._first_saved_track_cover(saved_tracks)
        uri_type, spotify_id = _parse_spotify_uri(content_uri)
        if uri_type == 'album':
            metadata = self.api.get(f'/albums/{spotify_id}') or {}
            return _first_image(metadata.get('images'))
        if uri_type == 'playlist':
            metadata = self.api.get(f'/playlists/{spotify_id}', params={'fields': 'images'}) or {}
            return _first_image(metadata.get('images'))
        if uri_type == 'track':
            return self.get_song(content_uri).get('cover_url')
        raise SpotifyError(
            f"Unsupported Spotify library URI '{content_uri}'.",
            code='unsupported_spotify_uri',
        )

    @staticmethod
    def _first_saved_track_cover(saved_tracks):
        items = (saved_tracks or {}).get('items') or []
        for item in items:
            track = (item or {}).get('track') or {}
            cover_url = _first_image((track.get('album') or {}).get('images'))
            if cover_url:
                return cover_url
        return None

    def saved_track_uris(self, limit=100):
        if limit <= 0:
            return []
        uris = []
        page = self.api.get('/me/tracks', params={'limit': min(50, limit)})
        while isinstance(page, dict) and len(uris) < limit:
            for item in (page.get('items') or []):
                track = (item or {}).get('track') or {}
                uri = track.get('uri')
                if uri:
                    uris.append(uri)
                    if len(uris) >= limit:
                        return uris
            next_page = page.get('next')
            page = self.api.get(next_page) if next_page else None
        return uris

    @staticmethod
    def _album_entry(album):
        return {
            'albumartist': _artist_names(album.get('artists')),
            'album': album.get('name') or 'Unknown album',
            'provider': 'spotify',
            'content_uri': album.get('uri'),
            'cover_url': _first_image(album.get('images')),
            'content_type': 'album',
        }

    @staticmethod
    def _playlist_entry(playlist):
        owner = playlist.get('owner') or {}
        owner_name = owner.get('display_name') or owner.get('id') or 'Spotify'
        return {
            'albumartist': owner_name,
            'album': playlist.get('name') or 'Unknown playlist',
            'provider': 'spotify',
            'content_uri': playlist.get('uri'),
            'cover_url': _first_image(playlist.get('images')),
            'content_type': 'playlist',
        }

    @staticmethod
    def _track_entry(track, *, album_name=None, cover_url=None):
        album = track.get('album') or {}
        duration = float(track.get('duration_ms', 0)) / 1000
        return {
            'album': album_name or album.get('name') or '',
            'artist': _artist_names(track.get('artists')),
            'duration': duration,
            'file': track.get('uri'),
            'provider': 'spotify',
            'title': track.get('name') or 'Unknown title',
            'track': str(track.get('track_number') or ''),
            'cover_url': cover_url or _first_image(album.get('images')),
        }


class SpotifyLibrary:
    """Manage account and explicitly curated Spotify library modes."""

    SUPPORTED_TYPES = ('album', 'playlist', 'track')

    def __init__(self, api, store):
        self.api = api
        self.store = store

    def status(self):
        return self.store.state()

    def set_mode(self, mode):
        return self.store.set_mode(mode)

    def add(self, reference):
        content_type, spotify_id, content_uri = _normalize_spotify_reference(reference)
        if content_type == 'album':
            item = SpotifyCatalog._album_entry(
                self.api.get(f'/albums/{spotify_id}')
            )
        elif content_type == 'playlist':
            item = SpotifyCatalog._playlist_entry(
                self.api.get(f'/playlists/{spotify_id}')
            )
        else:
            item = self._track_library_entry(
                self.api.get(f'/tracks/{spotify_id}')
            )
        item['content_uri'] = content_uri
        self.store.upsert(item)
        return item

    def remove(self, reference):
        _, _, content_uri = _normalize_spotify_reference(reference)
        return self.store.remove(content_uri)

    def remove_many(self, references):
        if not isinstance(references, list):
            raise SpotifyError(
                'Spotify library item URIs must be a list.',
                status=400,
                code='invalid_spotify_reference',
            )
        content_uris = [
            _normalize_spotify_reference(reference)[2]
            for reference in references
        ]
        return self.store.remove_many(content_uris)

    @staticmethod
    def _track_library_entry(track):
        album = track.get('album') or {}
        return {
            'albumartist': _artist_names(track.get('artists')) or 'Spotify',
            'album': track.get('name') or 'Unknown title',
            'provider': 'spotify',
            'content_uri': track.get('uri'),
            'cover_url': _first_image(album.get('images')),
            'content_type': 'track',
        }


SOLOIST_EXPIRED_EXIT_STATUS = '10'


def is_soloist_expired(timeout=1.0):
    """Return True when the user systemd unit for Soloist exited with status 10 (expired build)."""
    runtime_dir = os.environ.get('XDG_RUNTIME_DIR')
    if not runtime_dir or not os.path.exists(os.path.join(runtime_dir, 'systemd', 'private')):
        return False
    try:
        result = subprocess.run(
            [
                'systemctl', '--user', 'show', 'soloist.service',
                '-p', 'ActiveState', '-p', 'ExecMainStatus',
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    values = {}
    for line in result.stdout.splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return (
        values.get('ActiveState') in ('failed', 'inactive')
        and values.get('ExecMainStatus') == SOLOIST_EXPIRED_EXIT_STATUS
    )


class SpotifyService:
    """Shared authentication, API, and catalog services."""

    RECEIVER_STATUS_TTL_SECONDS = 60

    def __init__(
            self,
            oauth,
            api,
            catalog,
            library,
            device_name,
            *,
            receiver_expired_check=is_soloist_expired,
            clock=time.monotonic):
        self.oauth = oauth
        self.api = api
        self.catalog = catalog
        self.library = library
        self.device_name = device_name
        self._receiver_expired_check = receiver_expired_check
        self._clock = clock
        self._receiver_lock = threading.Lock()
        self._receiver_expired = False
        self._receiver_checked_at = None

    def receiver_expired(self, *, refresh=False):
        now = self._clock()
        with self._receiver_lock:
            if (not refresh and self._receiver_checked_at is not None
                    and now - self._receiver_checked_at < self.RECEIVER_STATUS_TTL_SECONDS):
                return self._receiver_expired
        expired = bool(self._receiver_expired_check())
        checked_at = self._clock()
        with self._receiver_lock:
            self._receiver_expired = expired
            self._receiver_checked_at = checked_at
            return self._receiver_expired

    def status(self):
        status = self.oauth.status()
        status['device_name'] = self.device_name
        status['enabled'] = getattr(self, 'enabled', False)
        status['receiver_expired'] = (
            self.receiver_expired() if status['enabled'] else False
        )
        return status


def create_spotify_service(
        client_id,
        redirect_uri,
        token_file,
        device_name,
        library_file=None,
        *,
        session=None):
    token_store = SpotifyTokenStore(token_file)
    oauth = SpotifyOAuth(client_id, redirect_uri, token_store, session=session)
    api = SpotifyWebApiClient(oauth, session=session)
    if library_file is None:
        library_file = Path(token_file).with_name('spotify_library.json')
    library = SpotifyLibrary(api, SpotifyLibraryStore(library_file))
    return SpotifyService(
        oauth,
        api,
        SpotifyCatalog(api, library),
        library,
        device_name,
    )


def _spotify_error_message(response):
    try:
        payload = response.json()
    except ValueError:
        return response.text or f'Spotify request failed with status {response.status_code}.'
    error = payload.get('error', payload)
    if isinstance(error, dict):
        return error.get('message') or error.get('error_description') or str(error)
    return str(error)


def _artist_names(artists):
    return ', '.join(
        artist.get('name', '')
        for artist in (artists or [])
        if artist.get('name')
    )


def _first_image(images):
    return images[0].get('url') if images else None


def _playlist_item_track(item):
    return item.get('item') or item.get('track')


def _parse_spotify_uri(uri):
    if not isinstance(uri, str):
        raise SpotifyError('Spotify content URI must be a string.', code='unsupported_spotify_uri')
    parts = uri.split(':')
    if len(parts) != 3 or parts[0] != 'spotify' or not parts[2]:
        raise SpotifyError(
            f"Invalid Spotify URI '{uri}'.",
            code='unsupported_spotify_uri',
        )
    return parts[1], parts[2]


def _normalize_spotify_reference(reference):
    if not isinstance(reference, str) or not reference.strip():
        raise SpotifyError(
            'Provide a Spotify album, playlist, or track link.',
            status=400,
            code='invalid_spotify_reference',
        )

    reference = reference.strip()
    if reference.startswith('spotify:'):
        content_type, spotify_id = _parse_spotify_uri(reference)
    else:
        parsed = urlparse(reference)
        if parsed.scheme not in ('http', 'https') or parsed.hostname != 'open.spotify.com':
            raise SpotifyError(
                'Use an open.spotify.com link or Spotify URI.',
                status=400,
                code='invalid_spotify_reference',
            )
        parts = [part for part in parsed.path.split('/') if part]
        if len(parts) == 3 and parts[0].startswith('intl-'):
            parts = parts[1:]
        if len(parts) != 2:
            raise SpotifyError(
                'The Spotify link must point to an album, playlist, or track.',
                status=400,
                code='invalid_spotify_reference',
            )
        content_type, spotify_id = parts

    if content_type not in SpotifyLibrary.SUPPORTED_TYPES or not spotify_id:
        raise SpotifyError(
            'Only Spotify album, playlist, and track links are supported.',
            status=400,
            code='unsupported_spotify_resource',
        )
    return content_type, spotify_id, f'spotify:{content_type}:{spotify_id}'
