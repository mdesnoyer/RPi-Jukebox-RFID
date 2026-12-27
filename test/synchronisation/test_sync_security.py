import importlib
import sys
from unittest.mock import MagicMock

import pytest

import jukebox.plugs as plugin
from components.player.playcontentcallback import PlayCardState
from jukebox.library import LibraryError


def _passthrough_decorator(obj=None, **ignored_kwargs):
    if obj is None:
        return lambda decorated: decorated
    return obj


@pytest.fixture
def rfidcards(monkeypatch):
    monkeypatch.setattr(plugin, 'register', _passthrough_decorator)
    monkeypatch.setattr(plugin, 'initialize', _passthrough_decorator)
    monkeypatch.setattr(plugin, 'finalize', _passthrough_decorator)
    monkeypatch.setattr(plugin, 'atexit', _passthrough_decorator)
    monkeypatch.setattr(plugin, 'tag', _passthrough_decorator)

    sys.modules.pop('components.synchronisation.rfidcards', None)
    module = importlib.import_module('components.synchronisation.rfidcards')
    yield module
    sys.modules.pop('components.synchronisation.rfidcards', None)


def _make_controller(rfidcards, monkeypatch, tmp_path, *, ssh=True):
    music_root = tmp_path / 'music'
    music_root.mkdir()
    remote_root = tmp_path / 'remote'
    (remote_root / 'audiofolders').mkdir(parents=True)

    controller = rfidcards.SyncRfidcards.__new__(rfidcards.SyncRfidcards)
    controller._sync_enabled = True
    controller._sync_on_rfid_scan_enabled = True
    controller._sync_is_mode_ssh = ssh
    controller._sync_remote_path = str(remote_root)
    controller._is_server_reachable = MagicMock(return_value=True)
    controller._is_dir_remote = MagicMock(return_value=True)
    controller._sync_paths = MagicMock(return_value=True)

    monkeypatch.setattr(rfidcards.components.player, 'get_music_library_path', lambda: str(music_root))
    monkeypatch.setattr(rfidcards.plugs, 'call_ignore_errors', MagicMock())
    return controller, music_root, remote_root


@pytest.mark.parametrize(
    ('folder', 'expected_rel'),
    [
        ('', ''),
        ('Album', 'Album/'),
        ('A/B', 'A/B/'),
    ],
)
def test_sync_folder_allows_root_and_relative_subfolders(rfidcards, monkeypatch, tmp_path, folder, expected_rel):
    controller, music_root, remote_root = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=True)

    assert controller._sync_folder(folder) is True

    expected_src = f'{remote_root / "audiofolders"}/{expected_rel}'
    expected_dst = f'{music_root}/{expected_rel}'
    controller._is_dir_remote.assert_called_once_with(expected_src)
    controller._sync_paths.assert_called_once_with(expected_src, expected_dst)


def test_sync_folder_allows_internal_absolute_path(rfidcards, monkeypatch, tmp_path):
    controller, music_root, remote_root = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=True)

    assert controller._sync_folder(str(music_root / 'Album')) is True

    controller._sync_paths.assert_called_once_with(
        f'{remote_root / "audiofolders"}/Album/',
        f'{music_root}/Album/',
    )


@pytest.mark.parametrize(
    'bad_folder',
    [
        None,
        123,
        '../outside',
        'A/../../outside',
        '//outside',
        '/outside',
        '~root',
        '\\outside',
        'Album\x00evil',
    ],
)
def test_sync_folder_rejects_traversal_and_invalid_paths(rfidcards, monkeypatch, tmp_path, bad_folder):
    controller, _, _ = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=True)
    makedirs = MagicMock()
    monkeypatch.setattr(rfidcards.os, 'makedirs', makedirs)

    with pytest.raises(LibraryError) as exc_info:
        controller._sync_folder(bad_folder)

    assert exc_info.value.code == 'invalid_path'
    controller._is_server_reachable.assert_not_called()
    controller._is_dir_remote.assert_not_called()
    controller._sync_paths.assert_not_called()
    makedirs.assert_not_called()


def test_sync_folder_rejects_escaping_local_symlink(rfidcards, monkeypatch, tmp_path):
    controller, music_root, _ = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (music_root / 'linked').symlink_to(outside, target_is_directory=True)
    makedirs = MagicMock()
    monkeypatch.setattr(rfidcards.os, 'makedirs', makedirs)

    with pytest.raises(LibraryError) as exc_info:
        controller._sync_folder('linked')

    assert exc_info.value.code == 'invalid_path'
    controller._is_server_reachable.assert_not_called()
    controller._is_dir_remote.assert_not_called()
    controller._sync_paths.assert_not_called()
    makedirs.assert_not_called()


def test_sync_folder_rejects_escaping_mounted_remote_symlink(rfidcards, monkeypatch, tmp_path):
    controller, _, remote_root = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=False)
    outside = tmp_path / 'outside_remote'
    outside.mkdir()
    (remote_root / 'audiofolders' / 'linked').symlink_to(outside, target_is_directory=True)
    makedirs = MagicMock()
    monkeypatch.setattr(rfidcards.os, 'makedirs', makedirs)

    with pytest.raises(LibraryError) as exc_info:
        controller._sync_folder('linked')

    assert exc_info.value.code == 'invalid_path'
    controller._is_dir_remote.assert_not_called()
    controller._sync_paths.assert_not_called()
    makedirs.assert_not_called()


def test_play_card_callback_ignores_spotify_uris(rfidcards, monkeypatch, tmp_path):
    controller, _, _ = _make_controller(rfidcards, monkeypatch, tmp_path, ssh=True)
    controller.sync_folder = MagicMock()

    controller._play_card_callback('spotify:album:123', PlayCardState.firstSwipe)

    controller.sync_folder.assert_not_called()
