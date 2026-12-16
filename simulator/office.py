"""Контрольный прогон на выделенной офисной БД.

См. раздел «Контрольные числа для двух строк» в инструкции
«Документация/Для разработчиков/Устройство системы.md».
"""
import argparse
import os
import time
from uuid import NAMESPACE_URL, uuid5

import httpx

from app.videofor_examples import make_event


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


# Dedicated synthetic camera IDs keep office bindings separate from the UI examples.
CASES = {
    "gate-out": ("students_on_track", "dec", 1),
    "violation": ("violations_day", "inc", 1),
    "exit": (TRANSPORT, "inc", 1),
    "instructors": ("instructors_on_track", "set", 4),
}


def detection(scenario):
    event = make_event(scenario, count=CASES[scenario][2])
    event["camera"]["id"] = str(uuid5(NAMESPACE_URL, "tablo-office/" + scenario))
    event["configuration"]["name"] = "Офис · " + event["configuration"]["name"]
    return event


def configure_sources(api):
    package = api.get("/api/videofor/configuration").raise_for_status().json()
    package["sources"] = []
    for scenario, (key, op, _) in CASES.items():
        event = detection(scenario)
        rule = {"indicator_key": key, "op": op, "name": event["configuration"]["name"]}
        if scenario == "gate-out":
            rule["conditions"] = [{"path": "meta.direction", "value": "out"},
                                  {"path": "meta.role", "value": "student"}]
            rule["value_path"] = "meta.count"
        if op == "set":
            rule["value_path"] = "object_count"
        package["sources"].append({
            "camera_id": event["camera"]["id"],
            "configuration_id": event["configuration"]["id"],
            "configuration_name": event["configuration"]["name"],
            "event_type": event["event_type"],
            "rules": [rule],
        })
    api.put("/api/videofor/configuration", json=package).raise_for_status()


def send(api, scenario):
    result = api.post("/api/videofor/submit", json=detection(scenario)).raise_for_status().json()
    deadline = time.monotonic() + 10
    while result["status"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.1)
        result = api.get(f"/api/videofor/journal/{result['id']}/result").raise_for_status().json()
    if result["status"] != "applied" or result["indicator_key"] != CASES[scenario][0]:
        raise RuntimeError(f"Событие {scenario} не учтено. {result}")


def prepare(api):
    if TRANSPORT not in values(api):
        api.post("/api/indicators", json={
            "key": TRANSPORT, "display_name": "Транспорт", "kind": "daily",
        }).raise_for_status()
    configure_sources(api)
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
        parser.error(
            "Для запуска требуется выделенный стенд. См. инструкцию "
            "«Документация/Для разработчиков/Устройство системы.md»"
        )
    headers = {"X-API-Key": os.getenv("API_KEY", "")}
    with httpx.Client(base_url="http://127.0.0.1:8000", headers=headers) as api:
        if step == "prepare":
            prepare(api)
            return
        expected = BASELINE.copy()
        if step == "change":
            scenarios = ["gate-out"]
        else:
            expected["students_on_track"] = 9
            scenarios = ["violation", "exit", "instructors"]
        check(api, expected)
        for scenario in scenarios:
            send(api, scenario)
            key, op, amount = CASES[scenario]
            if op == "set":
                expected[key] = amount
            else:
                expected[key] += amount if op == "inc" else -amount
        check(api, expected)


if __name__ == "__main__":
    main()
