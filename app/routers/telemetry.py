"""Live/history dashboard telemetry, alerts and request log endpoints."""

import time

from fastapi import APIRouter, HTTPException, Query, Request

from .. import database, settings
from .. import deps

router = APIRouter()


def _usage_view(raw):
    raw = raw or {}
    ok = int(raw.get("ok") or 0)
    fail = int(raw.get("fail") or 0)
    total = int(raw.get("requests") or 0)
    gen_ms = float(raw.get("gen_ms") or 0)
    gen_tokens = int(raw.get("gen_tokens") or 0)
    avg_latency = raw.get("avg_latency_ms")
    avg_ttft = raw.get("avg_ttft_ms")
    prompt_tokens = int(raw.get("prompt_tokens") or 0)
    completion_tokens = int(raw.get("completion_tokens") or 0)
    return {
        "requests": total,
        "ok": ok,
        "fail": fail,
        "success_rate": round(ok / total, 4) if total else None,
        "failovers": int(raw.get("failovers") or 0),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "avg_latency_ms": round(avg_latency, 1) if avg_latency is not None else None,
        "avg_ttft_ms": round(avg_ttft, 1) if avg_ttft is not None else None,
        "tokens_per_sec": (round(gen_tokens / (gen_ms / 1000.0), 2)
                           if gen_ms > 0 and gen_tokens > 0 else None),
    }


async def _attach_attempts(app, rows, node_names, db=None):
    if not rows:
        return rows
    db = db or deps.read_db(app)
    grouped = await database.get_attempts_for_requests(
        db, [r.get("id") for r in rows])
    for r in rows:
        attempts = grouped.get(r.get("id"), [])
        for a in attempts:
            a["node_name"] = node_names.get(a.get("node_id"))
        r["attempts_detail"] = attempts
        r["node_name"] = node_names.get(r.get("node_id"))
    return rows


def _node_loaded_models(app, nid):
    return list(app.state.ps.get(nid, []) or [])


def _node_loaded_vram_bytes(app, nid, loaded):
    total = 0
    names = set(loaded)
    for m in (app.state.catalog.get(nid, []) or []):
        if m.get("name") in names and m.get("size"):
            total += int(m["size"])
    return total


def _concurrency_stats(activity, since, now, bucket_seconds, buckets):
    """Peak/avg concurrency from in-memory request lifecycles in the window."""
    recs = []
    node_events = {}
    for rec in activity:
        started = rec.get("started")
        if started is None:
            continue
        finished = rec.get("finished")
        s = float(started)
        e = float(finished) if finished is not None else float(now)
        if e <= since or s >= now:
            continue
        cs = max(s, since)
        ce = min(e, now)
        if ce <= cs:
            continue
        recs.append((s, e, rec))
        if rec.get("node_id") is not None:
            evs = node_events.setdefault(rec["node_id"], [])
            evs.append((cs, 1))
            evs.append((ce, -1))

    bucket_events = [[] for _ in range(buckets)]
    bucket_overlap = [0] * buckets
    bucket_started = [0] * buckets
    window_events = []
    active_seconds = 0.0
    for s, e, _rec in recs:
        cs = max(s, since)
        ce = min(e, now)
        window_events.append((cs, 1))
        window_events.append((ce, -1))
        active_seconds += ce - cs
        if since <= s < now:
            bi = min(buckets - 1, max(0, int((s - since) // bucket_seconds)))
            bucket_started[bi] += 1
        s_idx = max(0, int((s - since) // bucket_seconds))
        e_idx = min(buckets - 1, max(0, int((e - 1e-6 - since) // bucket_seconds)))
        if s_idx > e_idx:
            continue
        for bi in range(s_idx, e_idx + 1):
            b_start = since + bi * bucket_seconds
            b_end = min(now, b_start + bucket_seconds)
            ls = max(s, b_start)
            le = min(e, b_end)
            if le > ls:
                bucket_events[bi].append((ls, 1))
                bucket_events[bi].append((le, -1))
                bucket_overlap[bi] += 1

    def sweep(events):
        if not events:
            return 0, 0.0
        events.sort(key=lambda x: (x[0], x[1]))
        active = 0
        peak = 0
        prev_t = events[0][0]
        area = 0.0
        for t, d in events:
            if t > prev_t:
                area += active * (t - prev_t)
                prev_t = t
            active += d
            if active > peak:
                peak = active
        return peak, area

    peak_all, _ = sweep(window_events)
    bucket_peaks = []
    bucket_avg = []
    for evs in bucket_events:
        peak, area = sweep(evs)
        bucket_peaks.append(peak)
        bucket_avg.append(round(area / max(1e-6, float(bucket_seconds)), 2))
    node_peaks = {}
    for nid, evs in node_events.items():
        node_peaks[nid] = sweep(evs)[0]
    started_requests = sum(bucket_started)
    return {
        "in_flight_peak": peak_all,
        "in_flight_avg": round(active_seconds / max(1.0, float(now - since)), 2),
        "started_requests": started_requests,
        "bucket_peaks": bucket_peaks,
        "bucket_avg": bucket_avg,
        "bucket_started": bucket_started,
        "bucket_overlap": bucket_overlap,
        "node_peaks": node_peaks,
    }


@router.get("/api/live")
async def api_live(
    request: Request,
    window: int | None = Query(None, ge=1),
):
    """Short-window (default 30s) live usage and current cluster state."""
    app = request.app
    max_window = int(settings.get("LIVE_WINDOW_MAX_SECONDS"))
    if window is not None and int(window) > max_window:
        raise HTTPException(
            status_code=422,
            detail=f"window must be <= {max_window} seconds")
    win = int(window or settings.get("LIVE_WINDOW_SECONDS"))
    win = max(1, min(win, max_window))
    now = time.time()
    since = now - win
    db = deps.read_db(app)
    nodes = list(deps.nodes(app))
    node_names = {n["id"]: n["name"] for n in nodes}
    routing = app.state.router

    usage_summary = _usage_view(await database.get_usage_summary(db, since))
    usage_nodes = {r["node_id"]: r for r in await database.get_usage_by_node(db, since)}
    usage_models = await database.get_usage_by_model(db, since)
    failed_attempts = {r["node_id"]: int(r.get("failed_attempts") or 0)
                       for r in await database.get_failed_attempts_by_node(db, since)}
    status_summary = {r["node_id"]: r for r in await database.get_node_status_summary(db, since)}

    active_list = []
    active_by_model = {}
    for req in list(routing.active_requests.values()):
        item = dict(req)
        item["elapsed_ms"] = max(0, int((now - float(req.get("started") or now)) * 1000))
        active_list.append(item)
        if req.get("model"):
            active_by_model[req["model"]] = active_by_model.get(req["model"], 0) + 1
    active_list.sort(key=lambda x: x.get("started") or 0)

    online = sum(1 for n in nodes if n.get("online"))
    unique_loaded = set()
    total_loaded = 0
    total_vram = 0
    for n in nodes:
        nid = n["id"]
        loaded = _node_loaded_models(app, nid)
        unique_loaded.update(loaded)
        total_loaded += len(loaded)
        total_vram += _node_loaded_vram_bytes(app, nid, loaded)
    catalog_count = sum(len(app.state.catalog.get(n["id"], []) or []) for n in nodes)

    node_view = []
    for n in sorted(nodes, key=lambda x: (-int(x.get("priority", settings.get("DEFAULT_PRIORITY"))), x["id"])):
        nid = n["id"]
        loaded = _node_loaded_models(app, nid)
        usage = _usage_view(usage_nodes.get(nid))
        ss = status_summary.get(nid) or {}
        checks = int(ss.get("checks") or 0)
        online_checks = int(ss.get("online_checks") or 0)
        lat_avg = ss.get("avg_latency_ms")
        cd_models = [m for (cnid, m), until in routing.cooldowns.items()
                     if cnid == nid and until and until > now]
        last_check = n.get("last_check")
        node_view.append({
            "id": nid,
            "name": n["name"],
            "url": n["url"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "enabled": bool(n.get("enabled", 1)),
            "online": bool(n.get("online")),
            "last_status": n.get("last_status"),
            "last_check": last_check,
            "last_check_age_s": round(max(0.0, now - float(last_check)), 1) if last_check else None,
            "latency_ms": n.get("latency_ms"),
            "last_error": n.get("last_error"),
            "active": int(routing.in_flight.get(nid, 0)),
            "loaded_models": loaded,
            "loaded_count": len(loaded),
            "model_count": len(app.state.catalog.get(nid, []) or []),
            "chat_count": sum(1 for m in (app.state.catalog.get(nid, []) or [])
                              if m.get("kind") == "chat"),
            "vram_loaded_bytes": _node_loaded_vram_bytes(app, nid, loaded),
            "cooldowns": cd_models,
            **deps.quarantine_fields(routing, nid, now),
            "checks_window": checks,
            "uptime_window_pct": round(online_checks / checks, 4) if checks else None,
            "check_avg_latency_ms": round(lat_avg, 1) if lat_avg is not None else None,
            "failed_attempts": failed_attempts.get(nid, 0),
            **usage,
        })

    models_view = []
    loaded_by_model = {}
    for n in nodes:
        for name in _node_loaded_models(app, n["id"]):
            loaded_by_model[name] = loaded_by_model.get(name, 0) + 1
    for r in usage_models:
        view = _usage_view(r)
        model = r.get("model")
        models_view.append({
            "model": model,
            "nodes_count": int(r.get("nodes_count") or 0),
            "loaded_nodes": loaded_by_model.get(model, 0),
            "active": active_by_model.get(model, 0),
            **view,
        })
    models_view.sort(key=lambda x: (-x["requests"], -(x["completion_tokens"] or 0), x["model"] or ""))

    if win <= 60:
        live_bucket = 1
    elif win <= 300:
        live_bucket = 5
    elif win <= 900:
        live_bucket = 15
    elif win <= 1800:
        live_bucket = 30
    else:
        live_bucket = 60
    live_buckets = max(1, (win + live_bucket - 1) // live_bucket)
    series_rows = await database.get_usage_series(db, since, live_bucket, live_buckets)
    timeline_raw = {}
    for r in series_rows:
        try:
            b = int(r.get("bucket"))
        except Exception:
            continue
        if b < 0:
            continue
        if b >= live_buckets:
            b = live_buckets - 1
        timeline_raw[b] = r
    timeline = []
    for i in range(live_buckets):
        view = _usage_view(timeline_raw.get(i))
        view["bucket"] = i
        view["ts"] = since + i * live_bucket
        timeline.append(view)

    conc = _concurrency_stats(routing.activity_log, since, now, live_bucket, live_buckets)
    for i, b in enumerate(timeline):
        b["active_peak"] = conc["bucket_peaks"][i]
        b["active_avg"] = conc["bucket_avg"][i]
        b["started"] = conc["bucket_started"][i]
        b["overlap"] = conc["bucket_overlap"][i]
    for nv in node_view:
        nv["active_peak"] = conc["node_peaks"].get(nv["id"], 0)

    recent = await database.get_requests_since(db, since, limit=50)
    await _attach_attempts(app, recent, node_names, db)
    alerts_window = await database.count_response_alerts(db, since)
    latest_alerts = await database.get_response_alerts(db, limit=10)

    return deps.json_response({
        "generated_at": now,
        "window_seconds": win,
        "window_label": f"{win}s",
        "bucket_seconds": live_bucket,
        "buckets": live_buckets,
        "summary": {
            "window_seconds": win,
            "window_label": f"{win}s",
            "active_requests": max(sum(routing.in_flight.values()), len(active_list)),
            "in_flight": dict(routing.in_flight),
            "in_flight_peak": conc["in_flight_peak"],
            "in_flight_avg": conc["in_flight_avg"],
            "started_requests": conc["started_requests"],
            "online_nodes": online,
            "offline_nodes": len(nodes) - online,
            "total_nodes": len(nodes),
            "unique_models_in_vram": len(unique_loaded),
            "total_loaded_instances": total_loaded,
            "total_vram_bytes": total_vram,
            "catalog_models": catalog_count,
            "alerts_window": alerts_window,
            **usage_summary,
        },
        "timeline": timeline,
        "nodes": node_view,
        "models": models_view,
        "active_requests": active_list,
        "recent_requests": recent,
        "alerts_window": alerts_window,
        "alerts": latest_alerts,
    })


@router.get("/api/history")
async def api_history(
    request: Request,
    hours: int | None = Query(None, ge=1),
):
    """Historical usage series plus node status history for a selectable range."""
    app = request.app
    max_hours = int(settings.get("HISTORY_MAX_HOURS"))
    if hours is not None and int(hours) > max_hours:
        raise HTTPException(
            status_code=422,
            detail=f"hours must be <= {max_hours}")
    hrs = int(hours or settings.get("HISTORY_DEFAULT_HOURS"))
    hrs = max(1, min(hrs, max_hours))
    now = time.time()
    span = hrs * 3600
    since = now - span
    if hrs <= 1:
        bucket_seconds = 60
    elif hrs <= 6:
        bucket_seconds = 300
    elif hrs <= 24:
        bucket_seconds = 900
    elif hrs <= 72:
        bucket_seconds = 3600
    else:
        bucket_seconds = 7200
    buckets = max(1, (span + bucket_seconds - 1) // bucket_seconds)
    db = deps.read_db(app)
    nodes = list(deps.nodes(app))
    node_names = {n["id"]: n["name"] for n in nodes}

    usage_summary = _usage_view(await database.get_usage_summary(db, since))
    usage_nodes = {r["node_id"]: r for r in await database.get_usage_by_node(db, since)}
    usage_models = await database.get_usage_by_model(db, since)
    failed_attempts = {r["node_id"]: int(r.get("failed_attempts") or 0)
                       for r in await database.get_failed_attempts_by_node(db, since)}
    status_summary = {r["node_id"]: r for r in await database.get_node_status_summary(db, since)}
    transitions = await database.get_status_transitions(db, since, limit=100)
    for ev in transitions:
        ev["node_name"] = node_names.get(ev.get("node_id"))

    node_view = []
    for n in sorted(nodes, key=lambda x: (-int(x.get("priority", settings.get("DEFAULT_PRIORITY"))), x["name"])):
        nid = n["id"]
        usage = _usage_view(usage_nodes.get(nid))
        ss = status_summary.get(nid) or {}
        checks = int(ss.get("checks") or 0)
        online_checks = int(ss.get("online_checks") or 0)
        lat_avg = ss.get("avg_latency_ms")
        lat_max = ss.get("max_latency_ms")
        node_view.append({
            "node_id": nid,
            "node": n["name"],
            "url": n["url"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "online": bool(n.get("online")),
            "last_status": n.get("last_status"),
            "last_check": n.get("last_check"),
            "latency_ms": n.get("latency_ms"),
            "last_error": n.get("last_error"),
            "checks": checks,
            "online_checks": online_checks,
            "offline_checks": int(ss.get("offline_checks") or 0),
            "uptime_pct": round(online_checks / checks, 4) if checks else None,
            "avg_check_latency_ms": round(lat_avg, 1) if lat_avg is not None else None,
            "max_check_latency_ms": lat_max,
            "transitions": int(ss.get("transitions") or 0),
            "offline_events": int(ss.get("offline_events") or 0),
            "last_event_ts": ss.get("last_event_ts"),
            "failed_attempts": failed_attempts.get(nid, 0),
            **usage,
        })

    series_raw = await database.get_usage_series(db, since, bucket_seconds, buckets)
    series_map = {}
    for r in series_raw:
        try:
            b = int(r.get("bucket"))
        except Exception:
            continue
        if b < 0:
            continue
        if b >= buckets:
            b = buckets - 1
        series_map[b] = r
    series = []
    for i in range(buckets):
        view = _usage_view(series_map.get(i))
        view["bucket"] = i
        view["ts"] = since + i * bucket_seconds
        series.append(view)

    models_view = []
    for r in usage_models:
        view = _usage_view(r)
        models_view.append({
            "model": r.get("model"),
            "nodes_count": int(r.get("nodes_count") or 0),
            **view,
        })
    models_view.sort(key=lambda x: (-x["requests"], -(x["completion_tokens"] or 0), x["model"] or ""))
    alerts = await database.get_response_alerts(db, since=since, limit=100)
    alerts_count = await database.count_response_alerts(db, since)

    return deps.json_response({
        "generated_at": now,
        "range_hours": hrs,
        "since": since,
        "bucket_seconds": bucket_seconds,
        "buckets": buckets,
        "summary": usage_summary,
        "series": series,
        "nodes": node_view,
        "models": models_view[:20],
        "events": transitions,
        "alerts": alerts,
        "alerts_count": alerts_count,
    })


@router.get("/api/dashboard")
async def api_dashboard(request: Request):
    app = request.app
    nodes = deps.nodes(app)
    online = sum(1 for n in nodes if n.get("online"))
    total_loaded = sum(len(app.state.ps.get(n["id"], []) or []) for n in nodes)
    unique_loaded = set()
    total_vram = 0
    for n in nodes:
        for name in (app.state.ps.get(n["id"], []) or []):
            unique_loaded.add(name)
            for m in (app.state.catalog.get(n["id"], []) or []):
                if m["name"] == name and m.get("size"):
                    total_vram += m["size"]
    catalog_count = sum(len(app.state.catalog.get(n["id"], []) or []) for n in nodes)

    node_view = []
    for n in nodes:
        nid = n["id"]
        models = app.state.catalog.get(nid, []) or []
        loaded = set(app.state.ps.get(nid, []) or [])
        node_view.append({
            "id": nid,
            "name": n["name"],
            "url": n["url"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "enabled": bool(n.get("enabled", 1)),
            "online": bool(n.get("online")),
            "last_status": n.get("last_status"),
            "last_check": n.get("last_check"),
            "latency_ms": n.get("latency_ms"),
            "last_error": n.get("last_error"),
            "model_count": len(models),
            "chat_count": sum(1 for m in models if m.get("kind") == "chat"),
            "loaded_count": sum(1 for m in models if m["name"] in loaded),
            **deps.quarantine_fields(app.state.router, nid),
        })

    db = deps.read_db(app)
    recent = await database.get_requests(db, limit=100)
    recent_node_names = {n["id"]: n["name"] for n in nodes}
    await _attach_attempts(app, recent, recent_node_names, db)

    # Performance per (model, node): stats, EWMA, learned limits, cooldowns.
    node_by_id = {n["id"]: n for n in nodes}
    model_kinds = {}
    for n in nodes:
        for m in (app.state.catalog.get(n["id"], []) or []):
            model_kinds.setdefault(m["name"], m.get("kind", "chat"))
    performance = []
    stat_rows = await database.get_routing_stats(db)
    for r in stat_rows:
        nid = r["node_id"]
        n = node_by_id.get(nid)
        if not n:
            continue
        model = r["model_name"]
        s, f = int(r.get("successes") or 0), int(r.get("failures") or 0)
        mem_cd = app.state.router.cooldowns.get((nid, model))
        lim = app.state.router.limits.get((nid, model)) or {}
        performance.append({
            "node_id": nid,
            "node": n["name"],
            "model": model,
            "kind": model_kinds.get(model, "chat"),
            "loaded": model in (app.state.ps.get(nid) or []),
            "successes": s,
            "failures": f,
            "success_rate": round(s / (s + f), 4) if (s + f) else None,
            "ttft_ms": r.get("ttft_ewma_ms"),
            "tokens_per_sec": r.get("tokens_per_sec_ewma"),
            "best_ttft_ms": r.get("best_ttft_ms"),
            "best_tokens_per_sec": r.get("best_tokens_per_sec"),
            "max_num_predict": lim.get("max_num_predict", r.get("max_num_predict")),
            "max_num_ctx": lim.get("max_num_ctx", r.get("max_num_ctx")),
            "limit_error_at": r.get("limit_error_at"),
            "cooldown_until": mem_cd or r.get("cooldown_until"),
            "in_flight": app.state.router.in_flight.get(nid, 0),
        })
    performance.sort(key=lambda x: (x["node"], x["model"]))

    # Best-ever observed performance per node (aggregated across models).
    node_metrics_rows = await database.get_node_metrics(db)
    metrics_by_node = {m["node_id"]: m for m in node_metrics_rows}
    node_best = {}
    for r in stat_rows:
        nid = r["node_id"]
        if nid not in node_by_id:
            continue
        b = node_best.setdefault(nid, {
            "best_ttft_ms": None, "best_ttft_model": None,
            "best_tokens_per_sec": None, "best_tps_model": None,
            "successes": 0, "failures": 0,
            "model_successes": {},
        })
        succ = int(r.get("successes") or 0)
        b["successes"] += succ
        b["failures"] += int(r.get("failures") or 0)
        model = r["model_name"]
        if succ > 0:
            b["model_successes"][model] = succ
        bt = r.get("best_ttft_ms")
        if bt is not None and (b["best_ttft_ms"] is None or bt < b["best_ttft_ms"]):
            b["best_ttft_ms"] = bt
            b["best_ttft_model"] = model
        bp = r.get("best_tokens_per_sec")
        if bp is not None and (b["best_tokens_per_sec"] is None or bp > b["best_tokens_per_sec"]):
            b["best_tokens_per_sec"] = bp
            b["best_tps_model"] = model
    node_performance = []
    for n in sorted(nodes, key=lambda x: (-int(x.get("priority", settings.get("DEFAULT_PRIORITY"))), x["name"])):
        nid = n["id"]
        b = node_best.get(nid, {})
        m = metrics_by_node.get(nid, {})
        succ = b.get("successes", 0)
        fail = b.get("failures", 0)
        model_successes = b.get("model_successes") or {}
        top_model = (max(model_successes.items(), key=lambda kv: kv[1])[0]
                     if model_successes else None)
        node_performance.append({
            "node_id": nid,
            "node": n["name"],
            "url": n["url"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "online": bool(n.get("online")),
            "best_ttft_ms": b.get("best_ttft_ms"),
            "best_ttft_model": b.get("best_ttft_model"),
            "best_tokens_per_sec": b.get("best_tokens_per_sec"),
            "best_tps_model": b.get("best_tps_model"),
            "max_vram_bytes": m.get("max_vram_bytes"),
            "max_vram_model": m.get("max_vram_model"),
            "max_loaded_vram_bytes": m.get("max_loaded_vram_bytes"),
            "max_loaded_ram_bytes": m.get("max_loaded_ram_bytes"),
            # Kept for API compatibility; "largest model" is not shown in UI
            # because a pulled model may never have run on the node.
            "max_model_size_bytes": m.get("max_model_size_bytes"),
            "max_model_size_model": m.get("max_model_size_model"),
            "models_ok_count": len(model_successes),
            "top_model": top_model,
            "top_model_successes": model_successes.get(top_model, 0) if top_model else 0,
            "successes": succ,
            "failures": fail,
            "success_rate": round(succ / (succ + fail), 4) if (succ + fail) else None,
        })

    return deps.json_response({
        "summary": {
            "online_nodes": online,
            "offline_nodes": len(nodes) - online,
            "total_nodes": len(nodes),
            "unique_models_in_vram": len(unique_loaded),
            "total_loaded_instances": total_loaded,
            "total_vram_bytes": total_vram,
            "catalog_models": catalog_count,
            "active_requests": sum(app.state.router.in_flight.values()),
            "in_flight": dict(app.state.router.in_flight),
        },
        "nodes": node_view,
        "node_performance": node_performance,
        "performance": performance,
        "recent_requests": recent,
    })


@router.get("/api/status")
async def api_status(request: Request):
    """Lightweight cluster status for the topbar badge."""
    app = request.app
    now = time.time()
    nodes = list(deps.nodes(app))
    routing = app.state.router
    offline = 0
    quarantined = 0
    disabled = 0
    for n in nodes:
        if not n.get("online"):
            offline += 1
        if not int(n.get("enabled", 1)):
            disabled += 1
        try:
            if deps.quarantine_fields(routing, n["id"], now).get("quarantined"):
                quarantined += 1
        except Exception:
            pass
    try:
        alerts_last_hour = await database.count_response_alerts(
            deps.read_db(app), now - 3600)
    except Exception:
        alerts_last_hour = 0
    return deps.json_response({
        "generated_at": now,
        "total_nodes": len(nodes),
        "online_nodes": len(nodes) - offline,
        "offline_nodes": offline,
        "disabled_nodes": disabled,
        "quarantined_nodes": quarantined,
        "alerts_last_hour": alerts_last_hour,
    })


# ---------- response filter alerts ----------

@router.get("/api/alerts")
async def api_alerts(
    request: Request,
    limit: int = Query(100, ge=1),
    hours: int | None = Query(None, ge=1),
):
    app = request.app
    max_limit = int(settings.get("API_ALERTS_MAX_LIMIT"))
    if limit > max_limit:
        raise HTTPException(
            status_code=422, detail=f"limit must be <= {max_limit}")
    if hours:
        max_hours = int(settings.get("HISTORY_MAX_HOURS"))
        if int(hours) > max_hours:
            raise HTTPException(
                status_code=422,
                detail=f"hours must be <= {max_hours}")
        hours = max(1, int(hours))
    since = time.time() - hours * 3600 if hours else None
    rows = await database.get_response_alerts(deps.read_db(app), since=since, limit=limit)
    return deps.json_response({"alerts": rows, "count": len(rows)})


# ---------- requests ----------

@router.get("/api/requests")
async def api_requests(
    request: Request,
    limit: int = Query(100, ge=1),
    model: str | None = None,
    node_id: int | None = None,
    status: str | None = None,
):
    app = request.app
    max_limit = int(settings.get("API_REQUESTS_MAX_LIMIT"))
    if limit > max_limit:
        raise HTTPException(
            status_code=422, detail=f"limit must be <= {max_limit}")
    db = deps.read_db(app)
    rows = await database.get_requests(db, limit=limit, model=model, node_id=node_id, status=status)
    node_names = {n["id"]: n["name"] for n in deps.nodes(app)}
    await _attach_attempts(app, rows, node_names, db)
    return deps.json_response({"requests": rows})
