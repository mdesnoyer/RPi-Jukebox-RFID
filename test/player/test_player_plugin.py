import importlib
import sys
from unittest.mock import Mock, sentinel

import jukebox.plugs as plugs


def test_compatibility_player_entrypoint_configures_optional_backends(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.playermpd', None)
    module = importlib.import_module('components.playermpd')
    initialize_mpd = Mock(return_value=sentinel.coordinator)
    configure_spotify = Mock()
    monkeypatch.setattr(module, 'initialize_mpd_player', initialize_mpd)
    monkeypatch.setattr(module, 'configure_spotify', configure_spotify)

    module.initialize()

    initialize_mpd.assert_called_once_with('components.playermpd')
    configure_spotify.assert_called_once_with(sentinel.coordinator)


def test_mpd_initialization_failure_still_configures_spotify(monkeypatch):
    monkeypatch.setattr(plugs, 'ALLOW_DIRECT_IMPORTS', True)
    sys.modules.pop('components.player.plugin', None)
    module = importlib.import_module('components.player.plugin')
    registered = []
    configure_spotify = Mock()
    monkeypatch.setattr(module, 'initialize_mpd_player', Mock(side_effect=RuntimeError('mpd down')))
    monkeypatch.setattr(module, 'configure_spotify', configure_spotify)
    monkeypatch.setattr(plugs, 'loaded_as', lambda name: 'player')
    monkeypatch.setattr(plugs, 'register', lambda obj, **kwargs: registered.append((obj, kwargs)))

    module.initialize()

    assert module.player_ctrl is not None
    assert len(registered) == 1
    assert registered[0][0] is module.player_ctrl
    assert registered[0][1]['replace'] is True
    configure_spotify.assert_called_once_with(module.player_ctrl)
