# -*- coding: utf-8 -*-
"""Validation helpers for outbound HTTP(S) URLs."""

import ipaddress
import socket
from urllib.parse import urlsplit


def _is_public_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip.split('%', 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not any((
        ip.is_multicast,
        ip.is_private,
        ip.is_loopback,
        ip.is_link_local,
        ip.is_reserved,
        ip.is_unspecified,
    ))


def _has_disallowed_chars(url: str) -> bool:
    return '\\' in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url)


def _parse_http_target(url: str):
    if not isinstance(url, str) or not url:
        raise ValueError('URL must be a non-empty string.')
    if _has_disallowed_chars(url):
        raise ValueError('URL must not contain whitespace, backslashes, or control characters.')

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ('http', 'https'):
        raise ValueError('URL must use http or https.')
    if parsed.username is not None or parsed.password is not None or '@' in parsed.netloc:
        raise ValueError('URL must not contain userinfo.')
    if not parsed.hostname:
        raise ValueError('URL must include a hostname.')

    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError('URL port is out of range.')
    return parsed.hostname, port or (443 if scheme == 'https' else 80)


def _verify_public_target(hostname: str, port: int) -> None:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError('Could not resolve URL host.') from exc

    if not infos:
        raise ValueError('Could not resolve URL host.')

    for info in infos:
        if not _is_public_ip(info[4][0]):
            raise ValueError('URL resolves to a non-public address.')


def validate_public_http_url(url: str, host_cache=None) -> str:
    """Ensure ``url`` is an HTTP(S) URL resolving only to public IP addresses."""
    target = _parse_http_target(url)
    if host_cache is not None and target in host_cache:
        error_message = host_cache[target]
        if error_message is not None:
            raise ValueError(error_message)
        return url
    try:
        _verify_public_target(*target)
    except ValueError as exc:
        if host_cache is not None:
            host_cache[target] = str(exc)
        raise
    if host_cache is not None:
        host_cache[target] = None
    return url
