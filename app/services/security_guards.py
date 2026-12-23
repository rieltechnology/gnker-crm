"""Shared input guards: URL scheme, SSRF, spreadsheet formula injection.

- ``clean_http_url``: only http/https URLs may be stored (javascript:,
  data:, file:, protocol-relative and credential-bearing URLs are
  rejected). Empty stays empty when allowed.
- ``validate_public_http_url``: SSRF guard for server-side fetches.
  The host must resolve exclusively to public addresses — RFC1918
  private, loopback, link-local, CGNAT, ULA, multicast, unspecified
  and reserved ranges are rejected. Callers must re-validate every
  redirect hop (``follow_redirects=False`` + manual loop).
  Residual risk: DNS rebinding between validation and connect
  (TOCTOU) is not fully eliminated without IP pinning; the check
  still blocks the direct/private-target and redirect-to-private
  cases.
- ``sanitize_spreadsheet_cell``: formula-injection guard for CSV/XLSX
  exports. A string whose first non-whitespace character is one of
  ``= + - @`` is prefixed with a single quote so spreadsheet apps
  treat it as text, never as a formula.
"""

import ipaddress
import socket
from urllib.parse import urlparse

# Networks a server-side fetch must never reach. Explicit ranges
# rather than ip.is_private: is_private also flags documentation /
# benchmarking ranges (e.g. 198.18.0.0/15 fake-IP DNS answers), which
# are not internal services and would break legitimate fetches in
# proxied environments.
_BLOCKED_NETWORKS = [
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",          # "this host" / unspecified source
        "10.0.0.0/8",         # RFC1918 private
        "100.64.0.0/10",      # CGNAT shared address space
        "127.0.0.0/8",        # loopback
        "169.254.0.0/16",     # link-local (cloud metadata)
        "172.16.0.0/12",      # RFC1918 private
        "192.0.0.0/24",       # IETF special registry (excl. NAT64/DNS64 /29s are inside)
        "192.168.0.0/16",     # RFC1918 private
        "224.0.0.0/4",        # multicast
        "240.0.0.0/4",        # reserved (incl. 255.255.255.255)
        "::/128",             # unspecified
        "::1/128",            # loopback
        "64:ff9b::/96",       # NAT64 (embeds an IPv4 target)
        "100::/64",           # discard-only
        "fc00::/7",           # unique local
        "fe80::/10",          # link-local
        "ff00::/8",           # multicast
    )
]


def clean_http_url(value, *, allow_empty: bool = True,
                   allow_local_uploads: bool = False) -> str | None:
    """Return the stripped URL when it is storable, else None.

    Storable = empty (when allowed), an http/https URL with a host,
    or — for image lists — our own ``/uploads/...`` relative path.
    Anything else (javascript:, data:, //host, credentials in URL,
    whitespace/control characters) returns None.
    """
    url = str(value or "").strip()
    if not url:
        return "" if allow_empty else None
    if allow_local_uploads and url.startswith("/uploads/"):
        return url
    # Control characters (tab/newline inside a scheme is a classic
    # "java\tscript:" smuggling trick) are rejected; an ordinary
    # space in a path is tolerated, browsers percent-encode it.
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return url


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # Unwrap IPv4-mapped / 6to4 / Teredo embeddings before checking.
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            ip = ip.teredo[1]
    if ip.is_unspecified or ip.is_loopback or ip.is_link_local \
            or ip.is_multicast:
        return True
    return any(ip.version == net.version and ip in net
               for net in _BLOCKED_NETWORKS)


def validate_public_http_url(url: str) -> str:
    """Raise ValueError unless ``url`` is http/https and every address
    its host resolves to is public. Returns the URL unchanged."""
    cleaned = clean_http_url(url, allow_empty=False)
    if cleaned is None:
        raise ValueError("只允许 http/https 链接")
    parsed = urlparse(cleaned)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _ip_is_blocked(literal):
            raise ValueError("目标地址是内网/保留地址，已拒绝")
        return cleaned
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, ValueError) as exc:
        raise ValueError("域名无法解析，已拒绝") from exc
    if not infos:
        raise ValueError("域名无法解析，已拒绝")
    for info in infos:
        sockaddr = info[4]
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError as exc:
            raise ValueError("域名解析结果异常，已拒绝") from exc
        if _ip_is_blocked(ip):
            raise ValueError("目标地址是内网/保留地址，已拒绝")
    return cleaned


def is_public_http_url(url: str) -> bool:
    try:
        validate_public_http_url(url)
        return True
    except ValueError:
        return False


_FORMULA_PREFIXES = ("=", "+", "-", "@")


def sanitize_spreadsheet_cell(value):
    """Prefix a leading single quote to formula-looking strings."""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \t\r\n")
    if stripped[:1] in _FORMULA_PREFIXES:
        return "'" + value
    return value


def sanitize_spreadsheet_row(row) -> list:
    return [sanitize_spreadsheet_cell(v) for v in row]
