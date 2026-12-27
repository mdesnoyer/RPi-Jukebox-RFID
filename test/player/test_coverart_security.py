import errno
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mutagen.id3 import APIC

import components.player
import components.player.backends.coverart_cache_manager as cache_mod
from components.player.backends.coverart_cache_manager import (
    COVER_PREFIX,
    CoverartCacheManager,
    NO_COVER_ART_EXTENSION,
)
from components.player.backends.mpd import PlayerMPD
from jukebox.library import LibraryError, resolve_library_path

VALID_JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 16
VALID_PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
VALID_WEBP = b'RIFF\x10\x00\x00\x00WEBPVP8 ' + b'\x00' * 8


def _make_manager(monkeypatch, cache_dir, library_root=None):
    fake_cfg = Mock()
    fake_cfg.setndefault.return_value = str(cache_dir)
    monkeypatch.setattr(cache_mod, 'cfg', fake_cfg)
    return CoverartCacheManager(library_root=library_root)


@pytest.mark.parametrize('require_exists', [False, True])
@pytest.mark.parametrize('bad_path', [
    '~root/x',
    '~/secret.mp3',
    '/etc/passwd',
    '/nonexistent/outside',
    '../outside',
    'escape_existing.mp3',
    'escape_dangling.mp3',
    'sub\\track.mp3',
    'bad\x00.mp3',
    None,
])
def test_resolve_library_path_rejects_outside_and_tilde_without_oracle(
    tmp_path, bad_path, require_exists,
):
    root = tmp_path / 'music'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    outside_file = outside / 'real.mp3'
    outside_file.write_bytes(b'audio')
    (root / 'escape_existing.mp3').symlink_to(outside_file)
    (root / 'escape_dangling.mp3').symlink_to(tmp_path / 'nonexistent' / 'file.mp3')

    with pytest.raises(LibraryError) as error:
        resolve_library_path(root, bad_path, allow_root=False, require_exists=require_exists)

    assert error.value.status == 400
    assert error.value.code == 'invalid_path'


def test_resolve_library_path_raises_not_found_for_missing_in_library_file(tmp_path):
    root = tmp_path / 'music'
    root.mkdir()

    for missing in ('missing.mp3', str(root / 'missing.mp3')):
        with pytest.raises(FileNotFoundError):
            resolve_library_path(root, missing, allow_root=False, require_exists=True)

    song = root / 'song.mp3'
    song.write_bytes(b'audio')
    assert resolve_library_path(root, 'song.mp3', allow_root=False, require_exists=True) == song.resolve()
    assert resolve_library_path(root, str(song), allow_root=False, require_exists=True) == song.resolve()


def test_resolve_library_path_allows_absolute_path_under_symlinked_root(tmp_path):
    real_root = tmp_path / 'real_music'
    real_root.mkdir()
    song = real_root / 'song.mp3'
    song.write_bytes(b'audio')
    outside = tmp_path / 'outside.mp3'
    outside.write_bytes(b'secret')
    (real_root / 'escape.mp3').symlink_to(outside)
    link_root = tmp_path / 'music_link'
    link_root.symlink_to(real_root, target_is_directory=True)

    resolved = resolve_library_path(
        link_root, str(link_root / 'song.mp3'), allow_root=False, require_exists=True,
    )
    assert resolved == song.resolve()
    with pytest.raises(LibraryError) as error:
        resolve_library_path(link_root, str(link_root / 'escape.mp3'), allow_root=False, require_exists=True)
    assert error.value.code == 'invalid_path'


@pytest.mark.parametrize(('mime', 'payload', 'expected'), [
    ('image/png', VALID_PNG, ('png', VALID_PNG)),
    ('IMAGE/JPEG', VALID_JPEG, ('jpg', VALID_JPEG)),
    ('image/webp', VALID_WEBP, ('webp', VALID_WEBP)),
    ('text/html', b'<html>hello</html>', (NO_COVER_ART_EXTENSION, b'')),
    ('image/svg+xml', b'<svg></svg>', (NO_COVER_ART_EXTENSION, b'')),
    ('image/png', VALID_JPEG, (NO_COVER_ART_EXTENSION, b'')),
    ('image/jpeg', b'not a jpeg', (NO_COVER_ART_EXTENSION, b'')),
])
def test_extract_album_art_validates_mime_and_magic_bytes(
    monkeypatch, tmp_path, mime, payload, expected,
):
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    song = tmp_path / 'song.mp3'
    song.write_bytes(b'audio')
    manager = _make_manager(monkeypatch, cache_dir, library_root=tmp_path)
    apic = APIC(encoding=3, mime=mime, type=3, desc='Cover', data=payload)
    monkeypatch.setattr(cache_mod, 'MP3', Mock(return_value=SimpleNamespace(tags={'APIC:': apic})))

    assert manager._extract_album_art(str(song)) == expected


def test_extract_album_art_rejects_oversized_and_missing_tags(monkeypatch, tmp_path):
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    song = tmp_path / 'song.mp3'
    song.write_bytes(b'audio')
    manager = _make_manager(monkeypatch, cache_dir, library_root=tmp_path)

    monkeypatch.setattr(cache_mod, 'MP3', Mock(return_value=SimpleNamespace(tags=None)))
    assert manager._extract_album_art(str(song)) == (NO_COVER_ART_EXTENSION, b'')

    oversized = VALID_PNG + b'\x00' * (cache_mod.MAX_COVERART_BYTES - len(VALID_PNG) + 1)
    apic = APIC(encoding=3, mime='image/png', type=3, desc='Cover', data=oversized)
    monkeypatch.setattr(cache_mod, 'MP3', Mock(return_value=SimpleNamespace(tags={'APIC:': apic})))
    assert manager._extract_album_art(str(song)) == (NO_COVER_ART_EXTENSION, b'')


def test_extract_album_art_rejects_symlink_and_outside_mp3(monkeypatch, tmp_path):
    root = tmp_path / 'music'
    root.mkdir()
    outside = tmp_path / 'outside.mp3'
    outside.write_bytes(b'audio')
    linked = root / 'queued.mp3'
    linked.symlink_to(outside)
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    manager = _make_manager(monkeypatch, cache_dir, library_root=root)
    mp3_mock = Mock()
    monkeypatch.setattr(cache_mod, 'MP3', mp3_mock)

    assert manager._extract_album_art(str(linked)) == (NO_COVER_ART_EXTENSION, b'')
    assert manager._extract_album_art(str(outside)) == (NO_COVER_ART_EXTENSION, b'')
    mp3_mock.assert_not_called()


def test_get_from_filesystem_skips_fifo_without_blocking(monkeypatch, tmp_path):
    import os

    root = tmp_path / 'music'
    album = root / 'album'
    album.mkdir(parents=True)
    song = album / 'track.mp3'
    song.write_bytes(b'audio')
    os.mkfifo(album / 'cover.jpg')
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    manager = _make_manager(monkeypatch, cache_dir, library_root=root)

    assert manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')


def test_get_from_filesystem_rejects_symlinks_spoofed_and_oversized(monkeypatch, tmp_path):
    root = tmp_path / 'music'
    album = root / 'album'
    album.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    outside_img = outside / 'cover.jpg'
    outside_img.write_bytes(VALID_JPEG)
    inside_img = root / 'other.jpg'
    inside_img.write_bytes(VALID_JPEG)
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    song = album / 'track.mp3'
    song.write_bytes(b'audio')
    manager = _make_manager(monkeypatch, cache_dir, library_root=root)

    cover = album / 'cover.jpg'
    cover.symlink_to(outside_img)
    assert manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')

    cover.unlink()
    cover.symlink_to(inside_img)
    assert manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')

    cover.unlink()
    cover.write_bytes(b'<html>plain text</html>')
    assert manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')

    cover.unlink()
    with cover.open('wb') as handle:
        handle.write(VALID_JPEG)
        handle.truncate(cache_mod.MAX_COVERART_BYTES + 1)
    assert manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')

    cover.unlink()
    linked_album = root / 'linked_album'
    linked_album.symlink_to(outside, target_is_directory=True)
    assert manager._get_from_filesystem(str(linked_album / 'track.mp3')) == (NO_COVER_ART_EXTENSION, b'')


def test_get_from_filesystem_accepts_valid_images_and_requires_library_root(monkeypatch, tmp_path):
    root = tmp_path / 'music'
    album = root / 'album'
    album.mkdir(parents=True)
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    song = album / 'track.mp3'
    song.write_bytes(b'audio')

    (album / 'Cover.jpeg').write_bytes(VALID_JPEG)
    manager = _make_manager(monkeypatch, cache_dir, library_root=root)
    assert manager._get_from_filesystem(str(song)) == ('jpg', VALID_JPEG)

    (album / 'Cover.jpeg').unlink()
    (album / 'cover.png').write_bytes(VALID_PNG)
    assert manager._get_from_filesystem(str(song)) == ('png', VALID_PNG)

    monkeypatch.setattr(components.player, 'get_music_library_path', Mock(return_value=None))
    no_root_manager = _make_manager(monkeypatch, cache_dir, library_root=None)
    assert no_root_manager._get_from_filesystem(str(song)) == (NO_COVER_ART_EXTENSION, b'')


def test_save_to_cache_refuses_preexisting_symlink_and_invalid_extension(monkeypatch, tmp_path):
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    outside_target = tmp_path / 'outside.png'
    outside_target.write_bytes(b'original')

    manager = _make_manager(monkeypatch, cache_dir, library_root=tmp_path)
    cache_key = f"{COVER_PREFIX}-{hashlib.sha256(b'song').hexdigest()}"
    symlink_path = cache_dir / f'{cache_key}.png'
    symlink_path.symlink_to(outside_target)

    monkeypatch.setattr(manager, '_extract_album_art', Mock(return_value=('png', VALID_PNG)))
    with pytest.raises(OSError) as error:
        manager._save_to_cache(str(tmp_path / 'song.mp3'))
    assert error.value.errno == errno.ELOOP
    assert outside_target.read_bytes() == b'original'

    monkeypatch.setattr(manager, '_extract_album_art', Mock(return_value=('html', b'<html>')))
    saved = manager._save_to_cache(str(tmp_path / 'other.mp3'))
    assert saved.endswith(f'.{NO_COVER_ART_EXTENSION}')
    assert (cache_dir / saved).read_bytes() == b''


def test_get_single_coverart_validates_song_path(monkeypatch, tmp_path):
    root = tmp_path / 'music'
    root.mkdir()
    outside = tmp_path / 'outside.mp3'
    outside.write_bytes(b'audio')
    (root / 'escape.mp3').symlink_to(outside)
    valid = root / 'song.mp3'
    valid.write_bytes(b'audio')

    monkeypatch.setattr(components.player, 'get_music_library_path', Mock(return_value=str(root)))
    backend = PlayerMPD.__new__(PlayerMPD)
    backend.coverart_cache_manager = Mock()
    backend.coverart_cache_manager.get_cache_filename.return_value = 'cover-abc.jpg'

    for bad in ('../outside.mp3', str(outside), '~root/x', 'escape.mp3'):
        with pytest.raises(LibraryError) as error:
            backend.get_single_coverart(bad)
        assert error.value.status == 400
        assert error.value.code == 'invalid_path'

    with pytest.raises(FileNotFoundError):
        backend.get_single_coverart('missing.mp3')

    backend.coverart_cache_manager.get_cache_filename.assert_not_called()

    assert backend.get_single_coverart('song.mp3') == 'cover-abc.jpg'
    backend.coverart_cache_manager.get_cache_filename.assert_called_once_with(valid.resolve())


def test_nginx_default_hardens_cover_cache_location():
    nginx_conf = (Path(__file__).resolve().parents[2] / 'resources/default-settings/nginx.default').read_text(
        encoding='utf-8',
    )
    assert 'location ^~ /cover-cache/' in nginx_conf
    assert 'add_header X-Content-Type-Options "nosniff" always;' in nginx_conf
    assert (
        'add_header Content-Security-Policy '
        '"default-src \'none\'; img-src \'self\'; style-src \'none\'; script-src \'none\'" always;'
    ) in nginx_conf
    assert 'try_files $uri =404;' in nginx_conf
