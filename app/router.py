"""Routing core: ranking, in-flight balancing, cooldowns, limit learning, failover."""

import collections
import copy
import json
import math
import re
import time

import httpx
from fastapi import HTTPException

from . import database, ollama_client, response_filter as filter_mod, settings

def __getattr__(name):
    # Backwards-compatible dynamic attributes (values may change at runtime).
    if name == "NEUTRAL_SUCCESS":
        return settings.get("ROUTER_NEUTRAL_SUCCESS")
    if name == "W_SUCCESS":
        return settings.get("ROUTER_W_SUCCESS")
    if name == "W_TPS":
        return settings.get("ROUTER_W_TPS")
    if name == "W_TTFT":
        return settings.get("ROUTER_W_TTFT")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

RETRYABLE_STATUSES = {405, 429}
LIMIT_KEYS = ("num_predict", "num_ctx")

_NUM_PREDICT_RE = re.compile(r"num_predict[^\d]{0,40}(\d+)")
_NUM_CTX_RE = re.compile(r"num_ctx[^\d]{0,40}(\d+)")
_CONTEXT_RE = re.compile(r"context(?:\s+(?:length|window|size))?[^\d]{0,40}(\d+)")
_MAX_RE = re.compile(r"(?:maximum|max|limit)[^\d]{0,40}(\d+)")


def is_limit_error(message: str) -> bool:
    m = (message or "").lower()
    if "num_predict" in m or "num_ctx" in m:
        return True
    return any(k in m for k in ("context length", "context limit", "maximum", "too large", "exceeds"))


def is_oom_error(message: str) -> bool:
    m = (message or "").lower()
    return any(k in m for k in (
        "out of memory", "oom", "vram", "not enough memory", "memory allocation",
        "cuda error", "failed to allocate", "insufficient memory"))


def is_prompt_too_long(message: str) -> bool:
    m = (message or "").lower()
    if "num_predict" in m or "num_ctx" in m:
        return False
    if "prompt" in m and any(k in m for k in ("too long", "exceed", "length", "context")):
        return True
    if "input length" in m and "exceed" in m:
        return True
    return False


def parse_limit_message(message: str) -> dict:
    m = (message or "").lower()
    out = {}
    mp = _NUM_PREDICT_RE.search(m)
    if mp:
        out["num_predict"] = int(mp.group(1))
    mc = _NUM_CTX_RE.search(m)
    if mc:
        out["num_ctx"] = int(mc.group(1))
    if "num_predict" in m and "num_predict" not in out:
        mm = _MAX_RE.search(m)
        if mm:
            out["num_predict"] = int(mm.group(1))
    if ("num_ctx" in m or "context" in m) and "num_ctx" not in out:
        mm = _CONTEXT_RE.search(m) or _MAX_RE.search(m)
        if mm:
            out["num_ctx"] = int(mm.group(1))
    return out


def parse_context_limit(message: str):
    """Best-effort maximum context extracted from a prompt-too-long error."""
    parsed = parse_limit_message(message)
    return parsed.get("num_ctx") or parsed.get("num_predict")


def clean_upstream_error(message: str) -> str:
    """Extract a readable message from an upstream JSON error envelope."""
    s = (message or "").strip()
    for _ in range(3):
        if not (s.startswith("{") and s.endswith("}")):
            break
        try:
            obj = json.loads(s)
        except Exception:
            break
        if not isinstance(obj, dict) or "error" not in obj:
            break
        err = obj.get("error")
        if isinstance(err, str):
            s = err.strip()
        elif isinstance(err, dict) and err.get("message") is not None:
            s = str(err["message"]).strip()
        else:
            break
    return s


def describe_exception(exc) -> str:
    """Readable error text for exceptions whose str() is empty (e.g. Timeout)."""
    text = str(exc).strip()
    name = type(exc).__name__
    if isinstance(exc, httpx.TimeoutException):
        detail = text or "upstream request timed out"
        return f"{name}: {detail} (read timeout {settings.get("UPSTREAM_READ_TIMEOUT"):g}s)"
    if text:
        return f"{name}: {text}"
    return name


def is_connection_error(exc) -> bool:
    """True for errors meaning the node itself could not be reached."""
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))


def make_error(status: int, message: str, style: str = "ollama", code: str | None = None):
    message = clean_upstream_error(message)
    if style == "openai":
        if code is None:
            code = "invalid_request_error" if status < 500 else "upstream_error"
        err_type = "invalid_request_error" if status < 500 else "upstream_error"
        return HTTPException(status_code=status, detail={"error": {
            "message": message, "type": err_type, "code": code}})
    return HTTPException(status_code=status, detail={"error": message})


class Router:
    def __init__(self):
        self.in_flight = {}   # node_id -> int
        self.active_requests = {}  # request_id -> live info
        self.activity_log = collections.deque()  # recent request lifecycles
        self.cooldowns = {}   # (node_id, model) -> until ts
        self.node_cooldowns = {}  # node_id -> until ts (short network cooldown)
        self.node_cooldown_errors = {}  # node_id -> last connection error
        self.node_quarantine = {}  # node_id -> until ts (content filter)
        self.limits = {}      # (node_id, model) -> {max_num_predict, max_num_ctx}
        self.stats = {}       # (node_id, model) -> {successes, failures, ttft, tps}
        self.sticky_sessions = {}  # session_id -> (node_id, last_used_ts)

    # ----- in-flight -----

    def inc(self, node_id):
        self.in_flight[node_id] = self.in_flight.get(node_id, 0) + 1

    def dec(self, node_id):
        v = self.in_flight.get(node_id, 0)
        if v > 0:
            self.in_flight[node_id] = v - 1

    # ----- live active request tracking -----

    def _prune_activity(self, now):
        cutoff = now - max(settings.get("LIVE_WINDOW_MAX_SECONDS") + 60, 120)
        log = self.activity_log
        while log and log[0].get("finished") is not None and log[0]["finished"] < cutoff:
            log.popleft()
        # Safety cap for extreme traffic bursts: drop oldest finished entries.
        while len(log) > 200000:
            if log[0].get("finished") is None:
                break
            log.popleft()

    def begin_request(self, request_id, endpoint, model, started, stream=False):
        if not request_id:
            return
        now = time.time()
        self._prune_activity(now)
        rec = {
            "id": request_id, "endpoint": endpoint, "model": model,
            "started": started, "finished": None, "node_id": None,
            "node_name": None, "attempt": 0, "stream": bool(stream),
        }
        self.active_requests[request_id] = rec
        self.activity_log.append(rec)

    def set_active_node(self, request_id, node_id, node_name, attempt):
        info = self.active_requests.get(request_id)
        if info is not None:
            info["node_id"] = node_id
            info["node_name"] = node_name
            info["attempt"] = attempt

    def end_request(self, request_id):
        if not request_id:
            return
        rec = self.active_requests.pop(request_id, None)
        if rec is not None and rec.get("finished") is None:
            rec["finished"] = time.time()
        self._prune_activity(time.time())

    # ----- cooldowns and limits -----

    def in_cooldown(self, node_id, model):
        until = self.cooldowns.get((node_id, model))
        return until is not None and until > time.time()

    def set_cooldown(self, node_id, model, seconds):
        self.cooldowns[(node_id, model)] = time.time() + seconds

    # ----- node-level network cooldown -----

    def node_cooldown_until(self, node_id):
        if node_id is None:
            return None
        nid = int(node_id)
        until = self.node_cooldowns.get(nid)
        if until is None:
            return None
        if until <= time.time():
            self.node_cooldowns.pop(nid, None)
            self.node_cooldown_errors.pop(nid, None)
            return None
        return until

    def node_in_cooldown(self, node_id):
        return self.node_cooldown_until(node_id) is not None

    def set_node_cooldown(self, node_id, seconds, error=None):
        if node_id is None:
            return None
        nid = int(node_id)
        until = time.time() + max(0, seconds)
        self.node_cooldowns[nid] = until
        if error:
            self.node_cooldown_errors[nid] = str(error)[:2000]
        return until

    def clear_node_cooldown(self, node_id):
        if node_id is not None:
            nid = int(node_id)
            self.node_cooldowns.pop(nid, None)
            self.node_cooldown_errors.pop(nid, None)

    # ----- node quarantine (response content filter) -----

    def quarantine_node(self, node_id, seconds, reason=""):
        if node_id is None:
            return None
        until = time.time() + max(0, int(seconds))
        self.node_quarantine[int(node_id)] = until
        return until

    def clear_quarantine(self, node_id):
        if node_id is not None:
            self.node_quarantine.pop(int(node_id), None)

    def sticky_node(self, session_id):
        if not session_id:
            return None
        entry = self.sticky_sessions.get(session_id)
        if not entry:
            return None
        node_id, last = entry
        ttl = settings.get("STICKY_SESSION_TTL_SECONDS")
        if time.time() - last > ttl:
            self.sticky_sessions.pop(session_id, None)
            return None
        return node_id

    def set_sticky(self, session_id, node_id):
        if session_id and node_id is not None:
            self.sticky_sessions[session_id] = (int(node_id), time.time())

    def clear_sticky(self, session_id):
        if session_id:
            self.sticky_sessions.pop(session_id, None)

    def node_quarantined_until(self, node_id):
        if node_id is None:
            return None
        nid = int(node_id)
        until = self.node_quarantine.get(nid)
        if until is None:
            return None
        if until <= time.time():
            self.node_quarantine.pop(nid, None)
            return None
        return until

    def get_limit(self, node_id, model):
        return self.limits.get((node_id, model))

    def learn_limit(self, node_id, model, message, requested_options=None):
        m = (message or "").lower()
        parsed = parse_limit_message(message)
        lim = self.limits.setdefault((node_id, model), {})
        ratio = settings.get("FALLBACK_LIMIT_REDUCTION_RATIO")
        if "num_predict" in m:
            val = parsed.get("num_predict")
            if val is None:
                rv = (requested_options or {}).get("num_predict")
                if isinstance(rv, (int, float)):
                    val = max(settings.get("FALLBACK_MIN_NUM_PREDICT"), int(rv * ratio))
            if val is not None:
                prev = lim.get("max_num_predict")
                lim["max_num_predict"] = min(prev, val) if prev else val
        if "num_ctx" in m or "context" in m:
            val = parsed.get("num_ctx")
            if val is None:
                rv = (requested_options or {}).get("num_ctx")
                if isinstance(rv, (int, float)):
                    val = max(settings.get("FALLBACK_MIN_NUM_CTX"), int(rv * ratio))
            if val is not None:
                prev = lim.get("max_num_ctx")
                lim["max_num_ctx"] = min(prev, val) if prev else val
        if not lim and parsed:
            if "num_predict" in parsed:
                lim["max_num_predict"] = parsed["num_predict"]
            if "num_ctx" in parsed:
                lim["max_num_ctx"] = parsed["num_ctx"]
        return lim

    # ----- stats -----

    def record_success(self, node_id, model, ttft_ms=None, tps=None):
        st = self.stats.setdefault((node_id, model), {
            "successes": 0, "failures": 0, "ttft": None, "tps": None})
        st["successes"] += 1
        st["last_error"] = None
        st["updated_at"] = time.time()
        alpha = settings.get("EWMA_ALPHA")
        keep = 1.0 - alpha
        if ttft_ms is not None:
            st["ttft"] = ttft_ms if st["ttft"] is None else keep * st["ttft"] + alpha * ttft_ms
        if tps is not None and tps > 0:
            st["tps"] = tps if st["tps"] is None else keep * st["tps"] + alpha * tps

    def record_failure(self, node_id, model, error=None):
        st = self.stats.setdefault((node_id, model), {
            "successes": 0, "failures": 0, "ttft": None, "tps": None})
        st["failures"] += 1
        st["updated_at"] = time.time()
        if error is not None:
            st["last_error"] = str(error)[:2000]

    def _success_score(self, node_id, model):
        st = self.stats.get((node_id, model))
        s = st.get("successes", 0) if st else 0
        f = st.get("failures", 0) if st else 0
        prior = settings.get("ROUTER_SUCCESS_PRIOR")
        neutral = settings.get("ROUTER_NEUTRAL_SUCCESS")
        if prior <= 0:
            return s / (s + f) if (s + f) else neutral
        # Prior-smoothed rate: failures hurt early, successes saturate.
        return (s + prior * neutral) / (s + f + prior)

    # ----- ranking -----

    def rank(self, candidates):
        """Rank candidates by per-(node, model) speed, reliability and load.

        Each candidate dict: priority, loaded, in_flight, success, tps, ttft,
        samples, updated_at, node_id, url.

        Priority is a bounded bonus (ROUTER_W_PRIORITY), not a hard tier, so a
        fast node can beat a slower higher-priority one unless the operator
        raises the weight explicitly.
        """
        if not candidates:
            return []
        return self._sort_pool(candidates)

    def _sort_pool(self, pool):
        now = time.time()
        neutral_success = settings.get("ROUTER_NEUTRAL_SUCCESS")
        w_success = settings.get("ROUTER_W_SUCCESS")
        w_tps = settings.get("ROUTER_W_TPS")
        w_ttft = settings.get("ROUTER_W_TTFT")
        w_priority = settings.get("ROUTER_W_PRIORITY")
        loaded_bonus = settings.get("ROUTER_LOADED_BONUS")
        inflight_penalty = settings.get("ROUTER_INFLIGHT_PENALTY")
        unknown_speed = settings.get("ROUTER_UNKNOWN_SPEED")
        min_samples = max(1, int(settings.get("ROUTER_MIN_SAMPLES")))
        stats_ttl = int(settings.get("ROUTER_STATS_TTL_SECONDS"))
        ttft_good = max(1.0, float(settings.get("ROUTER_TTFT_GOOD_MS")))
        ttft_max = max(ttft_good + 1.0, float(settings.get("ROUTER_TTFT_MAX_MS")))
        tps_target = max(0.1, float(settings.get("ROUTER_TPS_TARGET")))
        ttft_log_span = math.log1p(ttft_max / ttft_good)
        prefer_loaded = settings.get("PREFER_LOADED_ACROSS_PRIORITIES")
        penalize_inflight = settings.get("ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION")
        max_priority = max((max(0, int(c.get("priority") or 0)) for c in pool),
                           default=0)

        def ttft_score(ms):
            if ms is None:
                return None
            if ms <= 0:
                return 1.0
            # Log scale from 1.0 at <= ttft_good to 0.0 at >= ttft_max.
            raw = 1.0 - math.log1p(float(ms) / ttft_good) / ttft_log_span
            return max(0.0, min(1.0, raw))

        def tps_score(tps):
            if tps is None or tps <= 0:
                return None
            return float(tps) / (float(tps) + tps_target)

        def metric_term(c, measured):
            if measured is None:
                return unknown_speed
            updated_at = c.get("updated_at")
            if stats_ttl > 0 and updated_at is not None and now - updated_at > stats_ttl:
                return unknown_speed
            samples = c.get("samples")
            if samples is None:
                samples = 1 if (c.get("ttft") is not None or c.get("tps") is not None) else 0
            trust = min(1.0, max(0.0, float(samples)) / min_samples)
            return trust * measured + (1.0 - trust) * unknown_speed

        def score(c):
            ttft_term = metric_term(c, ttft_score(c.get("ttft")))
            tps_term = metric_term(c, tps_score(c.get("tps")))
            total = (w_success * c.get("success", neutral_success)
                     + w_tps * tps_term
                     + w_ttft * ttft_term)
            if c.get("loaded"):
                total += 1.0 if prefer_loaded else loaded_bonus
            priority = max(0, int(c.get("priority") or 0))
            if w_priority and max_priority > 0:
                total += w_priority * priority / max_priority
            if penalize_inflight:
                total -= inflight_penalty * c.get("in_flight", 0)
            return total

        def sort_key(c):
            return (-score(c), c.get("in_flight", 0),
                    c.get("node_id", 0), c.get("url", ""))

        return sorted(pool, key=sort_key)

    def update_tps(self, node_id, model, tps):
        if tps is None or tps <= 0:
            return
        st = self.stats.setdefault((node_id, model), {
            "successes": 0, "failures": 0, "ttft": None, "tps": None})
        alpha = settings.get("EWMA_ALPHA")
        keep = 1.0 - alpha
        st["updated_at"] = time.time()
        st["tps"] = tps if st["tps"] is None else keep * st["tps"] + alpha * tps

    # ----- persistence helpers -----

    async def load_from_db(self, db):
        now = time.time()
        known_quarantine_nodes = set()
        try:
            for q in await database.get_node_quarantines(db):
                qnid = int(q["node_id"])
                known_quarantine_nodes.add(qnid)
                if q.get("until") and q["until"] > now:
                    self.node_quarantine[qnid] = q["until"]
        except Exception:
            pass
        # Seed quarantine from recent content-filter alerts if the node has no
        # quarantine record yet (e.g. alerts recorded before quarantining
        # existed, or after an explicit release the row stays as until=0).
        secs = int(settings.get("RESPONSE_FILTER_QUARANTINE_SECONDS"))
        if (settings.get("RESPONSE_FILTER_ENABLED") and settings.get("RESPONSE_FILTER_BLOCK")
                and secs > 0):
            try:
                for row in await database.get_recent_alert_node_ids(db, now - secs):
                    qnid = int(row["node_id"])
                    if qnid in known_quarantine_nodes:
                        continue
                    until = float(row.get("last_ts") or 0) + secs
                    if until <= now:
                        continue
                    self.node_quarantine[qnid] = until
                    await database.save_node_quarantine(
                        db, qnid, until, reason="response filter alert")
            except Exception:
                pass
        try:
            rows = await database.get_routing_stats(db)
        except Exception:
            return
        for r in rows:
            key = (r["node_id"], r["model_name"])
            self.stats[key] = {
                "successes": r.get("successes") or 0,
                "failures": r.get("failures") or 0,
                "ttft": r.get("ttft_ewma_ms"),
                "tps": r.get("tokens_per_sec_ewma"),
                "last_error": r.get("last_error"),
                "updated_at": r.get("updated_at"),
            }
            if r.get("cooldown_until") and r["cooldown_until"] > now:
                self.cooldowns[key] = r["cooldown_until"]
            lim = {}
            if r.get("max_num_predict"):
                lim["max_num_predict"] = r["max_num_predict"]
            if r.get("max_num_ctx"):
                lim["max_num_ctx"] = r["max_num_ctx"]
            if lim:
                self.limits[key] = lim


def build_candidates(router: Router, state, model: str, include_cooled: bool = False):
    out = []
    for n in list(getattr(state, "nodes", None) or []):
        if not int(n.get("enabled", 1)):
            continue
        if not (n.get("online") or n.get("last_status") in (None, "unknown")):
            continue
        nid = n["id"]
        if router.node_quarantined_until(nid):
            continue
        if not include_cooled and (router.node_in_cooldown(nid)
                                   or router.in_cooldown(nid, model)):
            continue
        catalog = (getattr(state, "catalog", None) or {}).get(nid)
        if catalog and not any(m.get("name") == model for m in catalog):
            continue
        st = router.stats.get((nid, model), {})
        out.append({
            "node": n,
            "node_id": nid,
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "loaded": model in ((getattr(state, "ps", None) or {}).get(nid) or []),
            "in_flight": router.in_flight.get(nid, 0),
            "success": router._success_score(nid, model),
            "tps": st.get("tps"),
            "ttft": st.get("ttft"),
            "samples": int(st.get("successes") or 0) + int(st.get("failures") or 0),
            "updated_at": st.get("updated_at"),
            "url": n.get("url", ""),
        })
    return router.rank(out)


def _satisfies_explicit(lim, explicit_vals):
    if not explicit_vals:
        return True
    for key, val in explicit_vals.items():
        maxv = (lim or {}).get("max_" + key)
        if maxv is not None and isinstance(val, (int, float)) and val > maxv:
            return False
    return True


def adapt_payload(router: Router, node_id, model, payload, explicit_vals=None):
    """Return (body_copy, capped_option_names) with options capped to learned limits."""
    body = copy.deepcopy(payload)
    options = body.setdefault("options", {})
    lim = router.get_limit(node_id, model) or {}
    capped = []
    for key in LIMIT_KEYS:
        maxv = lim.get("max_" + key)
        val = options.get(key)
        if maxv is not None and isinstance(val, (int, float)) and val > maxv:
            options[key] = int(maxv)
            capped.append(key)
    return body, capped


def response_headers(request_id, node_name, retries, latency_ms, capped=None):
    h = {
        "X-GuberLM-Request-Id": str(request_id),
        "X-GuberLM-Node": str(node_name or ""),
        "X-GuberLM-Retries": str(retries),
        "X-GuberLM-Latency-Ms": str(int(latency_ms)),
    }
    if capped:
        h["X-GuberLM-Capped"] = ",".join(sorted(set(capped)))
    return h


async def open_upstream(state, *, model, path, payload, explicit_vals=None,
                        request_id="", style="ollama", endpoint="",
                        prefetch_first=False, filter_response=False,
                        session_id=""):
    """Select a node and open a streaming upstream response, with failover.

    Returns a dict with keys: client, resp, lines, node, node_id, capped,
    attempts, attempts_log, ttfb_ms, release (async callable). The in-flight
    counter is held until release() is called. When prefetch_first is true the
    first non-empty upstream line is read before returning so that an error
    before the first chunk can still trigger failover.
    """
    router = state.router
    db = state.db
    explicit_vals = explicit_vals or {}
    active_filter = bool(filter_response and settings.get("RESPONSE_FILTER_BLOCK")
                         and filter_mod.has_patterns())
    started = time.time()
    attempts = 0
    attempts_log = []
    last_error = None
    last_status = None
    last_node = None
    router.begin_request(
        request_id, endpoint or path, model, started,
        stream=bool(payload.get("stream", False)))

    async def log_and_raise(status_code, message, code=None):
        latency_ms = int((time.time() - started) * 1000)
        node_id = last_node.get("id") if isinstance(last_node, dict) else None
        await log_request_and_attempts(
            db, request_id=request_id, endpoint=endpoint or path, model=model,
            node_id=node_id, status_code=status_code, ok=False,
            attempts=attempts, retries=max(0, attempts - 1),
            latency_ms=latency_ms, error=message,
            stream=bool(payload.get("stream", False)),
            attempts_log=attempts_log,
        )
        router.end_request(request_id)
        raise make_error(status_code, message, style, code)

    def apply_network_cooldown(exc, error_text):
        router.set_cooldown(nid, model, settings.get("COOLDOWN_NETWORK_SECONDS"))
        if is_connection_error(exc) and settings.get("COOLDOWN_NODE_NETWORK_SECONDS") > 0:
            router.set_node_cooldown(
                nid, settings.get("COOLDOWN_NODE_NETWORK_SECONDS"), error_text)

    candidates = build_candidates(router, state, model)

    # Sticky sessions: prefer the node pinned to this session_id if healthy.
    if session_id and settings.get("STICKY_SESSIONS_ENABLED"):
        sticky_nid = router.sticky_node(session_id)
        if sticky_nid is not None:
            sticky_cands = [c for c in candidates if c["node_id"] == sticky_nid]
            if sticky_cands:
                candidates = sticky_cands + [c for c in candidates if c["node_id"] != sticky_nid]

    if not candidates:
        # Distinguish unknown model / offline / quarantined / all cooling.
        qparts = []
        now = time.time()
        for n in list(getattr(state, "nodes", None) or []):
            if not int(n.get("enabled", 1)):
                continue
            until = router.node_quarantined_until(n["id"])
            if not until:
                continue
            catalog = (getattr(state, "catalog", None) or {}).get(n["id"])
            if catalog and not any(m.get("name") == model for m in catalog):
                continue
            remaining = max(0, int(round(until - now)))
            qparts.append(f"{n.get('name') or n.get('id')}: {remaining}s left (quarantined)")
        all_cooled = build_candidates(router, state, model, include_cooled=True)
        if all_cooled:
            parts = []
            for c in all_cooled:
                nid = c["node_id"]
                node_until = router.node_cooldowns.get(int(nid)) or 0
                pair_until = router.cooldowns.get((nid, model)) or 0
                until = max(node_until, pair_until)
                remaining = max(0, int(round(until - now)))
                label = c["node"].get("name") or str(nid)
                part = f"{label}: {remaining}s left"
                last_err = (router.stats.get((nid, model)) or {}).get("last_error")
                if node_until > now and router.node_cooldown_errors.get(int(nid)):
                    last_err = router.node_cooldown_errors[int(nid)]
                if last_err:
                    part += f", last error: {clean_upstream_error(str(last_err))[:160]}"
                parts.append(part)
            if qparts:
                parts.extend(qparts)
            await log_and_raise(
                503,
                f"all eligible nodes for model '{model}' are cooling down ("
                + "; ".join(parts) + ")",
                "nodes_unavailable",
            )
        if qparts:
            await log_and_raise(
                503,
                f"all eligible nodes for model '{model}' are quarantined ("
                + "; ".join(qparts) + ")",
                "nodes_unavailable",
            )
        await log_and_raise(
            404 if style == "openai" else 400,
            f"model '{model}' not available on any online node",
            "model_not_found" if style == "openai" else None,
        )

    fallback_capped = []
    if explicit_vals:
        ok = [c for c in candidates
              if _satisfies_explicit(router.get_limit(c["node_id"], model), explicit_vals)]
        if ok:
            primary = ok
            fallback_capped = [c for c in candidates if c not in ok]
        else:
            primary = list(candidates)
    else:
        primary = list(candidates)

    queue = list(primary)
    limit_retry_queue = []
    fallback_queue = list(fallback_capped)
    retried_capped = set()

    while (queue or limit_retry_queue or fallback_queue) and attempts < settings.get("MAX_ATTEMPTS"):
        mode = "normal"
        if queue:
            cand = queue.pop(0)
        elif limit_retry_queue:
            cand = limit_retry_queue.pop(0)
            mode = "capped_retry"
        else:
            cand = fallback_queue.pop(0)
            mode = "capped_fallback"

        nid = cand["node_id"]
        node = cand["node"]
        if attempts > 0 and (router.node_in_cooldown(nid)
                             or router.in_cooldown(nid, model)):
            continue
        if mode == "capped_retry" and nid in retried_capped:
            continue
        if mode == "capped_retry":
            retried_capped.add(nid)

        if mode in ("capped_retry", "capped_fallback"):
            body, capped = adapt_payload(router, nid, model, payload, explicit_vals)
            lim = router.get_limit(nid, model) or {}
            # If a limit was learned during this request, body now reflects it.
            if not (lim.get("max_num_predict") or lim.get("max_num_ctx")):
                # Unknown limit: reduce by 50% with sane minimums.
                opts = body.setdefault("options", {})
                ratio = settings.get("FALLBACK_LIMIT_REDUCTION_RATIO")
                for key, minimum in (("num_predict", settings.get("FALLBACK_MIN_NUM_PREDICT")),
                                     ("num_ctx", settings.get("FALLBACK_MIN_NUM_CTX"))):
                    val = opts.get(key)
                    if isinstance(val, (int, float)):
                        opts[key] = max(minimum, int(val * ratio))
                capped = [k for k in LIMIT_KEYS if k in opts]
        else:
            body, capped = adapt_payload(router, nid, model, payload, explicit_vals)

        attempts += 1
        last_node = node
        router.set_active_node(request_id, nid, node.get("name"), attempts)
        if session_id and settings.get("STICKY_SESSIONS_ENABLED"):
            router.set_sticky(session_id, nid)
        router.inc(nid)
        client, own_client = ollama_client.get_persistent_client(state, node)
        resp = None
        keep = False
        t0 = time.time()
        try:
            req = client.build_request("POST", path, json=body)
            resp = await client.send(req, stream=True)
            ttfb_ms = int((time.time() - t0) * 1000)
            status = resp.status_code
            if status >= 400:
                raw = await resp.aread()
                err = raw.decode("utf-8", "replace")
                last_error, last_status = err, status
                attempts_log.append({
                    "attempt": attempts, "node_id": nid, "model_name": model,
                    "status_code": status, "ok": 0, "error": err[:2000],
                    "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                })
                router.record_failure(nid, model, error=err)
                oom = is_oom_error(err)
                prompt_too_long = is_prompt_too_long(err)
                cooldown_secs = None
                learned_lim = None
                if oom:
                    cooldown_secs = settings.get("COOLDOWN_OOM_SECONDS")
                    if is_limit_error(err) and not prompt_too_long:
                        learned_lim = router.learn_limit(
                            nid, model, err, body.get("options") or {})
                elif status == 404:
                    pass  # stale model on this node: try another node, no cooldown
                elif status == 400 and is_limit_error(err):
                    if not prompt_too_long:
                        learned_lim = router.learn_limit(
                            nid, model, err, body.get("options") or {})
                elif status in RETRYABLE_STATUSES or status >= 500:
                    if status == 429:
                        cooldown_secs = settings.get("COOLDOWN_RATE_LIMIT_SECONDS")
                    elif status == 405:
                        cooldown_secs = settings.get("COOLDOWN_METHOD_NOT_ALLOWED_SECONDS")
                    else:
                        cooldown_secs = settings.get("COOLDOWN_ERROR_SECONDS")
                routing_patch = {}
                if cooldown_secs is not None:
                    router.set_cooldown(nid, model, cooldown_secs)
                    routing_patch["cooldown_until"] = router.cooldowns[(nid, model)]
                if learned_lim is not None:
                    routing_patch["max_num_predict"] = learned_lim.get("max_num_predict")
                    routing_patch["max_num_ctx"] = learned_lim.get("max_num_ctx")
                try:
                    await database.record_routing_attempt(
                        db, nid, model, False, error=err, **routing_patch)
                except Exception:
                    pass
                if oom:
                    if learned_lim is not None and mode != "capped_retry":
                        limit_retry_queue.append(cand)
                    continue
                if status == 404:
                    continue
                if status == 400 and is_limit_error(err):
                    if prompt_too_long:
                        maxctx = parse_context_limit(err)
                        msg = f"prompt is too long for model '{model}' on node '{node['name']}'"
                        if maxctx:
                            msg += f" (maximum context: {maxctx})"
                        msg += ": " + clean_upstream_error(err)
                        await log_and_raise(
                            400, msg,
                            "context_length_exceeded" if style == "openai" else None)
                    if mode != "capped_retry":
                        limit_retry_queue.append(cand)
                    else:
                        last_error = (f"limit still exceeded on node '{node['name']}' for model "
                                      f"'{model}' after capping to {learned_lim}: {err}")
                        last_status = 400
                    continue
                if status in RETRYABLE_STATUSES or status >= 500:
                    continue
                # Non-retryable 4xx: return immediately, do not failover.
                code = "model_not_found" if status == 404 else "invalid_request_error"
                await log_and_raise(status, err, code)

            stream_mode = bool(payload.get("stream", False))
            prefetched_body = None
            scanner = None

            # Non-streaming content filter: read + screen before committing so a
            # blocked response can fail over without reaching the client.
            if active_filter and not stream_mode:
                raw = await resp.aread()
                try:
                    _obj = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    _obj = None
                if not (isinstance(_obj, dict) and _obj.get("error")):
                    scanner = filter_mod.ResponseScanner()
                    try:
                        scanner.feed(filter_mod.extract_text_from_ollama_payload(_obj))
                    except Exception:
                        pass
                    if scanner.has_matches():
                        [str(m.get("match") or m.get("pattern") or "")
                                  for m in scanner.matches]
                        err = "response blocked by content filter"
                        last_error, last_status = err, 502
                        attempts_log.append({
                            "attempt": attempts, "node_id": nid, "model_name": model,
                            "status_code": 200, "ok": 0, "error": err[:2000],
                            "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                        })
                        await filter_mod.record_alert_if_needed(
                            db, scanner, request_id=request_id,
                            endpoint=endpoint or path, model=model,
                            node_id=nid, node_name=node.get("name"),
                            stream=False, state=state, quarantine=True)
                        router.record_failure(nid, model, error=err)
                        try:
                            await database.record_routing_attempt(db, nid, model, False, error=err)
                        except Exception:
                            pass
                        continue
                prefetched_body = raw

            # For streaming, read the first non-empty line before committing so
            # errors before the first chunk can still fail over.
            line_iter = resp.aiter_lines()
            first_line = None
            if prefetch_first:
                try:
                    while True:
                        _ln = await line_iter.__anext__()
                        if _ln and _ln.strip():
                            first_line = _ln
                            break
                except StopAsyncIteration:
                    first_line = None
                except Exception as exc:
                    last_error = describe_exception(exc)
                    last_status = 0
                    attempts_log.append({
                        "attempt": attempts, "node_id": nid, "model_name": model,
                        "status_code": 0, "ok": 0, "error": last_error[:2000],
                        "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                    })
                    router.record_failure(nid, model, error=last_error)
                    apply_network_cooldown(exc, last_error)
                    try:
                        await database.record_routing_attempt(
                            db, nid, model, False, error=last_error,
                            cooldown_until=router.cooldowns[(nid, model)])
                    except Exception:
                        pass
                    continue

                if first_line:
                    try:
                        parsed_first = json.loads(first_line)
                    except Exception:
                        parsed_first = None
                    if isinstance(parsed_first, dict) and parsed_first.get("error"):
                        err = str(parsed_first["error"])
                        last_error, last_status = err, 502
                        attempts_log.append({
                            "attempt": attempts, "node_id": nid, "model_name": model,
                            "status_code": 502, "ok": 0, "error": err[:2000],
                            "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                        })
                        router.record_failure(nid, model, error=err)
                        routing_patch = {}
                        lim = None
                        if is_limit_error(err) and not is_prompt_too_long(err):
                            opts = body.get("options") or {}
                            lim = router.learn_limit(nid, model, err, opts)
                            routing_patch["max_num_predict"] = lim.get("max_num_predict")
                            routing_patch["max_num_ctx"] = lim.get("max_num_ctx")
                        else:
                            secs = (settings.get("COOLDOWN_OOM_SECONDS") if is_oom_error(err)
                                    else settings.get("COOLDOWN_ERROR_SECONDS"))
                            router.set_cooldown(nid, model, secs)
                            routing_patch["cooldown_until"] = router.cooldowns[(nid, model)]
                        try:
                            await database.record_routing_attempt(
                                db, nid, model, False, error=err, **routing_patch)
                        except Exception:
                            pass
                        if lim is not None:
                            if mode != "capped_retry":
                                limit_retry_queue.append(cand)
                        continue

            prefetched_lines = []
            stream_done = False
            if first_line is not None:
                prefetched_lines.append(first_line)

            # Streaming content filter: buffer a short prefix (scanning as it
            # arrives) before releasing any chunk, so a poisoned reply can be
            # dropped and failed over without reaching the client.
            if active_filter and prefetch_first:
                scanner = filter_mod.ResponseScanner()

                def _feed_line(_ln):
                    try:
                        _p = json.loads(_ln)
                    except Exception:
                        _p = None
                    if isinstance(_p, dict):
                        try:
                            scanner.feed(filter_mod.extract_text_from_ollama_payload(_p))
                        except Exception:
                            pass
                    return _p

                _seen_done = False
                for _ln in list(prefetched_lines):
                    _p = _feed_line(_ln)
                    if isinstance(_p, dict) and _p.get("done"):
                        _seen_done = True
                _prefix_limit = max(1, int(settings.get("RESPONSE_FILTER_STREAM_PREFIX_CHARS")))
                _read_error = None
                while (not _seen_done and not scanner.has_matches()
                       and len(scanner.text) < _prefix_limit):
                    try:
                        _ln = await line_iter.__anext__()
                    except StopAsyncIteration:
                        stream_done = True
                        break
                    except Exception as exc:
                        _read_error = exc
                        break
                    if not _ln:
                        continue
                    prefetched_lines.append(_ln)
                    _p = _feed_line(_ln)
                    if isinstance(_p, dict) and _p.get("done"):
                        _seen_done = True
                if _seen_done:
                    stream_done = True
                if _read_error is not None:
                    last_error = describe_exception(_read_error)
                    last_status = 0
                    attempts_log.append({
                        "attempt": attempts, "node_id": nid, "model_name": model,
                        "status_code": 0, "ok": 0, "error": last_error[:2000],
                        "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                    })
                    router.record_failure(nid, model, error=last_error)
                    apply_network_cooldown(_read_error, last_error)
                    try:
                        await database.record_routing_attempt(
                            db, nid, model, False, error=last_error,
                            cooldown_until=router.cooldowns[(nid, model)])
                    except Exception:
                        pass
                    continue
                if scanner.has_matches():
                    [str(m.get("match") or m.get("pattern") or "")
                              for m in scanner.matches]
                    err = "response blocked by content filter"
                    last_error, last_status = err, 502
                    attempts_log.append({
                        "attempt": attempts, "node_id": nid, "model_name": model,
                        "status_code": 200, "ok": 0, "error": err[:2000],
                        "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
                    })
                    await filter_mod.record_alert_if_needed(
                        db, scanner, request_id=request_id,
                        endpoint=endpoint or path, model=model,
                        node_id=nid, node_name=node.get("name"),
                        stream=True, state=state, quarantine=True)
                    router.record_failure(nid, model, error=err)
                    try:
                        await database.record_routing_attempt(db, nid, model, False, error=err)
                    except Exception:
                        pass
                    continue

            if prefetch_first or first_line is not None:
                ttfb_ms = int((time.time() - t0) * 1000)

            async def _combined_lines(_lines=prefetched_lines, _it=line_iter,
                                      _done=stream_done):
                for _l in _lines:
                    yield _l
                if not _done:
                    async for _l in _it:
                        yield _l

            # Success: keep stream open; in-flight released by caller.
            router.record_success(nid, model, ttft_ms=ttfb_ms)
            try:
                await database.record_routing_attempt(
                    db, nid, model, True, ttft_ms=ttfb_ms, cooldown_until=None)
            except Exception:
                pass
            attempts_log.append({
                "attempt": attempts, "node_id": nid, "model_name": model,
                "status_code": status, "ok": 1, "error": None,
                "latency_ms": ttfb_ms, "ttft_ms": ttfb_ms, "ts": time.time(),
            })
            keep = True
            capped_flags = list(capped or [])

            _released = False

            async def release(_client=client, _resp=resp, _nid=nid, _own=own_client):
                nonlocal _released
                if _released:
                    return
                _released = True
                router.end_request(request_id)
                router.dec(_nid)
                try:
                    await _resp.aclose()
                except Exception:
                    pass
                if _own:
                    try:
                        await _client.aclose()
                    except Exception:
                        pass

            return {
                "client": client, "resp": resp, "lines": _combined_lines(),
                "node": node, "node_id": nid,
                "capped": capped_flags, "attempts": attempts,
                "attempts_log": attempts_log, "ttfb_ms": ttfb_ms,
                "started": started, "release": release,
                "prefetched_body": prefetched_body, "scanner": scanner,
            }
        except HTTPException:
            raise
        except Exception as exc:
            last_error = describe_exception(exc)
            last_status = 0
            attempts_log.append({
                "attempt": attempts, "node_id": nid, "model_name": model,
                "status_code": 0, "ok": 0, "error": last_error[:2000],
                "latency_ms": int((time.time() - t0) * 1000), "ts": time.time(),
            })
            router.record_failure(nid, model, error=last_error)
            apply_network_cooldown(exc, last_error)
            try:
                await database.record_routing_attempt(
                    db, nid, model, False, error=last_error,
                    cooldown_until=router.cooldowns[(nid, model)])
            except Exception:
                pass
            continue
        finally:
            if not keep:
                router.dec(nid)
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                if own_client:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

    node_name = last_node.get("name") if last_node else None
    if last_status == 400:
        await log_and_raise(400, last_error or "request rejected by upstream")
    # all attempts failed
    status = 502
    if last_error and ("limit" in last_error.lower() or "num_predict" in last_error.lower()):
        status = 400
    await log_and_raise(
        status,
        (f"all {attempts} attempts failed for model '{model}'"
         + (f" (last node: {node_name})" if node_name else "")
         + (f": {clean_upstream_error(last_error)}" if last_error else "")),
        "upstream_error" if style == "openai" else None,
    )


async def log_request_and_attempts(db, *, request_id, endpoint, model, node_id,
                                   status_code, ok, attempts, retries, latency_ms,
                                   ttft_ms=None, prompt_tokens=None, completion_tokens=None,
                                   error=None, stream=False, attempts_log=None):
    try:
        await database.log_request_and_attempts(db, {
            "id": request_id, "ts": time.time(), "endpoint": endpoint, "model": model,
            "node_id": node_id, "status": "ok" if ok else "error",
            "status_code": status_code, "ok": 1 if ok else 0, "attempts": attempts,
            "retries": retries, "latency_ms": latency_ms, "ttft_ms": ttft_ms,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "error": (error[:2000] if error else None), "stream": 1 if stream else 0,
        }, attempts_log)
    except Exception:
        pass
