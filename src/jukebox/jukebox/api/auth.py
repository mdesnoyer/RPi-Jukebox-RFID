# -*- coding: utf-8 -*-
"""Shared token authentication helpers for the Jukebox HTTP and WebSocket API."""

import base64
import binascii
import hmac
import logging
import os
import secrets
import tempfile
import urllib.parse
from pathlib import Path

logger = logging.getLogger('jb.api.auth')

DEFAULT_TOKEN_FILE = '../../shared/settings/api_token'
_LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def resolve_token_path(token_file=DEFAULT_TOKEN_FILE):
    """Resolve token_file relative to src/jukebox when not absolute or ~-prefixed."""
    path = Path(token_file)
    if path.is_absolute() or str(token_file).startswith('~'):
        return path.expanduser()
    return (Path(__file__).resolve().parents[2] / path).resolve()


def _parse_token_file_content(raw):
    token = raw.rstrip('\r\n')
    if not token.strip():
        return None
    if '\r' in token or '\n' in token:
        raise ValueError('must contain a single-line token.')
    return token.strip()


def _tokens_equal(left, right):
    try:
        return hmac.compare_digest(left.encode('utf-8'), right.encode('utf-8'))
    except UnicodeEncodeError:
        return False


def load_or_create_api_token(token_file=DEFAULT_TOKEN_FILE):
    """Load the API token from disk, or atomically create a 0600 token file."""
    path = resolve_token_path(token_file)
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        raw = None

    if raw is not None:
        try:
            token = _parse_token_file_content(raw)
        except ValueError as error:
            raise ValueError(f"API token file '{path}' must contain a single-line token.") from error
        if token is not None:
            return token

    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd, tmp_name = tempfile.mkstemp(prefix='.api_token.', dir=str(path.parent))
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        fd_owned = False
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(f'{token}\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if fd_owned:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    logger.info("Generated API authentication token at '%s'", path)
    return token


def load_local_api_token(url=None, token_file=DEFAULT_TOKEN_FILE):
    """Return JUKEBOX_API_TOKEN if set, else the local token file for loopback URLs only."""
    env_token = os.environ.get('JUKEBOX_API_TOKEN')
    if env_token is not None:
        stripped = env_token.strip()
        if stripped and '\r' not in stripped and '\n' not in stripped:
            return stripped

    if url is not None:
        hostname = urllib.parse.urlsplit(url).hostname
        if hostname is None or hostname.lower() not in _LOOPBACK_HOSTS:
            return None

    try:
        raw = resolve_token_path(token_file).read_text(encoding='utf-8')
        return _parse_token_file_content(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def is_authorized(auth_header, expected_token):
    """Validate a Bearer or Basic Authorization header against expected_token."""
    if not expected_token:
        return True
    if not isinstance(auth_header, str) or not auth_header:
        return False

    scheme, sep, credentials = auth_header.strip().partition(' ')
    if not sep:
        return False

    scheme_lower = scheme.lower()
    token_part = credentials.strip()
    if scheme_lower == 'bearer':
        return bool(token_part) and _tokens_equal(token_part, expected_token)

    if scheme_lower == 'basic':
        try:
            decoded = base64.b64decode(token_part.encode('ascii'), validate=True).decode('utf-8')
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return False
        if ':' not in decoded:
            return False
        username, _, password = decoded.partition(':')
        return _tokens_equal(password, expected_token) or (
            password == '' and _tokens_equal(username, expected_token)
        )

    return False
