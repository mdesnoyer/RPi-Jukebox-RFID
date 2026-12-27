import os
import socket
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

import components.player
import jukebox.playlistgenerator as playlistgenerator
from components.player.backends.mpd import PlayerMPD
from jukebox.library import LibraryError
from jukebox.playlistgenerator import (
    TYPE_FILE,
    TYPE_PODCAST,
    TYPE_STREAM,
    PlaylistCollector,
    decode_livestream,
    decode_m3u,
    decode_podcast,
    decode_podcast_core,
)
from jukebox.urlvalidation import validate_public_http_url

PUBLIC_IPV4 = '93.184.216.34'
PUBLIC_IPV6 = '2606:2800:220:1:248:1893:25c8:1946'


def _addrinfo_for(ips, port=80):
    results = []
    for ip in ips:
        family = socket.AF_INET6 if ':' in ip else socket.AF_INET
        sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
        results.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr))
    return results


@pytest.fixture
def fake_dns(monkeypatch):
    mapping = {
        'public.example': [PUBLIC_IPV4],
        'public6.example': [PUBLIC_IPV6],
        'cdn.example': [PUBLIC_IPV4],
        'private.example': ['127.0.0.1'],
        'mixed.example': [PUBLIC_IPV4, '10.0.0.1'],
    }

    def _getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host not in mapping:
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        return _addrinfo_for(mapping[host], port or 80)

    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo)
    return mapping


class _FakeResponse:
    def __init__(self, status_code=200, chunks=(), headers=None, encoding='utf-8'):
        self.status_code = status_code
        self._chunks = list(chunks)
        self.headers = headers or {}
        self.encoding = encoding
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    'url',
    [
        'http://public.example/stream.mp3',
        'https://public.example:8443/feed.xml',
        'https://public6.example/feed.xml',
    ],
)
def test_validate_public_http_url_allows_public_addresses(fake_dns, url):
    assert validate_public_http_url(url) == url


@pytest.mark.parametrize(
    'blocked_ip',
    [
        '127.0.0.1',
        '10.0.0.1',
        '169.254.169.254',
        '192.168.1.1',
        '100.64.0.1',
        '::1',
        '::ffff:127.0.0.1',
        '224.0.1.1',
        '0.0.0.0',
        'fe80::1%eth0',
    ],
)
def test_validate_public_http_url_rejects_non_public_ips(fake_dns, blocked_ip):
    fake_dns['target.example'] = [blocked_ip]
    with pytest.raises(ValueError):
        validate_public_http_url('http://target.example/audio.mp3')


@pytest.mark.parametrize(
    'bad_url',
    [
        '',
        None,
        123,
        'file:///tmp/track.mp3',
        'ftp://public.example/track.mp3',
        'http://public.example/a b.mp3',
        ' http://public.example/a.mp3',
        'http://public.example/a.mp3\n',
        'http://public.example:0/a.mp3',
        'http://public.example:99999/a.mp3',
        'http://missing.example/a.mp3',
        'http://mixed.example/a.mp3',
        r'http://127.0.0.1:5556\@public.example/api/v1/rpc',
        'http://public.example\\@127.0.0.1/a.mp3',
        'http://user:pass@public.example/a.mp3',
        'http://@public.example/a.mp3',
    ],
)
def test_validate_public_http_url_rejects_bad_urls_and_mixed_dns(fake_dns, bad_url):
    with pytest.raises(ValueError):
        validate_public_http_url(bad_url)


def test_decode_podcast_core_blocks_private_url(fake_dns, monkeypatch):
    get = MagicMock()
    monkeypatch.setattr(playlistgenerator.requests, 'get', get)
    playlist = []

    decode_podcast_core('http://private.example/feed.xml', playlist)

    get.assert_not_called()
    assert playlist == []


def test_decode_podcast_core_follows_public_redirect_and_checks_request_opts(fake_dns, monkeypatch):
    responses = [
        _FakeResponse(status_code=302, headers={'location': 'https://cdn.example/final.xml'}),
        _FakeResponse(
            status_code=200,
            chunks=[
                b'<rss><item><enclosure url="https://cdn.example/ep1.mp3" type="audio/mpeg"/></item>',
                b'<item><enclosure url="http://private.example/secret.mp3" type="audio/mpeg"/></item></rss>',
            ],
            encoding=None,
        ),
    ]
    calls = []

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return responses[len(calls) - 1]

    monkeypatch.setattr(playlistgenerator.requests, 'get', _fake_get)
    playlist = []

    decode_podcast_core('https://public.example/feed.xml', playlist)

    assert calls == [
        (
            'https://public.example/feed.xml',
            {'timeout': playlistgenerator.PODCAST_TIMEOUT_SECONDS, 'allow_redirects': False, 'stream': True},
        ),
        (
            'https://cdn.example/final.xml',
            {'timeout': playlistgenerator.PODCAST_TIMEOUT_SECONDS, 'allow_redirects': False, 'stream': True},
        ),
    ]
    assert all(r.closed for r in responses)
    assert [(e.filetype, e.path) for e in playlist] == [
        (TYPE_PODCAST, 'https://cdn.example/ep1.mp3'),
    ]


def test_decode_podcast_core_blocks_redirect_to_loopback(fake_dns, monkeypatch):
    responses = [
        _FakeResponse(status_code=302, headers={'location': 'http://private.example/internal.xml'}),
    ]
    get = MagicMock(side_effect=responses)
    monkeypatch.setattr(playlistgenerator.requests, 'get', get)
    playlist = []

    decode_podcast_core('https://public.example/feed.xml', playlist)

    get.assert_called_once()
    assert responses[0].closed
    assert playlist == []


def test_decode_podcast_core_caps_redirects(fake_dns, monkeypatch):
    responses = [
        _FakeResponse(status_code=302, headers={'location': f'https://public.example/hop{i + 1}.xml'})
        for i in range(playlistgenerator.MAX_PODCAST_REDIRECTS + 1)
    ]
    get = MagicMock(side_effect=responses)
    monkeypatch.setattr(playlistgenerator.requests, 'get', get)
    playlist = []

    decode_podcast_core('https://public.example/hop0.xml', playlist)

    assert get.call_count == playlistgenerator.MAX_PODCAST_REDIRECTS + 1
    assert all(r.closed for r in responses)
    assert playlist == []


def test_decode_podcast_core_skips_non_200_body(fake_dns, monkeypatch):
    response = _FakeResponse(
        status_code=404,
        chunks=[b'<enclosure url="https://cdn.example/ep1.mp3" type="audio/mpeg"/>'],
    )
    monkeypatch.setattr(playlistgenerator.requests, 'get', MagicMock(return_value=response))
    playlist = []

    decode_podcast_core('https://public.example/feed.xml', playlist)

    assert response.closed
    assert playlist == []


def test_decode_podcast_core_rejects_oversized_response(fake_dns, monkeypatch):
    chunk = b'a' * (1024 * 1024)
    chunks = [chunk] * ((playlistgenerator.MAX_PODCAST_BYTES // len(chunk)) + 1)
    chunks.append(b'<enclosure url="https://cdn.example/ep1.mp3" type="audio/mpeg"/>')
    response = _FakeResponse(status_code=200, chunks=chunks)
    monkeypatch.setattr(playlistgenerator.requests, 'get', MagicMock(return_value=response))
    playlist = []

    decode_podcast_core('https://public.example/feed.xml', playlist)

    assert response.closed
    assert playlist == []


def test_decode_podcast_core_decodes_utf8_when_encoding_is_none(fake_dns, monkeypatch):
    response = _FakeResponse(
        status_code=200,
        chunks=['<rss><!-- höre --><enclosure url="https://cdn.example/ep.mp3"/></rss>'.encode('utf-8')],
        encoding=None,
    )
    monkeypatch.setattr(playlistgenerator.requests, 'get', MagicMock(return_value=response))
    playlist = []

    decode_podcast_core('https://public.example/feed.xml', playlist)

    assert [e.path for e in playlist] == ['https://cdn.example/ep.mp3']


def test_enclosure_regex_avoids_quadratic_backtracking_on_unclosed_tags():
    import time

    assert '[^<>]*' in playlistgenerator.enclosure_re.pattern
    payload = '<enclosure ' * 10000
    start = time.monotonic()
    assert playlistgenerator.enclosure_re.findall(payload) == []
    assert time.monotonic() - start < 1.0
    assert playlistgenerator.enclosure_re.findall(
        '<enclosure <enclosure url="https://cdn.example/ok.mp3"/>',
    ) == ['https://cdn.example/ok.mp3']


def test_decode_m3u_allows_colon_in_local_filenames_and_blocks_file_scheme(tmp_path):
    music = tmp_path / 'music'
    music.mkdir()
    colon_track = music / 'Chapter1: Arrival.mp3'
    colon_track.touch()
    m3u = music / 'list.m3u'
    m3u.write_text('Chapter1: Arrival.mp3\nfile:/etc/passwd\n', encoding='utf-8')
    playlist = []

    decode_m3u(_dir_entry(m3u), str(music), playlist, base_path=str(music))

    assert [(e.filetype, e.path) for e in playlist] == [
        (TYPE_FILE, str(colon_track)),
    ]


def test_podcast_and_filter_deduplicate_dns_lookups_per_host(monkeypatch, tmp_path):
    calls = []

    def _counting_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls.append((host, port))
        return _addrinfo_for([PUBLIC_IPV4], port or 80)

    monkeypatch.setattr(socket, 'getaddrinfo', _counting_getaddrinfo)
    items = ''.join(f'<item><enclosure url="https://cdn.example/ep{i}.mp3"/></item>' for i in range(10))
    response = _FakeResponse(status_code=200, chunks=[f'<rss>{items}</rss>'.encode('utf-8')])
    monkeypatch.setattr(playlistgenerator.requests, 'get', MagicMock(return_value=response))

    playlist = []
    decode_podcast_core('https://public.example/feed.xml', playlist)
    assert len(playlist) == 10
    assert calls.count(('cdn.example', 443)) == 1

    calls.clear()
    music = tmp_path / 'music'
    music.mkdir()
    uris = [f'https://cdn.example/ep{i}.mp3' for i in range(10)]
    assert PlayerMPD._filter_playlist_uris(uris, music) == uris
    assert calls == [('cdn.example', 443)]


def _dir_entry(path):
    for entry in os.scandir(path.parent):
        if entry.name == path.name:
            return entry
    raise AssertionError(f'Missing entry: {path}')


def test_decode_m3u_validates_urls_and_local_paths(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    music.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp3').touch()
    (outside / 'foo.xml').write_text('https://public.example/should-not-open.xml\n')
    track = music / 'track.mp3'
    track.touch()

    m3u = music / 'list.m3u'
    m3u.write_text('\n'.join([
        '#EXTM3U',
        'https://public.example/feed.xml',
        'https://public.example/stream.mp3',
        'http://private.example/stream.mp3',
        'ftp://public.example/file.mp3',
        'file:///tmp/secret.mp3',
        '../outside/secret.mp3',
        '../outside/foo.xml',
        str(outside / 'foo.xml'),
        '~root/secret.mp3',
        'track.mp3',
    ]) + '\n')

    podcast_core = MagicMock(
        side_effect=lambda url, pl: pl.append(playlistgenerator.PlaylistEntry(TYPE_PODCAST, url, url))
    )
    monkeypatch.setattr(playlistgenerator, 'decode_podcast_core', podcast_core)
    playlist = []

    assert decode_m3u(_dir_entry(m3u), str(music), playlist, base_path=str(music)) is True

    podcast_core.assert_called_once_with('https://public.example/feed.xml', playlist)
    assert [(e.filetype, e.path) for e in playlist] == [
        (TYPE_PODCAST, 'https://public.example/feed.xml'),
        (TYPE_STREAM, 'https://public.example/stream.mp3'),
        (TYPE_FILE, str(track)),
    ]


def test_decode_livestream_and_decode_podcast_enforce_bounds(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    music.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    outside_podcast = outside / 'show.podcast.txt'
    outside_podcast.write_text('https://public.example/feed.xml\n')

    live = music / 'radio.livestream.txt'
    live.write_text('\n'.join([
        'http://private.example/live.mp3',
        'file:///tmp/a.mp3',
        'https://public.example/live.mp3',
    ]) + '\n')

    playlist = []
    decode_livestream(_dir_entry(live), str(music), playlist)
    assert [e.path for e in playlist] == ['https://public.example/live.mp3']

    podcast_core = MagicMock()
    monkeypatch.setattr(playlistgenerator, 'decode_podcast_core', podcast_core)
    podcast_playlist = []
    decode_podcast(str(outside_podcast), str(music), podcast_playlist, base_path=str(music))
    podcast_core.assert_not_called()
    assert podcast_playlist == []


def test_playlist_collector_skips_external_symlinks(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    music.mkdir()
    good_track = music / 'good.mp3'
    good_track.touch()
    sub = music / 'sub'
    sub.mkdir()
    sub_track = sub / 'nested.mp3'
    sub_track.touch()

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'ext.mp3').touch()
    (outside / 'ext.livestream.txt').write_text('https://public.example/ext-live.mp3\n')
    (outside / 'ext.podcast.txt').write_text('https://public.example/ext-pod.xml\n')
    outside_dir = tmp_path / 'outside_dir'
    outside_dir.mkdir()
    (outside_dir / 'hidden.mp3').touch()

    (music / 'linked.mp3').symlink_to(outside / 'ext.mp3')
    (music / 'linked.livestream.txt').symlink_to(outside / 'ext.livestream.txt')
    (music / 'linked.podcast.txt').symlink_to(outside / 'ext.podcast.txt')
    (music / 'linked_dir').symlink_to(outside_dir, target_is_directory=True)

    get = MagicMock()
    monkeypatch.setattr(playlistgenerator.requests, 'get', get)

    collector = PlaylistCollector(str(music))
    collector.get_directory_content('.')
    assert [entry['name'] for entry in collector.playlist] == ['sub', 'good.mp3']

    collector.parse('.', recursive=True)
    assert list(collector) == [str(good_track), str(sub_track)]
    get.assert_not_called()


def _make_mpd(monkeypatch, music_root):
    monkeypatch.setattr(components.player, 'get_music_library_path', lambda: str(music_root))
    backend = PlayerMPD.__new__(PlayerMPD)
    backend.mpd_lock = nullcontext()
    backend.mpd_client = SimpleNamespace(clear=Mock(), addid=Mock(), play=Mock())
    backend.music_player_status = {'player_status': {}, 'audio_folder_status': {}}
    backend.current_folder_status = {}
    return backend


@pytest.mark.parametrize(
    ('bad_target', 'expected_exc'),
    [
        ('', ValueError),
        ('http://private.example/stream.mp3', ValueError),
        ('file:///tmp/secret.mp3', ValueError),
        ('ftp://public.example/file.mp3', ValueError),
        ('../outside.mp3', LibraryError),
        ('/tmp/outside.mp3', LibraryError),
        ('~root/secret.mp3', LibraryError),
    ],
)
def test_mpd_play_single_rejects_unsafe_targets_without_clearing(fake_dns, monkeypatch, tmp_path, bad_target, expected_exc):
    music = tmp_path / 'music'
    music.mkdir()
    backend = _make_mpd(monkeypatch, music)

    with pytest.raises(expected_exc):
        backend.play_single(bad_target)

    backend.mpd_client.clear.assert_not_called()
    backend.mpd_client.addid.assert_not_called()
    backend.mpd_client.play.assert_not_called()


def test_mpd_play_single_rejects_escaping_symlink(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    music.mkdir()
    outside = tmp_path / 'outside.mp3'
    outside.touch()
    (music / 'linked.mp3').symlink_to(outside)
    backend = _make_mpd(monkeypatch, music)

    for target in ('linked.mp3', str(outside)):
        with pytest.raises(LibraryError):
            backend.play_single(target)

    backend.mpd_client.clear.assert_not_called()
    backend.mpd_client.addid.assert_not_called()


def test_mpd_play_single_accepts_public_url_and_in_library_file(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    album = music / 'Album'
    album.mkdir(parents=True)
    track = album / 'song.mp3'
    track.touch()
    backend = _make_mpd(monkeypatch, music)

    backend.play_single('https://public.example/stream.mp3')
    backend.mpd_client.clear.assert_called_once()
    backend.mpd_client.addid.assert_called_once_with('https://public.example/stream.mp3')
    backend.mpd_client.play.assert_called_once()

    backend.mpd_client.clear.reset_mock()
    backend.mpd_client.addid.reset_mock()
    backend.mpd_client.play.reset_mock()

    backend.play_single('Album/song.mp3')
    backend.mpd_client.clear.assert_called_once()
    backend.mpd_client.addid.assert_called_once_with('Album/song.mp3')
    backend.mpd_client.play.assert_called_once()


def test_mpd_play_folder_rejects_traversal_and_unsafe_uris_without_clearing(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    album = music / 'Album'
    album.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp3').touch()
    backend = _make_mpd(monkeypatch, music)

    with pytest.raises(LibraryError):
        backend.play_folder('../outside')

    backend.mpd_client.clear.assert_not_called()
    backend.mpd_client.addid.assert_not_called()

    class _UnsafeCollector:
        def __init__(self, base_path):
            pass

        def parse(self, folder, recursive=False):
            pass

        def __iter__(self):
            return iter([
                'http://private.example/stream.mp3',
                'file:///tmp/secret.mp3',
                str(outside / 'secret.mp3'),
                '../outside/secret.mp3',
            ])

    monkeypatch.setattr(playlistgenerator, 'PlaylistCollector', _UnsafeCollector)
    backend.play_folder('Album')

    backend.mpd_client.clear.assert_not_called()
    backend.mpd_client.addid.assert_not_called()
    backend.mpd_client.play.assert_not_called()


def test_mpd_play_folder_accepts_valid_entries_and_skips_bad_ones(fake_dns, monkeypatch, tmp_path):
    music = tmp_path / 'music'
    album = music / 'Album'
    album.mkdir(parents=True)
    track = album / 'song.mp3'
    track.touch()
    outside = tmp_path / 'outside.mp3'
    outside.touch()
    backend = _make_mpd(monkeypatch, music)

    class _MixedCollector:
        def __init__(self, base_path):
            pass

        def parse(self, folder, recursive=False):
            pass

        def __iter__(self):
            return iter([
                'http://private.example/stream.mp3',
                'https://public.example/stream.mp3',
                str(outside),
                str(track),
            ])

    monkeypatch.setattr(playlistgenerator, 'PlaylistCollector', _MixedCollector)
    backend.play_folder('Album')

    backend.mpd_client.clear.assert_called_once()
    assert [call.args for call in backend.mpd_client.addid.call_args_list] == [
        ('https://public.example/stream.mp3',),
        (str(track),),
    ]
    backend.mpd_client.play.assert_called_once()


def test_mpd_replay_methods_do_not_hold_mpd_lock_during_play_folder(monkeypatch, tmp_path):
    import threading

    music = tmp_path / 'music'
    album = music / 'Album'
    album.mkdir(parents=True)
    backend = _make_mpd(monkeypatch, music)
    backend.mpd_lock = threading.Lock()
    backend.music_player_status = {
        'player_status': {'last_played_folder': 'Album'},
        'audio_folder_status': {},
    }
    backend.mpd_status = {'state': 'stop'}

    seen = []

    def _play_folder(folder):
        assert backend.mpd_lock.acquire(blocking=False)
        backend.mpd_lock.release()
        seen.append(folder)

    backend.play_folder = _play_folder
    backend.replay()
    backend.replay_if_stopped()
    backend.mpd_status = {'state': 'play'}
    backend.replay_if_stopped()
    assert seen == ['Album', 'Album']
