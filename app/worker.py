import asyncio
import logging
import time
from . import database, ollama_client, model_catalog, node_metrics, settings

logger = logging.getLogger("guberlm.worker")


class Worker:
    def __init__(self, app):
        self.app = app
        self._tasks = []
        self._running = False
        self._wake = None
        self._check_sem = None
        self._check_sem_loop = None
        self._check_sem_n = None

    async def start(self):
        self._running = True
        self._tasks = [
            asyncio.create_task(self._health_loop()),
            asyncio.create_task(self._catalog_loop()),
            asyncio.create_task(self._retention_loop()),
        ]

    async def stop(self):
        self._running = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _wake_event(self):
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def notify_settings_changed(self):
        """Wake sleeping loops so updated intervals/concurrency apply promptly."""
        if self._wake is not None:
            self._wake.set()

    async def _sleep(self, seconds):
        try:
            seconds = max(0.0, float(seconds))
        except (TypeError, ValueError):
            seconds = 1.0
        ev = self._wake_event()
        try:
            await asyncio.wait_for(ev.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            ev.clear()

    def _get_semaphore(self):
        concurrency = max(1, int(settings.get("WORKER_CHECK_CONCURRENCY")))
        loop = asyncio.get_running_loop()
        sem = self._check_sem
        if (sem is None or self._check_sem_loop is not loop
                or self._check_sem_n != concurrency):
            sem = asyncio.Semaphore(concurrency)
            self._check_sem = sem
            self._check_sem_loop = loop
            self._check_sem_n = concurrency
        return sem

    async def check_node(self, node):
        sem = self._get_semaphore()
        async with sem:
            return await self._check_node(node)

    def _probe_timeout(self, node):
        try:
            return int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT"))
        except (TypeError, ValueError):
            return settings.get("CHECK_TIMEOUT_DEFAULT")

    async def _check_node(self, node):
        """Probe /api/version + /api/tags; return True if online."""
        db = self.app.state.db
        client, own_client = ollama_client.get_persistent_client(
            self.app.state, node)
        timeout = self._probe_timeout(node)
        prev_status = node.get("last_status")
        try:
            start = time.time()
            await ollama_client.version(client, timeout=timeout)
            latency = int((time.time() - start) * 1000)
            tags = await ollama_client.tags(client, timeout=timeout)
            now = time.time()
            # Resolve the catalog (may call /api/show) before opening the
            # SQLite write transaction so no network I/O holds the write lock.
            models = []
            for m in tags.get("models", []) or []:
                details = m.get("details") or {}
                kind = await model_catalog.classify_with_show(
                    node.get("url"), m.get("name"), details,
                    lambda name, _c=client, _t=timeout:
                        ollama_client.show(_c, name, timeout=_t))
                models.append({
                    "name": m.get("name"),
                    "kind": kind,
                    "size": m.get("size"),
                    "digest": m.get("digest"),
                    "modified_at": m.get("modified_at"),
                    "details_json": __import__("json").dumps(details),
                })
        except Exception as exc:
            fields = self._mark_offline(node, exc)
            try:
                async with database.write_transaction(db):
                    await database.update_node(db, int(node["id"]), fields)
                    try:
                        await database.record_node_status(
                            db, int(node["id"]), False, error=fields["last_error"],
                            transition=(prev_status != "offline"),
                            ts=fields["last_check"])
                    except Exception:
                        pass
            except Exception as db_exc:
                logger.warning("node %s: failed to persist offline state: %s",
                               node.get("name") or node["id"],
                               ollama_client.describe_error(db_exc))
            finally:
                if own_client:
                    try:
                        await client.aclose()
                    except Exception:
                        pass
            return False

        self.app.state.catalog[int(node["id"])] = models
        router = getattr(self.app.state, "router", None)
        if router is not None:
            router.clear_node_cooldown(int(node["id"]))
        node.update({
            "online": True, "last_status": "online", "last_check": now,
            "last_error": None, "latency_ms": latency,
        })
        if prev_status != "online":
            model_catalog.clear_show_failure(node.get("url"))
            logger.info("node %s online (%sms)", node.get("name") or node["id"], latency)
        try:
            async with database.write_transaction(db):
                await database.update_node(db, int(node["id"]), {
                    "last_status": "online", "last_check": now,
                    "last_error": None, "latency_ms": latency,
                })
                try:
                    await database.record_node_status(
                        db, int(node["id"]), True, latency_ms=latency,
                        transition=(prev_status != "online"), ts=now)
                except Exception:
                    pass
                await database.upsert_node_models(db, int(node["id"]), models)
                try:
                    await database.record_node_metrics(
                        db, int(node["id"]),
                        **node_metrics.summarize_node_memory(models, []))
                except Exception:
                    pass
        except Exception as db_exc:
            # A storage error must not turn a reachable node offline.
            logger.warning("node %s: failed to persist online state: %s",
                           node.get("name") or node["id"],
                           ollama_client.describe_error(db_exc))
        finally:
            if own_client:
                try:
                    await client.aclose()
                except Exception:
                    pass
        return True

    def _mark_offline(self, node, exc):
        now = time.time()
        prev_status = node.get("last_status")
        msg = ollama_client.describe_error(exc)[:500]
        node.update({
            "online": False, "last_status": "offline", "last_check": now,
            "last_error": msg,
        })
        if prev_status != "offline":
            logger.warning("node %s (%s) offline: %s",
                           node.get("name") or node.get("id"),
                           node.get("url") or "", msg)
        return {"last_status": "offline", "last_check": now, "last_error": msg}

    async def refresh_catalogs(self):
        db = self.app.state.db
        # Offline nodes are handled by the health loop only; refreshing their
        # catalog would just hammer a node that is already known to be down.
        nodes = [node for node in list(self.app.state.nodes or [])
                 if node.get("enabled") and node.get("online")]
        sem = self._get_semaphore()

        async def _one(node):
            async with sem:
                await self._refresh_node_catalog(db, node)

        if nodes:
            await asyncio.gather(*(_one(node) for node in nodes),
                                 return_exceptions=True)

    async def _refresh_node_catalog(self, db, node):
        client, own_client = ollama_client.get_persistent_client(
            self.app.state, node)
        timeout = self._probe_timeout(node)
        prev_status = node.get("last_status")
        try:
            try:
                tags = await ollama_client.tags(client, timeout=timeout)
                models = []
                for m in tags.get("models", []) or []:
                    details = m.get("details") or {}
                    kind = await model_catalog.classify_with_show(
                        node.get("url"), m.get("name"), details,
                        lambda name, _c=client, _t=timeout:
                            ollama_client.show(_c, name, timeout=_t))
                    models.append({
                        "name": m.get("name"),
                        "kind": kind,
                        "size": m.get("size"),
                        "digest": m.get("digest"),
                        "modified_at": m.get("modified_at"),
                        "details_json": __import__("json").dumps(details),
                    })
                ps_models = []
                try:
                    ps = await ollama_client.ps(client, timeout=timeout)
                    ps_models = ps.get("models") or []
                except Exception:
                    pass
            except Exception as exc:
                # Invalid HTML/JSON or unreachable node during discovery:
                # mark it offline immediately and leave its old catalog untouched.
                fields = self._mark_offline(node, exc)
                try:
                    async with database.write_transaction(db):
                        await database.update_node(db, int(node["id"]), fields)
                        if prev_status != "offline":
                            await database.record_node_status(
                                db, int(node["id"]), False, error=fields["last_error"],
                                transition=True, ts=fields["last_check"])
                except Exception as db_exc:
                    logger.warning("node %s: failed to persist offline state: %s",
                                   node.get("name") or node["id"],
                                   ollama_client.describe_error(db_exc))
                return

            self.app.state.catalog[int(node["id"])] = models
            loaded = [m.get("name") for m in ps_models if m.get("name")]
            self.app.state.ps[int(node["id"])] = loaded
            if not isinstance(getattr(self.app.state, "ps_info", None), dict):
                self.app.state.ps_info = {}
            self.app.state.ps_info[int(node["id"])] = {
                m.get("name"): m for m in ps_models if m.get("name")}
            try:
                async with database.write_transaction(db):
                    await database.upsert_node_models(db, int(node["id"]), models)
                    for m in ps_models:
                        name = m.get("name")
                        if not name:
                            continue
                        await database.set_model_loaded(
                            db, int(node["id"]), name, 1,
                            node_metrics.ps_vram_bytes(m))
                    try:
                        await database.record_node_metrics(
                            db, int(node["id"]),
                            **node_metrics.summarize_node_memory(models, ps_models))
                    except Exception:
                        pass
            except Exception as db_exc:
                logger.warning("node %s: failed to persist catalog: %s",
                               node.get("name") or node["id"],
                               ollama_client.describe_error(db_exc))
        finally:
            if own_client:
                try:
                    await client.aclose()
                except Exception:
                    pass

    async def _health_loop(self):
        while self._running:
            try:
                now = time.time()
                nodes = list(self.app.state.nodes or [])
                due = []
                for node in nodes:
                    if not node.get("enabled"):
                        continue
                    interval = max(settings.get("CHECK_INTERVAL_MIN"), min(
                        int(node.get("check_interval") or settings.get("CHECK_INTERVAL_DEFAULT")),
                        settings.get("CHECK_INTERVAL_MAX")))
                    last = float(node.get("last_check") or 0)
                    if now - last >= interval:
                        due.append(node)
                if due:
                    await asyncio.gather(
                        *(self.check_node(node) for node in due),
                        return_exceptions=True)
            except Exception:
                pass
            await self._sleep(settings.get("WORKER_HEALTH_LOOP_SECONDS"))

    async def _catalog_loop(self):
        while self._running:
            try:
                await self.refresh_catalogs()
            except Exception:
                pass
            await self._sleep(settings.get("WORKER_CATALOG_INTERVAL_SECONDS"))

    async def _retention_loop(self):
        while self._running:
            try:
                await database.cleanup_retention(self.app.state.db)
            except Exception:
                pass
            await self._sleep(settings.get("WORKER_RETENTION_INTERVAL_SECONDS"))