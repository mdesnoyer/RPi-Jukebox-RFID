import logging
import os
import stat
from unittest.mock import Mock

import components.player
import components.player.mpd_plugin as mpd_plugin
import jukebox.plugs as plugs
import misc


def test_recursive_chmod_updates_real_entries_and_skips_symlinks(tmp_path):
    outside_dir = tmp_path / 'outside'
    outside_dir.mkdir()
    outside_file = outside_dir / 'secret.mp3'
    outside_file.write_bytes(b'outside')
    os.chmod(outside_dir, 0o755)
    os.chmod(outside_file, 0o644)

    root = tmp_path / 'music'
    subdir = root / 'album'
    subdir.mkdir(parents=True)
    real_file = subdir / 'track.mp3'
    real_file.write_bytes(b'audio')
    os.chmod(root, 0o755)
    os.chmod(subdir, 0o755)
    os.chmod(real_file, 0o644)

    (root / 'linked_file.mp3').symlink_to(outside_file)
    (root / 'linked_dir').symlink_to(outside_dir, target_is_directory=True)
    (root / 'broken_link.mp3').symlink_to(tmp_path / 'does-not-exist')

    misc.recursive_chmod(root, mode_files=0o660, mode_dirs=0o2770)

    assert stat.S_IMODE(os.stat(root).st_mode) == 0o2770
    assert stat.S_IMODE(os.stat(subdir).st_mode) == 0o2770
    assert stat.S_IMODE(os.stat(real_file).st_mode) == 0o660
    assert stat.S_IMODE(os.stat(outside_dir).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(outside_file).st_mode) == 0o644


def test_recursive_chmod_skips_symlinked_root(tmp_path):
    target_dir = tmp_path / 'target'
    target_dir.mkdir()
    target_file = target_dir / 'track.mp3'
    target_file.write_bytes(b'audio')
    os.chmod(target_dir, 0o755)
    os.chmod(target_file, 0o644)

    root_link = tmp_path / 'music_link'
    root_link.symlink_to(target_dir, target_is_directory=True)

    misc.recursive_chmod(root_link, mode_files=0o660, mode_dirs=0o2770)
    misc.recursive_chmod(f'{root_link}/', mode_files=0o660, mode_dirs=0o2770)

    assert stat.S_IMODE(os.stat(target_dir).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(target_file).st_mode) == 0o644


def test_recursive_chmod_warns_and_continues_on_unreadable_file(tmp_path, caplog):
    root = tmp_path / 'music'
    root.mkdir()
    locked = root / 'locked.mp3'
    readable = root / 'readable.mp3'
    locked.write_bytes(b'locked')
    readable.write_bytes(b'ok')
    os.chmod(locked, 0o000)
    os.chmod(readable, 0o644)

    try:
        with caplog.at_level(logging.WARNING, logger='jb.misc'):
            misc.recursive_chmod(root, mode_files=0o660, mode_dirs=0o2770)
    finally:
        os.chmod(locked, 0o600)

    assert stat.S_IMODE(os.stat(readable).st_mode) == 0o660
    assert any('locked.mp3' in record.message for record in caplog.records)


def test_mpd_plugin_sets_group_only_library_modes(monkeypatch, tmp_path):
    coordinator = Mock()
    monkeypatch.setattr(mpd_plugin, 'PlayerCoordinator', Mock(return_value=coordinator))
    monkeypatch.setattr(mpd_plugin, 'PlayerMPD', Mock(return_value=Mock()))
    monkeypatch.setattr(plugs, 'register', Mock())
    monkeypatch.setattr(plugs, 'loaded_as', Mock(return_value='player'))
    monkeypatch.setattr(components.player, 'get_music_library_path', Mock(return_value=str(tmp_path)))
    chmod_mock = Mock()
    monkeypatch.setattr(misc, 'recursive_chmod', chmod_mock)

    mpd_plugin.initialize_mpd_player('components.player')

    chmod_mock.assert_called_once_with(str(tmp_path), mode_files=0o660, mode_dirs=0o2770)
