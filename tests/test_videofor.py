"""Integration tests use a unique schema in an explicit TEST_DATABASE_URL."""
import asyncio
import os
import unittest
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from starlette.datastructures import State

from app.config import settings
from app.db import Database
from app.main import app, build_board, gateway_url
from app.pusher import PAUSE_KEY, Pusher
from app.state import StateCache
from app.videofor import Detection, WEBHOOK, process_next, run_worker
from app.videofor_settings import load_profile
from simulator.videofor_v24 import make_event

TZ = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 14, 12, tzinfo=TZ)
INCOMING = {"X-API-Key": "sender"}


class FormatTests(unittest.TestCase):
    def test_datetime_priority_and_ms_fallback(self):
        body = make_event("exit", when=NOW)
        body["ts_start"] = 1733479126000
        self.assertEqual(Detection(**body).start_time(TZ), NOW)
        del body["dt_start"]
        self.assertEqual(Detection(**body).start_time(TZ),
                         datetime(2024, 12, 6, 9, 58, 46, tzinfo=timezone.utc))


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL for PostgreSQL 16")
class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def new_database(self):
        db = Database(os.environ["TEST_DATABASE_URL"])
        schema = "test_vf_" + uuid4().hex
        admin = await asyncpg.connect(db.dsn)
        self.addAsyncCleanup(admin.close)
        await admin.execute(f"create schema {schema}")
        self.addAsyncCleanup(admin.execute, f"drop schema {schema} cascade")
        db.pool = await asyncpg.create_pool(
            db.dsn, min_size=1, max_size=5, server_settings={"search_path": schema},
        )
        self.addAsyncCleanup(db.close)
        await db.init_schema()
        await db.init_schema()
        return db

    async def asyncSetUp(self):
        db = await self.new_database()
        self.pool = db.pool
        self.enterContext(patch.object(settings, "api_key", "admin"))
        self.enterContext(patch.object(settings, "videofor_api_key", "sender"))
        self.enterContext(patch.object(app, "state", State()))
        state = self.state = app.state
        state.db = db
        state.lock = asyncio.Lock()
        state.cache = StateCache(TZ)
        state.cache.now = lambda: NOW
        state.cache.load(await db.load_indicators(), {}, {}, NOW.date())
        state.board = build_board(None, state.cache.indicators)
        state.pusher = Mock(paused=False, output_lock=asyncio.Lock())
        state.videofor_wakeup = asyncio.Event()
        self.api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"X-API-Key": "admin"},
        )
        self.addAsyncCleanup(self.api.aclose)

    async def send(self, body, status=202):
        r = await self.api.post(WEBHOOK, headers=INCOMING, json=body)
        self.assertEqual(r.status_code, status, r.text)
        if status in (202, 204):
            self.assertEqual(r.content, b"")

    async def sources(self):
        r = await self.api.get("/api/videofor/sources")
        return r.raise_for_status().json()["sources"]

    async def bind(self, source_id, key="transport_day", op="inc", replay=False):
        r = await self.api.put(f"/api/videofor/sources/{source_id}/binding", json={
            "indicator_key": key, "op": op, "include_unmapped": replay,
        })
        return r.raise_for_status().json()["queued"]

    async def drain(self):
        while await process_next(self.state):
            pass

    async def test_authorization_and_invalid_requests(self):
        body = make_event("exit", when=NOW)
        self.assertEqual((await self.api.post(WEBHOOK, json=body)).status_code, 401)
        self.assertEqual((await self.api.get("/api/state", headers=INCOMING)).status_code, 401)
        self.assertEqual((await self.api.get("/api/videofor/sources", headers=INCOMING)).status_code, 401)
        for key in ("", "admin"):
            with patch.object(settings, "videofor_api_key", key):
                await self.send(body, 503)
        for field in ("camera", "image_uri", "type"):
            await self.send({k: v for k, v in body.items() if k != field}, 400)
        for count in [-1, 0.1, True]:
            await self.send({**body, "object_count": count}, 400)
        self.assertEqual(await self.sources(), [])

    async def test_unknown_preserved_manual_replay_and_duplicate(self):
        body = make_event("exit", when=NOW)
        body["custom"] = [{"x": 1}]
        await self.send(body)
        await self.send(body, 204)
        src, = await self.sources()
        self.assertEqual((src["total"], src["unmapped"]), (1, 1))
        sample = await self.api.get(f"/api/videofor/sources/{src['id']}/sample")
        self.assertEqual(sample.json(), body)
        self.assertEqual(await self.bind(src["id"]), 0)
        self.assertFalse(await process_next(self.state))
        self.assertEqual(await self.bind(src["id"], replay=True), 1)
        self.assertEqual(await self.bind(src["id"], replay=True), 0)
        await self.drain()
        await self.send(body, 204)
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.assertEqual(await self.pool.fetchval("select count(*) from events"), 1)
        self.state.pusher.mark_dirty.assert_called_once()

    async def test_minimal_and_idless(self):
        body = make_event("exit", when=NOW)
        await self.send({k: body[k] for k in ("camera", "type", "image_uri")})
        self.assertEqual((await self.sources())[0]["status"], "incomplete")
        del body["id"]
        await self.send(body)
        await self.send(body)
        self.assertEqual((await self.sources())[0]["total"], 2)

    async def test_disabled_admin_hides_raw_data(self):
        body = make_event("exit", when=NOW)
        await self.send(body)
        src, = await self.sources()
        with patch.object(settings, "api_key", ""):
            await self.send(body, 503)
            self.assertEqual(await self.sources(), [])
            sample = await self.api.get(f"/api/videofor/sources/{src['id']}/sample")
            self.assertEqual(sample.status_code, 503)

    async def test_decrement_carries_previous_day_and_stops_at_zero(self):
        key = "instructors_on_track"
        self.state.cache.load(self.state.cache.indicators, {}, {key: 1}, NOW.date())
        await self.send(make_event("instructors", count=9, when=NOW))
        src, = await self.sources()
        await self.bind(src["id"], key, "dec", True)
        await self.send(make_event("instructors", count=3, when=NOW))
        await self.drain()
        self.assertEqual(self.state.cache.values[key], 0)
        self.assertEqual(await self.pool.fetchval("select sum(value) from events"), 2)

    async def test_distinct_routes_and_snapshot_at_receipt(self):
        body = make_event("exit", when=NOW)
        await self.send(body)
        src, = await self.sources()
        await self.bind(src["id"])
        await self.send(make_event("exit", when=NOW))
        for variant in ({"camera": {"id": str(uuid4())}},
                        {"configuration": {"id": str(uuid4())}},
                        {"event_type": "recognition_area"}):
            await self.send({**body, **variant, "id": str(uuid4())})
        self.assertEqual(len(await self.sources()), 4)
        await self.bind(src["id"], key="violations_day")
        await self.send(make_event("exit", when=NOW))
        r = await self.api.delete(f"/api/videofor/sources/{src['id']}/binding")
        self.assertEqual(r.status_code, 204)
        await self.send(make_event("exit", when=NOW))
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.assertEqual(self.state.cache.values["violations_day"], 1)

    async def test_gauge_set_zero_stale_missing_and_disabled(self):
        key = "students_on_track"
        await self.send(make_event("students", count=12, when=NOW))
        src, = await self.sources()
        await self.bind(src["id"], key, "set", True)
        await self.drain()
        self.assertEqual(self.state.cache.values[key], 12)
        for difference, count, status in [(-1, 7, "stale"), (0, None, "missing_count"), (1, 0, "applied")]:
            body = make_event("students", when=NOW + timedelta(seconds=difference))
            body["object_count"] = count
            await self.send(body)
            await self.drain()
            self.assertEqual((await self.sources())[0]["status"], status)
            self.assertEqual(self.state.cache.values[key], 0 if count == 0 else 12)
        await self.pool.execute("update indicators set enabled=false where key=$1", key)
        await self.send(make_event("students", count=5, when=NOW))
        await self.drain()
        self.assertEqual((await self.sources())[0]["status"], "disabled")

    async def test_local_day_and_late_delivery(self):
        await self.send(make_event("exit", when=NOW))
        src, = await self.sources()
        await self.bind(src["id"])
        for hour in (20, 21):
            utc = datetime(2026, 12, 13, hour, 59, tzinfo=timezone.utc)
            await self.send(make_event("exit", when=utc))
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.state.pusher.mark_dirty.assert_called_once()
        values = await self.pool.fetch("select day, value from counter_values order by day")
        self.assertEqual([tuple(r) for r in values], [
            (NOW.date() - timedelta(days=1), 1), (NOW.date(), 1),
        ])

    async def test_concurrent_duplicates_and_distinct_events(self):
        await self.send(make_event("exit", when=NOW))
        src, = await self.sources()
        await self.bind(src["id"])
        body = make_event("exit", when=NOW)
        replies = await asyncio.gather(*[
            self.api.post(WEBHOOK, json=body, headers=INCOMING) for _ in range(8)
        ])
        self.assertEqual(sorted(r.status_code for r in replies), [202] + [204] * 7)
        await asyncio.gather(*(self.send(make_event("exit", when=NOW)) for _ in range(9)))
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 10)

    async def test_transaction_rollback_and_restart(self):
        await self.send(make_event("exit", when=NOW))
        src, = await self.sources()
        await self.bind(src["id"], replay=True)
        original = Database.set_counter

        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            raise RuntimeError("interrupted")

        with patch.object(Database, "set_counter", fail), self.assertRaises(RuntimeError):
            await process_next(self.state)
        self.assertEqual(await self.pool.fetchval("select count(*) from events"), 0)
        self.assertEqual((await self.sources())[0]["status"], "pending")
        self.assertEqual(self.state.cache.values["transport_day"], 0)
        self.state.videofor_wakeup = asyncio.Event()
        worker = asyncio.create_task(run_worker(self.state))
        try:
            async with asyncio.timeout(3):
                while not self.state.pusher.mark_dirty.called:
                    await asyncio.sleep(.01)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.assertFalse(await process_next(self.state))

    async def test_only_videofor_event_input_and_indicator_catalog(self):
        for method, path in (("post", "/api/events"), ("get", "/api/event-catalog"),
                             ("delete", "/api/event-catalog/sample"), ("post", "/api/event-rules"),
                             ("delete", "/api/event-rules"), ("delete", "/api/unmatched-events")):
            r = await self.api.request(method, path, json={})
            self.assertEqual(r.status_code, 404, path)
        path = "/api/indicators"
        catalog = (await self.api.get(path)).raise_for_status().json()
        self.assertEqual(set(catalog), {"indicators"})
        self.assertEqual(len(catalog["indicators"]), 4)
        body = {"key": "visitors", "display_name": "Посетители", "kind": "daily"}
        bad = await self.api.post(path, json={**body, "rule": {"event_type": "student_in"}})
        self.assertEqual(bad.status_code, 400)
        (await self.api.post(path, json=body)).raise_for_status()
        (await self.api.patch(path + "/visitors", json={"enabled": False})).raise_for_status()
        self.assertFalse((await self.api.get(path)).json()["indicators"][-1]["enabled"])
        (await self.api.delete(path + "/visitors")).raise_for_status()
        self.assertEqual((await self.api.get(path)).json(), catalog)
        for table in ("event_rules", "unmatched_events", "observed_events"):
            self.assertIsNone(await self.pool.fetchval("select to_regclass($1)", table))

    async def test_paused_rules_skip_without_losing_priority_or_history(self):
        body = make_event("gate-in", count=3, when=NOW)
        await self.send(body)
        src, = await self.sources()
        path = f"/api/videofor/sources/{src['id']}"
        first = {"name": "Вход", "indicator_key": "students_on_track", "op": "inc",
                 "value_path": "meta.count", "enabled": False}
        second = {"name": "Общий", "indicator_key": "transport_day", "op": "inc"}
        rules = [first, second]
        result = await self.api.put(path + "/binding", json={"rules": rules, "include_unmapped": True})
        self.assertEqual(result.raise_for_status().json()["queued"], 1)
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.assertEqual((await self.journal())["items"][0]["matched_rule"]["position"], 2)
        second["enabled"] = False
        (await self.api.put(path + "/binding", json={"rules": rules})).raise_for_status()
        self.assertFalse((await self.sources())[0]["rules"][0]["enabled"])
        event = make_event("gate-in", count=3, when=NOW)
        preview = await self.api.post("/api/videofor/submit?preview=true", json=event)
        self.assertEqual(preview.json()["status"], "disabled")
        await self.send(event)
        self.assertFalse(await process_next(self.state))
        first["enabled"] = True
        (await self.api.put(path + "/binding", json={"rules": rules})).raise_for_status()
        await self.send(make_event("gate-in", count=3, when=NOW))
        await self.drain()
        self.assertEqual(self.state.cache.values["students_on_track"], 3)
        self.assertEqual([r["status"] for r in (await self.journal())["items"]],
                         ["applied", "disabled", "applied"])

    async def journal(self, **filters):
        r = await self.api.get("/api/videofor/journal", params=filters)
        return r.raise_for_status().json()

    async def test_disabled_rules_preserve_backlog_across_config_transfer(self):
        await self.send(make_event("gate-in", count=3, when=NOW))
        src, = await self.sources()
        path = f"/api/videofor/sources/{src['id']}/binding"
        rule = {"indicator_key": "students_on_track", "op": "inc", "value_path": "meta.count",
                "enabled": False}
        body = {"rules": [rule], "include_unmapped": True}
        result = await self.api.put(path, json=body)
        self.assertEqual(result.raise_for_status().json()["queued"], 0)
        config = "/api/videofor/configuration"
        package = (await self.api.get(config)).raise_for_status().json()
        self.assertFalse(package["sources"][0]["rules"][0]["enabled"])
        (await self.api.delete(path)).raise_for_status()
        (await self.api.put(config, json=package)).raise_for_status()
        await self.state.db.init_schema()
        imported, = await self.sources()
        self.assertFalse(imported["rules"][0]["enabled"])
        self.assertEqual(imported["unmapped"], 1)
        await self.send(make_event("gate-in", count=5, when=NOW))
        rule["enabled"] = True
        result = await self.api.put(path, json=body)
        self.assertEqual(result.raise_for_status().json()["queued"], 1)
        await self.drain()
        self.assertEqual(self.state.cache.values["students_on_track"], 3)
        self.assertEqual([r["status"] for r in (await self.journal())["items"]], ["disabled", "applied"])

    async def test_ordered_rules_preview_and_audit(self):
        key = "students_on_track"
        body = make_event("students", when=NOW)
        body["meta"] = {"direction": "in", "people": [{"role": "student"}], "count": "3"}
        await self.send(body)
        src, = await self.sources()
        path = f"/api/videofor/sources/{src['id']}"
        rule = {"name": "Вход", "indicator_key": key, "op": "inc", "value_path": "meta.count",
                "conditions": [{"path": "meta.direction", "value": "in"},
                               {"path": "meta.people.0.role", "value": "student"}]}
        fallback = {"name": "Выход", "indicator_key": key, "op": "dec", "amount": 2,
                    "conditions": [{"path": "meta.direction", "value": "out"}]}
        data = {"rules": [rule, fallback]}
        r = await self.api.post(path + "/preview", json={**data, "record_id": src["last_id"]})
        result = r.raise_for_status().json()
        self.assertEqual((result["status"], result["position"], result["before_value"],
                          result["after_value"]), ("preview", 1, 0, 3))
        self.assertEqual((await self.sources())[0]["rules"], [])
        self.assertEqual((await self.journal())["items"][0]["status"], "unmapped")
        self.state.pusher.mark_dirty.assert_not_called()
        bad = await self.api.put(path + "/binding", json={"rules": [{**rule, "conditions": []}, fallback]})
        self.assertEqual(bad.status_code, 400)
        r = await self.api.put(path + "/binding", json={**data, "include_unmapped": True})
        self.assertEqual(r.raise_for_status().json()["queued"], 1)
        for changes in ({"direction": "out"}, {"people": []}, {"count": True}):
            await self.send({**body, "id": str(uuid4()), "meta": {**body["meta"], **changes}})
        await self.bind(src["id"])
        await self.drain()
        self.assertEqual(self.state.cache.values[key], 1)
        page = await self.journal(source_id=src["id"], limit=2)
        self.assertEqual([r["status"] for r in page["items"]], ["missing_count", "filtered"])
        self.assertIn("meta.people.0.role", page["items"][1]["reason"])
        items = (await self.journal(before=page["next"]))["items"]
        self.assertEqual([(r["matched_rule"]["name"], r["before_value"], r["after_value"])
                          for r in items], [("Выход", 3, 1), ("Вход", 0, 3)])
        raw = await self.api.get(f"/api/videofor/journal/{items[1]['id']}")
        self.assertEqual(raw.json(), body)

    async def test_receiver_settings_authentication_and_custom_paths(self):
        path = "/api/videofor/settings"
        key = "test-key-not-for-production"
        data = {"auth": "bearer", "new_key": key,
                "parsing": {"id_path": "meta.uid", "time_path": "meta.time"}}
        r = await self.api.put(path, json=data)
        self.assertTrue(r.raise_for_status().json()["local_key"])
        self.assertNotIn(key, r.text)
        self.assertNotIn("key_hash", r.text)
        self.assertNotIn(key, await self.state.db.get_config("videofor_settings"))
        self.state.videofor_profile = await load_profile(self.state.db)
        body = make_event("exit", when=NOW)
        del body["dt_start"], body["ts_start"]
        body["meta"] = {"uid": 75, "time": int(NOW.timestamp() * 1000)}
        await self.send(body, 401)
        bearer = {"Authorization": "Bearer " + key, "X-API-Key": ""}
        self.assertEqual((await self.api.get(path, headers=bearer)).status_code, 401)
        for expected in [202, 204]:
            r = await self.api.post(WEBHOOK, headers=bearer, json={**body, "id": str(uuid4())})
            self.assertEqual(r.status_code, expected)
        records = (await self.journal())["items"]
        self.assertEqual([(r["event_id"], r["status"]) for r in records],
                         [("75", "duplicate"), ("75", "unmapped")])
        r = await self.api.put(path, json={"use_env_key": True, "parsing": {
            "use_received_at": True, "deduplicate": False}})
        self.assertFalse(r.raise_for_status().json()["local_key"])
        await self.send(body)
        await self.send(body)
        self.assertEqual((await self.sources())[0]["unmapped"], 3)
        (await self.api.put(path, json={"enabled": False})).raise_for_status()
        await self.send(body, 503)

    async def test_invalid_requests_in_journal_only_for_authorized_sender(self):
        await self.send({"bad": True}, 400)
        r = await self.api.post(WEBHOOK, content=b"broken", headers=INCOMING)
        self.assertEqual(r.status_code, 400)
        r = await self.api.post(WEBHOOK, content=b"secret", headers={"X-API-Key": "wrong"})
        self.assertEqual(r.status_code, 401)
        first, second = (await self.journal(status="invalid"))["items"]
        self.assertIn("camera", second["reason"])
        r = await self.api.get(f"/api/videofor/journal/{first['id']}")
        self.assertEqual(r.json(), "broken")

    async def test_portable_configuration_into_clean_database(self):
        path = "/api/videofor/configuration"
        await self.send(make_event("exit", when=NOW))
        src, = await self.sources()
        await self.bind(src["id"])
        secret = "another-secret-for-testing"
        (await self.api.put("/api/videofor/settings", json={
            "new_key": secret, "parsing": {"id_path": "meta.number"}})).raise_for_status()
        r = await self.api.get(path)
        package = r.raise_for_status().json()
        for excluded in (secret, "key_hash", "test_run", "image_uri", "counter_values", '"received_at"'):
            self.assertNotIn(excluded, r.text)
        # Import into a different isolated schema, preserving its existing counts and auth.
        db = self.state.db = await self.new_database()
        self.state.videofor_profile = await load_profile(db)
        await db.pool.execute("insert into counter_values values ($1,'transport_day',6,now())", NOW.date())
        info = await self.api.post(path + "/validate", json=package)
        self.assertEqual(info.raise_for_status().json()["rules"], 1)
        self.assertEqual(await self.sources(), [])
        invalid = {**package, "indicators": [i for i in package["indicators"] if i["key"] != "transport_day"]}
        self.assertEqual((await self.api.put(path, json=invalid)).status_code, 400)
        self.assertEqual(await self.sources(), [])
        self.assertEqual(package["format"], "tablo-config-v2")
        self.assertNotIn("event_rules", package)
        self.assertNotIn("events", info.json())
        old = {**package, "format": "tablo-config-v1",
               "event_rules": [{"event_type": "student_in", "indicator_key": "students_on_track",
                                "enabled": True, "op": "inc", "checkpoint": None}]}
        old["sources"] = [{**s, "rules": [{k: v for k, v in r.items() if k != "enabled"}
                                         for r in s["rules"]]} for s in package["sources"]]
        (await self.api.put(path, json=old)).raise_for_status()
        await db.init_schema()
        self.assertEqual((await self.journal())["items"], [])
        self.assertEqual(self.state.cache.values["transport_day"], 6)
        self.assertEqual((await self.api.get(path)).json(), package)
        await self.send(make_event("exit", when=NOW))
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 7)

    async def test_operator_offline_preview_send_and_duplicate(self):
        path = "/api/videofor/submit"
        with patch.object(settings, "videofor_api_key", ""):
            body = (await self.api.get("/api/videofor/examples")).json()["gate-in"]
            await self.send(body, 503)
            self.assertEqual((await self.api.post(path, headers=INCOMING, json=body)).status_code, 401)
            self.assertEqual((await self.api.post(path, json={})).status_code, 400)
            preview = await self.api.post(path + "?preview=true", json=body)
            self.assertEqual(preview.json()["status"], "unmapped")
            self.assertEqual(await self.sources(), [])
            self.assertEqual((await self.activity())["items"], [])
            first = (await self.api.post(path, json=body)).raise_for_status().json()
            self.assertEqual(first["status"], "unmapped")
            await self.bind(first["source_id"])
            body["id"] = str(uuid4())
            preview = (await self.api.post(path + "?preview=true", json=body)).json()
            self.assertEqual((preview["status"], preview["before_value"], preview["after_value"]),
                             ("preview", 0, 1))
            self.assertEqual(len((await self.activity())["items"]), 1)
            self.state.pusher.mark_dirty.assert_not_called()
            result = (await self.api.post(path, json=body)).json()
            self.assertEqual(result["status"], "pending")
            await self.drain()
            saved = (await self.api.get(f"/api/videofor/journal/{result['id']}/result")).json()
            self.assertEqual((saved["status"], saved["after_value"]), ("applied", 1))
            self.assertTrue((await self.activity())["items"][0]["submitted_by_operator"])
            self.assertIsNone((await self.api.get("/api/videofor/settings")).json()["last_seen"])
            preview = await self.api.post(path + "?preview=true", json=body)
            self.assertEqual(preview.json()["status"], "duplicate")
        await self.send(body, 204)
        self.assertFalse((await self.activity())["items"][0]["submitted_by_operator"])
        self.assertEqual(self.state.cache.values["transport_day"], 1)

    async def test_selective_and_full_reset_protect_history_and_counts(self):
        key, other = "students_on_track", "transport_day"
        reset = "/api/state/reset"
        body = make_event("students", count=3, when=NOW)
        await self.send(body)
        src, = await self.sources()
        await self.bind(src["id"], key, "set", replay=True)
        self.assertEqual((await self.api.post(reset, json={"expected": {key: 0}})).status_code, 409)
        await self.drain()
        (await self.api.post("/api/state/adjust", json={"key": other, "delta": 4})).raise_for_status()
        for expected, status in [({}, 400), ({"bad": 1}, 400), ({key: 3, other: 2}, 409)]:
            self.assertEqual((await self.api.post(reset, json={"expected": expected})).status_code, status)
        self.assertEqual(self.state.cache.values[key], 3)
        (await self.api.post(reset, json={"expected": {key: 3}})).raise_for_status()
        self.assertEqual((self.state.cache.values[key], self.state.cache.values[other]), (0, 4))
        reset_row, event = (await self.activity(indicator_key=key))["items"]
        self.assertEqual((reset_row["op"], reset_row["before_value"], reset_row["after_value"]),
                         ("reset", 3, 0))
        self.assertEqual(event["status"], "applied")
        self.assertTrue((await self.sources())[0]["rules"])
        await self.send(body, 204)
        (await self.api.post(reset, json={"expected": self.state.cache.values})).raise_for_status()
        self.assertFalse(any(self.state.cache.values.values()))
        self.assertFalse(await self.pool.fetchval("select exists(select 1 from counter_values where value!=0)"))
        await self.send(make_event("students", count=6, when=NOW))
        await self.drain()
        self.assertEqual(self.state.cache.values[key], 6)

    async def test_operator_actions_need_admin(self):
        for path in ("/api/state/reset", "/api/videofor/submit"):
            self.assertEqual((await self.api.post(path, headers=INCOMING, json={})).status_code, 401)
            with patch.object(settings, "api_key", ""):
                self.assertEqual((await self.api.post(path, json={})).status_code, 503)

    async def test_virtual_screen_survives_reload_and_connects_with_current_state(self):
        state = self.state
        state.tablo = Mock(base_url="", reconfigure=AsyncMock())
        path = "/api/tablo/connection"
        with patch.object(settings, "tablo_url", "http://example.invalid"):
            self.assertEqual(await gateway_url(state.db), settings.tablo_url)
            (await self.api.put(path, json={"url": ""})).raise_for_status()
            self.assertEqual(await gateway_url(state.db), "")
            self.assertEqual((await self.api.get(path)).json()["url"], "")
            state.pusher.mark_dirty.assert_not_called()
            (await self.api.put(path, json={"url": settings.tablo_url})).raise_for_status()
            state.pusher.mark_dirty.assert_called_once_with("config")

    def display(self, url="", paused=False):
        state = self.state
        state.tablo = Mock(base_url=url, connected=bool(url), device={}, push_areas=AsyncMock())
        state.pusher = Pusher(state.tablo, state.db, state.cache, state.board, 1, paused=paused)
        return state.pusher

    async def test_virtual_pause_keeps_counting_and_draft_working_until_explicit_resume(self):
        pusher = self.display()
        preview = "/api/display/preview"
        status = "/api/tablo/status"
        self.assertTrue((await self.api.get(preview)).json()["areas"])
        (await self.api.post("/api/display/clear")).raise_for_status()
        self.assertTrue((await self.api.get(status)).json()["paused"])
        pusher.tablo.push_areas.assert_not_awaited()
        self.assertEqual((await self.api.get(preview)).json()["areas"], [])
        await self.send(make_event("exit", when=NOW))
        src, = await self.sources()
        await self.bind(src["id"], replay=True)
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        body = {"key": "transport_day", "delta": 4}
        (await self.api.post("/api/state/adjust", json=body)).raise_for_status()
        board = self.state.board.model_dump()
        (await self.api.put("/api/display/config", json=board)).raise_for_status()
        self.assertTrue(pusher.paused)
        self.assertEqual((await self.api.get(preview)).json()["areas"], [])
        draft = (await self.api.post(preview, json=board)).raise_for_status().json()["areas"]
        self.assertTrue(any(area["msg"].strip() == "5" for area in draft))
        # A new worker must stay paused even if startup sees undelivered values.
        pusher = self.display(paused=await self.state.db.get_config(PAUSE_KEY) == "1")
        pusher.mark_dirty("startup")
        self.assertTrue((await self.api.get(status)).json()["paused"])
        (await self.api.post("/api/display/push")).raise_for_status()
        self.assertFalse((await self.api.get(status)).json()["paused"])
        self.assertEqual(await self.state.db.get_config(PAUSE_KEY), "0")
        self.assertEqual((await self.api.get(preview)).json()["areas"], draft)
        pusher.tablo.push_areas.assert_not_awaited()

    async def test_clear_waits_for_current_frame_then_resume_sends_latest_values(self):
        pusher = self.display("http://gateway")
        started, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        frames = []

        async def send_frame(areas):
            if not frames:
                started.set()
                await release.wait()
            frames.append(areas)
            if len(frames) == 3:
                sent.set()

        pusher.tablo.push_areas.side_effect = send_frame
        worker = asyncio.create_task(pusher.run())
        try:
            pusher.mark_dirty("startup")
            await asyncio.wait_for(started.wait(), 2)
            clearing = asyncio.create_task(pusher.clear())
            await asyncio.sleep(0)
            self.assertFalse(clearing.done())
            release.set()
            await asyncio.wait_for(clearing, 2)
            self.assertTrue(frames[0])
            self.assertEqual(frames[1], [])
            body = {"key": "transport_day", "delta": 73}
            (await self.api.post("/api/state/adjust", json=body)).raise_for_status()
            self.assertTrue(pusher.paused)
            self.assertFalse(pusher._dirty.is_set())
            (await self.api.post("/api/display/push")).raise_for_status()
            await asyncio.wait_for(sent.wait(), 3)
            self.assertTrue(any(a["msg"].strip() == "73" for a in frames[-1]))
        finally:
            release.set()
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def test_failed_gateway_clear_keeps_display_running(self):
        pusher = self.display("http://gateway")
        pusher.tablo.push_areas.side_effect = RuntimeError("offline")
        with self.assertLogs("app", level="WARNING"):
            response = await self.api.post("/api/display/clear")
        self.assertEqual(response.status_code, 502)
        self.assertFalse(pusher.paused)
        self.assertIsNone(await self.state.db.get_config(PAUSE_KEY))
        self.assertTrue((await self.api.get("/api/display/preview")).json()["areas"])

    async def test_reset_rolls_back_if_writing_history_fails(self):
        expected = {"transport_day": 4, "students_on_track": 10}
        for key, value in expected.items():
            (await self.api.post("/api/state/adjust", json={"key": key, "delta": value})).raise_for_status()
        await self.pool.execute("""alter table counter_activity add constraint fail_reset
            check (op != 'reset' or indicator_key != 'students_on_track')""")
        self.state.pusher.mark_dirty.reset_mock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://test", headers={"X-API-Key": "admin"}) as client:
            response = await client.post("/api/state/reset", json={"expected": expected})
        self.assertEqual(response.status_code, 500)
        today, _ = await self.state.db.load_state(NOW.date())
        self.assertEqual(today, expected)
        self.assertEqual({key: self.state.cache.values[key] for key in expected}, expected)
        self.assertEqual(len((await self.activity())["items"]), 2)
        self.state.pusher.mark_dirty.assert_not_called()

    async def test_archive_old_session_and_preserve_ids(self):
        body = make_event("exit", when=NOW)
        await self.send(body)
        src, = await self.sources()
        await self.bind(src["id"], replay=True)
        await self.pool.execute("""
            alter table videofor_inbox drop constraint vf_status_v2, add column test_run uuid;
            update videofor_inbox set test_run=gen_random_uuid();
            drop index vf_identity;
            create unique index vf_identity on videofor_inbox(event_id, test_run) nulls not distinct
                where status<>'duplicate';
        """)
        live = make_event("exit", when=NOW)
        await self.send(live)
        await self.state.db.set_config("videofor_settings", '{"enabled":true,"test_run":null}')
        for _ in range(2):
            await self.state.db.init_schema()
        self.assertTrue((await load_profile(self.state.db)).enabled)
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 1)
        self.assertEqual((await self.journal())["items"][1]["status"], "archived")
        await self.send(live, 204)
        await self.send(body)
        await self.drain()
        self.assertEqual(self.state.cache.values["transport_day"], 2)

    async def test_first_match_and_removal(self):
        await self.send(make_event("gate-in", count=3, when=NOW))
        src, = await self.sources()
        path = f"/api/videofor/sources/{src['id']}/binding"
        first = {"name": "First", "indicator_key": "students_on_track", "op": "inc",
                 "value_path": "meta.count",
                 "conditions": [{"path": "meta.direction", "op": "exists"},
                                {"path": "meta.direction", "op": "ne", "value": "out"},
                                {"path": "meta.ignore", "op": "missing"}]}
        second = {"name": "Fallback", "indicator_key": "transport_day", "op": "inc"}
        (await self.api.put(path, json={"rules": [first, second], "include_unmapped": True})).raise_for_status()
        await self.send(make_event("gate-out", when=NOW))
        await self.drain()
        items = (await self.journal())["items"]
        self.assertEqual([(i["matched_rule"]["position"], i["after_value"]) for i in items],
                         [(2, 1), (1, 3)])
        self.assertEqual(len((await self.sources())[0]["rules"]), 2)
        self.assertEqual((await self.api.delete(path)).status_code, 204)

    async def activity(self, **filters):
        r = await self.api.get("/api/journal", params=filters)
        return r.raise_for_status().json()

    async def test_unified_history_filters_origins_and_pagination(self):
        key = "students_on_track"
        (await self.api.post("/api/state/adjust", json={"key": key, "delta": 10})).raise_for_status()
        await self.send(make_event("students", count=13, when=NOW))
        src, = await self.sources()
        await self.bind(src["id"], key, "set", replay=True)
        await self.drain()
        event = make_event("students", count=11, when=NOW)
        (await self.api.post("/api/videofor/submit", json=event)).raise_for_status()
        await self.drain()
        items = (await self.activity(indicator_key=key))["items"]
        self.assertEqual([(i["origin"], i["before_value"], i["after_value"]) for i in items],
                         [("videofor", 13, 11), ("videofor", 10, 13), ("manual", 0, 10)])
        self.assertEqual(self.state.cache.values[key], 11)
        self.assertEqual((await self.activity(origin="videofor"))["items"], items[:2])
        self.assertEqual((await self.activity(submitted_by_operator=True))["items"], [items[0]])
        self.assertEqual((await self.activity(submitted_by_operator=False))["items"], [items[1]])
        self.assertEqual((await self.activity(origin="manual"))["items"], [items[2]])
        self.assertEqual((await self.activity(source_id=src["id"]))["items"], items[:2])
        self.assertEqual((await self.activity(indicator_key="violations_day"))["items"], [])
        self.assertEqual(len((await self.journal())["items"]), 2)
        page = await self.activity(limit=2)
        page2 = await self.activity(limit=2, before=page["next"])
        self.assertEqual(page["items"] + page2["items"], items)
        self.assertIsNone(page2["next"])
        self.assertEqual((await self.api.get("/api/journal?before=bad")).status_code, 400)
        r = await self.api.get(f"/api/videofor/journal/{items[0]['id']}")
        self.assertEqual(r.json(), event)

    async def test_old_history_remains_read_only_after_upgrade(self):
        await self.pool.execute("""
            create table event_rules(indicator_key text references indicators(key));
            insert into event_rules values ('transport_day');
            create table observed_events(event_type text);
            create table unmatched_events(event_type text);
            insert into events(event_type,event_time,source,value,payload)
            values ('legacy',now(),'old',4,'{"value":4}'),
                   ('prior',now(),'old',2,'{"value":2}'),
                   ('car',now(),'Videofor',1,'{"videofor_inbox_id":42}');
            insert into counter_activity(origin,event_id,indicator_key,op,amount,before_value,after_value)
              select 'api',id,'transport_day','inc',4,1,5 from events where event_type='legacy';
            insert into counter_activity(origin,unmatched)
              values ('api','{"event_type":"miss","checkpoint":"TK9"}');
        """)
        for _ in range(2):
            await self.state.db.init_schema()
        self.assertFalse(await self.pool.fetchval("select to_regclass('event_rules') is not null"))
        self.assertEqual(await self.pool.fetchval("select count(*) from archived_event_rules"), 1)
        self.assertEqual(await self.sources(), [])
        (await self.api.delete("/api/indicators/transport_day")).raise_for_status()
        entries = (await self.activity(origin="archive"))["items"]
        self.assertEqual(len(entries), 3)
        self.assertEqual({e["event_type"] for e in entries}, {"legacy", "prior", "miss"})
        prior = next(e for e in entries if e["event_type"] == "legacy")
        self.assertEqual((prior["before_value"], prior["after_value"]), (1, 5))
        path = f"/api/journal/archive/{prior['id']}"
        self.assertEqual((await self.api.get(path)).json()["value"], 4)
        entry, = (await self.activity(status="unmapped"))["items"]
        self.assertEqual((entry["origin"], entry["checkpoint"]), ("archive", "TK9"))
        for url in (path, "/api/journal"):
            self.assertEqual((await self.api.get(url, headers=INCOMING)).status_code, 401)
            with patch.object(settings, "api_key", ""):
                self.assertEqual((await self.api.get(url)).status_code, 503)

    async def test_failed_adjustment_keeps_cache_and_history_unchanged(self):
        for body in [{"key": "unknown", "delta": 1}, {"key": "transport_day", "delta": 2**31}]:
            self.assertEqual((await self.api.post("/api/state/adjust", json=body)).status_code, 400)
        self.assertEqual(self.state.cache.values["transport_day"], 0)
        self.assertEqual((await self.activity())["items"], [])
        self.state.pusher.mark_dirty.assert_not_called()
