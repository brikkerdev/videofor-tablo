from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class EventIn(BaseModel):
    event_type: str
    event_time: datetime
    source: str
    object_type: str | None = None
    checkpoint: str | None = None
    value: int


class Threshold(BaseModel):
    value: int
    op: str = ">="
    color: str = "0xffff0000"
    target: str = "line"
    duration_seconds: int = 0


class LineConfig(BaseModel):
    key: str
    enabled: bool = True
    color: str = "0xffffffff"
    brightness: int = Field(default=255, ge=0, le=255)
    threshold: Threshold | None = None


class TextElement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    value: str = Field(max_length=256)


class ValueElement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["value"]
    field: str = Field(min_length=1)


class DateElement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["date"]
    format: str = Field(default="%d.%m.%Y", max_length=32, pattern=r"^(?:%[dmyY]|[ .,/–-])+$")


RowElement = Annotated[TextElement | ValueElement | DateElement, Field(discriminator="type")]
DisplayRow = Annotated[list[RowElement], Field(max_length=12)]


class BoardConfig(BaseModel):
    rows: list[DisplayRow] | None = Field(default=None, min_length=1, max_length=6)
    lines: list[LineConfig] = Field(default_factory=list)
    columns: int = 1
    align: str = "justify"
    padding: int = Field(default=0, ge=0, le=40)
    fontname: str = "Tahoma"
    fontsize: int = 16
    stunt: int = 2
    screen_brightness: int = Field(default=255, ge=0, le=255)

    def line(self, key: str) -> LineConfig:
        for ln in self.lines:
            if ln.key == key:
                return ln
        return LineConfig(key=key)


class RuleIn(BaseModel):
    event_type: str
    checkpoint: str | None = None
    indicator_key: str | None = None
    op: Literal["inc", "dec", "set"] = "inc"


class IndicatorIn(BaseModel):
    key: str | None = None
    display_name: str
    kind: Literal["daily", "gauge"] = "daily"
    sort_order: int | None = None
    rule: RuleIn | None = None


class IndicatorPatch(BaseModel):
    display_name: str | None = None
    kind: Literal["daily", "gauge"] | None = None
    sort_order: int | None = None
    enabled: bool | None = None
