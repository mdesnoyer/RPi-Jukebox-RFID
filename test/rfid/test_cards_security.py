import importlib
import sys
from unittest.mock import Mock

import pytest

import jukebox.cfghandler as cfghandler
import jukebox.plugs as plugs


@pytest.fixture
def cards_env(monkeypatch):
    registered = {}
    finalizers = []
    atexit_hooks = []

    def fake_register(obj=None, **kwargs):
        def decorator(target):
            registered[kwargs.get('name') or target.__name__] = target
            return target
        if obj is not None:
            return decorator(obj)
        return decorator

    monkeypatch.setattr(plugs, 'register', fake_register)
    monkeypatch.setattr(plugs, 'finalize', lambda fn: finalizers.append(fn) or fn)
    monkeypatch.setattr(plugs, 'atexit', lambda fn: atexit_hooks.append(fn) or fn)
    monkeypatch.setattr(plugs, 'loaded_as', lambda _name: 'cards')

    module_name = 'components.rfid.cards'
    had_module = module_name in sys.modules
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    module = importlib.import_module(module_name)

    cfg_cards = cfghandler.ConfigHandler('cards')
    cfg_main = cfghandler.ConfigHandler('jukebox')
    publisher = Mock()
    monkeypatch.setattr(module, 'cfg_cards', cfg_cards)
    monkeypatch.setattr(module, 'cfg_main', cfg_main)
    monkeypatch.setattr(module.publishing, 'get_publisher', lambda: publisher)

    try:
        yield module, registered, finalizers, atexit_hooks, cfg_cards, cfg_main, publisher
    finally:
        if not had_module:
            sys.modules.pop(module_name, None)


def test_card_database_io_functions_are_not_registered_for_rpc(cards_env):
    module, registered, finalizers, atexit_hooks, *_ = cards_env

    assert 'load_card_database' not in registered
    assert 'save_card_database' not in registered
    assert {'list_cards', 'delete_card', 'register_card'}.issubset(registered)
    assert module.finalize in finalizers
    assert module.atexit in atexit_hooks


def test_card_database_io_functions_reject_filename_argument(cards_env, tmp_path):
    module, *_ = cards_env
    other_file = str(tmp_path / 'other.yaml')

    with pytest.raises(TypeError):
        module.load_card_database(other_file)
    with pytest.raises(TypeError):
        module.load_card_database(filename=other_file)
    with pytest.raises(TypeError):
        module.save_card_database(other_file)
    with pytest.raises(TypeError):
        module.save_card_database(filename=other_file)


def test_finalize_and_atexit_load_and_save_configured_database(cards_env, tmp_path):
    module, _registered, _finalizers, _atexit_hooks, cfg_cards, cfg_main, publisher = cards_env
    db_file = tmp_path / 'cards.yaml'
    db_file.write_text("'0001':\n  alias: toggle\n", encoding='utf-8')
    cfg_main.config_dict({'rfid': {'card_database': str(db_file)}})

    module.finalize()

    assert cfg_cards.loaded_from == str(db_file)
    assert cfg_cards['0001']['alias'] == 'toggle'
    publisher.send.assert_called_once()
    assert publisher.send.call_args.args[0] == 'cards.database.has_changed'

    with cfg_cards:
        cfg_cards['0002'] = {'alias': 'play_pause'}
    module.atexit(signal_id=15)

    reloaded = cfghandler.ConfigHandler('cards-verify')
    reloaded.load(str(db_file))
    assert reloaded['0001']['alias'] == 'toggle'
    assert reloaded['0002']['alias'] == 'play_pause'


def test_finalize_creates_empty_database_when_missing(cards_env, tmp_path):
    module, _registered, _finalizers, _atexit_hooks, cfg_cards, cfg_main, publisher = cards_env
    db_file = tmp_path / 'missing_cards.yaml'
    cfg_main.config_dict({'rfid': {'card_database': str(db_file)}})

    module.finalize()

    assert db_file.is_file()
    assert dict(cfg_cards.items()) == {}
    publisher.send.assert_called_once()


def test_atexit_skips_write_when_unchanged(cards_env, monkeypatch, tmp_path):
    module, _registered, _finalizers, _atexit_hooks, cfg_cards, cfg_main, _publisher = cards_env
    db_file = tmp_path / 'cards.yaml'
    db_file.write_text("'0001':\n  alias: toggle\n", encoding='utf-8')
    cfg_main.config_dict({'rfid': {'card_database': str(db_file)}})
    module.finalize()

    save_mock = Mock()
    monkeypatch.setattr(cfg_cards, 'save', save_mock)

    module.atexit(signal_id=15)
    save_mock.assert_called_once_with(only_if_changed=True)
