import importlib
import sys
from unittest.mock import Mock

import pytest

import jukebox.cfghandler as cfghandler
import jukebox.plugs as plugs


@pytest.fixture
def misc_env(monkeypatch):
    registered = {}

    def fake_register(obj=None, **kwargs):
        def decorator(target):
            registered[kwargs.get('name') or target.__name__] = target
            return target
        if obj is not None:
            return decorator(obj)
        return decorator

    monkeypatch.setattr(plugs, 'register', fake_register)

    module_name = 'components.misc'
    had_module = module_name in sys.modules
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    module = importlib.import_module(module_name)

    cfg = cfghandler.ConfigHandler('jukebox')
    cfg.config_dict({'webapp': {'show_covers': True, 'coverart_cache_path': '/initial/cache'}})
    monkeypatch.setattr(module, 'cfg', cfg)

    try:
        yield module, cfg, registered
    finally:
        if not had_module:
            sys.modules.pop(module_name, None)


def test_set_app_settings_updates_allowed_setting(misc_env):
    misc, cfg, registered = misc_env

    assert misc.ALLOWED_APP_SETTINGS == {'show_covers': bool}
    assert 'set_app_settings' in registered

    misc.set_app_settings({'show_covers': False})
    assert cfg.getn('webapp', 'show_covers') is False
    assert misc.get_app_settings() == {'show_covers': False}

    misc.set_app_settings({'show_covers': True})
    assert cfg.getn('webapp', 'show_covers') is True


@pytest.mark.parametrize('payload', [None, {}])
def test_set_app_settings_empty_or_none_is_noop(misc_env, monkeypatch, payload):
    misc, cfg, _registered = misc_env
    setn_spy = Mock(wraps=cfg.setn)
    monkeypatch.setattr(cfg, 'setn', setn_spy)

    misc.set_app_settings(payload)

    setn_spy.assert_not_called()
    assert cfg.getn('webapp', 'show_covers') is True


def test_set_app_settings_default_argument_is_noop(misc_env, monkeypatch):
    misc, cfg, _registered = misc_env
    setn_spy = Mock(wraps=cfg.setn)
    monkeypatch.setattr(cfg, 'setn', setn_spy)

    misc.set_app_settings()

    setn_spy.assert_not_called()


@pytest.mark.parametrize('invalid_settings', [[], 'show_covers', 123, True, ('show_covers', False)])
def test_set_app_settings_rejects_non_dict(misc_env, invalid_settings):
    misc, cfg, _registered = misc_env

    with pytest.raises(ValueError):
        misc.set_app_settings(invalid_settings)

    assert cfg.getn('webapp', 'show_covers') is True
    assert cfg.getn('webapp', 'coverart_cache_path') == '/initial/cache'


@pytest.mark.parametrize(
    'payload',
    [
        {'coverart_cache_path': '/tmp/x'},
        {'unknown_setting': True},
        {'show_covers': False, 'coverart_cache_path': '/tmp/x'},
        {'show_covers': False, 'unknown_setting': True},
    ],
)
def test_set_app_settings_rejects_disallowed_keys_without_mutating_cfg(misc_env, payload):
    misc, cfg, _registered = misc_env

    with pytest.raises(ValueError):
        misc.set_app_settings(payload)

    assert cfg.getn('webapp', 'show_covers') is True
    assert cfg.getn('webapp', 'coverart_cache_path') == '/initial/cache'
    assert 'unknown_setting' not in cfg['webapp']


@pytest.mark.parametrize('bad_value', [1, 0, 'true', 'false', None, []])
def test_set_app_settings_rejects_non_bool_show_covers(misc_env, bad_value):
    misc, cfg, _registered = misc_env

    with pytest.raises(ValueError):
        misc.set_app_settings({'show_covers': bad_value})

    assert cfg.getn('webapp', 'show_covers') is True
