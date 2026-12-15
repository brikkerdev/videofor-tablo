"""One operator timeline. Each changed indicator has an independent history."""
import json
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

router = APIRouter(prefix="/api/journal")


@router.get("")
async def journal(request: Request, before: str | None = None, source_id: int | None = None,
                  indicator_key: str | None = None, origin: Literal["videofor", "archive", "manual"] | None = None,
                  submitted_by_operator: bool | None = None,
                  status: str | None = None,
                  limit: int = Query(25, ge=1, le=100)):
    # Wall time alone is insufficient when one API call changes several indicators.
    stamp = channel = row_id = None
    if before:
        try:
            date, channel, number = before.split("|")
            stamp, row_id = datetime.fromisoformat(date), int(number)
            if not stamp.tzinfo or not 0 < row_id < 2**63:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Неверная граница страницы") from None
    rows = await request.app.state.db.pool.fetch(
        """with activity as (
               select 'videofor'::text as origin, q.id, q.received_at, q.source_id,
                      q.submitted_by_operator, q.status, q.reason,
                      q.indicator_key, q.op, q.amount, q.before_value, q.after_value,
                      q.matched_rule, q.event_id, q.event_time, s.camera_id, s.configuration_id,
                      s.configuration_name, s.event_type, null::text as checkpoint
               from videofor_inbox q left join videofor_sources s on s.id=q.source_id
               union all
               select case when a.origin='api' then 'archive' else a.origin end,
                      a.id, a.received_at, null, false,
                      case when a.unmatched is null then 'applied' else 'unmapped' end,
                      case when a.unmatched is not null then 'Нет правила для этого события и точки' end,
                      a.indicator_key, a.op, a.amount, a.before_value, a.after_value,
                      null, null, e.event_time, null, null, null,
                      coalesce(e.event_type,a.unmatched->>'event_type'),
                      coalesce(e.checkpoint,a.unmatched->>'checkpoint')
               from counter_activity a left join events e on e.id=a.event_id
           )
           select * from activity
           where ($1::timestamptz is null or (received_at,origin,id)<($1,$2::text,$3::bigint))
             and ($4::bigint is null or source_id=$4)
             and ($5::text is null or indicator_key=$5)
             and ($6::text is null or origin=$6)
             and ($7::text is null or status=$7)
             and ($8::boolean is null or (origin='videofor' and submitted_by_operator=$8))
           order by received_at desc, origin desc, id desc limit $9""",
        stamp, channel, row_id, source_id, indicator_key, origin, status, submitted_by_operator, limit + 1)
    items = [{**dict(r), "matched_rule": json.loads(r["matched_rule"] or "null")} for r in rows[:limit]]
    cursor = None
    if len(rows) > limit:
        last = items[-1]
        cursor = f"{last['received_at'].isoformat()}|{last['origin']}|{last['id']}"
    return {"items": items, "next": cursor}


@router.get("/archive/{record_id}")
async def archive_payload(record_id: int, request: Request):
    payload = await request.app.state.db.pool.fetchval(
        """select coalesce(a.unmatched,e.payload) from counter_activity a
           left join events e on a.event_id=e.id where a.id=$1 and a.origin='api'""", record_id)
    if payload is None:
        raise HTTPException(404, "Нет данных запроса")
    return Response(content=payload, media_type="application/json", headers={"Cache-Control": "no-store"})
