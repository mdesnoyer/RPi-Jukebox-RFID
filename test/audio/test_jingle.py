import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import jukebox.plugs as plugin


def _load_jingle_module():
    names = ('initialize', 'register', 'finalize', 'atexit')
    saved = {name: getattr(plugin, name) for name in names}
    try:
        for name in names:
            setattr(plugin, name, lambda func: func)
        path = Path(__file__).parents[2] / 'src/jukebox/components/jingle/__init__.py'
        spec = importlib.util.spec_from_file_location('jingle_under_test', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            setattr(plugin, name, original)


jingle = _load_jingle_module()


@pytest.mark.parametrize(('muted', 'current_volume'), [(True, 0), (1, 50), (False, 0)])
def test_jingle_play_skips_when_muted_or_zero_volume(monkeypatch, muted, current_volume):
    calls = []
    player = MagicMock()
    factory = MagicMock()
    factory.auto.return_value = player

    def fake_call(package, plugin_name, method, args=()):
        calls.append((package, plugin_name, method, tuple(args)))
        if method == 'get_mute':
            return muted
        if method == 'get_volume':
            return current_volume
        return None

    monkeypatch.setattr(jingle, 'factory', factory, raising=False)
    monkeypatch.setattr(jingle.cfg, 'getn', lambda *keys, default=None: 30)
    monkeypatch.setattr(jingle.plugin, 'call_ignore_errors', fake_call)

    jingle.play('shutdownsound.wav')

    player.play.assert_not_called()
    assert not any(method == 'set_volume' for _, _, method, _ in calls)


def test_jingle_play_sets_and_restores_volume_when_audible(monkeypatch):
    calls = []
    player = MagicMock()
    factory = MagicMock()
    factory.auto.return_value = player

    def fake_call(package, plugin_name, method, args=()):
        calls.append((method, tuple(args)))
        if method == 'get_mute':
            return 0
        if method == 'get_volume':
            return 55
        return None

    monkeypatch.setattr(jingle, 'factory', factory, raising=False)
    monkeypatch.setattr(jingle.cfg, 'getn', lambda *keys, default=None: 30)
    monkeypatch.setattr(jingle.plugin, 'call_ignore_errors', fake_call)

    jingle.play('startupsound.wav')

    player.play.assert_called_once_with('startupsound.wav')
    set_calls = [args for method, args in calls if method == 'set_volume']
    assert set_calls == [(30,), (55,)]
