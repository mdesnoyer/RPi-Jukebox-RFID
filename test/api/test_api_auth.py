import asyncio
import base64
import http.server
import importlib.util
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest
import tornado.httpclient
import tornado.testing
import tornado.websocket

import misc.loggingext
from jukebox.api import auth as api_auth
from jukebox.api.auth import (
    DEFAULT_TOKEN_FILE,
    is_authorized,
    load_local_api_token,
    load_or_create_api_token,
    resolve_token_path,
)
from jukebox.api.server import ApiServer, EventBroker, make_application
from jukebox.library import MusicLibrary
from jukebox.rpc.client import RpcClient

ROOT = Path(__file__).parents[2]
EXPECTED_CHALLENGE = 'Basic realm="Phoniebox", charset="UTF-8"'
COMPILER = shutil.which('gcc') or shutil.which('cc')


class FakeSpotifyOAuth:
    def authorization_url(self):
        return 'https://accounts.spotify.test/authorize'

    def complete(self, code, state):
        self.last = (code, state)


class FakeSpotifyService:
    def __init__(self):
        self.oauth = FakeSpotifyOAuth()

    def status(self):
        return {'enabled': True, 'connected': False}


def _basic(user, password):
    encoded = base64.b64encode(f'{user}:{password}'.encode('utf-8')).decode('ascii')
    return f'Basic {encoded}'


def test_resolve_token_path_resolves_relative_to_src_jukebox():
    assert resolve_token_path(DEFAULT_TOKEN_FILE) == (ROOT / 'shared' / 'settings' / 'api_token').resolve()


def test_load_or_create_api_token_creates_0600_reuses_and_never_logs(tmp_path, caplog):
    token_path = tmp_path / 'nested' / 'api_token'
    with caplog.at_level(logging.DEBUG, logger='jb.api.auth'):
        created = load_or_create_api_token(token_path)

    assert len(created) >= 32
    assert token_path.is_file()
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert created not in caplog.text
    assert str(token_path) in caplog.text

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger='jb.api.auth'):
        reused = load_or_create_api_token(token_path)
    assert reused == created
    assert created not in caplog.text


def test_load_or_create_api_token_rejects_multiline_token(tmp_path):
    token_path = tmp_path / 'api_token'
    token_path.write_text('line1\nline2\n', encoding='utf-8')
    with pytest.raises(ValueError, match='single-line'):
        load_or_create_api_token(token_path)


def test_load_local_api_token_loopback_remote_and_env_override(tmp_path, monkeypatch):
    token_path = tmp_path / 'api_token'
    token_path.write_text('file-secret-token\n', encoding='utf-8')
    monkeypatch.delenv('JUKEBOX_API_TOKEN', raising=False)

    assert load_local_api_token(token_file=token_path) == 'file-secret-token'
    assert load_local_api_token('http://localhost:5556/api/v1/rpc', token_path) == 'file-secret-token'
    assert load_local_api_token('http://127.0.0.1:5556/api/v1/rpc', token_path) == 'file-secret-token'
    assert load_local_api_token('ws://[::1]:5556/api/v1/events', token_path) == 'file-secret-token'
    assert load_local_api_token('http://phoniebox.local:5556/api/v1/rpc', token_path) is None
    assert load_local_api_token('http://192.168.1.20:5556/api/v1/rpc', token_path) is None
    assert load_local_api_token(token_file=tmp_path / 'missing') is None

    monkeypatch.setenv('JUKEBOX_API_TOKEN', '   ')
    assert load_local_api_token('http://localhost:5556/api/v1/rpc', token_path) == 'file-secret-token'

    monkeypatch.setenv('JUKEBOX_API_TOKEN', '  env-secret-token  ')
    assert load_local_api_token('http://192.168.1.20:5556/api/v1/rpc', token_path) == 'env-secret-token'


def test_is_authorized_accepts_and_rejects_headers():
    secret = 'test-secret-123'
    assert is_authorized(None, None)
    assert is_authorized(None, '')
    assert is_authorized(f'Bearer {secret}', secret)
    assert is_authorized(f'bearer {secret}', secret)
    assert is_authorized(_basic('phoniebox', secret), secret)
    assert is_authorized(_basic('', secret), secret)
    assert is_authorized(_basic(secret, ''), secret)

    for bad in (
        None,
        123,
        '',
        'Bearer',
        'Bearer wrong',
        f'Digest {secret}',
        _basic('phoniebox', 'wrong'),
        _basic(secret, 'extra'),
        'Basic not-valid-base64!!!',
        'Basic ' + base64.b64encode(b'no-colon').decode('ascii'),
        'Basic ' + base64.b64encode(b'\xff\xfe').decode('ascii'),
        'Bearer caf\u00e9',
        _basic('phoniebox', 'caf\u00e9'),
        _basic('caf\u00e9', ''),
    ):
        assert not is_authorized(bad, secret), bad

    assert is_authorized('Bearer caf\u00e9', 'caf\u00e9')
    assert is_authorized(_basic('phoniebox', 'caf\u00e9'), 'caf\u00e9')


def test_token_files_strip_surrounding_whitespace_consistently(tmp_path, monkeypatch):
    token_path = tmp_path / 'api_token'
    token_path.write_text('  spaced-token  \n', encoding='utf-8')
    monkeypatch.delenv('JUKEBOX_API_TOKEN', raising=False)

    assert load_or_create_api_token(token_path) == 'spaced-token'
    assert load_local_api_token('http://localhost:5556/api/v1/rpc', token_path) == 'spaced-token'


def test_api_server_creates_token_file_and_respects_auth_enabled(tmp_path):
    token_path = tmp_path / 'api_token'
    server = ApiServer(bind_address='127.0.0.1', port=0, token_file=token_path)
    assert token_path.is_file()
    assert server.auth_token == token_path.read_text(encoding='utf-8').strip()

    disabled_path = tmp_path / 'unused_token'
    disabled = ApiServer(bind_address='127.0.0.1', port=0, auth_enabled=False, token_file=disabled_path)
    assert disabled.auth_token is None
    assert not disabled_path.exists()

    explicit_path = tmp_path / 'explicit_unused'
    explicit = ApiServer(bind_address='127.0.0.1', port=0, auth_token='custom', token_file=explicit_path)
    assert explicit.auth_token == 'custom'
    assert not explicit_path.exists()

    with pytest.raises(ValueError, match='non-empty'):
        ApiServer(bind_address='127.0.0.1', port=0, auth_token='', token_file=explicit_path)
    with pytest.raises(ValueError, match='non-empty'):
        ApiServer(bind_address='127.0.0.1', port=0, auth_token='   ', token_file=explicit_path)

    explicit_disabled = ApiServer(
        bind_address='127.0.0.1', port=0, auth_enabled=False, auth_token='', token_file=explicit_path,
    )
    assert explicit_disabled.auth_token is None


class ApiAuthHandlerTest(tornado.testing.AsyncHTTPTestCase):
    TOKEN = 'test-api-token-value'

    def get_app(self):
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.rpc_calls = []

        def rpc_processor(request):
            self.rpc_calls.append(request)
            return {'result': 'ok', 'id': request.get('id')}

        self.broker = EventBroker()
        self.library_directory = tempfile.TemporaryDirectory()
        self.library = MusicLibrary(lambda: self.library_directory.name, lambda: 'u1')
        self.spotify_service = FakeSpotifyService()
        return make_application(
            self.broker,
            self.executor,
            rpc_processor,
            library=self.library,
            spotify_service=self.spotify_service,
            auth_token=self.TOKEN,
        )

    def tearDown(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.library_directory.cleanup()
        super().tearDown()

    def _assert_unauthorized(self, response):
        assert response.code == 401
        assert response.headers.get('WWW-Authenticate') == EXPECTED_CHALLENGE
        assert json.loads(response.body) == {
            'error': {
                'code': 'unauthorized',
                'message': 'Authentication required.',
            },
        }

    def test_health_and_spotify_callback_stay_public(self):
        health = self.fetch('/api/v1/health')
        assert health.code == 200
        assert json.loads(health.body) == {'status': 'ok'}

        callback = self.fetch('/api/v1/spotify/oauth/callback?code=c&state=s')
        assert callback.code == 200
        assert self.spotify_service.oauth.last == ('c', 's')

    def test_protected_http_routes_reject_unauthenticated_requests(self):
        self._assert_unauthorized(self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'id': '1'}),
        ))
        assert self.rpc_calls == []

        self._assert_unauthorized(self.fetch('/api/v1/library/entries?folder=.'))

        self._assert_unauthorized(self.fetch(
            '/api/v1/library/files?folder=.&name=track.mp3',
            method='PUT',
            body=b'audio',
        ))
        assert list(Path(self.library_directory.name).iterdir()) == []

        self._assert_unauthorized(self.fetch('/api/v1/spotify'))

    @tornado.testing.gen_test
    async def test_websocket_requires_auth_before_open(self):
        ws_url = self.get_url('/api/v1/events').replace('http:', 'ws:')
        with pytest.raises(tornado.httpclient.HTTPClientError) as error:
            await tornado.websocket.websocket_connect(ws_url)
        assert error.value.code == 401
        assert error.value.response.headers.get('WWW-Authenticate') == EXPECTED_CHALLENGE
        assert self.broker.clients == set()

        authed = tornado.httpclient.HTTPRequest(
            ws_url,
            headers={'Authorization': f'Bearer {self.TOKEN}'},
        )
        connection = await tornado.websocket.websocket_connect(authed)
        connection.close()

    def test_valid_bearer_and_basic_auth_succeed_and_invalid_fails(self):
        for header in (
            f'Bearer {self.TOKEN}',
            _basic('phoniebox', self.TOKEN),
            _basic(self.TOKEN, ''),
        ):
            response = self.fetch(
                '/api/v1/rpc',
                method='POST',
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': header,
                },
                body=json.dumps({'id': '1'}),
            )
            assert response.code == 200, header

        for bad_header in ('Bearer wrong', _basic('phoniebox', 'wrong'), 'Basic !!!'):
            response = self.fetch(
                '/api/v1/rpc',
                method='POST',
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': bad_header,
                },
                body=json.dumps({'id': '1'}),
            )
            self._assert_unauthorized(response)

    def test_non_ascii_auth_header_returns_401_and_post_routes_require_json(self):
        non_ascii_basic = _basic('phoniebox', 'caf\u00e9')
        self._assert_unauthorized(self.fetch(
            '/api/v1/rpc',
            method='POST',
            headers={'Content-Type': 'application/json', 'Authorization': non_ascii_basic},
            body=json.dumps({'id': '1'}),
        ))

        auth_headers = {'Authorization': f'Bearer {self.TOKEN}'}
        for route in ('/api/v1/library/refresh', '/api/v1/spotify/oauth/start'):
            rejected = self.fetch(
                route,
                method='POST',
                headers={**auth_headers, 'Content-Type': 'text/plain'},
                body=b'',
            )
            assert rejected.code == 400, route
            assert json.loads(rejected.body)['error']['code'] == 'invalid_content_type'

            accepted = self.fetch(
                route,
                method='POST',
                headers={**auth_headers, 'Content-Type': 'application/json'},
                body=b'',
            )
            assert accepted.code == 200, route


def test_rpc_client_and_sniffer_use_token(tmp_path, monkeypatch):
    token_path = tmp_path / 'api_token'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]

    server = ApiServer(bind_address='127.0.0.1', port=port, token_file=token_path)
    server.start_and_wait()
    try:
        url = f'http://127.0.0.1:{port}/api/v1/rpc'
        monkeypatch.delenv('JUKEBOX_API_TOKEN', raising=False)
        monkeypatch.setattr(api_auth, 'resolve_token_path', lambda _=DEFAULT_TOKEN_FILE: token_path)

        unauth_client = RpcClient(url, auth_token='')
        with pytest.raises(Exception, match='Authentication required'):
            unauth_client.enque('core', 'version')

        for client in (RpcClient(url), RpcClient(url, auth_token=server.auth_token)):
            try:
                client.enque('nonexistent_pkg', 'nonexistent_plugin')
            except Exception as error:
                assert 'Authentication required' not in str(error)

        monkeypatch.setenv('JUKEBOX_API_TOKEN', server.auth_token)
        assert RpcClient('http://192.168.1.20:5556/api/v1/rpc')._auth_token == server.auth_token
        monkeypatch.delenv('JUKEBOX_API_TOKEN', raising=False)
        assert RpcClient('http://192.168.1.20:5556/api/v1/rpc')._auth_token is None

        spec = importlib.util.spec_from_file_location(
            'run_publicity_sniffer_auth_test',
            ROOT / 'src' / 'jukebox' / 'run_publicity_sniffer.py',
        )
        sniffer = importlib.util.module_from_spec(spec)
        with mock.patch.object(
            misc.loggingext,
            'configure_default',
            return_value=logging.getLogger('sniffer.auth.test'),
        ):
            spec.loader.exec_module(sniffer)

        ws_url = f'ws://127.0.0.1:{port}/api/v1/events'
        with pytest.raises(tornado.httpclient.HTTPClientError) as error:
            asyncio.run(sniffer.sniff(ws_url, [''], auth_token=''))
        assert error.value.code == 401
    finally:
        server.terminate()


def test_pbc_sends_bearer_token_and_rejects_crlf(tmp_path):
    if COMPILER is None:
        pytest.skip('a C compiler is required')
    executable = tmp_path / 'pbc'
    subprocess.run(
        [COMPILER, str(ROOT / 'src' / 'cli_client' / 'pbc.c'), '-o', str(executable), '-Wall', '-Werror'],
        check=True,
        capture_output=True,
        text=True,
    )

    received_auth = []
    connections = []

    class TrackingServer(http.server.HTTPServer):
        def get_request(self):
            connections.append(True)
            return super().get_request()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            self.rfile.read(length)
            received_auth.append(self.headers.get('Authorization'))
            body = b'{"result": "ok", "id": 123}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = TrackingServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        port = server.server_address[1]
        base_cmd = [
            str(executable),
            '-a',
            f'http://127.0.0.1:{port}/api/v1/rpc',
            '-p',
            'player',
            '-o',
            'ctrl',
            '-m',
            'status',
        ]
        env_clean = {k: v for k, v in os.environ.items() if k != 'JUKEBOX_API_TOKEN'}
        subprocess.run(
            base_cmd,
            env={**env_clean, 'JUKEBOX_API_TOKEN': 'cli-token-42'},
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert received_auth == ['Bearer cli-token-42']

        received_auth.clear()
        connections.clear()
        for bad_token in ('abc\r\nX-Injected: 1', 'abc\ndef', 'abc\rdef'):
            result = subprocess.run(
                base_cmd,
                env={**env_clean, 'JUKEBOX_API_TOKEN': bad_token},
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert result.returncode != 0
            assert 'JUKEBOX_API_TOKEN' in result.stderr
            assert received_auth == []
            assert connections == []

        help_result = subprocess.run([str(executable), '-h'], capture_output=True, text=True, timeout=5)
        assert 'JUKEBOX_API_TOKEN' in help_result.stderr

        fake_root = tmp_path / 'repo'
        cli_dir = fake_root / 'src' / 'cli_client'
        cli_dir.mkdir(parents=True)
        local_bin = cli_dir / 'pbc'
        shutil.copy2(executable, local_bin)
        token_dir = fake_root / 'shared' / 'settings'
        token_dir.mkdir(parents=True)
        (token_dir / 'api_token').write_text('  loopback-file-token  \n', encoding='utf-8')
        received_auth.clear()
        subprocess.run(
            [str(local_bin), *base_cmd[1:]],
            env=env_clean,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert received_auth == ['Bearer loopback-file-token']

        # Non-loopback hostname (even if DNS resolves to loopback) does not get the local token file
        received_auth.clear()
        subprocess.run(
            [str(local_bin), '-a', f'http://127.0.0.2:{port}/api/v1/rpc', *base_cmd[3:]],
            env=env_clean,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert received_auth in ([], [None])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_installer_generates_api_token_and_prints_console_only(tmp_path):
    settings_dir = tmp_path / 'settings'
    settings_dir.mkdir()
    log_file = tmp_path / 'install.log'
    core_routine = ROOT / 'installation' / 'routines' / 'setup_jukebox_core.sh'
    finish_script = ROOT / 'installation' / 'includes' / '05_finish.sh'
    script = f'''
set -e
INSTALLATION_PATH="{ROOT}"
SETTINGS_PATH="{settings_dir}"
SYSTEMD_USR_PATH="{tmp_path}"
ENABLE_AUTOHOTSPOT=false
ANSWER_FILE="yes"
CURRENT_IP_ADDRESS="127.0.0.1"
FIN_MESSAGE=""
log() {{ printf '%s\\n' "$1" >> "{log_file}"; }}
print_c() {{ printf 'CONSOLE:%s\\n' "$1"; }}
print_lc() {{ printf 'CONSOLE:%s\\n' "$1"; log "$1"; }}
exit_on_error() {{ printf 'ERROR:%s\\n' "$1" >&2; exit 1; }}
hostname() {{ printf 'phoniebox\\n'; }}
source "{core_routine}"
source "{finish_script}"
_jukebox_core_install_settings
finish
'''
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr

    token_file = settings_dir / 'api_token'
    assert token_file.is_file()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    token = token_file.read_text(encoding='utf-8').strip()
    assert len(token) >= 32
    assert token in result.stdout
    assert str(token_file) in result.stdout
    assert token not in log_file.read_text(encoding='utf-8')

    # Re-running does not overwrite an existing token or print it again
    rerun = subprocess.run(
        ['bash', '-c', script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert token_file.read_text(encoding='utf-8').strip() == token
    assert token not in rerun.stdout

    # Stale GENERATED_API_TOKEN in the environment is cleared when api_token already exists
    stale = subprocess.run(
        ['bash', '-c', script],
        env={**os.environ, 'GENERATED_API_TOKEN': 'stale-leaked-token'},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert stale.returncode == 0, stale.stdout + stale.stderr
    assert 'stale-leaked-token' not in stale.stdout

    # Kiosk mode appends a clear authentication note
    kiosk = subprocess.run(
        ['bash', '-c', 'ENABLE_KIOSK_MODE=true\n' + script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert kiosk.returncode == 0, kiosk.stdout + kiosk.stderr
    assert 'kiosk' in kiosk.stdout.lower()
    assert 'auth_enabled' in kiosk.stdout

    # Dangling symlink at api_token is rejected without creating its target
    symlink_target = tmp_path / 'outside_token'
    token_file.unlink()
    token_file.symlink_to(symlink_target)
    bad_link = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=15)
    assert bad_link.returncode == 1
    assert not symlink_target.exists()

    # Empty python3 token output fails instead of writing an empty api_token
    token_file.unlink()
    empty_gen = subprocess.run(
        ['bash', '-c', 'python3() { :; }\nexport -f python3\n' + script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert empty_gen.returncode == 1
    assert not token_file.exists()


def test_rpc_client_import_stays_stdlib_only():
    import sys

    code = (
        'import sys\n'
        'sys.modules["tornado"] = None\n'
        'sys.modules["ruamel"] = None\n'
        'sys.modules["ruamel.yaml"] = None\n'
        'from jukebox.rpc.client import RpcClient\n'
        'assert RpcClient is not None\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        env={**os.environ, 'PYTHONPATH': str(ROOT / 'src' / 'jukebox')},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
