import asyncio
import hmac
import json
import logging
import re
from urllib.parse import urlparse
from uuid import uuid4
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import settings
from .db import Database
from .models import (
    BoardConfig,
    EventIn,
    IndicatorIn,
    IndicatorPatch,
    LineConfig,
    RuleIn,
    ValueElement,
)
from .pusher import Pusher
from .render import BOARD_H, BOARD_W, render_areas
from .rules import apply_op, match_rules
from .state import StateCache
from .tablo import TabloClient

logger = logging.getLogger("app")

STATIC_DIR = Path(__file__).parent / "static"
CONFIG_KEY = "display_config"

_bg_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _bg_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("Фоновая задача упала: %s", t.exception())

    task.add_done_callback(_done)
    return task


def migrate_rows(board: BoardConfig, indicators) -> BoardConfig:
    if board.rows is not None:
        return board
    by_key = {item.key: item for item in indicators}
    ordered = [line.key for line in board.lines if line.key in by_key]
    ordered += [item.key for item in indicators if item.key not in ordered]
    visible = [by_key[key] for key in ordered if board.line(key).enabled]
    row_count = max(3, (len(visible) + 1) // 2)
    rows = [[] for _ in range(row_count)]
    for index, item in enumerate(visible):
        row = rows[index // 2]
        row.extend([
            {"type": "text", "value": ("   " if row else "") + item.display_name + ": "},
            {"type": "value", "field": item.key},
        ])
    return BoardConfig.model_validate({**board.model_dump(), "rows": rows})


def build_board(raw: str | None, indicators) -> BoardConfig:
    if raw:
        try:
            board = BoardConfig.model_validate_json(raw)
        except Exception:
            logger.warning("display_config повреждён, беру значения по умолчанию")
            board = BoardConfig()
    else:
        board = BoardConfig()
    known = {ln.key for ln in board.lines}
    for ind in indicators:
        if ind.key not in known:
            board.lines.append(LineConfig(key=ind.key))
    return migrate_rows(board, indicators)


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (value or "").lower()).strip("_")


async def reload_dictionaries(app: FastAPI, prune: bool = False) -> None:
    db: Database = app.state.db
    cache: StateCache = app.state.cache
    async with app.state.lock:
        cache.rollover_if_needed()
        today = cache.today()
        today_values, prev_values = await db.load_state(today)
        cache.load(await db.load_indicators(), today_values, prev_values, today)
        app.state.rules = await db.load_rules()
        board = build_board(await db.get_config(CONFIG_KEY), cache.indicators)
        if prune:
            keys = await db.load_all_indicator_keys()
            board.lines = [ln for ln in board.lines if ln.key in keys]
            if board.rows is not None:
                for row in board.rows:
                    row[:] = [part for part in row if not isinstance(part, ValueElement) or part.field in keys]
        app.state.board = board
        app.state.pusher.board = board
        await db.set_config(CONFIG_KEY, board.model_dump_json())
    app.state.pusher.mark_dirty("reload")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=settings.log_level.upper())
    db = Database(settings.database_url)
    await db.connect()
    await db.init_schema()

    state = StateCache(settings.tz)
    today = state.today()
    today_values, prev_values = await db.load_state(today)
    state.load(await db.load_indicators(), today_values, prev_values, today)

    raw_board = await db.get_config(CONFIG_KEY)
    board = build_board(raw_board, state.indicators)
    try:
        legacy_board = json.loads(raw_board) if raw_board else {}
    except ValueError:
        legacy_board = None
    legacy_rows = isinstance(legacy_board, dict) and legacy_board.get("rows") is None and raw_board is not None
    legacy_panel = legacy_board.get("top_panel") if isinstance(legacy_board, dict) else None
    # Older releases also showed the panel with the default configuration.
    had_panel = raw_board is None or (
        isinstance(legacy_panel, dict) and legacy_panel.get("enabled", True)
    )
    previous_area_count = 0
    if had_panel or legacy_rows:
        old_count = 2 * len([ind for ind in state.indicators if board.line(ind.key).enabled])
        previous_area_count = old_count + (1 if had_panel else 0)

    tablo_url        = await db.get_config("tablo_url")        or settings.tablo_url
    tablo_token      = await db.get_config("tablo_token")      or settings.tablo_token
    tablo_matrix_ip  = await db.get_config("tablo_matrix_ip")  or settings.tablo_matrix_ip
    tablo_matrix_pass= await db.get_config("tablo_matrix_pass")or settings.tablo_matrix_pass

    tablo = TabloClient(
        tablo_url,
        tablo_token,
        tablo_matrix_ip,
        tablo_matrix_pass,
        previous_area_count=previous_area_count,
    )
    tablo.start()
    width, height = BOARD_W, BOARD_H
    for _ in range(16):
        if tablo.connected:
            break
        await asyncio.sleep(0.5)
    if tablo.device:
        width = tablo.device.get("width", width)
        height = tablo.device.get("height", height)

    pusher = Pusher(tablo, db, state, board, settings.push_retry_seconds, width, height)
    if had_panel or legacy_rows or await db.is_dirty():
        pusher.mark_dirty("startup")
    pusher_task = asyncio.create_task(pusher.run())

    app.state.db = db
    app.state.cache = state
    app.state.board = board
    app.state.tablo = tablo
    app.state.rules = await db.load_rules()
    app.state.pusher = pusher
    app.state.lock = asyncio.Lock()
    logger.info("Сервис запущен, день %s, пояс %s, панель %dx%d", today, state.tz, width, height)

    yield

    pusher_task.cancel()
    await tablo.close()
    await db.close()


app = FastAPI(title="videofor-tablo integration", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def admin_guard(request: Request, call_next):
    path = request.url.path
    if (
        settings.api_key
        and request.method != "OPTIONS"
        and path.startswith("/api/")
        and not hmac.compare_digest(request.headers.get("x-api-key") or "", settings.api_key)
    ):
        resp = JSONResponse(
            status_code=401,
            content={"status": "error", "message": "Unauthorized"},
        )
    else:
        resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=400,
        content={"status": "error", "message": "Invalid request body"},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "message": str(exc.detail)},
    )


@app.post("/api/events")
async def receive_event(
    event: EventIn,
    request: Request,
    x_api_key: str | None = Header(default=None),
):
    if settings.api_key and not hmac.compare_digest(x_api_key or "", settings.api_key):
        raise HTTPException(status_code=401, detail="Unauthorized")

    cache: StateCache = request.app.state.cache
    await request.app.state.db.record_observed_event(event)
    matched = match_rules(request.app.state.rules, event.event_type)
    if not matched:
        await request.app.state.db.record_unmatched_event(event)
        raise HTTPException(status_code=400, detail="Invalid event type")

    if event.event_time.tzinfo is None:
        event.event_time = event.event_time.replace(tzinfo=cache.tz)

    async with request.app.state.lock:
        cache.rollover_if_needed()
        old_vals: dict[str, int] = {}
        changes: dict[str, int] = {}
        for rule in matched:
            if rule.indicator_key not in old_vals:
                old_vals[rule.indicator_key] = cache.values.get(rule.indicator_key, 0)
            current = changes.get(rule.indicator_key, old_vals[rule.indicator_key])
            changes[rule.indicator_key] = apply_op(rule.op, current, event.value)
        await request.app.state.db.record_event(event, changes, cache.day)
        cache.values.update(changes)
        cache.updated_at = cache.now()

    ind_by_key = {ind.key: ind.display_name for ind in cache.indicators}
    parts = []
    for key, new_val in changes.items():
        delta = new_val - old_vals.get(key, 0)
        name = ind_by_key.get(key, key)
        parts.append(f"{name} {'+' if delta >= 0 else ''}{delta}")
    request.app.state.pusher.mark_dirty("event", details="; ".join(parts))
    return {
        "status": "success",
        "message": "Data received and displayed",
        "received_at": cache.now().isoformat(timespec="seconds"),
    }


@app.get("/api/state")
async def get_state(request: Request):
    cache: StateCache = request.app.state.cache
    cache.rollover_if_needed()
    return cache.snapshot()


@app.get("/api/display/config")
async def get_display_config(request: Request):
    board: BoardConfig = request.app.state.board
    cache: StateCache = request.app.state.cache
    tablo: TabloClient = request.app.state.tablo
    device = tablo.device or {}
    return {
        "board": board.model_dump(),
        "indicators": [
            {"key": ind.key, "display_name": ind.display_name}
            for ind in cache.indicators
        ],
        "device": {
            "width": device.get("width", BOARD_W),
            "height": device.get("height", BOARD_H),
        },
    }


def validate_row_fields(board: BoardConfig, keys: set[str]) -> None:
    for row_number, row in enumerate(board.rows or (), 1):
        for element in row:
            if isinstance(element, ValueElement) and element.field not in keys:
                raise HTTPException(400, f"Строка {row_number}. Неизвестный показатель {element.field}")


@app.put("/api/display/config")
async def put_display_config(body: BoardConfig, request: Request):
    async with request.app.state.lock:
        body = migrate_rows(body, request.app.state.cache.indicators)
        validate_row_fields(body, await request.app.state.db.load_all_indicator_keys())
        await request.app.state.db.set_config(CONFIG_KEY, body.model_dump_json())
        request.app.state.board = body
        request.app.state.pusher.board = body
    request.app.state.pusher.mark_dirty("config")
    return {"board": body.model_dump()}


@app.post("/api/display/preview")
async def preview_draft(raw: dict, request: Request):
    """Validate a candidate configuration and render it without saving."""
    from pydantic import ValidationError

    raw = {key: value for key, value in raw.items() if key not in {"top_panel", "online_window_seconds"}}
    if not raw or not any(key in BoardConfig.model_fields for key in raw):
        raise HTTPException(400, "Ожидалась конфигурация табло")
    try:
        board = BoardConfig.model_validate(raw)
    except ValidationError as exc:
        issue = exc.errors()[0]
        field = ".".join(str(part) for part in issue["loc"])
        raise HTTPException(400, f"{field}: {issue['msg']}") from exc

    def check_fields(data, model, path=""):
        for key, value in data.items():
            if key not in type(model).model_fields:
                raise HTTPException(400, f"Неизвестное поле: {path}{key}")
            nested = getattr(model, key)
            if isinstance(value, dict) and isinstance(nested, BaseModel):
                check_fields(value, nested, f"{path}{key}.")
            if isinstance(value, list) and isinstance(nested, list):
                for i, (item, parsed) in enumerate(zip(value, nested)):
                    if isinstance(item, dict) and isinstance(parsed, BaseModel):
                        check_fields(item, parsed, f"{path}{key}[{i}].")

    check_fields(raw, board)
    cache = request.app.state.cache
    board = migrate_rows(board, cache.indicators)
    known = await request.app.state.db.load_all_indicator_keys()
    validate_row_fields(board, known)
    seen = set()
    for line in board.lines:
        if line.key not in known or line.key in seen:
            raise HTTPException(400, f"Неизвестный или повторяющийся показатель: {line.key}")
        seen.add(line.key)
    for ind in cache.indicators:
        if ind.key not in seen:
            board.lines.append(LineConfig(key=ind.key))
    device = request.app.state.tablo.device or {}
    width, height = device.get("width", BOARD_W), device.get("height", BOARD_H)
    if board.columns not in (1, 2) or board.fontsize < 1:
        raise HTTPException(400, "Проверьте число колонок и размер шрифта")
    cache.rollover_if_needed()
    areas = render_areas(cache.indicators, cache.values, board, width, height, day=cache.day)
    return {"areas": areas, "board": board.model_dump()}


@app.get("/api/display/preview")
async def get_display_preview(request: Request):
    cache: StateCache = request.app.state.cache
    board: BoardConfig = request.app.state.board
    tablo: TabloClient = request.app.state.tablo
    device = tablo.device or {}
    width = device.get("width", BOARD_W)
    height = device.get("height", BOARD_H)
    cache.rollover_if_needed()
    areas = render_areas(cache.indicators, cache.values, board, width, height, day=cache.day)
    return {"areas": areas}


@app.post("/api/display/push")
async def push_display(request: Request):
    request.app.state.pusher.mark_dirty("push")
    return {"status": "ok"}


@app.post("/api/display/clear")
async def clear_display(request: Request):
    tablo: TabloClient = request.app.state.tablo
    pusher: Pusher = request.app.state.pusher
    pusher.paused = True
    pusher._dirty.clear()
    try:
        await tablo.push_areas([])
    except Exception as exc:
        pusher.paused = False
        raise HTTPException(status_code=502, detail=str(exc))
    return {"status": "ok"}


@app.get("/api/tablo/status")
async def get_tablo_status(request: Request):
    tablo: TabloClient = request.app.state.tablo
    pusher: Pusher = request.app.state.pusher
    reachable = tablo.base_url != ""
    device = tablo.device or {}
    last_push = None
    if pusher.last_push_at is not None:
        last_push = {
            "at": pusher.last_push_at.strftime("%H:%M:%S"),
            "ok": pusher.last_ok,
            "error": pusher.last_error,
        }
    return {
        "reachable": reachable,
        "simulated": settings.tablo_simulated,
        "connected": tablo.connected,
        "paused": pusher.paused,
        "url": tablo.base_url,
        "device": {
            "width": device.get("width", BOARD_W),
            "height": device.get("height", BOARD_H),
            "brightness": device.get("brightness", "—"),
        },
        "last_push": last_push,
    }


@app.post("/api/tablo/reconnect")
async def reconnect_tablo(request: Request):
    tablo: TabloClient = request.app.state.tablo
    _spawn(tablo.reconnect())
    return {"status": "ok"}


@app.get("/api/tablo/push-log")
async def get_push_log(request: Request):
    pusher: Pusher = request.app.state.pusher
    return list(pusher.push_log)


class TabloConnectionIn(BaseModel):
    url: str = ""
    token: str = ""
    matrix_ip: str = ""
    matrix_pass: str = ""


@app.get("/api/tablo/connection")
async def get_tablo_connection(request: Request):
    db: Database = request.app.state.db
    tablo: TabloClient = request.app.state.tablo
    cur_token = await db.get_config("tablo_token") or settings.tablo_token
    cur_pass = await db.get_config("tablo_matrix_pass") or settings.tablo_matrix_pass
    return {
        "url":             await db.get_config("tablo_url")         or settings.tablo_url,
        "token":           "",
        "has_token":       bool(cur_token),
        "matrix_ip":       await db.get_config("tablo_matrix_ip")   or settings.tablo_matrix_ip,
        "matrix_pass":     "",
        "has_matrix_pass": bool(cur_pass),
        "active_url":      tablo.base_url,
    }


@app.put("/api/tablo/connection")
async def put_tablo_connection(body: TabloConnectionIn, request: Request):
    db: Database = request.app.state.db
    tablo: TabloClient = request.app.state.tablo
    url = body.url.strip()
    if url:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(status_code=400, detail="URL шлюза должен начинаться с http:// или https://")
    cur_token = await db.get_config("tablo_token") or settings.tablo_token
    cur_pass = await db.get_config("tablo_matrix_pass") or settings.tablo_matrix_pass
    new_token = body.token.strip() if body.token.strip() else cur_token
    new_pass = body.matrix_pass.strip() if body.matrix_pass.strip() else cur_pass
    await db.set_config("tablo_url",         url)
    await db.set_config("tablo_token",       new_token)
    await db.set_config("tablo_matrix_ip",   body.matrix_ip.strip())
    await db.set_config("tablo_matrix_pass", new_pass)
    _spawn(tablo.reconfigure(url, new_token, body.matrix_ip.strip(), new_pass))
    return {"status": "ok"}


class BrightnessIn(BaseModel):
    value: int = Field(ge=0, le=255)


@app.post("/api/tablo/brightness")
async def set_brightness(body: BrightnessIn, request: Request):
    tablo: TabloClient = request.app.state.tablo
    ok = await tablo.set_brightness(body.value)
    async with request.app.state.lock:
        request.app.state.board.screen_brightness = body.value
        await request.app.state.db.set_config(
            CONFIG_KEY, request.app.state.board.model_dump_json()
        )
    return {"status": "ok" if ok else "unreachable", "value": body.value}


class AdjustIn(BaseModel):
    key: str
    delta: int


@app.post("/api/state/adjust")
async def adjust_state(body: AdjustIn, request: Request):
    cache: StateCache = request.app.state.cache
    async with request.app.state.lock:
        cache.rollover_if_needed()
        current = cache.values.get(body.key, 0)
        new_val = max(0, current + body.delta)
        cache.values[body.key] = new_val
        cache.updated_at = cache.now()
        await request.app.state.db.set_counter_value(cache.day, body.key, new_val)
    request.app.state.pusher.mark_dirty("adjust")
    return {"key": body.key, "value": new_val}


@app.get("/api/event-catalog")
async def get_event_catalog(request: Request):
    db: Database = request.app.state.db
    board: BoardConfig = request.app.state.board
    observed = await db.list_observed_events()
    indicators = await db.load_all_indicators()
    rules = await db.load_all_rules()

    ind_by_key = {i["key"]: i for i in indicators}
    obs_by_type = {o["event_type"]: o for o in observed}
    rules_by_event: dict[str, list[dict]] = {}
    for r in rules:
        rules_by_event.setdefault(r["event_type"], []).append(r)

    events = []
    for et in sorted(set(obs_by_type) | set(rules_by_event)):
        o = obs_by_type.get(et)
        mappings = []
        for r in rules_by_event.get(et, []):
            ind = ind_by_key.get(r["indicator_key"])
            mappings.append(
                {
                    "indicator_key": r["indicator_key"],
                    "display_name": ind["display_name"] if ind else r["indicator_key"],
                    "op": r["op"],
                    "checkpoint": r["checkpoint"],
                    "rule_enabled": r["enabled"],
                    "indicator_enabled": bool(ind and ind["enabled"]),
                    "line_enabled": board.line(r["indicator_key"]).enabled,
                }
            )
        if not mappings:
            status = "unhandled"
        elif any(
            m["rule_enabled"] and m["indicator_enabled"] and m["line_enabled"]
            for m in mappings
        ):
            status = "displayed"
        else:
            status = "configured"
        events.append(
            {
                "event_type": et,
                "object_type": o["object_type"] if o else None,
                "checkpoint": o["checkpoint"] if o else None,
                "count": o["count"] if o else 0,
                "last_seen": o["last_seen"].isoformat() if o and o["last_seen"] else None,
                "observed": o is not None,
                "received": bool(o and o["count"] > 0),
                "status": status,
                "mappings": mappings,
            }
        )

    unmatched = await db.list_unmatched_events()
    return {
        "unmatched": [
            {**event, "last_seen": event["last_seen"].isoformat(timespec="seconds")}
            for event in unmatched
        ],
        "events": events,
        "indicators": [
            {
                "key": i["key"],
                "display_name": i["display_name"],
                "kind": i["kind"],
                "sort_order": i["sort_order"],
                "enabled": i["enabled"],
                "line_enabled": board.line(i["key"]).enabled,
            }
            for i in indicators
        ],
    }


@app.post("/api/indicators")
async def create_indicator(body: IndicatorIn, request: Request):
    db: Database = request.app.state.db
    base = body.key or (body.rule.event_type if body.rule else body.display_name)
    key = slugify(base)
    if not key and not body.key:
        key = f"indicator_{uuid4().hex}"
    if not key:
        raise HTTPException(status_code=400, detail="Cannot derive indicator key; provide 'key'")
    if await db.indicator_exists(key):
        raise HTTPException(status_code=409, detail=f"Indicator '{key}' already exists")
    sort_order = (
        body.sort_order
        if body.sort_order is not None
        else await db.max_sort_order() + 10
    )
    await db.create_indicator(key, body.display_name, body.kind, sort_order)
    if body.rule:
        await db.create_rule(body.rule.event_type, None, key, body.rule.op)
    await reload_dictionaries(request.app)
    return {"status": "ok", "key": key}


@app.patch("/api/indicators/{key}")
async def patch_indicator(key: str, body: IndicatorPatch, request: Request):
    db: Database = request.app.state.db
    if not await db.indicator_exists(key):
        raise HTTPException(status_code=404, detail=f"Indicator '{key}' not found")
    await db.update_indicator(
        key,
        display_name=body.display_name,
        kind=body.kind,
        sort_order=body.sort_order,
        enabled=body.enabled,
    )
    await reload_dictionaries(request.app)
    return {"status": "ok"}


@app.delete("/api/indicators/{key}")
async def delete_indicator(key: str, request: Request):
    db: Database = request.app.state.db
    if not await db.indicator_exists(key):
        raise HTTPException(status_code=404, detail=f"Indicator '{key}' not found")
    await db.delete_indicator(key)
    await reload_dictionaries(request.app, prune=True)
    return {"status": "ok"}


@app.post("/api/event-rules")
async def create_event_rule(body: RuleIn, request: Request):
    db: Database = request.app.state.db
    if not body.indicator_key:
        raise HTTPException(status_code=400, detail="indicator_key is required")
    if not await db.indicator_exists(body.indicator_key):
        raise HTTPException(
            status_code=404, detail=f"Indicator '{body.indicator_key}' not found"
        )
    await db.create_rule(body.event_type, None, body.indicator_key, body.op)
    await reload_dictionaries(request.app)
    return {"status": "ok"}


@app.delete("/api/event-rules")
async def delete_event_rule(event_type: str, indicator_key: str, request: Request):
    await request.app.state.db.delete_rule(event_type, indicator_key)
    await reload_dictionaries(request.app)
    return {"status": "ok"}


@app.delete("/api/unmatched-events")
async def dismiss_unmatched_event(event_type: str, request: Request, checkpoint: str | None = None):
    await request.app.state.db.delete_unmatched_event(event_type, checkpoint)
    return {"status": "ok"}


@app.delete("/api/event-catalog/{event_type}")
async def dismiss_observed_event(event_type: str, request: Request):
    await request.app.state.db.delete_observed_event(event_type)
    return {"status": "ok"}


@app.get("/health")
async def health(request: Request):
    await request.app.state.db.ping()
    return {"status": "ok"}


@app.get("/")
async def root():
    return RedirectResponse(url="/ui/")


app.mount("/ui", StaticFiles(directory=str(STATIC_DIR), html=True), name="ui")
