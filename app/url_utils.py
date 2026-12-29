"""Canonical node URL handling to prevent duplicate nodes."""

from urllib.parse import urlsplit, urlunsplit

DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_node_url(raw):
    """Return a canonical base URL for an Ollama node.

    Normalization: trims whitespace/trailing slashes, lowercases scheme and
    hostname, drops default ports (http:80, https:443) and removes empty
    query/fragment. Preserves a reverse-proxy path prefix.
    Raises ValueError for unsupported or unsafe URLs.
    """
    if not isinstance(raw, str):
        raise ValueError("url required")
    s = raw.strip()
    if not s:
        raise ValueError("url required")
    parts = urlsplit(s)
    scheme = (parts.scheme or "").lower()
    if scheme not in DEFAULT_PORTS:
        raise ValueError("url must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("url must not contain query or fragment")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("invalid url port")
    host = parts.hostname
    if not host:
        raise ValueError("url host required")
    host = host.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None and port != DEFAULT_PORTS[scheme]:
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = (parts.path or "").rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))
