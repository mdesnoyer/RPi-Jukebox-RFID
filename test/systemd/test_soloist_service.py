from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace

import pytest

from components.player.backends.spotify import SpotifyPlayer
from components.player.spotify import SpotifyError, SpotifyService, is_soloist_expired


SERVICES = Path(__file__).parents[2] / 'resources' / 'default-services'


def test_soloist_uses_stored_key_and_waits_for_audio():
    service = ConfigParser(interpolation=None)
    service.read(SERVICES / 'soloist.service')

    unit = service['Unit']
    assert 'pipewire-pulse.service' in unit['Requires'].split()
    assert 'pipewire-pulse.service' in unit['After'].split()

    command = service['Service']['ExecStart']
    assert '--device-name "%%SPOTIFY_DEVICE_NAME%%"' in command
    assert '--data-dir %h/.local/share/soloist' in command
    assert '--initial-volume 100' in command
    assert unit['ConditionPathExists'] == '%h/.local/share/soloist/credentials/api_key'
    assert '--api-key' not in command
    assert service['Service']['RestartPreventExitStatus'] == '10'
    assert service['Service']['UMask'] == '0077'


def test_spotify_dropin_only_adds_optional_jukebox_dependency():
    dropin = ConfigParser(interpolation=None)
    dropin.read(SERVICES / 'jukebox-spotify.conf')

    unit = dropin['Unit']
    assert unit['Wants'] == 'soloist.service'
    assert unit['After'] == 'soloist.service'


def test_is_soloist_expired_detects_exit_status_10_and_handles_missing_systemd(monkeypatch, tmp_path):
    monkeypatch.delenv('XDG_RUNTIME_DIR', raising=False)
    assert is_soloist_expired() is False

    systemd_dir = tmp_path / 'systemd'
    systemd_dir.mkdir()
    (systemd_dir / 'private').write_text('')
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))

    monkeypatch.setattr(
        'components.player.spotify.subprocess.run',
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout='ActiveState=failed\nExecMainStatus=10\n',
        ),
    )
    assert is_soloist_expired() is True

    monkeypatch.setattr(
        'components.player.spotify.subprocess.run',
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout='ActiveState=active\nExecMainStatus=0\n',
        ),
    )
    assert is_soloist_expired() is False


def test_spotify_service_and_player_report_expired_soloist():
    oauth = SimpleNamespace(
        connected=True,
        status=lambda: {'configured': True, 'connected': True, 'redirect_uri': None},
    )
    service = SpotifyService(
        oauth,
        SimpleNamespace(get=lambda *args, **kwargs: {'devices': []}),
        SimpleNamespace(),
        SimpleNamespace(),
        'Phoniebox',
        receiver_expired_check=lambda: True,
    )
    service.enabled = True
    assert service.status()['receiver_expired'] is True

    player = SpotifyPlayer(service, poll_interval=3600.0)
    try:
        with pytest.raises(SpotifyError) as error:
            player._ensure_device()
    finally:
        player.exit()
    assert error.value.code == 'soloist_expired'
    assert 'install_soloist.sh' in str(error.value)


def test_spotify_status_and_complete_do_not_block_tornado_ioloop():
    import asyncio
    import json
    import threading
    import time
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    from jukebox.api.server import EventBroker, make_application

    entered = threading.Event()
    release = threading.Event()

    def slow_check():
        entered.set()
        release.wait(2.0)
        return True

    oauth = SimpleNamespace(
        status=lambda: {'configured': True, 'connected': True, 'redirect_uri': None},
        complete_from_redirect=lambda url: None,
    )
    service = SpotifyService(
        oauth,
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        'Phoniebox',
        receiver_expired_check=slow_check,
    )
    service.enabled = True

    ready = threading.Event()
    box = {}

    def run_server():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        executor = ThreadPoolExecutor(max_workers=2)
        app = make_application(EventBroker(), executor, spotify_service=service)
        server = app.listen(0, address='127.0.0.1')
        box.update(
            loop=loop,
            server=server,
            executor=executor,
            port=next(iter(server._sockets.values())).getsockname()[1],
        )
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    assert ready.wait(2.0)
    try:
        base = f"http://127.0.0.1:{box['port']}"
        for make_req in (
            lambda: urllib.request.urlopen(f'{base}/api/v1/spotify', timeout=3).read(),
            lambda: urllib.request.urlopen(
                urllib.request.Request(
                    f'{base}/api/v1/spotify/oauth/complete',
                    data=json.dumps({'redirect_url': 'http://127.0.0.1/cb?code=1&state=2'}).encode(),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                ),
                timeout=3,
            ).read(),
        ):
            service._receiver_checked_at = None
            entered.clear()
            release.clear()
            req_thread = threading.Thread(target=make_req, daemon=True)
            req_thread.start()
            assert entered.wait(2.0)
            try:
                started = time.monotonic()
                urllib.request.urlopen(f'{base}/api/v1/health', timeout=2).read()
                elapsed = time.monotonic() - started
            finally:
                release.set()
                req_thread.join(2.0)
            assert elapsed < 0.25, f'health endpoint stalled for {elapsed:.3f}s'
    finally:
        box['loop'].call_soon_threadsafe(lambda: (box['server'].stop(), box['loop'].stop()))
        thread.join(2.0)
        box['executor'].shutdown(wait=False)
