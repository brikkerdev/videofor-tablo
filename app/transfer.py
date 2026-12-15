"""Portable Tablo configuration. No credentials, hardware addresses or event data."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, model_validator

from .models import BoardConfig, ValueElement
from .videofor import replace_rules, rules_by_source, upsert_source
from .videofor_rules import Action, Binding, Parsing, StrictModel
from .videofor_settings import CONFIG_KEY, profile

router = APIRouter(prefix="/api/videofor")


class Indicator(StrictModel):
    key: str = Field(pattern=r"^[a-z0-9_]+$", max_length=256)
    display_name: str = Field(min_length=1, max_length=256)
    kind: Literal["daily", "gauge"]
    sort_order: int = Field(ge=-2147483648, le=2147483647)
    enabled: bool


class Source(StrictModel):
    camera_id: UUID
    configuration_id: UUID
    configuration_name: str | None
    event_type: str = Field(min_length=1, max_length=256)
    rules: list[Action] = Field(max_length=64)


class Package(StrictModel):
    format: Literal["tablo-config-v2"]
    indicators: list[Indicator] = Field(min_length=1)
    sources: list[Source]
    parsing: Parsing
    board: BoardConfig

    @model_validator(mode="before")
    @classmethod
    def read_previous_export(cls, data):
        if isinstance(data, dict) and data.get("format") == "tablo-config-v1":
            data = {**data, "format": "tablo-config-v2"}
            data.pop("event_rules", None)
        return data

    @model_validator(mode="after")
    def check_references(self):
        keys = {i.key for i in self.indicators}
        if len(keys) != len(self.indicators):
            raise ValueError("Повтор показателя")
        if len({(s.camera_id, s.configuration_id, s.event_type) for s in self.sources}) != len(self.sources):
            raise ValueError("Повтор источника")
        refs = set()
        for source in self.sources:
            if source.rules:
                Binding(rules=source.rules)
            refs.update(r.indicator_key for r in source.rules)
        lines = {line.key for line in self.board.lines}
        if len(lines) != len(self.board.lines) or self.board.columns not in (1, 2) or self.board.fontsize < 1:
            raise ValueError("Проверьте параметры экрана")
        refs.update(lines)
        refs.update(item.field for row in self.board.rows or [] for item in row if isinstance(item, ValueElement))
        if not refs <= keys:
            raise ValueError("Неизвестный показатель в правилах или раскладке")
        return self


@router.get("/configuration")
async def export_config(request: Request):
    state = request.app.state
    async with state.lock, state.db.pool.acquire() as conn, conn.transaction(
        isolation="repeatable_read", readonly=True
    ):
        rows = await conn.fetch(
            """select id, camera_id, configuration_id, configuration_name, event_type
               from videofor_sources where configuration_id is not null and event_type is not null
               order by id""")
        rules = await rules_by_source(conn)
        sources = []
        for row in rows:
            data = dict(row)
            sources.append(Source(rules=rules.get(data.pop("id"), []), **data))
        indicators = await conn.fetch("select * from indicators order by sort_order, key")
        package = Package(format="tablo-config-v2", indicators=[dict(i) for i in indicators],
                          sources=sources,
                          parsing=profile(state).parsing, board=state.board)
    return Response(content=package.model_dump_json(indent=2), media_type="application/json",
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": 'attachment; filename="tablo-config-v2.json"'})


async def import_config(state, package: Package):
    """Caller holds state.lock through the subsequent cache refresh."""
    p = profile(state).model_copy(update={"parsing": package.parsing})
    async with state.db.pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("select exists(select 1 from videofor_inbox where status='pending')"):
            raise HTTPException(409, "Дождитесь обработки очереди перед импортом")
        await conn.executemany(
            """insert into indicators (key,display_name,kind,sort_order,enabled) values ($1,$2,$3,$4,$5)
               on conflict (key) do update set display_name=excluded.display_name, kind=excluded.kind,
               sort_order=excluded.sort_order, enabled=excluded.enabled""",
            [(i.key, i.display_name, i.kind, i.sort_order, i.enabled) for i in package.indicators])
        for s in package.sources:
            source_id = await upsert_source(conn, s.camera_id, s.configuration_id,
                                            s.configuration_name, s.event_type)
            await replace_rules(conn, source_id, s.rules)
        await conn.executemany(
            """insert into config (key,value) values ($1,$2)
               on conflict (key) do update set value=excluded.value,updated_at=now()""",
            [(CONFIG_KEY, p.model_dump_json()), ("display_config", package.board.model_dump_json())])
    state.videofor_profile = p


@router.post("/configuration/validate")
async def validate_config(body: Package):
    return {"indicators": len(body.indicators),
            "sources": len(body.sources), "rules": sum(len(s.rules) for s in body.sources),
            "rows": len(body.board.rows or [])}
