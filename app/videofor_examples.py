"""Synthetic inputs shared by the operator panel and the CLI simulator."""
import random
from datetime import datetime
from uuid import NAMESPACE_URL, uuid4, uuid5


SCENARIOS = {
    "exit": ("TK1", "Выезд из гаража ТК1", "car"),
    "parking": ("TK2", "Машина на парковке", "car"),
    "violation": ("TK2", "Нарушение границы зоны", "recognition_area"),
    "students": ("TK3", "Число учеников", "recognition_counter"),
    "instructors": ("TK4", "Число инструкторов", "recognition_counter"),
    "gate-in": ("TK3", "Проходная трека", "recognition_area"),
    "gate-out": ("TK3", "Проходная трека", "recognition_area"),
}


def make_event(scenario: str, *, count: int | None = None, when: datetime | None = None) -> dict:
    camera, name, event_type = SCENARIOS[scenario]
    source = "gate" if scenario.startswith("gate-") else scenario
    when = when or datetime.now().astimezone()
    payload = {
        "type": "event",
        "event_type": event_type,
        "id": str(uuid4()),
        "dt_start": when.isoformat(timespec="milliseconds"),
        "ts_start": int(when.timestamp() * 1000),
        "camera": {"id": str(uuid5(NAMESPACE_URL, "tablo-demo/camera/" + camera))},
        "configuration": {
            "id": str(uuid5(NAMESPACE_URL, "tablo-demo/scenario/" + source)),
            "name": name,
        },
        "image_uri": "https://example.invalid/demo/frame.jpg",
        "meta": {"simulated": True},
    }
    if event_type == "recognition_counter":
        payload["object_count"] = count if count is not None else random.randint(0, 15)
    if source == "gate":
        # Example metadata only. Confirm the real field names with the supplier.
        payload["meta"].update(direction=scenario.split("-")[1], role="student",
                               count=1 if count is None else count)
    return payload
