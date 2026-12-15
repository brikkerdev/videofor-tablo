"""Videofor v2.4 webhook, durable inbox, previews and scenario bindings."""
import asyncio
import json
import logging
from datetime import datetime, time, timedelta
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, ValidationError

from .config import settings
from .db import Database
from .videofor_examples import SCENARIOS, make_event
from .videofor_rules import Action, Binding, MAX_COUNT, Parsing, apply_op, decide
from .videofor_settings import profile, router as settings_router

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/videofor")
WEBHOOK = router.prefix + "/events"
router.include_router(settings_router)


class Camera(BaseModel):
    id: UUID


class Configuration(BaseModel):
    id: UUID
    name: str | None = None


class Detection(BaseModel):
    type: Literal["event"]
    camera: Camera
    image_uri: str = Field(min_length=1)
    id: str | int | None = None
    event_type: str | None = Field(default=None, min_length=1, max_length=256)
    configuration: Configuration | None = None
    dt_start: str | None = None
    ts_start: int | None = None
    object_count: int | None = Field(default=None, ge=0, le=MAX_COUNT, strict=True)

    def start_time(self, tz) -> datetime | None:
        return Parsing().timestamp(self.model_dump(), datetime.now(tz))


async def rules_by_source(conn, source_id=None):
    rows = await conn.fetch(
        """select source_id, name, indicator_key, op, conditions, value_path, amount, enabled
           from videofor_rules where ($1::bigint is null or source_id=$1)
           order by source_id, position""", source_id)
    result = {}
    for row in rows:
        data = dict(row)
        key = data.pop("source_id")
        data["conditions"] = json.loads(data["conditions"])
        result.setdefault(key, []).append(Action(**data))
    return result


async def replace_rules(conn, source_id, rules):
    await conn.execute("delete from videofor_rules where source_id=$1", source_id)
    await conn.executemany(
        """insert into videofor_rules
           (source_id,position,indicator_key,op,name,conditions,value_path,amount,enabled)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
        [(source_id, i, r.indicator_key, r.op, r.name, json.dumps(r.model_dump()["conditions"]),
          r.value_path, r.amount, r.enabled) for i, r in enumerate(rules, 1)],
    )


async def upsert_source(conn, camera_id, configuration_id, name, event_type):
    return await conn.fetchval(
        """insert into videofor_sources as s
               (camera_id, configuration_id, configuration_name, event_type)
           values ($1,$2,$3,$4)
           on conflict (camera_id, configuration_id, event_type) do update
               set configuration_name = coalesce(excluded.configuration_name, s.configuration_name)
           returning id""", camera_id, configuration_id, name, event_type)


def decision_fields(result):
    rule = result.get("rule", {})
    snapshot = json.dumps({**rule, "position": result["position"]}) if rule else None
    return (result["status"], result["reason"], rule.get("indicator_key"), rule.get("op"),
            result.get("amount"), snapshot)


async def resolve(conn, event, data, p, now, source_id):
    when = p.parsing.timestamp(data, now)
    if not (event.configuration and event.event_type):
        result = dict(status="incomplete", reason="Нет configuration.id или event_type")
    elif not when or when.astimezone(now.tzinfo).date() > now.date():
        result = dict(status="incomplete", reason="Проверьте поле времени и дату события")
    else:
        rules = (await rules_by_source(conn, source_id)).get(source_id, []) if source_id else []
        result = decide(data, rules)
    return when, result


async def enqueue(conn, event, data, p, now, *, operator=False):
    cfg = event.configuration
    source_id = await upsert_source(conn, event.camera.id, cfg.id if cfg else None,
                                    cfg.name if cfg else None, event.event_type)
    when, result = await resolve(conn, event, data, p, now, source_id)
    identity = p.parsing.identity(data)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
    args = (identity, source_id, payload, when, event.object_count, operator)
    sql = """insert into videofor_inbox
                 (event_id, source_id, payload, event_time, object_count, submitted_by_operator,
                  status, reason, indicator_key, op, amount, matched_rule)
             values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)"""
    inserted = await conn.fetchval(sql + " on conflict do nothing returning id",
                                   *args, *decision_fields(result))
    if inserted is None:
        inserted = await conn.fetchval(sql + " returning id", *args, "duplicate",
                                       "Повтор идентификатора события", None, None, None, None)
        return inserted, "duplicate"
    return inserted, result["status"]


@router.post("/events", name="videofor_receive", status_code=202, response_class=Response,
             responses={204: {"description": "Уже принято"}})
async def receive(request: Request):
    state = request.app.state
    try:
        try:
            data = await request.json()
            event = Detection.model_validate(data)
        except (ValidationError, ValueError, UnicodeError) as exc:
            if isinstance(exc, ValidationError):
                reason = "Проверьте поля " + ", ".join(
                    ".".join(map(str, err["loc"])) for err in exc.errors()[:6])
                raw = json.dumps(data, ensure_ascii=False)
            else:
                reason = "Некорректный JSON"
                raw = json.dumps((await request.body())[:8192].decode(errors="replace"))
            await state.db.pool.execute(
                "insert into videofor_inbox (payload, status, reason) values ($1,'invalid',$2)",
                raw, reason)
            return Response(status_code=400)

        async with state.lock, state.db.pool.acquire() as conn, conn.transaction():
            p = profile(state)
            if not p.authorized(request.headers):
                return Response(status_code=401)
            _, status = await enqueue(conn, event, data, p, state.cache.now())
    except (asyncpg.DataError, ValueError):
        return Response(status_code=400)
    except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
        logger.error("Ошибка записи Videofor: %s", type(exc).__name__)
        raise HTTPException(503, "Событие не сохранено") from exc
    if status == "pending":
        state.videofor_wakeup.set()
    return Response(status_code=204 if status == "duplicate" else 202)


@router.get("/sources")
async def sources(request: Request):
    state = request.app.state
    p = profile(state)
    if not settings.api_key:
        return {"enabled": False, "sources": []}
    async with state.db.pool.acquire() as conn:
        rows = await conn.fetch(
            """select s.id,s.camera_id,s.configuration_id,s.configuration_name,s.event_type,
                      stats.*, last_event.id as last_id, last_event.received_at, last_event.status, last_event.event_id,
                      last_event.object_count
               from videofor_sources s
               cross join lateral (
                   select count(*) as total,
                          count(*) filter (where status='unmapped') as unmapped,
                          count(*) filter (where status='pending') as pending,
                          count(*) filter (where status='applied') as applied
                   from videofor_inbox where source_id = s.id and status not in ('duplicate','archived')
               ) stats
               left join lateral (
                   select id, received_at, status, event_id, object_count
                   from videofor_inbox where source_id = s.id order by id desc limit 1
               ) last_event on true
               order by last_event.received_at desc nulls last, s.id""")
        bindings = await rules_by_source(conn)
    items = []
    for row in rows:
        rules = bindings.get(row["id"], [])
        items.append({**dict(row), "rules": rules,
                      "indicator_key": rules[0].indicator_key if rules else None,
                      "op": rules[0].op if rules else "inc"})
    return {"enabled": p.active, "sources": items}


@router.get("/sources/{source_id}/sample")
async def sample(source_id: int, request: Request):
    payload = await request.app.state.db.pool.fetchval(
        "select payload from videofor_inbox where source_id=$1 order by id desc limit 1",
        source_id,
    )
    if payload is None:
        raise HTTPException(404, "У источника ещё нет событий")
    return Response(content=payload, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/journal")
async def journal(request: Request, before: int | None = None, source_id: int | None = None,
                  status: str | None = None,
                  limit: int = Query(25, ge=1, le=100)):
    rows = await request.app.state.db.pool.fetch(
        """select q.id,q.source_id,q.received_at,q.event_id,q.event_time,q.status,q.reason,
                  q.submitted_by_operator,q.indicator_key,q.op,q.amount,
                  q.before_value,q.after_value,q.matched_rule,s.camera_id,s.event_type,
                  s.configuration_name,s.configuration_id
           from videofor_inbox q left join videofor_sources s on s.id=q.source_id
           where ($1::bigint is null or q.id<$1) and ($2::bigint is null or q.source_id=$2)
             and ($3::text is null or q.status=$3)
           order by q.id desc limit $4""",
        before, source_id, status, limit + 1)
    items = [{**dict(r), "matched_rule": json.loads(r["matched_rule"] or "null")} for r in rows[:limit]]
    return {"items": items, "next": items[-1]["id"] if len(rows) > limit else None}


@router.get("/journal/{event_id}")
async def journal_payload(event_id: int, request: Request, pretty: bool = False):
    data = await request.app.state.db.pool.fetchval(
        "select payload from videofor_inbox where id=$1", event_id)
    if data is None:
        raise HTTPException(404, "Запись не найдена")
    if pretty:
        # Preserve numeric event IDs that exceed the browser's safe integer range.
        data = json.dumps(json.loads(data), ensure_ascii=False, indent=2)
    return Response(content=data, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.put("/sources/{source_id}/binding")
async def bind(source_id: int, binding: Binding, request: Request):
    state = request.app.state
    queued = 0
    async with state.lock, state.db.pool.acquire() as conn, conn.transaction():
        keys = {r.indicator_key for r in binding.rules}
        valid = await conn.fetch(
            "select key from indicators where enabled and key=any($1::text[]) for share", list(keys))
        if len(valid) != len(keys):
            raise HTTPException(400, "Выберите активный показатель")
        source = await conn.fetchrow("select * from videofor_sources where id=$1 for update", source_id)
        if source is None:
            raise HTTPException(404, "Источник не найден")
        if not source["configuration_id"] or not source["event_type"]:
            raise HTTPException(400, "Нет идентификатора сценария или типа события")
        await replace_rules(conn, source_id, binding.rules)
        # Keep the backlog available until the operator has an active rule for it.
        if binding.include_unmapped and any(r.enabled for r in binding.rules):
            async for row in conn.cursor(
                """select id,payload from videofor_inbox where source_id=$1 and status='unmapped'
                   order by id for update""",
                source_id,
            ):
                decision = decide(json.loads(row["payload"]), binding.rules)
                await conn.execute(
                    """update videofor_inbox set status=$2,reason=$3,indicator_key=$4,
                           op=$5,amount=$6,matched_rule=$7 where id=$1""",
                    row["id"], *decision_fields(decision))
                queued += decision["status"] == "pending"
    if queued:
        state.videofor_wakeup.set()
    return {"queued": queued}


@router.delete("/sources/{source_id}/binding", status_code=204)
async def unbind(source_id: int, request: Request):
    state = request.app.state
    async with state.lock, state.db.pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval("select id from videofor_sources where id=$1 for update", source_id):
            raise HTTPException(404, "Источник не найден")
        await replace_rules(conn, source_id, [])
    return Response(status_code=204)


async def calculate(conn, row, cache):
    """Compute a change against current counters without writing it."""
    key, op, amount = row["indicator_key"], row["op"], row["amount"]
    when = row["event_time"]
    if not row["enabled"]:
        return {"status": "disabled", "reason": "Показатель отключён или удалён"}
    if amount is None:
        return {"status": "missing_count", "reason": "Не указано количество"}
    if not when or when.astimezone(cache.tz).date() > cache.today():
        return {"status": "incomplete", "reason": "Проверьте время события"}
    day = when.astimezone(cache.tz).date()
    gauge = row["kind"] == "gauge"
    if day < cache.today() and gauge:
        return {"status": "stale", "reason": "Показание за прошлый день"}
    until = None if gauge else datetime.combine(day + timedelta(days=1), time.min, cache.tz)
    newer = await conn.fetchval(
        """select exists (select 1 from videofor_inbox
           where status='applied' and indicator_key=$1 and event_time > $2
             and ($3 or op='set') and ($4::timestamptz is null or event_time < $4))""",
        key, when, op == "set", until,
    )
    if newer:
        return {"status": "stale", "reason": "Уже есть более свежее показание"}
    current = await conn.fetchval(
        "select value from counter_values where day=$1 and indicator_key=$2", day, key)
    if current is None:
        current = cache.values.get(key, 0) if gauge else 0
    new_value = apply_op(op, current, amount)
    if new_value > MAX_COUNT:
        return {"status": "error", "reason": "Слишком большое значение показателя"}
    return {"status": "applied", "reason": None,
            "before_value": current, "after_value": new_value}


class Preview(Binding):
    record_id: int | None = None


@router.post("/sources/{source_id}/preview")
async def preview(source_id: int, body: Preview, request: Request):
    state = request.app.state
    async with state.lock, state.db.pool.acquire() as conn:
        record = await conn.fetchrow(
            """select payload, received_at from videofor_inbox where source_id=$1
               and ($2::bigint is null or id=$2) order by id desc limit 1""",
            source_id, body.record_id)
        if not record:
            raise HTTPException(404, "Нет примера для проверки правила")
        payload = json.loads(record["payload"])
        decision = decide(payload, body.rules)
        if decision["status"] != "pending":
            return decision
        when = profile(state).parsing.timestamp(payload, record["received_at"].astimezone(state.cache.tz))
        return await preview_change(conn, decision, when, state.cache)


async def preview_change(conn, decision, when, cache):
    rule = decision["rule"]
    ind = await conn.fetchrow("select kind, enabled from indicators where key=$1",
                              rule["indicator_key"])
    if not ind:
        raise HTTPException(400, "Выберите показатель")
    row = {**rule, **dict(ind), "amount": decision["amount"], "event_time": when}
    result = await calculate(conn, row, cache)
    if "after_value" in result:
        result["status"] = "preview"
    return {**decision, **result}


@router.get("/journal/{event_id}/result")
async def submission_result(event_id: int, request: Request):
    record = await request.app.state.db.pool.fetchrow(
        """select id, source_id, status, reason, indicator_key, before_value, after_value
           from videofor_inbox where id=$1""", event_id)
    if not record:
        raise HTTPException(404, "Запись не найдена")
    return dict(record)


@router.get("/examples")
async def examples(request: Request):
    now = request.app.state.cache.now()
    return {key: make_event(key, when=now, count=3) for key in SCENARIOS}


@router.post("/submit")
async def submit(request: Request, preview: bool = False):
    """Operator-only input goes through the same inbox as authenticated camera traffic."""
    state = request.app.state
    try:
        data = await request.json()
        event = Detection.model_validate(data)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, err["loc"])) for err in exc.errors()[:6])
        raise HTTPException(400, "Проверьте поля " + fields) from None
    except ValueError:
        raise HTTPException(400, "Некорректный JSON") from None

    async with state.lock, state.db.pool.acquire() as conn, conn.transaction():
        p, now = profile(state), state.cache.now()
        if preview:
            identity = p.parsing.identity(data)
            if identity and await conn.fetchval(
                """select exists(select 1 from videofor_inbox where event_id=$1
                   and status not in ('duplicate','archived'))""", identity):
                return {"status": "duplicate", "reason": "Повтор идентификатора события"}
            source_id = await conn.fetchval(
                """select id from videofor_sources where camera_id=$1
                   and configuration_id is not distinct from $2::uuid
                   and event_type is not distinct from $3::text""",
                event.camera.id, event.configuration.id if event.configuration else None, event.event_type)
            when, decision = await resolve(conn, event, data, p, now, source_id)
            if decision["status"] != "pending":
                return decision
            return await preview_change(conn, decision, when, state.cache)
        record_id, status = await enqueue(conn, event, data, p, now, operator=True)
    if status == "pending":
        state.videofor_wakeup.set()
    return await submission_result(record_id, request)


async def process_next(state) -> bool:
    """Commit journal, counter and inbox status together. Only then publish the value."""
    async with state.lock:
        cache = state.cache
        async with state.db.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """select q.id, q.indicator_key, q.op, q.amount, q.event_time,
                          s.event_type, s.camera_id, i.kind, i.enabled
                   from videofor_inbox q join videofor_sources s on s.id=q.source_id
                   left join indicators i on i.key=q.indicator_key
                   where q.status='pending' order by q.id limit 1 for update of q"""
            )
            if row is None:
                return False
            result = await calculate(conn, row, cache)
            status = result["status"]
            new_value = result.get("after_value")
            if status == "applied":
                key = row["indicator_key"]
                day = row["event_time"].astimezone(cache.tz).date()
                await conn.execute(
                    """insert into events (event_type, event_time, source, checkpoint, value, payload)
                       values ($1,$2,'Videofor',$3,$4,jsonb_build_object('videofor_inbox_id',$5::bigint))""",
                    row["event_type"], row["event_time"], str(row["camera_id"]), row["amount"], row["id"])
                await Database.set_counter(conn, day, key, new_value)
            await conn.execute(
                """update videofor_inbox set status=$2,reason=$3,before_value=$4,after_value=$5,
                       processed_at=clock_timestamp() where id=$1""",
                row["id"], status, result["reason"], result.get("before_value"), new_value)
        if status == "applied":
            cache.rollover_if_needed()
            if day == cache.day:
                cache.values[key] = new_value
                cache.updated_at = cache.now()
                state.pusher.mark_dirty("event", details=f"Videofor · {key} → {new_value}")
    return True


async def run_worker(state):
    wakeup = state.videofor_wakeup
    wakeup.set()
    while True:
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=30)
        except asyncio.TimeoutError:
            pass
        wakeup.clear()
        try:
            while await process_next(state):
                await asyncio.sleep(0)
        except Exception:
            logger.exception("Не удалось обработать очередь Videofor, повтор через 5 секунд")
            await asyncio.sleep(5)
            wakeup.set()
