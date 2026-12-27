import errno
import logging
import os
import stat
from typing import (Any)

logger = logging.getLogger('jb.misc')


def _chmod_file_at(dirfd, filename, mode_files):
    try:
        st = os.lstat(filename, dir_fd=dirfd)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ELOOP):
            logger.warning("Skipping chmod for %s: %s", filename, exc)
        return
    if stat.S_ISLNK(st.st_mode):
        return
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOENT):
            logger.warning("Skipping chmod for %s: %s", filename, exc)
        return
    try:
        os.fchmod(fd, mode_files)
    except OSError as exc:
        logger.warning("Failed to chmod %s: %s", filename, exc)
    finally:
        os.close(fd)


def recursive_chmod(path, mode_files, mode_dirs):
    """Recursively change folder and file permissions without following symlinks

    mode_files/mode dirs can be given in octal notation e.g. 0o660
    flags from the stats module.

    Reference: https://docs.python.org/3/library/os.html#os.chmod"""
    raw_path = os.fspath(path)
    sep = os.fsencode(os.sep) if isinstance(raw_path, bytes) else os.sep
    if os.path.islink(raw_path.rstrip(sep) or raw_path):
        return
    for dirpath, _, filenames, dirfd in os.fwalk(path, follow_symlinks=False):
        try:
            os.fchmod(dirfd, mode_dirs)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP):
                continue
            logger.warning("Failed to chmod directory %s: %s", dirpath, exc)
        for filename in filenames:
            _chmod_file_at(dirfd, filename, mode_files)


def flatten(iterable):
    """Flatten all levels of hierarchy in nested iterables"""
    res = []
    try:
        iterator = iter(iterable)
    except TypeError:
        res.append(iterable)
    else:
        for it in iterator:
            res = [*res, *flatten(it)]
    return res


def getattr_hierarchical(obj: Any, name: str) -> Any:
    """Like the builtin getattr, but descends though the hierarchy levels"""
    for sub_name in name.split("."):
        obj = getattr(obj, sub_name)
    return obj
