from collections.abc import Iterable
from dataclasses import dataclass
import ipaddress
import re
import socket
from urllib.parse import urlparse, urlunparse

from app.core.config import settings

_BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost", ".arpa")
_BLOCKED_EXACT_HOSTS = {"localhost", "metadata.google.internal", "metadata"}
_NON_CANONICAL_IPV4_LABEL = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_MAX_URL_LENGTH = 1024


class UnsafeStreamURLError(ValueError):
    """Raised when a camera stream_url violates LFI/SSRF safety constraints."""


@dataclass(slots=True, frozen=True)
class ResolvedCameraTarget:
    request_url: str
    host_header: str | None = None
    sni_hostname: str | None = None


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None and _is_disallowed_ip(ip.ipv4_mapped):
            return True
        if ip.sixtofour is not None and _is_disallowed_ip(ip.sixtofour):
            return True
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if _is_disallowed_ip(server_ip) or _is_disallowed_ip(client_ip):
                return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _is_allowlisted(hostname: str, effective_port: int, allowlist_entries: Iterable[str]) -> bool:
    for raw_entry in allowlist_entries:
        entry = (raw_entry or "").strip().lower()
        if not entry:
            continue
        if ":" in entry and not entry.startswith("["):
            host_part, port_part = entry.rsplit(":", 1)
            if port_part.isdigit():
                if _normalize_host(host_part) == hostname and int(port_part) == effective_port:
                    return True
                continue
        if _normalize_host(entry.strip("[]")) == hostname:
            return True
    return False


def _is_non_canonical_ipv4_literal(hostname: str) -> bool:
    labels = hostname.split(".")
    if labels and all(_NON_CANONICAL_IPV4_LABEL.match(lbl) for lbl in labels):
        return True
    try:
        socket.inet_aton(hostname)
        return True
    except OSError:
        return False


def _validate_and_parse(
    raw_url: str,
    *,
    allowed_internal_hosts: Iterable[str] | None = None,
) -> tuple[str, object, str, int, bool, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    if not isinstance(raw_url, str):
        raise UnsafeStreamURLError("URL камеры должен быть строкой")

    url = raw_url.strip()
    if not url or len(url) > _MAX_URL_LENGTH:
        raise UnsafeStreamURLError("Некорректная длина URL камеры")

    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch == "\\" for ch in url):
        raise UnsafeStreamURLError("URL камеры содержит недопустимые символы")

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UnsafeStreamURLError("Разрешены только HTTP/HTTPS URL для камер")

    if parsed.username is not None or parsed.password is not None:
        raise UnsafeStreamURLError("Учётные данные в URL камеры запрещены")

    if not parsed.hostname:
        raise UnsafeStreamURLError("В URL камеры отсутствует имя хоста")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeStreamURLError("Некорректный порт в URL камеры") from exc

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    hostname = _normalize_host(parsed.hostname)
    if not hostname:
        raise UnsafeStreamURLError("В URL камеры отсутствует имя хоста")

    allowlist_source = (
        settings.ALLOWED_INTERNAL_CAMERA_HOSTS
        if allowed_internal_hosts is None
        else allowed_internal_hosts
    )
    if _is_allowlisted(hostname, effective_port, allowlist_source):
        return url, parsed, hostname, effective_port, True, None

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            raise UnsafeStreamURLError(
                f"Доступ к внутреннему или служебному IP-адресу '{hostname}' запрещён"
            )
        return url, parsed, hostname, effective_port, False, ip_obj

    if _is_non_canonical_ipv4_literal(hostname):
        raise UnsafeStreamURLError(
            f"Неканонический формат IP-адреса '{hostname}' запрещён"
        )

    if hostname in _BLOCKED_EXACT_HOSTS or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        raise UnsafeStreamURLError(f"Доступ к внутреннему хосту '{hostname}' запрещён")

    return url, parsed, hostname, effective_port, False, None


def _resolve_and_verify_ips(
    hostname: str, effective_port: int
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        addr_infos = socket.getaddrinfo(hostname, effective_port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeStreamURLError(f"Не удалось разрешить хост '{hostname}'") from exc

    if not addr_infos:
        raise UnsafeStreamURLError(f"Хост '{hostname}' не имеет IP-адресов")

    verified: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        resolved_ip_str = sockaddr[0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(resolved_ip_str)
        except ValueError as exc:
            raise UnsafeStreamURLError(
                f"Некорректный IP-адрес '{resolved_ip_str}' для хоста '{hostname}'"
            ) from exc
        if _is_disallowed_ip(resolved_ip):
            raise UnsafeStreamURLError(
                f"Хост '{hostname}' резолвится во внутренний IP-адрес '{resolved_ip_str}'"
            )
        verified.append(resolved_ip)

    if not verified:
        raise UnsafeStreamURLError(f"Хост '{hostname}' не имеет валидных IP-адресов")
    return verified


def validate_camera_stream_url(
    raw_url: str,
    *,
    allowed_internal_hosts: Iterable[str] | None = None,
    resolve_dns: bool = False,
) -> str:
    """Validate camera stream_url against LFI and SSRF."""
    url, _parsed, hostname, effective_port, allowlisted, ip_obj = _validate_and_parse(
        raw_url, allowed_internal_hosts=allowed_internal_hosts
    )
    if resolve_dns and not allowlisted and ip_obj is None:
        _resolve_and_verify_ips(hostname, effective_port)
    return url


def resolve_camera_stream_target(
    raw_url: str,
    *,
    allowed_internal_hosts: Iterable[str] | None = None,
) -> ResolvedCameraTarget:
    """Validate stream_url and pin DNS resolution to a verified IP to prevent DNS rebinding TOCTOU."""
    url, parsed, hostname, effective_port, allowlisted, ip_obj = _validate_and_parse(
        raw_url, allowed_internal_hosts=allowed_internal_hosts
    )
    if allowlisted or ip_obj is not None:
        return ResolvedCameraTarget(request_url=url)

    verified_ips = _resolve_and_verify_ips(hostname, effective_port)
    pinned_ip = verified_ips[0]
    ip_host = f"[{pinned_ip}]" if isinstance(pinned_ip, ipaddress.IPv6Address) else str(pinned_ip)

    if parsed.port is not None:
        pinned_netloc = f"{ip_host}:{parsed.port}"
        host_header = f"{hostname}:{parsed.port}"
    else:
        pinned_netloc = ip_host
        host_header = hostname

    pinned_url = urlunparse(parsed._replace(netloc=pinned_netloc))
    sni_hostname = hostname if parsed.scheme.lower() == "https" else None
    return ResolvedCameraTarget(
        request_url=pinned_url,
        host_header=host_header,
        sni_hostname=sni_hostname,
    )
