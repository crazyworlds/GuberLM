"""Detection of suspicious upstream response content.

The scanner observes/accumulates text from upstream responses. When blocking is
enabled (default), a matched response is not delivered: the request fails over
to another node and the offending node is quarantined (excluded from
balancing) for a configurable period. Matches are also logged/persisted.
"""

import logging
import re

from . import database, settings

logger = logging.getLogger("guberlm.response_filter")


def has_patterns():
    """True when the response filter has at least one usable term/regex."""
    if not settings.get("RESPONSE_FILTER_ENABLED"):
        return False
    for term in settings.get("RESPONSE_FILTER_TERMS"):
        if str(term).strip():
            return True
    for pat in settings.get("RESPONSE_FILTER_REGEXES"):
        pat = str(pat)
        if not pat:
            continue
        try:
            re.compile(pat)
        except re.error:
            continue
        return True
    return False


def extract_text_from_ollama_payload(obj):
    """Best-effort text extraction from native Ollama response/chunk JSON."""
    parts = []
    if isinstance(obj, dict):
        msg = obj.get("message")
        if isinstance(msg, dict):
            for key in ("content", "thinking"):
                val = msg.get(key)
                if isinstance(val, str):
                    parts.append(val)
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    parts.append(args)
        for key in ("response", "thinking", "error"):
            val = obj.get(key)
            if isinstance(val, str):
                parts.append(val)
    elif isinstance(obj, str):
        parts.append(obj)
    return "\n".join(p for p in parts if p)


class ResponseScanner:
    def __init__(self):
        self.enabled = bool(settings.get("RESPONSE_FILTER_ENABLED"))
        self.terms = [str(t).strip().lower() for t in settings.get("RESPONSE_FILTER_TERMS")
                      if str(t).strip()]
        self.regexes = []
        for pat in settings.get("RESPONSE_FILTER_REGEXES"):
            pat = str(pat)
            if not pat:
                continue
            try:
                # Regexes are case-sensitive by default (use (?i) if needed);
                # terms above are always matched case-insensitively.
                self.regexes.append((pat, re.compile(pat)))
            except re.error:
                continue
        self.max_chars = max(1024, int(settings.get("RESPONSE_FILTER_MAX_CHARS")))
        self.active = bool(self.terms or self.regexes)
        self.text = ""
        self.matches = []
        self._seen = set()

    def feed(self, text):
        if not self.enabled or not self.active or not isinstance(text, str) or not text:
            return
        try:
            remaining = self.max_chars - len(self.text)
            if remaining <= 0:
                return
            self.text += text[:remaining]
            lower = self.text.lower()
            for term in self.terms:
                if term in self._seen:
                    continue
                if term in lower:
                    self._seen.add(term)
                    self.matches.append({
                        "type": "term", "pattern": term, "match": term,
                    })
            for pat, rx in self.regexes:
                key = "re:" + pat
                if key in self._seen:
                    continue
                m = rx.search(self.text)
                if m:
                    self._seen.add(key)
                    self.matches.append({
                        "type": "regex", "pattern": pat,
                        "match": m.group(0)[:200],
                    })
        except Exception:
            # Detection must never interfere with proxying.
            pass

    def has_matches(self):
        return bool(self.matches)

    def snippet(self):
        if not self.matches or not self.text:
            return ""
        try:
            idx = None
            lower = self.text.lower()
            for m in self.matches:
                if m.get("type") == "term":
                    pos = lower.find(m["pattern"])
                else:
                    mm = re.search(m["pattern"], self.text)
                    pos = mm.start() if mm else None
                if pos is not None and (idx is None or pos < idx):
                    idx = pos
            if idx is None:
                idx = 0
            start = max(0, idx - 80)
            end = min(len(self.text), idx + 220)
            return self.text[start:end]
        except Exception:
            return self.text[:300]


async def quarantine_node(state, db, node_id, reason=""):
    """Exclude a node from balancing for the configured quarantine period."""
    if not node_id:
        return None
    seconds = int(settings.get("RESPONSE_FILTER_QUARANTINE_SECONDS"))
    if seconds <= 0:
        return None
    router = getattr(state, "router", None) if state is not None else None
    if router is None or not hasattr(router, "quarantine_node"):
        return None
    until = router.quarantine_node(node_id, seconds, reason=reason)
    try:
        await database.save_node_quarantine(db, node_id, until, reason=reason)
    except Exception:
        pass
    return until


async def record_alert_if_needed(db, scanner, *, request_id, endpoint, model,
                                 node_id=None, node_name=None, stream=False,
                                 state=None, quarantine=False):
    """Persist one alert per request if the scanner matched suspicious text."""
    if scanner is None or not scanner.has_matches():
        return None
    try:
        markers = list(scanner.matches)
        labels = [str(m.get("match") or m.get("pattern") or "") for m in markers]
        async with database.write_transaction(db):
            await database.record_response_alert(db, {
                "request_id": request_id,
                "endpoint": endpoint,
                "model": model,
                "node_id": node_id,
                "node_name": node_name,
                "stream": 1 if stream else 0,
                "markers": markers,
                "snippet": scanner.snippet(),
            })
            until = None
            if quarantine and node_id:
                until = await quarantine_node(
                    state, db, node_id,
                    reason=("response filter: " + ", ".join(labels))[:500])
        logger.warning(
            "response filter matched request=%s node=%s model=%s markers=%s%s",
            request_id, node_name, model, labels,
            (" quarantined_until=%s" % int(until)) if until else "")
        return until
    except Exception:
        return None
