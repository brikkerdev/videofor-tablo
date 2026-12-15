"""Runtime receiver settings. Sender secrets never leave the server on reads."""
import hashlib
import hmac
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, SecretStr

from .config import settings
from .videofor_rules import Parsing, StrictModel

router = APIRouter()
CONFIG_KEY = "videofor_settings"


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


class Receiver(StrictModel):
    enabled: bool = True
    auth: Literal["api_key", "bearer"] = "api_key"
    parsing: Parsing = Field(default_factory=Parsing)


class SettingsUpdate(Receiver):
    new_key: SecretStr | None = None
    use_env_key: bool = False


class Profile(Receiver):
    key_hash: str | None = None

    @property
    def has_key(self):
        if self.key_hash:
            return not hmac.compare_digest(self.key_hash, digest(settings.api_key))
        return settings.videofor_enabled

    @property
    def active(self):
        return bool(self.enabled and settings.api_key and self.has_key)

    def authorized(self, headers):
        candidate = headers.get("x-api-key", "")
        if self.auth == "bearer":
            prefix, _, candidate = headers.get("authorization", "").partition(" ")
            if prefix.lower() != "bearer":
                return False
        return self.active and hmac.compare_digest(
            self.key_hash or digest(settings.videofor_api_key), digest(candidate)
        )


async def load_profile(db):
    raw = await db.get_config(CONFIG_KEY)
    return Profile.model_validate_json(raw) if raw else Profile()


def profile(state):
    return getattr(state, "videofor_profile", Profile())


async def save_profile(state, p):
    await state.db.set_config(CONFIG_KEY, p.model_dump_json())
    state.videofor_profile = p


@router.get("/settings")
async def read_settings(request: Request):
    state = request.app.state
    p = profile(state)
    last_seen = await state.db.pool.fetchval(
        "select received_at from videofor_inbox where not submitted_by_operator and status<>'archived' order by id desc limit 1")
    return {
        **p.model_dump(exclude={"key_hash"}),
        "has_key": p.has_key, "local_key": bool(p.key_hash), "active": p.active,
        "last_seen": last_seen,
        "url": str(request.url_for("videofor_receive")),
    }


@router.put("/settings")
async def update_settings(body: SettingsUpdate, request: Request):
    state = request.app.state
    async with state.lock:
        p = profile(state).model_copy(update={
            "enabled": body.enabled, "parsing": body.parsing, "auth": body.auth,
        })
        if body.new_key:
            key = body.new_key.get_secret_value()
            if body.use_env_key or not 16 <= len(key) <= 256 or not key.isascii() or not key.isprintable() or " " in key:
                raise HTTPException(400, "Ключ должен содержать 16–256 печатных ASCII-символов без пробелов")
            if key == settings.api_key:
                raise HTTPException(400, "Ключ отправителя должен отличаться от ключа управления")
            p.key_hash = digest(key)
        elif body.use_env_key:
            p.key_hash = None
        if p.enabled and not p.has_key:
            raise HTTPException(400, "Задайте отдельный ключ отправителя")
        await save_profile(state, p)
    return await read_settings(request)
