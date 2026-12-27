# -*- coding: utf-8 -*-
"""Safe file operations within the configured MPD music library."""

import errno
import os
import secrets
import stat
from pathlib import Path, PurePosixPath


MAX_UPLOAD_SIZE = 1024 * 1024 * 1024
MAX_DELETE_ENTRIES = 1000
FILE_MODE = 0o660
DIR_MODE = 0o2770

AUDIO_EXTENSIONS = frozenset({
    '.aac',
    '.aif',
    '.aiff',
    '.ape',
    '.flac',
    '.m4a',
    '.m4b',
    '.mp3',
    '.mp4',
    '.oga',
    '.ogg',
    '.opus',
    '.wav',
    '.wma',
    '.wv',
})
PLAYLIST_EXTENSIONS = frozenset({'.m3u', '.m3u8', '.pls'})
COVER_EXTENSIONS = frozenset({'.gif', '.jpeg', '.jpg', '.png', '.webp'})
TEXT_FILE_ENDINGS = ('livestream.txt', 'podcast.txt')
SUPPORTED_EXTENSIONS = AUDIO_EXTENSIONS | PLAYLIST_EXTENSIONS | COVER_EXTENSIONS


class LibraryError(Exception):
    """An expected library operation failure suitable for an HTTP response."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _contains_path(root, path):
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _parse_relative_path(value, *, allow_root):
    if not isinstance(value, str):
        raise LibraryError(400, 'invalid_path', 'The library path must be a string.')
    if '\x00' in value or '\\' in value:
        raise LibraryError(400, 'invalid_path', 'The library path contains invalid characters.')

    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts:
        raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.')

    parts = tuple(part for part in path.parts if part != '.')
    if not allow_root and not parts:
        raise LibraryError(400, 'invalid_path', 'The music-library root cannot be selected.')
    return parts


def resolve_library_path(root, value, *, allow_root=True, require_exists=False):
    """Resolve a relative or internal absolute path without escaping ``root``."""
    root = Path(root).expanduser().resolve(strict=True)
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        parts = _parse_relative_path(str(value), allow_root=allow_root)
        candidate = root.joinpath(*parts)

    resolved = candidate.resolve(strict=require_exists)
    if not _contains_path(root, resolved) or (not allow_root and resolved == root):
        raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.')
    return resolved


def _validate_name(name, *, file_name=False):
    if (
        not isinstance(name, str)
        or not name
        or name in ('.', '..')
        or name.startswith('.')
        or '/' in name
        or '\\' in name
        or '\x00' in name
    ):
        kind = 'file' if file_name else 'folder'
        raise LibraryError(400, f'invalid_{kind}_name', f'The {kind} name is invalid.')
    return name


def _validate_file_type(name):
    lower_name = name.casefold()
    if lower_name.endswith(TEXT_FILE_ENDINGS):
        return
    if Path(lower_name).suffix not in SUPPORTED_EXTENSIONS:
        raise LibraryError(415, 'unsupported_file_type', f"'{name}' is not a supported library file.")


def _entry_type(name):
    lower_name = name.casefold()
    suffix = Path(lower_name).suffix
    if lower_name.endswith('livestream.txt'):
        return 'stream'
    if lower_name.endswith('podcast.txt'):
        return 'podcast'
    if suffix in AUDIO_EXTENSIONS:
        return 'file'
    if suffix in PLAYLIST_EXTENSIONS:
        return 'playlist'
    if suffix in COVER_EXTENSIONS:
        return 'image'
    return 'other'


def _operation_error(error, action):
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return LibraryError(507, 'insufficient_storage', f'Not enough storage to {action}.')
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return LibraryError(403, 'permission_denied', f'Permission denied while trying to {action}.')
    return LibraryError(500, 'storage_error', f'Could not {action}: {error.strerror or error}.')


def _close_quietly(fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _open_dir_nofollow(root, parts):
    try:
        current_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError as error:
        raise LibraryError(404, 'folder_not_found', 'The destination folder does not exist.') from error
    except NotADirectoryError as error:
        raise LibraryError(400, 'not_a_folder', 'The destination path is not a folder.') from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.') from error
        raise _operation_error(error, 'open the music library') from error

    try:
        for part in parts:
            next_fd = _open_child_dir_nofollow(current_fd, part)
            os.close(current_fd)
            current_fd = next_fd
    except BaseException:
        _close_quietly(current_fd)
        raise
    return current_fd


def _open_child_dir_nofollow(parent_fd, part):
    try:
        return os.open(
            part,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except FileNotFoundError as error:
        raise LibraryError(404, 'folder_not_found', 'The destination folder does not exist.') from error
    except NotADirectoryError as error:
        try:
            is_link = stat.S_ISLNK(os.lstat(part, dir_fd=parent_fd).st_mode)
        except OSError:
            is_link = False
        if is_link:
            raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.') from error
        raise LibraryError(400, 'not_a_folder', 'The destination path is not a folder.') from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.') from error
        raise _operation_error(error, f"open folder '{part}'") from error


def _create_temp_upload_file(parent_fd):
    while True:
        temp_name = f'.phoniebox-upload-{secrets.token_hex(8)}.part'
        try:
            temp_fd = os.open(
                temp_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            return temp_name, temp_fd
        except FileExistsError:
            continue


def _unlink_matching_reservation(dir_fd, file_name, identity):
    try:
        current = os.stat(file_name, dir_fd=dir_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == identity:
            os.unlink(file_name, dir_fd=dir_fd)
    except OSError:
        pass


def _cleanup_upload_start(parent_fd, reservation_fd, file_name, temp_name, temp_fd, stream):
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass
    else:
        _close_quietly(temp_fd)
    if temp_name is not None:
        try:
            os.unlink(temp_name, dir_fd=parent_fd)
        except OSError:
            pass
    if reservation_fd is not None:
        try:
            reservation = os.fstat(reservation_fd)
            _unlink_matching_reservation(
                parent_fd,
                file_name,
                (reservation.st_dev, reservation.st_ino),
            )
        except OSError:
            pass
        _close_quietly(reservation_fd)
    _close_quietly(parent_fd)


def _rmtree_at(parent_fd, name):
    dir_fd = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent_fd,
    )
    try:
        with os.scandir(dir_fd) as entries:
            items = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
        for entry_name, is_dir in items:
            if is_dir:
                _rmtree_at(dir_fd, entry_name)
            else:
                os.unlink(entry_name, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _group_delete_targets(relative_paths):
    grouped = {}
    seen = set()
    for relative_path in relative_paths:
        parts = _parse_relative_path(relative_path, allow_root=False)
        if parts in seen:
            continue
        seen.add(parts)
        grouped.setdefault(parts[:-1], []).append((parts, parts[-1], relative_path))
    return grouped


def _inspect_delete_leaf(root, parent_fd, parts, leaf, relative_path):
    try:
        st = os.lstat(leaf, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise _operation_error(error, f"inspect '{relative_path}'") from error
    if stat.S_ISLNK(st.st_mode):
        resolved = root.joinpath(*parts).resolve(strict=False)
        if not _contains_path(root, resolved):
            raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.')
    return st


def _validate_delete_groups(root, grouped):
    for parent_parts, items in grouped.items():
        try:
            parent_fd = _open_dir_nofollow(root, parent_parts)
        except LibraryError as error:
            if error.code == 'folder_not_found':
                raise LibraryError(
                    404,
                    'entry_not_found',
                    f"'{items[0][2]}' does not exist.",
                ) from error
            raise
        try:
            for parts, leaf, relative_path in items:
                try:
                    _inspect_delete_leaf(root, parent_fd, parts, leaf, relative_path)
                except FileNotFoundError as error:
                    raise LibraryError(404, 'entry_not_found', f"'{relative_path}' does not exist.") from error
        finally:
            _close_quietly(parent_fd)


def _delete_group(root, parent_parts, items):
    try:
        parent_fd = _open_dir_nofollow(root, parent_parts)
    except LibraryError as error:
        if error.code == 'folder_not_found':
            return []
        raise
    deleted = []
    try:
        for parts, leaf, relative_path in items:
            try:
                st = _inspect_delete_leaf(root, parent_fd, parts, leaf, relative_path)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    os.unlink(leaf, dir_fd=parent_fd)
                else:
                    _rmtree_at(parent_fd, leaf)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise _operation_error(error, f"delete '{relative_path}'") from error
            deleted.append(relative_path)
    finally:
        _close_quietly(parent_fd)
    return deleted


class UploadSession:
    """Write one upload to a temporary file and publish it atomically."""

    def __init__(self, target, dir_fd, file_name, reservation_fd, temp_name, stream):
        self.target = target
        self.relative_path = None
        self._dir_fd = dir_fd
        self._file_name = file_name
        self._reservation_fd = reservation_fd
        reservation = os.fstat(reservation_fd)
        self._reservation_identity = (reservation.st_dev, reservation.st_ino)
        self._temp_name = temp_name
        self._stream = stream
        self.size = 0
        self._completed = False

    def write(self, chunk):
        if self.size + len(chunk) > MAX_UPLOAD_SIZE:
            raise LibraryError(413, 'file_too_large', 'Files are limited to 1 GiB.')
        try:
            self._stream.write(chunk)
            self.size += len(chunk)
        except OSError as error:
            raise _operation_error(error, f"write '{self.target.name}'") from error

    def finish(self):
        try:
            self._stream.flush()
            stream_fd = self._stream.fileno()
            os.fsync(stream_fd)
            os.fchmod(stream_fd, FILE_MODE)
            self._stream.close()
            self._stream = None

            current = os.stat(self._file_name, dir_fd=self._dir_fd, follow_symlinks=False)
            current_identity = (current.st_dev, current.st_ino)
            if current_identity != self._reservation_identity:
                raise LibraryError(
                    409,
                    'duplicate_name',
                    f"'{self.target.name}' was created while the upload was running.",
                )

            os.replace(
                self._temp_name,
                self._file_name,
                src_dir_fd=self._dir_fd,
                dst_dir_fd=self._dir_fd,
            )
            self._temp_name = None
            self._completed = True
        except LibraryError:
            self.abort()
            raise
        except OSError as error:
            self.abort()
            raise _operation_error(error, f"save '{self.target.name}'") from error
        finally:
            self._close_reservation()

    def abort(self):
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None

        if self._temp_name is not None and self._dir_fd is not None:
            try:
                os.unlink(self._temp_name, dir_fd=self._dir_fd)
            except OSError:
                pass
            self._temp_name = None

        if not self._completed and self._dir_fd is not None:
            _unlink_matching_reservation(
                self._dir_fd,
                self._file_name,
                self._reservation_identity,
            )
        self._close_reservation()

    def _close_reservation(self):
        _close_quietly(self._reservation_fd)
        self._reservation_fd = None
        _close_quietly(self._dir_fd)
        self._dir_fd = None


class MusicLibrary:
    """Perform validated mutations beneath a lazily resolved library root."""

    def __init__(self, root_provider, update_callback):
        self._root_provider = root_provider
        self._update_callback = update_callback

    @property
    def root(self):
        root_value = self._root_provider()
        if not root_value:
            raise LibraryError(503, 'library_unavailable', 'The MPD music-library path is unavailable.')
        try:
            root = Path(root_value).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise LibraryError(503, 'library_unavailable', 'The MPD music-library path is unavailable.') from error
        if not root.is_dir():
            raise LibraryError(503, 'library_unavailable', 'The MPD music-library path is not a directory.')
        return root

    def _directory(self, relative_path):
        parts = _parse_relative_path(relative_path, allow_root=True)
        candidate = self.root.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError as error:
            raise LibraryError(404, 'folder_not_found', 'The destination folder does not exist.') from error
        if not _contains_path(self.root, resolved):
            raise LibraryError(400, 'invalid_path', 'The library path must stay within the music library.')
        if not resolved.is_dir():
            raise LibraryError(400, 'not_a_folder', 'The destination path is not a folder.')
        return resolved

    def start_upload(self, folder, file_name):
        file_name = _validate_name(file_name, file_name=True)
        _validate_file_type(file_name)
        parts = _parse_relative_path(folder, allow_root=True)
        root = self.root
        target = root.joinpath(*parts, file_name)
        parent_fd = _open_dir_nofollow(root, parts)

        reservation_fd = None
        temp_name = None
        temp_fd = None
        stream = None
        try:
            try:
                reservation_fd = os.open(
                    file_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    FILE_MODE,
                    dir_fd=parent_fd,
                )
            except FileExistsError as error:
                raise LibraryError(
                    409,
                    'duplicate_name',
                    f"'{file_name}' already exists in this folder.",
                ) from error
            except OSError as error:
                raise _operation_error(error, f"reserve '{file_name}'") from error

            temp_name, temp_fd = _create_temp_upload_file(parent_fd)
            stream = os.fdopen(temp_fd, 'wb')
            session = UploadSession(target, parent_fd, file_name, reservation_fd, temp_name, stream)
            session.relative_path = target.relative_to(root).as_posix()
            return session
        except BaseException as error:
            _cleanup_upload_start(parent_fd, reservation_fd, file_name, temp_name, temp_fd, stream)
            if isinstance(error, OSError):
                raise _operation_error(error, f"start upload for '{file_name}'") from error
            raise

    def create_folder(self, parent, name):
        name = _validate_name(name)
        parts = _parse_relative_path(parent, allow_root=True)
        root = self.root
        target = root.joinpath(*parts, name)
        parent_fd = _open_dir_nofollow(root, parts)
        child_fd = None
        try:
            os.mkdir(name, DIR_MODE, dir_fd=parent_fd)
            child_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            os.fchmod(child_fd, DIR_MODE)
        except FileExistsError as error:
            raise LibraryError(
                409,
                'duplicate_name',
                f"'{name}' already exists in this folder.",
            ) from error
        except OSError as error:
            raise _operation_error(error, f"create folder '{name}'") from error
        finally:
            _close_quietly(child_fd)
            _close_quietly(parent_fd)
        return target.relative_to(root).as_posix()

    def list_entries(self, folder):
        root = self.root
        parent = self._directory(folder)
        entries = []
        try:
            directory_entries = sorted(
                os.scandir(parent),
                key=lambda entry: (not entry.is_dir(follow_symlinks=True), entry.name.casefold()),
            )
            for entry in directory_entries:
                if entry.name.startswith('.'):
                    continue
                resolved = Path(entry.path).resolve(strict=False)
                if not _contains_path(root, resolved):
                    continue
                if entry.is_dir(follow_symlinks=True):
                    entry_type = 'directory'
                elif entry.is_file(follow_symlinks=True):
                    entry_type = _entry_type(entry.name)
                else:
                    continue
                entries.append({
                    'name': entry.name,
                    'relpath': Path(entry.path).relative_to(root).as_posix(),
                    'type': entry_type,
                })
        except OSError as error:
            raise _operation_error(error, f"list folder '{folder}'") from error
        return entries

    def delete_entries(self, relative_paths):
        if not isinstance(relative_paths, list) or not relative_paths:
            raise LibraryError(400, 'invalid_request', 'Select at least one file or folder to delete.')
        if len(relative_paths) > MAX_DELETE_ENTRIES:
            raise LibraryError(
                400,
                'too_many_entries',
                f'At most {MAX_DELETE_ENTRIES} entries can be deleted at once.',
            )

        root = self.root
        grouped = _group_delete_targets(relative_paths)
        _validate_delete_groups(root, grouped)
        deleted = []
        for parent_parts in sorted(grouped, key=len, reverse=True):
            deleted.extend(_delete_group(root, parent_parts, grouped[parent_parts]))
        return deleted

    def update(self):
        try:
            return self._update_callback()
        except Exception as error:
            raise LibraryError(502, 'mpd_update_failed', f'Could not update the MPD library: {error}') from error


def create_music_library():
    """Create the production library service after player plugins are loaded."""
    import components.player
    import jukebox.plugs

    return MusicLibrary(
        components.player.get_music_library_path,
        lambda: jukebox.plugs.call('player', 'ctrl', 'update'),
    )
