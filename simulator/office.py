"""Контрольный прогон на выделенной офисной БД. Запуск только на выделенном стенде."""
import argparse
import os
from datetime import datetime

import httpx


TRANSPORT = "transport_day"
BASELINE = {
    "violations_day": 12,
    TRANSPORT: 48,
    "students_on_track": 10,
    "instructors_on_track": 3,
}


def values(api):
    state = api.get("/api/state").raise_for_status().json()
    return {row["key"]: row["value"] for row in state["indicators"]}


def prepare(api):
    if TRANSPORT not in values(api):
        api.post("/api/indicators", json={
            "key": TRANSPORT, "display_name": "Транспорт", "kind": "daily",
            "rule": {"event_type": "transport", "op": "inc"},
        }).raise_for_status()
    current = values(api)
    for key, target in BASELINE.items():
        delta = target - current[key]
        if delta:
            api.post("/api/state/adjust", json={"key": key, "delta": delta}).raise_for_status()
    config = {
        "columns": 2,
        "rows": [
            [{"type": "text", "value": "Нарушения: "}, {"type": "value", "field": "violations_day"},
             {"type": "text", "value": "  Транспорт: "}, {"type": "value", "field": "transport_day"}],
            [{"type": "text", "value": "Ученики: "}, {"type": "value", "field": "students_on_track"},
             {"type": "text", "value": "  Инструкторы: "}, {"type": "value", "field": "instructors_on_track"}],
        ],
        "lines": [{"key": key, "enabled": key in BASELINE}
                  for key in [*BASELINE, *(k for k in current if k not in BASELINE)]],
    }
    api.put("/api/display/config", json=config).raise_for_status()
    check(api, BASELINE)


def check(api, expected):
    actual = values(api)
    for key, value in expected.items():
        if actual.get(key) != value:
            raise RuntimeError(f"{key}: ожидали {value}, получили {actual.get(key)}")
    areas = api.get("/api/display/preview").raise_for_status().json()["areas"]
    rows_by_y: dict[str, list[str]] = {}
    for area in sorted(areas, key=lambda a: (int(a["y"]), int(a["x"]))):
        rows_by_y.setdefault(area["y"], []).append(area["msg"].strip())
    messages = [" ".join(" ".join(parts).split()) for _, parts in sorted(rows_by_y.items(), key=lambda kv: int(kv[0]))]
    expected_messages = [
        f"Нарушения: {expected['violations_day']} Транспорт: {expected[TRANSPORT]}",
        f"Ученики: {expected['students_on_track']} Инструкторы: {expected['instructors_on_track']}",
    ]
    if messages != expected_messages:
        raise RuntimeError(f"Неверные значения в предпросмотре: {messages}")
    if len({area["y"] for area in areas}) != 2:
        raise RuntimeError("Ожидались две строки в предпросмотре")
    print("Две строки, счётчики:", expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["prepare", "change", "burst"])
    step = parser.parse_args().step
    if os.getenv("OFFICE_DEMO") != "1":
        parser.error("Запустите на выделенном стенде")
    headers = {"X-API-Key": os.getenv("API_KEY", "")}
    with httpx.Client(base_url="http://127.0.0.1:8000", headers=headers) as api:
        if step == "prepare":
            prepare(api)
            return
        expected = BASELINE.copy()
        if step == "change":
            events = [("student_out", "students_on_track", -1)]
        else:
            expected["students_on_track"] = 9
            events = [("violation", "violations_day", 1), ("transport", TRANSPORT, 1),
                      ("instructor_in", "instructors_on_track", 1)]
        check(api, expected)
        for event, key, delta in events:
            api.post("/api/events", json={
                "source": "office-demo", "event_type": event,
                "event_time": datetime.now().astimezone().isoformat(), "value": 1,
                "checkpoint": "TK1" if event == "transport" else None,
            }).raise_for_status()
            expected[key] += delta
        check(api, expected)


if __name__ == "__main__":
    main()
