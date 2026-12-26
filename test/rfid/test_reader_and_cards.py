import importlib.util
import threading
from pathlib import Path
from unittest.mock import MagicMock

import jukebox.cfghandler as cfghandler
import jukebox.plugs as plugin


def _load_plugin_module(module_name, rel_path):
    names = ('register', 'initialize', 'finalize', 'atexit')
    saved = {name: getattr(plugin, name) for name in names}
    try:
        for name in names:
            setattr(plugin, name, lambda func: func)
        path = Path(__file__).parents[2] / rel_path
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            setattr(plugin, name, original)


cards_mod = _load_plugin_module('rfid_cards_under_test', 'src/jukebox/components/rfid/cards/__init__.py')
reader_mod = _load_plugin_module('rfid_reader_under_test', 'src/jukebox/components/rfid/reader/__init__.py')


def test_register_card_saves_kwargs_not_args(monkeypatch):
    cfg_cards = cfghandler.ConfigHandler('test_register_card')
    cfg_cards.config_dict({})
    monkeypatch.setattr(cards_mod, 'cfg_cards', cfg_cards)
    monkeypatch.setattr(cards_mod.plugs, 'loaded_as', lambda name: 'cards')
    monkeypatch.setattr(cards_mod.publishing, 'get_publisher', lambda: MagicMock())

    cards_mod.register_card(
        'card-1',
        'play_album',
        args=['Artist'],
        kwargs={'album': 'Stories', 'provider': 'spotify'},
        auto_save=False,
    )

    assert cfg_cards['card-1']['args'] == ['Artist']
    assert cfg_cards['card-1']['kwargs'] == {'album': 'Stories', 'provider': 'spotify'}


def test_reader_checks_decoded_card_action_for_ignore_card_removal(monkeypatch):
    cfg_cards = cfghandler.ConfigHandler('test_reader_cards')
    cfg_cards.config_dict({'cmd-card': {'alias': 'next_song'}})
    monkeypatch.setattr(reader_mod, 'cfg_cards', cfg_cards)
    monkeypatch.setattr(reader_mod.publishing, 'get_publisher', lambda: MagicMock())
    monkeypatch.setattr(reader_mod.plugs, 'call_ignore_errors', MagicMock())

    class FakeReader:
        def __enter__(self):
            return iter(['cmd-card'])

        def __exit__(self, *args):
            return False

    runner = reader_mod.ReaderRunner.__new__(reader_mod.ReaderRunner)
    runner._logger = MagicMock()
    runner._reader_cfg_key = 'read_00'
    runner._reader_module = MagicMock(ReaderClass=lambda key: FakeReader())
    runner._cfg_same_id_delay = 1.0
    runner._cfg_log_ignored_cards = False
    runner._cancel = threading.Event()
    runner.topic = 'rfid.card_id'
    trigger = MagicMock()
    runner._timer_thread = MagicMock(trigger=trigger, ident=1)
    # Stop after the first iteration by setting cancel inside wait().
    runner._cancel.wait = lambda timeout=None: runner._cancel.set()

    runner.run()

    # next_song alias sets ignore_card_removal_action=True; removal timer must not be armed.
    trigger.set.assert_not_called()
