import json
import socket
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import tornado.httpclient
import tornado.testing
import tornado.websocket

from jukebox.api import server as api_server_module
from jukebox.api.server import (
    ApiServer,
    EventBroker,
    default_allowed_hosts,
    extract_host,
    is_allowed_host,
    make_application,
)
from jukebox.library import MusicLibrary


class FakeSpotifyService:
    def status(self):
        return {'enabled': False}


@pytest.mark.parametrize(
    ('header', 'expected'),
    [
        ('localhost', 'localhost'),
        ('LOCALHOST:5556', 'localhost'),
        ('127.0.0.1:5556', '127.0.0.1'),
        ('192.168.1.20', '192.168.1.20'),
        ('[::1]', '::1'),
        ('[::1]:5556', '::1'),
        ('[FE80::1]:80', 'fe80::1'),
        ('Phoniebox.Local:80', 'phoniebox.local'),
        ('phoniebox.local.', 'phoniebox.local'),
        ('localhost.', 'localhost'),
    ],
)
def test_extract_host_accepts_valid_headers(header, expected):
    assert extract_host(header) == expected


@pytest.mark.parametrize(
    'header',
    [
        None,
        123,
        '',
        '   ',
        'foo bar',
        'localhost:abc',
        'localhost:0',
        'localhost:65536',
        'localhost:',
        '::1',
        'a:b:c',
        '[::1',
        '[::1]extra',
        '[::1]:abc',
        '[127.0.0.1]',
        'localhost]',
        'user@localhost',
        'localhost/path',
        'localhost\\path',
        'localhost,rebind.example',
        'localhost?x=1',
        'localhost#frag',
        '.',
        '..',
        '.localhost',
        'localhost..',
        '127.0.0.1.',
    ],
)
def test_extract_host_rejects_malformed_headers(header):
    assert extract_host(header) is None


def test_default_allowed_hosts_includes_local_and_extra(monkeypatch):
    monkeypatch.setattr(socket, 'gethostname', lambda: 'PhonieBox')
    hosts = default_allowed_hosts(['MyBox.Home:8080', 'jukebox', 'bad host'])
    assert hosts == frozenset({'phoniebox', 'phoniebox.local', 'mybox.home', 'jukebox'})


def test_default_allowed_hosts_avoids_duplicate_local_suffix(monkeypatch):
    monkeypatch.setattr(socket, 'gethostname', lambda: 'phoniebox.local')
    assert default_allowed_hosts() == frozenset({'phoniebox.local'})


def test_is_allowed_host_checks_localhost_ips_and_allowlist(monkeypatch):
    monkeypatch.setattr(socket, 'gethostname', lambda: 'phoniebox')
    allowed = [
        'localhost',
        'localhost:5556',
        '127.0.0.1:5556',
        '[::1]:5556',
        '192.168.1.20',
        'phoniebox',
        'phoniebox.local',
        'PhonieBox.LOCAL:80',
    ]
    for header in allowed:
        assert is_allowed_host(header), header

    assert is_allowed_host('MyBox.Home:8080', allowed_hosts=['mybox.home'])

    rejected = [
        None,
        '',
        'rebind.example',
        'rebind.example:80',
        'localhost.evil.example',
        '127.0.0.1.evil.example',
        'foo bar',
        'user@localhost',
        'localhost/path',
        'localhost\\path',
        'localhost,rebind.example',
    ]
    for header in rejected:
        assert not is_allowed_host(header, allowed_hosts=default_allowed_hosts(['mybox.home'])), header


def test_api_server_reads_allowed_hosts_from_config(monkeypatch):
    monkeypatch.setattr(
        api_server_module.cfg,
        'getn',
        lambda *keys, default=None: ['jukebox'] if keys == ('api', 'allowed_hosts') else default,
    )
    server = ApiServer(bind_address='127.0.0.1', port=5556)
    assert server.allowed_hosts == ['jukebox']

    explicit = ApiServer(bind_address='127.0.0.1', port=5556, allowed_hosts=['custom.home'])
    assert explicit.allowed_hosts == ['custom.home']


class HostValidationHandlerTest(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.rpc_calls = []

        def rpc_processor(request):
            self.rpc_calls.append(request)
            return {'result': 'ok'}

        self.broker = EventBroker()
        self.library_directory = tempfile.TemporaryDirectory()
        self.library = MusicLibrary(lambda: self.library_directory.name, lambda: 'u1')
        return make_application(
            self.broker,
            self.executor,
            rpc_processor,
            library=self.library,
            spotify_service=FakeSpotifyService(),
            allowed_hosts=['mybox.home'],
        )

    def tearDown(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.library_directory.cleanup()
        super().tearDown()

    def test_allowed_hosts_succeed(self):
        local_hostname = socket.gethostname().strip().lower().rstrip('.')
        allowed_headers = [
            'localhost',
            'localhost:5556',
            '127.0.0.1:5556',
            '[::1]:5556',
            '192.168.1.20',
            'MyBox.Home:80',
        ]
        if local_hostname:
            allowed_headers.extend([local_hostname, f'{local_hostname}.local'])

        for host in allowed_headers:
            response = self.fetch('/api/v1/health', headers={'Host': host})
            assert response.code == 200, host

    def test_disallowed_host_rejected_on_health(self):
        rejected_hosts = (
            'rebind.example',
            'rebind.example:80',
            'localhost.evil.example',
            '127.0.0.1.evil.example',
            '',
        )
        for host in rejected_hosts:
            response = self.fetch('/api/v1/health', headers={'Host': host})
            assert response.code == 421, host
            assert json.loads(response.body) == {
                'error': {
                    'code': 'invalid_host',
                    'message': 'Host header is not allowed.',
                },
            }

        for host in ('foo bar', 'user@localhost', 'localhost/path'):
            response = self.fetch('/api/v1/health', headers={'Host': host})
            assert response.code in (400, 421), host

    def test_disallowed_host_rejected_on_rpc_without_executing(self):
        response = self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Host': 'rebind.example', 'Content-Type': 'application/json'},
            body=json.dumps({'id': '1'}),
        )
        assert response.code == 421
        assert json.loads(response.body)['error']['code'] == 'invalid_host'
        assert self.rpc_calls == []

    def test_disallowed_host_rejected_on_upload_without_creating_file(self):
        response = self.fetch(
            '/api/v1/library/files?folder=.&name=track.mp3',
            method='PUT',
            headers={'Host': 'rebind.example'},
            body=b'audio data',
        )
        assert response.code == 421
        assert json.loads(response.body)['error']['code'] == 'invalid_host'
        assert list(Path(self.library_directory.name).iterdir()) == []

    def test_disallowed_host_rejected_on_streaming_json_folder_create(self):
        response = self.fetch(
            '/api/v1/library/folders',
            method='POST',
            headers={'Host': 'rebind.example', 'Content-Type': 'application/json'},
            body=json.dumps({'parent': '.', 'name': 'Album'}),
        )
        assert response.code == 421
        assert list(Path(self.library_directory.name).iterdir()) == []

    def test_disallowed_host_rejected_on_spotify_callback(self):
        response = self.fetch(
            '/api/v1/spotify/oauth/callback?code=c&state=s',
            headers={'Host': 'rebind.example'},
        )
        assert response.code == 421

    @tornado.testing.gen_test
    async def test_disallowed_host_rejected_on_websocket_before_upgrade(self):
        request = tornado.httpclient.HTTPRequest(
            self.get_url('/api/v1/events').replace('http:', 'ws:'),
            headers={'Host': 'rebind.example', 'Origin': 'http://rebind.example'},
        )
        with pytest.raises(tornado.httpclient.HTTPClientError) as error:
            await tornado.websocket.websocket_connect(request)

        assert error.value.code == 421
        assert self.broker.clients == set()
