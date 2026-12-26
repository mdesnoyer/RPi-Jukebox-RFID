import json
import stat
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest

from components.player.backends import spotify as spotify_backend
from components.player.backends.spotify import SpotifyPlayer
from components.player.coordinator import PlayerCoordinator
from components.player.spotify import (
    SpotifyCatalog,
    SpotifyError,
    SpotifyLibrary,
    SpotifyLibraryStore,
    SpotifyOAuth,
    SpotifyTokenStore,
    SpotifyWebApiClient,
)


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self.payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300
        self.content = b'' if payload is None else json.dumps(payload).encode()
        self.text = self.content.decode()

    def json(self):
        return self.payload


class NonJsonResponse(FakeResponse):
    def __init__(self, body, status=200):
        super().__init__(status=status)
        self.content = body.encode()
        self.text = body

    def json(self):
        raise ValueError('not JSON')


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(('POST', url, kwargs))
        return self.responses.pop(0)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def test_pkce_authorization_stores_and_refreshes_tokens(tmp_path):
    session = FakeSession([
        FakeResponse({
            'access_token': 'initial',
            'refresh_token': 'refresh',
            'expires_in': 60,
        }),
        FakeResponse({
            'access_token': 'refreshed',
            'expires_in': 3600,
        }),
    ])
    token_path = tmp_path / 'spotify.json'
    now = [1000]
    oauth = SpotifyOAuth(
        'client-id',
        'https://box.example/api/v1/spotify/oauth/callback',
        SpotifyTokenStore(token_path),
        session=session,
        clock=lambda: now[0],
    )

    authorization_url = oauth.authorization_url()
    query = parse_qs(urlparse(authorization_url).query)
    assert query['client_id'] == ['client-id']
    assert query['code_challenge_method'] == ['S256']
    assert 'user-library-read' in query['scope'][0]

    oauth.complete('authorization-code', query['state'][0])

    stored = json.loads(token_path.read_text())
    assert stored['refresh_token'] == 'refresh'
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert oauth.access_token() == 'initial'

    now[0] = 1031
    assert oauth.access_token() == 'refreshed'
    refresh_call = session.calls[-1]
    assert refresh_call[2]['data']['grant_type'] == 'refresh_token'
    assert json.loads(token_path.read_text())['refresh_token'] == 'refresh'


LOOPBACK_REDIRECT_URI = 'http://127.0.0.1:3000/api/v1/spotify/oauth/callback'


def _loopback_oauth(tmp_path, session):
    return SpotifyOAuth(
        'client-id',
        LOOPBACK_REDIRECT_URI,
        SpotifyTokenStore(tmp_path / 'spotify.json'),
        session=session,
        clock=lambda: 1000,
    )


def _pending_state(oauth):
    return parse_qs(urlparse(oauth.authorization_url()).query)['state'][0]


@pytest.mark.parametrize('prefix', [LOOPBACK_REDIRECT_URI, LOOPBACK_REDIRECT_URI.removeprefix('http://')])
def test_pasted_redirect_completes_authorization(tmp_path, prefix):
    session = FakeSession([FakeResponse({
        'access_token': 'initial',
        'refresh_token': 'refresh',
        'expires_in': 60,
    })])
    oauth = _loopback_oauth(tmp_path, session)
    state = _pending_state(oauth)

    oauth.complete_from_redirect(f'  {prefix}?code=pasted-code&state={state}\n')

    assert oauth.connected
    token_request = session.calls[0][2]['data']
    assert token_request['code'] == 'pasted-code'
    assert token_request['redirect_uri'] == LOOPBACK_REDIRECT_URI


@pytest.mark.parametrize('pasted, error_code', [
    (None, 'invalid_redirect_url'),
    ('   ', 'invalid_redirect_url'),
    (LOOPBACK_REDIRECT_URI + '?code=' + 'x' * 5000, 'invalid_redirect_url'),
    ('https://accounts.spotify.com/authorize?client_id=client-id&state=s', 'redirect_url_mismatch'),
    ('http://127.0.0.1:4000/api/v1/spotify/oauth/callback?code=c&state=s', 'redirect_url_mismatch'),
    (LOOPBACK_REDIRECT_URI + '?error=access_denied&state=s', 'spotify_access_denied'),
    (LOOPBACK_REDIRECT_URI + '?state=s', 'invalid_redirect_url'),
    (LOOPBACK_REDIRECT_URI + '?code=c1&code=c2&state=s', 'invalid_redirect_url'),
    (LOOPBACK_REDIRECT_URI + '?code=c&state=unknown-state', 'invalid_oauth_state'),
])
def test_pasted_redirect_rejects_unusable_addresses(tmp_path, pasted, error_code):
    session = FakeSession([])
    oauth = _loopback_oauth(tmp_path, session)
    _pending_state(oauth)

    with pytest.raises(SpotifyError) as error:
        oauth.complete_from_redirect(pasted)

    assert error.value.code == error_code
    assert session.calls == []
    assert not oauth.connected


def test_web_api_refreshes_once_after_an_unauthorized_response(tmp_path):
    token_store = SpotifyTokenStore(tmp_path / 'tokens.json')
    token_store.save({
        'access_token': 'expired-at-server',
        'refresh_token': 'refresh',
        'expires_at': 9999,
    })
    oauth_session = FakeSession([
        FakeResponse({'access_token': 'new', 'expires_in': 3600}),
    ])
    oauth = SpotifyOAuth(
        'client',
        'https://box.example/callback',
        token_store,
        session=oauth_session,
        clock=lambda: 100,
    )
    api_session = FakeSession([
        FakeResponse({'error': {'message': 'expired'}}, status=401),
        FakeResponse({'devices': []}),
    ])
    api = SpotifyWebApiClient(oauth, session=api_session)

    assert api.get('/me/player/devices') == {'devices': []}
    assert len(api_session.calls) == 2
    assert api_session.calls[-1][2]['headers']['Authorization'] == 'Bearer new'


def test_web_api_accepts_non_json_success_for_player_control():
    oauth = SimpleNamespace(access_token=lambda **kwargs: 'token')
    session = FakeSession([NonJsonResponse('command accepted')])
    api = SpotifyWebApiClient(oauth, session=session)

    assert api.put('/me/player/pause') is None


def test_web_api_preserves_non_json_error_message():
    oauth = SimpleNamespace(access_token=lambda **kwargs: 'token')
    session = FakeSession([NonJsonResponse('service unavailable', status=503)])
    api = SpotifyWebApiClient(oauth, session=session)

    with pytest.raises(SpotifyError, match='service unavailable') as error:
        api.get('/me/player')

    assert error.value.status == 503


class FakeCatalogApi:
    def get(self, path, params=None):
        if path == '/me/tracks':
            return {'total': 1}
        if path == '/albums/album-id':
            return {
                'name': 'Saved Album',
                'images': [{'url': 'https://images/album.jpg'}],
            }
        raise AssertionError(path)

    def paginate(self, path, params=None, item_transform=lambda value: value):
        values = {
            '/me/albums': [{
                'album': {
                    'name': 'Saved Album',
                    'uri': 'spotify:album:album-id',
                    'artists': [{'name': 'Artist'}],
                    'images': [{'url': 'https://images/album.jpg'}],
                },
            }],
            '/me/playlists': [{
                'name': 'Stories',
                'uri': 'spotify:playlist:playlist-id',
                'owner': {'display_name': 'Parent'},
                'images': [{'url': 'https://images/playlist.jpg'}],
            }],
            '/albums/album-id/tracks': [{
                'name': 'Chapter One',
                'uri': 'spotify:track:track-id',
                'artists': [{'name': 'Reader'}],
                'duration_ms': 61000,
                'track_number': 1,
            }],
        }[path]
        return [item_transform(value) for value in values]


def test_catalog_combines_saved_albums_playlists_and_tracks():
    catalog = SpotifyCatalog(FakeCatalogApi())

    entries = catalog.list_albums()

    assert [entry['content_type'] for entry in entries] == [
        'album',
        'playlist',
        'collection',
    ]
    assert all(entry['provider'] == 'spotify' for entry in entries)

    songs = catalog.list_songs('spotify:album:album-id')
    assert songs == [{
        'album': 'Saved Album',
        'artist': 'Reader',
        'duration': 61.0,
        'file': 'spotify:track:track-id',
        'provider': 'spotify',
        'title': 'Chapter One',
        'track': '1',
        'cover_url': 'https://images/album.jpg',
    }]


class FakeCuratedApi:
    def get(self, path, params=None):
        values = {
            '/albums/album-id': {
                'name': 'Bedtime Album',
                'uri': 'spotify:album:album-id',
                'artists': [{'name': 'Storyteller'}],
                'images': [{'url': 'https://images/album.jpg'}],
            },
            '/playlists/playlist-id': {
                'name': 'Quiet Time',
                'uri': 'spotify:playlist:playlist-id',
                'owner': {'display_name': 'Parent'},
                'images': [{'url': 'https://images/playlist.jpg'}],
            },
            '/tracks/track-id': {
                'name': 'One Story',
                'uri': 'spotify:track:track-id',
                'artists': [{'name': 'Reader'}],
                'duration_ms': 90000,
                'track_number': 3,
                'album': {
                    'name': 'Story Collection',
                    'images': [{'url': 'https://images/track.jpg'}],
                },
            },
        }
        return values[path]

    def paginate(self, path, params=None, item_transform=lambda value: value):
        raise AssertionError(f'Curated mode must not read account library: {path}')


def test_curated_library_persists_mode_and_normalized_metadata(tmp_path):
    path = tmp_path / 'spotify_library.json'
    library = SpotifyLibrary(FakeCuratedApi(), SpotifyLibraryStore(path))

    playlist = library.add(
        'https://open.spotify.com/playlist/playlist-id?si=shared-value'
    )
    track = library.add('spotify:track:track-id')
    library.set_mode('curated')

    assert playlist == {
        'albumartist': 'Parent',
        'album': 'Quiet Time',
        'provider': 'spotify',
        'content_uri': 'spotify:playlist:playlist-id',
        'cover_url': 'https://images/playlist.jpg',
        'content_type': 'playlist',
    }
    assert track['content_type'] == 'track'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert SpotifyLibraryStore(path).state() == library.status()

    library.set_mode('account')
    assert len(library.status()['items']) == 2
    library.set_mode('curated')
    library.remove('https://open.spotify.com/playlist/playlist-id')
    assert [item['content_uri'] for item in library.status()['items']] == [
        'spotify:track:track-id',
    ]
    library.add('spotify:album:album-id')
    with pytest.raises(SpotifyError):
        library.remove_many([
            'spotify:track:track-id',
            'spotify:playlist:missing',
        ])
    assert len(library.status()['items']) == 2
    library.remove_many([
        'spotify:track:track-id',
        'spotify:album:album-id',
    ])
    assert library.status()['items'] == []


def test_curated_catalog_filters_items_and_opens_single_tracks(tmp_path):
    api = FakeCuratedApi()
    library = SpotifyLibrary(api, SpotifyLibraryStore(tmp_path / 'library.json'))
    library.add('spotify:album:album-id')
    library.add('spotify:track:track-id')
    library.set_mode('curated')
    catalog = SpotifyCatalog(api, library)

    assert [item['content_type'] for item in catalog.list_library_items(['track'])] == [
        'track',
    ]
    assert catalog.list_songs('spotify:track:track-id') == [{
        'album': 'Story Collection',
        'artist': 'Reader',
        'duration': 90.0,
        'file': 'spotify:track:track-id',
        'provider': 'spotify',
        'title': 'One Story',
        'track': '3',
        'cover_url': 'https://images/track.jpg',
    }]


@pytest.mark.parametrize(
    'reference',
    [
        'https://example.com/playlist/playlist-id',
        'https://open.spotify.com/artist/artist-id',
        'spotify:show:show-id',
        '',
    ],
)
def test_curated_library_rejects_unsupported_references(tmp_path, reference):
    library = SpotifyLibrary(
        FakeCuratedApi(),
        SpotifyLibraryStore(tmp_path / 'library.json'),
    )

    with pytest.raises(SpotifyError):
        library.add(reference)


class FakeTimer:
    def __init__(self, name, interval, callback):
        self.callback = callback
        self.timer_thread = None

    def start(self):
        pass

    def close(self):
        pass


class FakePlaybackApi:
    def __init__(self, *, active=False, play_errors=None):
        self.calls = []
        self.active = active
        self.play_errors = list(play_errors or [])

    def get(self, path, params=None):
        self.calls.append(('GET', path, params, None))
        if path == '/me/player/devices':
            return {'devices': [{
                'id': 'device-id',
                'name': 'Phoniebox',
                'is_active': self.active,
            }]}
        if path == '/me/player':
            return None
        raise AssertionError(path)

    def put(self, path, params=None, json_body=None):
        self.calls.append(('PUT', path, params, json_body))
        if path == '/me/player/play' and self.play_errors:
            raise self.play_errors.pop(0)

    def post(self, path, params=None, json_body=None):
        self.calls.append(('POST', path, params, json_body))


def test_player_describes_spotify_library_views():
    player = SpotifyPlayer.__new__(SpotifyPlayer)

    assert player.library_source() == {
        'id': 'spotify',
        'label': 'Spotify',
        'views': [
            {
                'id': 'albums',
                'label': 'Albums',
                'kind': 'items',
                'content_types': ['album'],
            },
            {
                'id': 'playlists',
                'label': 'Playlists',
                'kind': 'items',
                'content_types': ['playlist'],
            },
            {
                'id': 'tracks',
                'label': 'Tracks',
                'kind': 'items',
                'content_types': ['track', 'collection'],
            },
        ],
    }


def test_coordinator_infers_spotify_backend_from_content_uri():
    local = SimpleNamespace(
        play_single=Mock(),
        set_active=Mock(),
        stop=Mock(),
    )
    spotify = SimpleNamespace(
        play_single=Mock(),
        set_active=Mock(),
        stop=Mock(),
    )
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    coordinator.register_backend('spotify', spotify)

    coordinator.play_single('spotify:track:track-id')

    spotify.play_single.assert_called_once_with('spotify:track:track-id')
    local.play_single.assert_not_called()


def test_play_by_queue_position_is_unsupported_on_spotify():
    player = SpotifyPlayer.__new__(SpotifyPlayer)
    with pytest.raises(NotImplementedError, match='queue position'):
        player.play(0)


def test_player_transfers_to_connect_device_before_starting_context(monkeypatch):
    monkeypatch.setattr(
        spotify_backend.multitimer,
        'GenericEndlessTimerClass',
        FakeTimer,
    )
    api = FakePlaybackApi()
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True

    player.play_album('Artist', 'Album', 'spotify:album:album-id')

    assert api.calls[:3] == [
        ('GET', '/me/player/devices', None, None),
        ('PUT', '/me/player', None, {
            'device_ids': ['device-id'],
            'play': False,
        }),
        ('PUT', '/me/player/play', {'device_id': 'device-id'}, {
            'context_uri': 'spotify:album:album-id',
        }),
    ]


def test_player_starts_curated_track_as_single_uri(monkeypatch):
    monkeypatch.setattr(
        spotify_backend.multitimer,
        'GenericEndlessTimerClass',
        FakeTimer,
    )
    api = FakePlaybackApi()
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True

    player.play_album('Reader', 'One Story', 'spotify:track:track-id')

    assert api.calls[2] == (
        'PUT',
        '/me/player/play',
        {'device_id': 'device-id'},
        {'uris': ['spotify:track:track-id']},
    )


def test_player_retries_restriction_after_device_transfer(monkeypatch):
    monkeypatch.setattr(
        spotify_backend.multitimer,
        'GenericEndlessTimerClass',
        FakeTimer,
    )
    sleep = Mock()
    monkeypatch.setattr(spotify_backend.time, 'sleep', sleep)
    api = FakePlaybackApi(play_errors=[
        SpotifyError(
            'Player command failed: Restriction violated',
            status=403,
        ),
    ])
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True

    player.play_album('Artist', 'Album', 'spotify:album:album-id')

    play_calls = [call for call in api.calls if call[1] == '/me/player/play']
    assert len(play_calls) == 2
    assert play_calls[0] == play_calls[1]
    sleep.assert_called_once_with(spotify_backend.TRANSFER_RETRY_DELAY)


def test_player_does_not_retry_restriction_on_active_device(monkeypatch):
    monkeypatch.setattr(
        spotify_backend.multitimer,
        'GenericEndlessTimerClass',
        FakeTimer,
    )
    sleep = Mock()
    monkeypatch.setattr(spotify_backend.time, 'sleep', sleep)
    api = FakePlaybackApi(
        active=True,
        play_errors=[
            SpotifyError(
                'Player command failed: Restriction violated',
                status=403,
            ),
        ],
    )
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True

    with pytest.raises(SpotifyError, match='Restriction violated'):
        player.play_album('Artist', 'Album', 'spotify:album:album-id')

    sleep.assert_not_called()


def test_player_status_matches_existing_mpd_webapp_contract():
    status = SpotifyPlayer._normalize_status({
        'is_playing': True,
        'progress_ms': 12000,
        'shuffle_state': True,
        'repeat_state': 'track',
        'item': {
            'uri': 'spotify:track:track-id',
            'name': 'Chapter One',
            'duration_ms': 61000,
            'track_number': 1,
            'artists': [{'name': 'Reader'}],
            'album': {
                'name': 'Stories',
                'images': [{'url': 'https://images/cover.jpg'}],
            },
        },
    })

    assert status['state'] == 'play'
    assert status['songid'] == 'spotify:track:track-id'
    assert status['elapsed'] == '12.0'
    assert status['duration'] == '61.0'
    assert status['random'] == '1'
    assert status['repeat'] == '1'
    assert status['single'] == '1'
    assert status['provider'] == 'spotify'


class PlayingPlaybackApi(FakePlaybackApi):
    def get(self, path, params=None):
        if path == '/me/player':
            self.calls.append(('GET', path, params, None))
            return {
                'is_playing': True,
                'device': {'id': 'device-id', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:track-id', 'name': 'Song'},
            }
        return super().get(path, params)


def _idle_test_player(monkeypatch, api, now):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service, poll_interval=5.0, clock=lambda: now[0])
    player._active = True
    return player


def _status_polls(api):
    return sum(1 for call in api.calls if call[:2] == ('GET', '/me/player'))


def test_status_polling_backs_off_and_sleeps_when_idle(monkeypatch):
    now = [0]
    api = FakePlaybackApi()
    player = _idle_test_player(monkeypatch, api, now)

    def tick_at(seconds):
        now[0] = seconds
        player._poll_status_tick()
        return _status_polls(api)

    assert tick_at(0) == 1
    assert tick_at(5) == 2
    assert tick_at(130) == 3
    assert tick_at(150) == 3
    assert tick_at(190) == 4
    assert tick_at(600) == 4
    assert tick_at(650) == 4
    assert tick_at(660) == 5

    player.pause(1)
    assert _status_polls(api) == 6
    assert tick_at(665) == 7


def test_status_polling_continues_while_playing(monkeypatch):
    now = [0]
    api = PlayingPlaybackApi()
    player = _idle_test_player(monkeypatch, api, now)

    for seconds in range(0, 1205, 5):
        now[0] = seconds
        player._poll_status_tick()

    assert _status_polls(api) == len(range(0, 1205, 5))
    assert player.playerstatus()['state'] == 'play'


def test_web_api_pauses_requests_until_retry_after_expires():
    now = [0]
    oauth = SimpleNamespace(access_token=lambda **kwargs: 'token')
    limited = FakeResponse({'error': {'message': 'Too many requests'}}, status=429)
    limited.headers = {'Retry-After': '120'}
    session = FakeSession([limited, FakeResponse({'devices': []})])
    api = SpotifyWebApiClient(oauth, session=session, clock=lambda: now[0])

    with pytest.raises(SpotifyError) as first:
        api.get('/me/player/devices')
    assert first.value.status == 429
    assert first.value.code == 'spotify_rate_limited'

    # A second request already in flight must not shorten the first cooldown.
    api._start_rate_limit_cooldown(SimpleNamespace(headers={'Retry-After': '1'}))
    now[0] = 119
    with pytest.raises(SpotifyError) as blocked:
        api.get('/me/player/devices')
    assert blocked.value.code == 'spotify_rate_limited'
    assert len(session.calls) == 1

    now[0] = 121
    assert api.get('/me/player/devices') == {'devices': []}
    assert len(session.calls) == 2


def test_web_api_logs_hourly_request_count(caplog):
    now = [0]
    oauth = SimpleNamespace(access_token=lambda **kwargs: 'token')
    session = FakeSession([FakeResponse({}) for _ in range(4)])
    api = SpotifyWebApiClient(oauth, session=session, clock=lambda: now[0])

    for _ in range(3):
        api.get('/me/player')
    now[0] = 3600
    with caplog.at_level('INFO', logger='jb.player.spotify'):
        api.get('/me/player')

    assert 'Spotify API: 3 requests in the last 60 min' in caplog.text


def test_oauth_token_refresh_does_not_block_status_or_authorization_url(tmp_path):
    token_store = SpotifyTokenStore(tmp_path / 'tokens.json')
    token_store.save({
        'access_token': 'old',
        'refresh_token': 'refresh',
        'expires_at': 0,
    })
    request_started = threading.Event()
    release_request = threading.Event()

    class BlockingSession:
        def post(self, url, **kwargs):
            request_started.set()
            assert release_request.wait(2)
            return FakeResponse({'access_token': 'new', 'expires_in': 3600})

    oauth = SpotifyOAuth(
        'client-id',
        'https://box.example/callback',
        token_store,
        session=BlockingSession(),
        clock=lambda: 1000,
    )
    result = []
    worker = threading.Thread(target=lambda: result.append(oauth.access_token()))
    worker.start()
    assert request_started.wait(1)

    status_done = threading.Event()
    url_done = threading.Event()

    def check_non_blocking():
        assert oauth.status()['connected'] is True
        status_done.set()
        assert oauth.authorization_url().startswith('https://accounts.spotify.com/authorize?')
        url_done.set()

    caller = threading.Thread(target=check_non_blocking)
    caller.start()
    assert status_done.wait(0.5), 'oauth.status() blocked on in-flight token refresh'
    assert url_done.wait(0.5), 'oauth.authorization_url() blocked on in-flight token refresh'
    caller.join(1)

    release_request.set()
    worker.join(1)
    assert result == ['new']


def test_oauth_clears_tokens_when_refresh_token_is_revoked(tmp_path):
    token_path = tmp_path / 'tokens.json'
    token_store = SpotifyTokenStore(token_path)
    token_store.save({
        'access_token': 'old',
        'refresh_token': 'revoked-refresh',
        'expires_at': 0,
    })
    # Transient 503 must keep tokens intact; invalid_grant must clear them.
    session = FakeSession([
        FakeResponse({'error': 'server_error'}, status=503),
        FakeResponse({
            'error': 'invalid_grant',
            'error_description': 'Refresh token revoked',
        }, status=400),
    ])
    oauth = SpotifyOAuth(
        'client-id',
        'https://box.example/callback',
        token_store,
        session=session,
        clock=lambda: 1000,
    )

    with pytest.raises(SpotifyError):
        oauth.access_token()
    assert oauth.connected is True
    assert token_path.exists()

    with pytest.raises(SpotifyError):
        oauth.access_token()
    assert oauth.connected is False
    assert not token_path.exists()


def test_oauth_disconnect_during_refresh_does_not_restore_tokens(tmp_path):
    token_path = tmp_path / 'tokens.json'
    token_store = SpotifyTokenStore(token_path)
    token_store.save({
        'access_token': 'old',
        'refresh_token': 'refresh',
        'expires_at': 0,
    })
    request_started = threading.Event()
    release_request = threading.Event()

    class BlockingSession:
        def post(self, url, **kwargs):
            request_started.set()
            assert release_request.wait(2)
            return FakeResponse({'access_token': 'new', 'expires_in': 3600})

    oauth = SpotifyOAuth(
        'client-id',
        'https://box.example/callback',
        token_store,
        session=BlockingSession(),
        clock=lambda: 1000,
    )
    errors = []

    def run_refresh():
        try:
            oauth.access_token()
        except SpotifyError as error:
            errors.append(error)

    worker = threading.Thread(target=run_refresh)
    worker.start()
    assert request_started.wait(1)

    disconnect_thread = threading.Thread(target=oauth.disconnect)
    disconnect_thread.start()
    disconnect_thread.join(0.5)
    assert not disconnect_thread.is_alive()

    release_request.set()
    worker.join(1)
    assert errors and errors[0].code == 'spotify_not_connected'
    assert oauth.connected is False
    assert not token_path.exists()


def test_unreadable_library_store_does_not_fall_back_to_account_mode(tmp_path):
    path = tmp_path / 'spotify_library.json'
    path.write_text('{corrupt json', encoding='utf-8')
    store = SpotifyLibraryStore(path)
    api = FakeCuratedApi()
    library = SpotifyLibrary(api, store)
    catalog = SpotifyCatalog(api, library)

    with pytest.raises(SpotifyError) as error:
        store.state()
    assert error.value.code == 'spotify_library_unreadable'

    with pytest.raises(SpotifyError):
        catalog.list_library_items()

    # Unknown mode values also fail closed to curated instead of account.
    path.write_text(json.dumps({'mode': 'unexpected', 'items': []}), encoding='utf-8')
    assert store.state()['mode'] == 'curated'

    # Invalid UTF-8 bytes fail safely for both library store and token store.
    path.write_bytes(b'\xff\xfe\x00\x01')
    with pytest.raises(SpotifyError) as utf8_error:
        store.state()
    assert utf8_error.value.code == 'spotify_library_unreadable'
    assert SpotifyTokenStore(path).load() is None

    # Non-list items fail closed; null items normalize to empty list.
    path.write_text(json.dumps({'mode': 'curated', 'items': None}), encoding='utf-8')
    assert store.state() == {'mode': 'curated', 'items': []}
    path.write_text(json.dumps({'mode': 'curated', 'items': 'bad'}), encoding='utf-8')
    with pytest.raises(SpotifyError) as items_error:
        store.state()
    assert items_error.value.code == 'spotify_library_unreadable'


def test_liked_songs_cover_art_fetches_single_track_and_caches(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    calls = []

    class TrackingApi:
        def get(self, path, params=None):
            calls.append((path, params))
            if path == '/me/tracks':
                return {
                    'total': 500,
                    'items': [{
                        'track': {
                            'uri': 'spotify:track:1',
                            'album': {'images': [{'url': 'https://images/liked.jpg'}]},
                        },
                    }],
                    'next': 'https://api.spotify.com/v1/me/tracks?offset=1',
                }
            raise AssertionError(f'Unexpected GET {path}')

        def paginate(self, path, **kwargs):
            raise AssertionError(f'Cover lookup must not paginate {path}')

    catalog = SpotifyCatalog(TrackingApi())
    entries = catalog.list_library_items(['collection'])
    assert entries == [{
        'albumartist': 'Spotify',
        'album': 'Liked Songs',
        'provider': 'spotify',
        'content_uri': SpotifyCatalog.SAVED_TRACKS_URI,
        'cover_url': 'https://images/liked.jpg',
        'content_type': 'collection',
    }]

    calls.clear()
    service = SimpleNamespace(
        api=catalog.api,
        catalog=catalog,
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)

    assert player.get_album_coverart('Spotify', 'Liked Songs', SpotifyCatalog.SAVED_TRACKS_URI) == (
        'https://images/liked.jpg'
    )
    assert player.get_album_coverart('Spotify', 'Liked Songs', SpotifyCatalog.SAVED_TRACKS_URI) == (
        'https://images/liked.jpg'
    )
    assert calls == [('/me/tracks', {'limit': 1})]


def test_saved_track_uris_stops_at_limit_and_skips_null_tracks():
    calls = []

    class PagedApi:
        def get(self, path, params=None):
            calls.append((path, params))
            if path == '/me/tracks':
                return {
                    'items': [
                        {'track': {'uri': 'spotify:track:1'}},
                        {'track': None},
                        {'track': {'uri': 'spotify:track:2'}},
                    ],
                    'next': 'page-2',
                }
            if path == 'page-2':
                return {
                    'items': [
                        {'track': {'uri': 'spotify:track:3'}},
                        {'track': {'uri': 'spotify:track:4'}},
                    ],
                    'next': 'page-3',
                }
            raise AssertionError(f'Fetched extra page {path}')

        def paginate(self, path, **kwargs):
            raise AssertionError('saved_track_uris must not fetch every page before slicing')

    catalog = SpotifyCatalog(PagedApi())
    assert catalog.saved_track_uris(limit=3) == [
        'spotify:track:1',
        'spotify:track:2',
        'spotify:track:3',
    ]
    assert calls == [('/me/tracks', {'limit': 3}), ('page-2', None)]

    null_items_api = SimpleNamespace(get=lambda path, params=None: {'items': None, 'next': None})
    assert SpotifyCatalog(null_items_api).saved_track_uris(limit=5) == []


def test_stop_swallows_spotify_errors_and_clears_status(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    api = FakePlaybackApi()

    def failing_put(path, params=None, json_body=None):
        if path == '/me/player/pause':
            raise SpotifyError('Spotify unavailable', status=503)

    api.put = failing_put
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    spotify = SpotifyPlayer(service)
    spotify._device_id = 'device-id'
    spotify._status = {'state': 'play', 'provider': 'spotify'}
    local = SimpleNamespace(set_active=Mock(), stop=Mock(), play_single=Mock())

    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    coordinator.register_backend('spotify', spotify, make_active=True)

    # Switching back to local MPD must succeed even when Spotify pause fails with 503.
    coordinator.play_single('local.mp3')

    assert coordinator.get_active_backend() == 'mpd'
    assert spotify.playerstatus()['state'] == 'stop'
    local.play_single.assert_called_once_with('local.mp3')


def test_playback_controls_resolve_device_without_transfer_or_type_error(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    for action in (
        lambda p: p.pause(1),
        lambda p: p.prev(),
        lambda p: p.next(),
        lambda p: p.seek(12.5),
        lambda p: p.shuffle('enable'),
        lambda p: p.repeat('toggle'),
    ):
        api = FakePlaybackApi(active=False)
        service = SimpleNamespace(
            api=api,
            catalog=SimpleNamespace(),
            device_name='Phoniebox',
            oauth=SimpleNamespace(connected=True),
        )
        player = SpotifyPlayer(service)
        player._active = True
        assert player._device_id is None

        action(player)

        # Must resolve Phoniebox's device_id and include it without stealing playback via PUT /me/player.
        assert all(call[:2] != ('PUT', '/me/player') for call in api.calls)
        control_calls = [
            call for call in api.calls
            if call[1] not in ('/me/player/devices', '/me/player')
        ]
        assert len(control_calls) == 1
        assert control_calls[0][2]['device_id'] == 'device-id'


def test_ensure_device_handles_empty_204_devices_response(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    api = SimpleNamespace(get=lambda path, params=None: None)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)

    with pytest.raises(SpotifyError) as error:
        player._ensure_device()
    assert error.value.code == 'spotify_device_unavailable'


def test_replay_if_stopped_starts_when_stopped_and_is_noop_when_playing(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    api = FakePlaybackApi(active=True)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True
    player.play_album('Artist', 'Album', 'spotify:album:album-id')
    api.calls.clear()

    player._status = {'state': 'play', 'provider': 'spotify'}
    player.replay_if_stopped()
    assert api.calls == []

    player._status = {'state': 'stop', 'provider': 'spotify'}
    player.replay_if_stopped()
    play_calls = [call for call in api.calls if call[:2] == ('PUT', '/me/player/play')]
    assert play_calls == [
        ('PUT', '/me/player/play', {'device_id': 'device-id'}, {'context_uri': 'spotify:album:album-id'}),
    ]


def test_repeat_toggle_cycles_through_context_track_and_off(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    api = FakePlaybackApi(active=True)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._device_id = 'device-id'

    player._status = {'repeat': '0', 'single': '0'}
    player.repeat('toggle')
    player._status = {'repeat': '1', 'single': '0'}
    player.repeat('toggle')
    player._status = {'repeat': '1', 'single': '1'}
    player.repeat('toggle')

    repeat_states = [
        call[2]['state'] for call in api.calls if call[:2] == ('PUT', '/me/player/repeat')
    ]
    assert repeat_states == ['context', 'track', 'off']


def test_toggle_restarts_last_body_when_stopped_and_resumes_when_paused(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    api = FakePlaybackApi(active=True)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    assert player.has_last_playback() is False

    player.play_album('Artist', 'Album', 'spotify:album:album-id')
    assert player.has_last_playback() is True

    # Playing -> toggle pauses.
    api.calls.clear()
    player._status = {'state': 'play', 'provider': 'spotify'}
    player.toggle()
    assert [c[:2] for c in api.calls if c[0] == 'PUT'] == [('PUT', '/me/player/pause')]

    # Paused -> toggle resumes with json_body=None without restarting from track 1.
    api.calls.clear()
    player._status = {'state': 'pause', 'provider': 'spotify'}
    player.toggle()
    assert [c for c in api.calls if c[:2] == ('PUT', '/me/player/play')] == [
        ('PUT', '/me/player/play', {'device_id': 'device-id'}, None),
    ]

    # Stopped -> toggle restarts the saved context_uri.
    api.calls.clear()
    player._status = {'state': 'stop', 'provider': 'spotify'}
    player.toggle()
    assert [c for c in api.calls if c[:2] == ('PUT', '/me/player/play')] == [
        ('PUT', '/me/player/play', {'device_id': 'device-id'}, {'context_uri': 'spotify:album:album-id'}),
    ]

    # Stopped with no saved body -> falls back to plain play().
    api.calls.clear()
    player._last_playback_body = None
    assert player.has_last_playback() is False
    player._status = {'state': 'stop', 'provider': 'spotify'}
    player.toggle()
    assert [c for c in api.calls if c[:2] == ('PUT', '/me/player/play')] == [
        ('PUT', '/me/player/play', {'device_id': 'device-id'}, None),
    ]


def test_inactive_poller_detects_external_playback_and_activates_backend(monkeypatch):
    now = [0]
    api = PlayingPlaybackApi()
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    service = SimpleNamespace(
        api=api,
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    local = SimpleNamespace(set_active=Mock(), stop=Mock(), playerstatus=lambda: {'state': 'stop'})
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    player = SpotifyPlayer(
        service,
        poll_interval=5.0,
        clock=lambda: now[0],
        on_external_playback=lambda: coordinator.select_backend('spotify'),
    )
    coordinator.register_backend('spotify', player)
    assert coordinator.get_active_backend() == 'mpd'

    # While inactive, polling detects external playback on Phoniebox and switches backend.
    now[0] = 60
    player._poll_status_tick()

    assert coordinator.get_active_backend() == 'spotify'
    assert coordinator.playerstatus()['state'] == 'play'
    local.stop.assert_called_once()


def test_poller_clears_stale_playing_status_when_entering_sleep(monkeypatch):
    now = [0]
    published = []
    monkeypatch.setattr(
        spotify_backend.publishing,
        'get_publisher',
        lambda: SimpleNamespace(send=lambda topic, data: published.append((topic, dict(data)))),
    )

    class FailingApi(FakePlaybackApi):
        def get(self, path, params=None):
            if path == '/me/player':
                raise SpotifyError('network down', status=503)
            return super().get(path, params)

    player = _idle_test_player(monkeypatch, FailingApi(), now)
    player._status = {'state': 'play', 'provider': 'spotify'}

    now[0] = 600
    player._poll_status_tick()

    assert player._sleeping is True
    assert player.playerstatus()['state'] == 'stop'
    assert published and published[-1] == ('playerstatus', player.playerstatus())


def test_normalize_status_and_refresh_survive_null_artists_and_unexpected_errors(monkeypatch):
    status = SpotifyPlayer._normalize_status({
        'is_playing': True,
        'item': {
            'uri': 'spotify:track:1',
            'name': 'Track',
            'artists': None,
            'album': None,
        },
    })
    assert status['artist'] == ''
    assert status['state'] == 'play'

    now = [0]
    api = SimpleNamespace(get=Mock(side_effect=RuntimeError('unexpected parse error')))
    player = _idle_test_player(monkeypatch, api, now)
    # Must not raise and kill the periodic MultiTimer thread.
    player._refresh_status()


def test_overlapping_polls_do_not_overwrite_newer_status(monkeypatch):
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    first_started = threading.Event()
    release_first = threading.Event()
    call_count = {'n': 0}

    class RacingApi:
        def get(self, path, params=None):
            call_count['n'] += 1
            if call_count['n'] == 1:
                first_started.set()
                assert release_first.wait(2)
                return None
            return {
                'is_playing': True,
                'device': {'id': 'device-id', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:fresh', 'name': 'Fresh Song'},
            }

    service = SimpleNamespace(
        api=RacingApi(),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    player = SpotifyPlayer(service)
    player._active = True

    stale_thread = threading.Thread(target=player._refresh_status)
    stale_thread.start()
    assert first_started.wait(1)

    player._poll_status()
    assert player.playerstatus()['state'] == 'play'

    release_first.set()
    stale_thread.join(1)
    assert player.playerstatus()['state'] == 'play'
    assert player.playerstatus()['title'] == 'Fresh Song'


def test_active_sleeping_poller_wakes_on_external_playback_or_recovery(monkeypatch):
    now = [1000.0]
    api = SimpleNamespace(get=Mock(return_value=None))
    player = _idle_test_player(monkeypatch, api, now)
    player._status = {'state': 'play', 'provider': 'spotify'}

    now[0] += 601.0
    player._poll_status_tick()
    assert player._sleeping is True
    assert player.playerstatus()['state'] == 'stop'
    assert api.get.call_count == 0

    now[0] += 60.0
    api.get.return_value = {
        'is_playing': True,
        'device': {'id': 'device-id', 'name': 'Phoniebox'},
        'item': {'uri': 'spotify:track:ext', 'name': 'External'},
    }
    player._poll_status_tick()
    assert api.get.call_count == 1
    assert player._sleeping is False
    assert player.playerstatus()['state'] == 'play'
    assert player.playerstatus()['title'] == 'External'


def test_external_playback_publishes_status_without_redundant_poll(monkeypatch):
    calls = [0]

    def fake_get(path, params=None):
        calls[0] += 1
        if calls[0] == 1:
            return {
                'is_playing': True,
                'device': {'id': 'device-id', 'name': 'Phoniebox'},
                'item': {'uri': 'spotify:track:ext', 'name': 'External'},
            }
        raise SpotifyError('rate limited', status=429)

    published = []
    monkeypatch.setattr(spotify_backend.multitimer, 'GenericEndlessTimerClass', FakeTimer)
    monkeypatch.setattr(
        spotify_backend.publishing,
        'get_publisher',
        lambda: SimpleNamespace(send=lambda topic, data: published.append((topic, data))),
    )
    service = SimpleNamespace(
        api=SimpleNamespace(get=fake_get),
        catalog=SimpleNamespace(),
        device_name='Phoniebox',
        oauth=SimpleNamespace(connected=True),
    )
    local = SimpleNamespace(set_active=Mock(), stop=Mock())
    coordinator = PlayerCoordinator()
    coordinator.register_backend('mpd', local)
    player = SpotifyPlayer(
        service,
        poll_interval=3600.0,
        on_external_playback=lambda: coordinator.select_backend('spotify'),
    )
    coordinator.register_backend('spotify', player)

    player._poll_status_tick()

    assert coordinator.get_active_backend() == 'spotify'
    assert calls[0] == 1
    assert len(published) == 1
    assert published[0][0] == 'playerstatus'
    assert published[0][1]['state'] == 'play'
