import asyncio
import logging
from collections import deque
from datetime import datetime

from .db import Database
from .models import BoardConfig
from .render import BOARD_H, BOARD_W, render_areas
from .render import _alert
from .state import StateCache
from .tablo import TabloClient

logger = logging.getLogger("app.pusher")

TICK_SECONDS = 30
MIN_PUSH_INTERVAL = 2.0
PUSH_LOG_SIZE = 50
PAUSE_KEY = "display_paused"


class Pusher:
    def __init__(
        self,
        tablo: TabloClient,
        db: Database,
        state: StateCache,
        board: BoardConfig,
        retry_seconds: int,
        width: int = BOARD_W,
        height: int = BOARD_H,
        *,
        paused: bool = False,
    ):
        self.tablo = tablo
        self.db = db
        self.state = state
        self.board = board
        self.retry_seconds = retry_seconds
        self.width = width
        self.height = height
        self._dirty = asyncio.Event()
        self._last_push_t = 0.0
        # A screen update may span several HTTP requests. Finish all its
        # batches before clearing the screen, without locking the counters.
        self.output_lock = asyncio.Lock()
        self.paused = paused
        self.last_ok: bool | None = None
        self.last_error: str = ""
        self.last_push_at = None
        self._threshold_since: dict[str, datetime] = {}
        self._threshold_prev: dict[str, bool] = {}
        self._threshold_vals: dict[str, int] = {}
        self._trigger: str = "startup"
        self._trigger_details: str = ""
        self.push_log: deque = deque(maxlen=PUSH_LOG_SIZE)

    def mark_dirty(self, trigger: str = "manual", details: str = "") -> None:
        if self.paused:
            return
        self._trigger = trigger
        self._trigger_details = details
        self._dirty.set()

    async def clear(self) -> None:
        async with self.output_lock:
            if self.tablo.base_url:
                await self.tablo.push_areas([])
            await self.db.set_config(PAUSE_KEY, "1")
            self.paused = True
            self._dirty.clear()

    async def resume(self) -> None:
        async with self.output_lock:
            if self.paused:
                await self.db.set_config(PAUSE_KEY, "0")
                self.paused = False
                self._last_push_t = 0.0
            self.mark_dirty("push")

    async def run(self) -> None:
        display_day = self.state.day
        while True:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=TICK_SECONDS)
            except asyncio.TimeoutError:
                if self.state.today() == display_day:
                    continue
                self._trigger = "rollover"
                self._trigger_details = ""
            loop = asyncio.get_running_loop()
            wait = MIN_PUSH_INTERVAL - (loop.time() - self._last_push_t)
            if wait > 0:
                await asyncio.sleep(wait)
            self._dirty.clear()
            if self.paused:
                continue
            self.state.rollover_if_needed()
            now = self.state.now()

            for ln in self.board.lines:
                if ln.threshold is None:
                    self._threshold_since.pop(ln.key, None)
                    self._threshold_prev.pop(ln.key, None)
                    continue
                val = self.state.values.get(ln.key, 0)
                duration = ln.threshold.duration_seconds or 0
                is_alert = _alert(ln.threshold, val)
                was_alert = self._threshold_prev.get(ln.key, False)
                prev_val = self._threshold_vals.get(ln.key)
                self._threshold_prev[ln.key] = is_alert
                self._threshold_vals[ln.key] = val

                if duration == 0:
                    if is_alert:
                        self._threshold_since.setdefault(ln.key, now)
                    else:
                        self._threshold_since.pop(ln.key, None)
                else:
                    val_changed = prev_val is not None and val != prev_val
                    if is_alert and (not was_alert or val_changed):
                        self._threshold_since[ln.key] = now
                        loop = asyncio.get_running_loop()
                        loop.call_later(duration + 0.1, self._dirty.set)
                    since = self._threshold_since.get(ln.key)
                    if since and (now - since).total_seconds() >= duration:
                        self._threshold_since.pop(ln.key, None)

            if not self.tablo.base_url:
                display_day = now.date()
                continue
            device = self.tablo.device or {}
            areas = render_areas(
                self.state.indicators,
                self.state.values,
                self.board,
                device.get("width", self.width),
                device.get("height", self.height),
                threshold_since=self._threshold_since,
                day=now.date(),
            )
            try:
                async with self.output_lock:
                    if self.paused or not self.tablo.base_url:
                        continue
                    await self.tablo.push_areas(areas)
                await self.db.set_pushed_at()
                self._last_push_t = asyncio.get_running_loop().time()
                display_day = now.date()
                self.last_ok = True
                self.last_error = ""
                self.last_push_at = now
                self.push_log.appendleft({"at": now.strftime("%H:%M:%S"), "ok": True, "error": "", "trigger": self._trigger, "details": self._trigger_details})
                logger.info("Состояние доставлено на табло (%d областей)", len(areas))
            except Exception as exc:
                self.last_ok = False
                self.last_error = str(exc)
                self.last_push_at = now
                self.push_log.appendleft({"at": now.strftime("%H:%M:%S"), "ok": False, "error": str(exc), "trigger": self._trigger, "details": self._trigger_details})
                logger.warning("Push на табло не удался: %s", exc)
                self._dirty.set()
                await asyncio.sleep(self.retry_seconds)
