"""Pure functions shared by the rule editor, HTTP receiver and manual replay."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_COUNT = 2_147_483_647
Path = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^.\s]+(\.[^.\s]+)*$")]
MISSING = object()


def lookup(payload, path: str):
    """Dot-separated object keys and zero-based array indices. No expressions."""
    value = payload
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            return MISSING
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Condition(StrictModel):
    path: Path
    op: Literal["eq", "ne", "exists", "missing"] = "eq"
    value: str = Field(default="", max_length=512)

    def matches(self, payload):
        item = lookup(payload, self.path)
        if self.op == "missing":
            return item is MISSING
        if self.op == "exists":
            return item is not MISSING
        if item is MISSING or isinstance(item, (dict, list)):
            return False
        text = "null" if item is None else str(item).lower() if isinstance(item, bool) else str(item)
        return (text == self.value) == (self.op == "eq")


class Action(StrictModel):
    enabled: bool = True
    name: str = Field(default="", max_length=120)
    indicator_key: str = Field(min_length=1)
    op: Literal["inc", "dec", "set"]
    conditions: list[Condition] = Field(default_factory=list, max_length=16)
    value_path: Path | None = None
    amount: int = Field(default=1, strict=True, ge=0, le=MAX_COUNT)


class Binding(StrictModel):
    rules: list[Action] = Field(min_length=1, max_length=64)
    include_unmapped: bool = False

    @model_validator(mode="before")
    @classmethod
    def legacy(cls, data):
        if isinstance(data, dict) and "indicator_key" in data:
            rule = dict(data)
            replay = rule.pop("include_unmapped", False)
            if rule.get("op") == "set":
                rule.setdefault("value_path", "object_count")
            return {"rules": [rule], "include_unmapped": replay}
        return data

    @model_validator(mode="after")
    def check_order(self):
        active = [rule for rule in self.rules if rule.enabled]
        if any(not rule.conditions for rule in active[:-1]):
            raise ValueError("Правило без условий должно быть последним")
        return self


def decide(payload, rules: list[Action]) -> dict:
    if not rules:
        return {"status": "unmapped", "reason": "Нет правил для этого источника"}
    if not any(rule.enabled for rule in rules):
        return {"status": "disabled", "reason": "Все правила источника отключены"}
    skipped = []
    for pos, rule in enumerate(rules, 1):
        if not rule.enabled:
            continue
        failed = next((c for c in rule.conditions if not c.matches(payload)), None)
        if failed:
            skipped.append(f"№{pos} · {failed.path}")
            continue
        result = {"rule": rule.model_dump(), "position": pos}
        amount = rule.amount
        if rule.value_path:
            amount = lookup(payload, rule.value_path)
            if isinstance(amount, str) and amount.isdecimal() and len(amount) <= 10:
                amount = int(amount)
            if type(amount) is not int or not 0 <= amount <= MAX_COUNT:
                return dict(result, status="missing_count",
                            reason=f"В поле {rule.value_path} нет целого числа от 0 до {MAX_COUNT}")
        return dict(result, status="pending", amount=amount, reason=None)
    return {"status": "filtered", "reason": "Не совпали условия " + ", ".join(skipped)}


class Parsing(StrictModel):
    id_path: Path = "id"
    time_path: Path | None = None
    use_received_at: bool = False
    deduplicate: bool = True

    def identity(self, data):
        value = lookup(data, self.id_path)
        if not self.deduplicate or type(value) not in (str, int):
            return None
        text = str(value).strip()
        if not text or len(text) > 256:
            return None
        try:
            return str(UUID(text))
        except ValueError:
            return text

    def timestamp(self, data, now):
        if self.use_received_at:
            return now
        if self.time_path:
            value = lookup(data, self.time_path)
        else:
            value = data.get("dt_start")
            if value is None:
                value = data.get("ts_start")
        try:
            if type(value) is int or (isinstance(value, str) and value.isdecimal()):
                dt = datetime.fromtimestamp(int(value) / 1000, timezone.utc)
            elif isinstance(value, str):
                dt = datetime.fromisoformat(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=now.tzinfo)
            else:
                return None
            if 1 < dt.year < 9999:
                return dt
        except (OverflowError, OSError, ValueError):
            pass
        return None


def apply_op(op: str, current: int, value: int) -> int:
    if op == "inc":
        return current + value
    if op == "dec":
        return max(0, current - value)
    if op == "set":
        return max(0, value)
    raise ValueError(f"Unknown op: {op}")
