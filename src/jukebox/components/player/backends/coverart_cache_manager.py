"""Cover-art cache support for the MPD backend."""

import hashlib
import logging
import os
import stat
from pathlib import Path
from queue import Queue
from threading import Thread
from typing import Optional

from mutagen.id3 import APIC, ID3
from mutagen.mp3 import MP3

import components.player
import jukebox.cfghandler

COVER_PREFIX = 'cover'
NO_COVER_ART_EXTENSION = 'no-art'
NO_CACHE = ''
CACHE_PENDING = 'CACHE_PENDING'
ALLOWED_IMAGE_MIMES = {
    'image/jpeg': 'jpg',
    'image/png': 'png',
    'image/gif': 'gif',
    'image/webp': 'webp',
}
ALLOWED_EXTENSIONS = frozenset(ALLOWED_IMAGE_MIMES.values())
ALLOWED_COVER_SUFFIXES = frozenset({'.jpg', '.jpeg', '.png', '.gif', '.webp'})
MAX_COVERART_BYTES = 10 * 1024 * 1024

logger = logging.getLogger('jb.CoverartCacheManager')
cfg = jukebox.cfghandler.get_handler('jukebox')


def _detect_image_extension(data: bytes) -> Optional[str]:
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return None


def _relative_parts_under_root(root, target_path):
    try:
        raw_root = Path(os.path.abspath(os.path.expanduser(os.fspath(root))))
        resolved_root = raw_root.resolve(strict=True)
        raw_target = Path(os.fspath(target_path))
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if not raw_target.is_absolute():
        return None
    norm_target = Path(os.path.normpath(raw_target))
    for base in (resolved_root, raw_root):
        try:
            rel_parts = norm_target.relative_to(base).parts
            break
        except ValueError:
            continue
    else:
        return None
    if not rel_parts or any(part in ('', '.', '..') for part in rel_parts):
        return None
    return resolved_root, rel_parts


def _open_regular_file_under_root(root, target_path):
    """Open an existing regular file under ``root`` without following symlinks or blocking."""
    resolved = _relative_parts_under_root(root, target_path)
    if resolved is None:
        return None
    resolved_root, rel_parts = resolved
    dir_fd = None
    file_fd = None
    try:
        dir_fd = os.open(resolved_root, os.O_RDONLY | os.O_DIRECTORY)
        for part in rel_parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(rel_parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            os.close(file_fd)
            return None
        file_obj = os.fdopen(file_fd, 'rb')
        file_fd = None
        return file_obj
    except OSError:
        if file_fd is not None:
            os.close(file_fd)
        return None
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


class CoverartCacheManager:
    def __init__(self, library_root=None):
        coverart_cache_path = cfg.setndefault('webapp', 'coverart_cache_path', value='../../src/webapp/build/cover-cache')
        self.cache_folder_path = Path(coverart_cache_path).expanduser()
        self._library_root = library_root
        self.write_queue = Queue()
        self.worker_thread = Thread(target=self.process_write_requests)
        self.worker_thread.daemon = True  # Ensure the thread closes with the program
        self.worker_thread.start()

    def _get_library_root(self):
        if self._library_root is not None:
            return self._library_root
        return components.player.get_music_library_path()

    def generate_cache_key(self, base_filename: str) -> str:
        return f"{COVER_PREFIX}-{hashlib.sha256(base_filename.encode()).hexdigest()}"

    def get_cache_filename(self, mp3_file_path: str) -> str:
        base_filename = Path(mp3_file_path).stem
        cache_key = self.generate_cache_key(base_filename)

        for path in self.cache_folder_path.iterdir():
            if path.stem == cache_key:
                if path.suffix == f".{NO_COVER_ART_EXTENSION}":
                    return NO_CACHE
                return path.name

        self.save_to_cache(mp3_file_path)
        return CACHE_PENDING

    def save_to_cache(self, mp3_file_path: str):
        self.write_queue.put(mp3_file_path)

    def _save_to_cache(self, mp3_file_path: str):
        base_filename = Path(mp3_file_path).stem
        cache_key = self.generate_cache_key(base_filename)

        file_extension, data = self._extract_album_art(mp3_file_path)
        if file_extension == NO_COVER_ART_EXTENSION:  # Check if cover has been added as separate file in folder
            file_extension, data = self._get_from_filesystem(mp3_file_path)

        if file_extension not in ALLOWED_EXTENSIONS and file_extension != NO_COVER_ART_EXTENSION:
            file_extension, data = (NO_COVER_ART_EXTENSION, b'')

        cache_filename = f"{cache_key}.{file_extension}"
        full_path = self.cache_folder_path / cache_filename  # Works due to Pathlib

        fd = os.open(full_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        try:
            file_obj = os.fdopen(fd, 'wb')
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with file_obj as file:
            file.write(data)
            logger.debug(f"Created file: {cache_filename}")

        return cache_filename

    def _extract_album_art(self, mp3_file_path: str) -> tuple:
        library_root = self._get_library_root()
        if not library_root:
            return (NO_COVER_ART_EXTENSION, b'')
        mp3_file = _open_regular_file_under_root(library_root, mp3_file_path)
        if mp3_file is None:
            return (NO_COVER_ART_EXTENSION, b'')
        try:
            with mp3_file:
                audio_file = MP3(mp3_file, ID3=ID3)
        except Exception as e:
            logger.error(f"Error reading MP3 file {mp3_file_path}: {e}")
            return (NO_COVER_ART_EXTENSION, b'')

        if not audio_file.tags:
            return (NO_COVER_ART_EXTENSION, b'')

        for tag in audio_file.tags.values():
            if not isinstance(tag, APIC) or not isinstance(tag.mime, str) or not tag.data:
                continue
            expected_ext = ALLOWED_IMAGE_MIMES.get(tag.mime.lower())
            if expected_ext is None or not isinstance(tag.data, (bytes, bytearray)):
                continue
            if len(tag.data) > MAX_COVERART_BYTES:
                continue
            if _detect_image_extension(tag.data) == expected_ext:
                return (expected_ext, bytes(tag.data))

        return (NO_COVER_ART_EXTENSION, b'')

    @staticmethod
    def _read_cover_file(root: Path, file: Path) -> Optional[tuple]:
        if file.suffix.lower() not in ALLOWED_COVER_SUFFIXES or file.is_symlink():
            return None
        img_file = _open_regular_file_under_root(root, file)
        if img_file is None:
            return None
        try:
            with img_file:
                data = img_file.read(MAX_COVERART_BYTES + 1)
        except OSError:
            return None
        if len(data) > MAX_COVERART_BYTES:
            return None
        detected_ext = _detect_image_extension(data)
        if detected_ext is None:
            return None
        return (detected_ext, data)

    def _get_from_filesystem(self, mp3_file_path: str) -> tuple:
        library_root = self._get_library_root()
        if not library_root:
            return (NO_COVER_ART_EXTENSION, b'')
        root = Path(library_root)

        directory = Path(mp3_file_path).parent
        cover_files = list(directory.glob('Cover.*')) + list(directory.glob('cover.*'))

        for file in cover_files:
            result = self._read_cover_file(root, file)
            if result is not None:
                return result

        return (NO_COVER_ART_EXTENSION, b'')

    def process_write_requests(self):
        while True:
            mp3_file_path = self.write_queue.get()
            try:
                self._save_to_cache(mp3_file_path)
            except Exception as e:
                logger.error(f"Error processing write request: {e}")
            self.write_queue.task_done()

    def flush_cache(self):
        for path in self.cache_folder_path.iterdir():
            if path.is_file():
                path.unlink()
                logger.debug(f"Deleted cached file: {path.name}")
        logger.info("Cache flushed successfully.")
