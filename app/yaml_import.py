import yaml

from . import settings
from .url_utils import normalize_node_url


def _parse_duration(value, default):
    """Accept seconds as int/float or duration strings like '5s', '2m', '500ms'."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return max(1, int(value))
    s = str(value).strip().lower()
    try:
        if s.endswith("ms"):
            return max(1, int(float(s[:-2]) / 1000.0) or 1)
        if s.endswith("s"):
            return max(1, int(float(s[:-1])))
        if s.endswith("m"):
            return max(1, int(float(s[:-1]) * 60))
        if s.endswith("h"):
            return max(1, int(float(s[:-1]) * 3600))
        return max(1, int(float(s)))
    except Exception:
        return default


def parse_endpoints(text):
    data = yaml.safe_load(text) or {}
    endpoints = None
    if isinstance(data, dict):
        if "discovery" in data and isinstance(data["discovery"], dict):
            st = data["discovery"].get("static", {})
            if isinstance(st, dict):
                endpoints = st.get("endpoints")
        if endpoints is None:
            endpoints = data.get("endpoints")
        if endpoints is None and isinstance(data.get("static"), dict):
            endpoints = data["static"].get("endpoints")
    if not endpoints or not isinstance(endpoints, list):
        return []
    out = []
    for e in endpoints:
        if not isinstance(e, dict):
            continue
        url = e.get("url") or e.get("endpoint") or e.get("address")
        if not url:
            continue
        try:
            url = normalize_node_url(str(url))
        except ValueError:
            continue
        name = e.get("name") or e.get("alias") or url.split("//")[-1].split("/")[0]
        default_priority = int(settings.get("DEFAULT_PRIORITY"))
        try:
            priority = int(e.get("priority", default_priority))
        except Exception:
            priority = default_priority
        entry = {
            "name": str(name),
            "url": url,
            "type": e.get("type", "ollama"),
            "priority": priority,
            "insecure_skip_verify": int(bool(e.get("insecure_skip_verify", True))),
            "check_interval": _parse_duration(
                e.get("check_interval"), settings.get("CHECK_INTERVAL_DEFAULT")),
            "check_timeout": _parse_duration(
                e.get("check_timeout"), settings.get("CHECK_TIMEOUT_DEFAULT")),
        }
        api_key = e.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            entry["api_key"] = api_key.strip()
        out.append(entry)
    return out