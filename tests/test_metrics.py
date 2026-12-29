"""Tests for the Prometheus / OpenMetrics /metrics endpoint."""

import asyncio
import os
import re
import tempfile
import time

import pytest
from httpx import ASGITransport, AsyncClient

import app.main
from app import config
from tests.conftest import (
    PROBE_MODEL,
    chat_models,
    register_node,
    start_live_mock,
)

MOCK_SERVERS = []


@pytest.fixture(autouse=True)
def _shutdown_mocks():
    yield
    for server in MOCK_SERVERS:
        try:
            server.should_exit = True
        except Exception:
            pass
    MOCK_SERVERS.clear()


def _mk(models=None):
    url, mock, server = start_live_mock(models=models)
    MOCK_SERVERS.append(server)
    return url, mock, server


def run_test(body):
    async def _go():
        directory = tempfile.mkdtemp(prefix="ollabrain-test-")
        config.DATA_DIR = directory
        config.DB_PATH = os.path.join(directory, "ollabrain.db")
        async with app.main.lifespan(app.main.app):
            transport = ASGITransport(app=app.main.app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                return await body(client)

    return asyncio.run(_go())


_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"])*)"')


def parse_samples(text):
    samples = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.rpartition(" ")
        samples[head] = value
    return samples


def metric_value(samples, name, **labels):
    for head, value in samples.items():
        if head == name and not labels:
            return float(value)
        if not head.startswith(name + "{"):
            continue
        found = dict(_LABEL_RE.findall(head))
        if all(str(found.get(key)) == str(want) for key, want in labels.items()):
            return float(value)
    raise AssertionError(f"metric {name} {labels} not found")


def test_metrics_prometheus_text_and_values():
    async def _go(c):
        url, _mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="metrics-node")
        state = app.main.app.state
        node = [n for n in state.nodes if n["id"] == nid][0]
        assert await state.worker.check_node(node) is True

        r = await c.post("/api/chat", json={
            "model": PROBE_MODEL, "stream": False,
            "messages": [{"role": "user", "content": "hello"}],
        })
        assert r.status_code == 200, r.text

        state.router.inc(nid)
        state.router.begin_request("metrics-active", "/api/chat", PROBE_MODEL, time.time())
        state.router.set_active_node("metrics-active", nid, "metrics-node", 1)
        state.router.stats.pop((nid, PROBE_MODEL), None)
        state.router.record_success(nid, PROBE_MODEL, ttft_ms=12.5, tps=44.5)
        try:
            res = await c.get("/metrics")
            assert res.status_code == 200
            assert res.headers["content-type"].startswith("text/plain")
            text = res.text
            assert "# HELP ollabrain_up" in text
            assert "# TYPE ollabrain_up gauge" in text
            assert "# TYPE ollabrain_node_model_successes_total counter" in text
            assert "# EOF" not in text

            samples = parse_samples(text)
            assert metric_value(samples, "ollabrain_up") == 1
            assert metric_value(samples, "ollabrain_nodes_total") == 1
            assert metric_value(samples, "ollabrain_nodes_online") == 1
            assert metric_value(samples, "ollabrain_nodes_offline") == 0
            assert metric_value(samples, "ollabrain_in_flight") == 1
            assert metric_value(samples, "ollabrain_node_in_flight",
                                node_id=nid, node_name="metrics-node") == 1
            assert metric_value(samples, "ollabrain_node_online", node_id=nid) == 1
            assert metric_value(samples, "ollabrain_node_latency_ms", node_id=nid) >= 0
            assert metric_value(samples, "ollabrain_node_models_loaded", node_id=nid) >= 0
            assert metric_value(samples, "ollabrain_node_requests_window", node_id=nid) >= 1
            assert metric_value(samples, "ollabrain_requests_window") >= 1
            assert metric_value(samples, "ollabrain_requests_errors_window") == 0
            assert metric_value(samples, "ollabrain_node_model_ttft_ms",
                                node_id=nid, model=PROBE_MODEL) == 12.5
            assert metric_value(samples, "ollabrain_node_model_tokens_per_sec",
                                node_id=nid, model=PROBE_MODEL) == 44.5
            assert metric_value(samples, "ollabrain_node_model_successes_total",
                                node_id=nid, model=PROBE_MODEL) >= 1
            assert metric_value(samples, "ollabrain_alerts_total") == 0
            assert metric_value(samples, "ollabrain_nodes_quarantined") == 0
        finally:
            state.router.end_request("metrics-active")
            state.router.dec(nid)

    run_test(_go)


def test_metrics_openmetrics_negotiation():
    async def _go(c):
        res = await c.get("/metrics", headers={
            "Accept": "application/openmetrics-text; version=1.0.0; charset=utf-8",
        })
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/openmetrics-text")
        text = res.text
        assert text.rstrip().endswith("# EOF")
        # OpenMetrics counter families use the base name in TYPE/HELP while
        # samples keep the _total suffix.
        assert "# TYPE ollabrain_node_successes counter" in text
        assert "# TYPE ollabrain_node_successes_total counter" not in text
        assert "# TYPE ollabrain_up gauge" in text

    run_test(_go)


def test_metrics_quarantine_alerts_and_errors():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "RESPONSE_FILTER_TERMS": ["evil.example"],
            "RESPONSE_FILTER_REGEXES": [r"\bBADCODE-[A-Z0-9]{4,}\b"],
        })
        assert r.status_code == 200, r.text
        poison_url, poison_mock, _ = _mk(models=chat_models())
        benign_url, _, _ = _mk(models=chat_models())
        poison_id = await register_node(app.main.app, poison_url, name="poison-node")
        benign_id = await register_node(app.main.app, benign_url, name="benign-node")
        poison_mock.chat_reply = "see evil.example BADCODE-X92DDR"

        r = await c.post("/api/chat", json={
            "model": PROBE_MODEL, "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r.status_code == 200, r.text
        assert r.headers.get("X-OllamaBrain-Node") == "benign-node"

        res = await c.get("/metrics")
        assert res.status_code == 200
        samples = parse_samples(res.text)
        assert metric_value(samples, "ollabrain_alerts_total") >= 1
        assert metric_value(samples, "ollabrain_alerts_window") >= 1
        assert metric_value(samples, "ollabrain_nodes_quarantined") == 1
        assert metric_value(samples, "ollabrain_node_quarantined",
                            node_id=poison_id, node_name="poison-node") == 1
        assert metric_value(samples, "ollabrain_node_quarantine_remaining_seconds",
                            node_id=poison_id) > 0
        assert metric_value(samples, "ollabrain_node_quarantined",
                            node_id=benign_id, node_name="benign-node") == 0
        assert metric_value(samples, "ollabrain_node_errors_total", node_id=poison_id) >= 1
        assert metric_value(samples, "ollabrain_node_model_errors_total",
                            node_id=poison_id, model=PROBE_MODEL) >= 1

    run_test(_go)


def test_metrics_respects_inbound_api_key():
    async def _go(c):
        old = config.OLLABRAIN_API_KEY
        config.OLLABRAIN_API_KEY = "metrics-secret"
        try:
            denied = await c.get("/metrics")
            assert denied.status_code == 401
            allowed = await c.get("/metrics", headers={
                "Authorization": "Bearer metrics-secret",
            })
            assert allowed.status_code == 200
        finally:
            config.OLLABRAIN_API_KEY = old

    run_test(_go)
