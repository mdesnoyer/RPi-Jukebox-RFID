import importlib
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

import components.player
import jukebox.cfghandler as cfghandler
import jukebox.plugs as plugs


REPO_ROOT = Path(__file__).resolve().parents[2]
STARTUP_MP3 = REPO_ROOT / 'resources' / 'audio' / 'startupsound.mp3'


def _passthrough_decorator(obj=None, **ignored_kwargs):
    if obj is None:
        return lambda decorated: decorated
    return obj


@pytest.fixture
def jingle_env(monkeypatch, tmp_path):
    monkeypatch.setattr(plugs, 'register', _passthrough_decorator)
    monkeypatch.setattr(plugs, 'initialize', _passthrough_decorator)
    monkeypatch.setattr(plugs, 'finalize', _passthrough_decorator)
    monkeypatch.setattr(plugs, 'atexit', _passthrough_decorator)

    parent_name = 'components.jingle'
    module_name = 'components.jingle.jinglemp3'
    had_parent = parent_name in sys.modules
    had_module = module_name in sys.modules
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    module = importlib.import_module(module_name)

    cfg = cfghandler.ConfigHandler('jukebox')
    monkeypatch.setattr(module, 'cfg', cfg)

    music_dir = tmp_path / 'music'
    music_dir.mkdir()
    monkeypatch.setattr(components.player, 'get_music_library_path', lambda: str(music_dir))

    run_mock = Mock(return_value=subprocess.CompletedProcess(['mpg123'], 0, stdout=b'', stderr=b''))
    monkeypatch.setattr(module.subprocess, 'run', run_mock)

    try:
        yield module, cfg, music_dir, run_mock
    finally:
        if not had_module:
            sys.modules.pop(module_name, None)
        if not had_parent:
            sys.modules.pop(parent_name, None)


def test_play_allows_relative_resources_audio_from_other_cwd(jingle_env, monkeypatch, tmp_path):
    module, cfg, _music_dir, run_mock = jingle_env
    cfg.config_dict({'jinglemp3': {'call_parameters': ['-d', '2']}})
    monkeypatch.chdir(tmp_path)

    module.JingleMp3Play().play('../../resources/audio/startupsound.mp3')

    run_mock.assert_called_once_with(
        ['mpg123', '-q', '-d', '2', '--', str(STARTUP_MP3.resolve())],
        capture_output=True,
        timeout=30,
    )


def test_play_allows_absolute_resources_audio_and_music_library(jingle_env, monkeypatch, tmp_path):
    module, _cfg, music_dir, run_mock = jingle_env
    monkeypatch.chdir(tmp_path)
    song = music_dir / 'chime.mp3'
    song.write_bytes(b'ID3')
    dash_song = music_dir / '-track.mp3'
    dash_song.write_bytes(b'ID3')

    player = module.JingleMp3Play()
    player.play(str(STARTUP_MP3))
    player.play(str(song))
    player.play(str(dash_song))

    assert run_mock.call_args_list[0].args == (['mpg123', '-q', '--', str(STARTUP_MP3.resolve())],)
    assert run_mock.call_args_list[0].kwargs == {'capture_output': True, 'timeout': 30}
    assert run_mock.call_args_list[1].args == (['mpg123', '-q', '--', str(song.resolve())],)
    assert run_mock.call_args_list[1].kwargs == {'capture_output': True, 'timeout': 30}
    assert run_mock.call_args_list[2].args == (['mpg123', '-q', '--', str(dash_song.resolve())],)
    assert run_mock.call_args_list[2].kwargs == {'capture_output': True, 'timeout': 30}


def test_play_allows_relative_path_inside_cwd_music_library(jingle_env, monkeypatch):
    module, _cfg, music_dir, run_mock = jingle_env
    song = music_dir / 'local.mp3'
    song.write_bytes(b'ID3')
    monkeypatch.chdir(music_dir)

    module.JingleMp3Play().play('local.mp3')

    run_mock.assert_called_once_with(
        ['mpg123', '-q', '--', str(song.resolve())],
        capture_output=True,
        timeout=30,
    )


def test_play_expands_tilde_only_for_configured_music_library(jingle_env, monkeypatch, tmp_path):
    module, _cfg, _music_dir, run_mock = jingle_env
    fake_home = tmp_path / 'home'
    lib = fake_home / 'audio'
    lib.mkdir(parents=True)
    song = lib / 'bell.mp3'
    song.write_bytes(b'ID3')
    monkeypatch.setenv('HOME', str(fake_home))
    monkeypatch.setattr(components.player, 'get_music_library_path', lambda: '~/audio')

    module.JingleMp3Play().play(str(song))
    run_mock.assert_called_once_with(
        ['mpg123', '-q', '--', str(song.resolve())],
        capture_output=True,
        timeout=30,
    )

    run_mock.reset_mock()
    with pytest.raises(ValueError, match='allowed audio directory'):
        module.JingleMp3Play().play('~/audio/bell.mp3')
    run_mock.assert_not_called()


def test_play_handles_uninitialized_or_empty_music_library(jingle_env, monkeypatch, tmp_path):
    module, _cfg, _music_dir, run_mock = jingle_env
    outside = tmp_path / 'outside.mp3'
    outside.write_bytes(b'ID3')
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(components.player, 'get_music_library_path', Mock(side_effect=RuntimeError('not ready')))
    module.JingleMp3Play().play(str(STARTUP_MP3))
    run_mock.assert_called_once()

    run_mock.reset_mock()
    monkeypatch.setattr(components.player, 'get_music_library_path', lambda: '')
    with pytest.raises(ValueError, match='allowed audio directory'):
        module.JingleMp3Play().play(str(outside))
    run_mock.assert_not_called()


@pytest.mark.parametrize(
    'bad_filename',
    [
        None,
        123,
        '',
        'bad\x00name.mp3',
        '-w',
        '--stdout',
        'http://127.0.0.1/x.mp3',
        'file:///etc/passwd',
        '../../resources/audio/../default-settings/jukebox.default.yaml',
        '../../../nonexistent.mp3',
    ],
)
def test_play_rejects_invalid_or_disallowed_paths(jingle_env, monkeypatch, tmp_path, bad_filename):
    module, _cfg, _music_dir, run_mock = jingle_env
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError):
        module.JingleMp3Play().play(bad_filename)

    run_mock.assert_not_called()


def test_play_rejects_outside_file_directory_and_escaping_symlink_uniformly(jingle_env, tmp_path):
    module, _cfg, music_dir, run_mock = jingle_env
    outside = tmp_path / 'outside.mp3'
    outside.write_bytes(b'ID3')
    missing = tmp_path / 'missing.mp3'
    escaping_link = music_dir / 'escape.mp3'
    escaping_link.symlink_to(outside)

    messages = set()
    for target in (str(outside), str(missing), str(escaping_link), str(music_dir)):
        with pytest.raises(ValueError) as exc_info:
            module.JingleMp3Play().play(target)
        messages.add(str(exc_info.value))

    assert len(messages) == 1
    assert 'allowed audio directory' in next(iter(messages))
    run_mock.assert_not_called()


def test_play_catches_and_logs_timeout(jingle_env, caplog):
    module, _cfg, _music_dir, run_mock = jingle_env
    assert module.JINGLE_TIMEOUT_SECONDS == 30
    run_mock.side_effect = subprocess.TimeoutExpired(cmd=['mpg123'], timeout=30)

    with caplog.at_level(logging.ERROR, logger='jb.jingle.mp3'):
        module.JingleMp3Play().play(str(STARTUP_MP3))

    assert 'timed out' in caplog.text.lower()
