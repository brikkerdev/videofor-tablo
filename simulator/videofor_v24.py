"""Generate synthetic Videofor v2.4 requests with stable camera and scenario IDs."""
import argparse
import asyncio
import os
import random

import httpx

from app.videofor_examples import SCENARIOS, make_event


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS)
    parser.add_argument("--count", type=int)
    parser.add_argument("--bearer", action="store_true", help="Отправить ключ через Authorization")
    parser.add_argument("--once", action="store_true", help="Отправить один запрос и выйти")
    args = parser.parse_args()
    key = os.getenv("VIDEOFOR_API_KEY")
    if not key:
        parser.error("Задайте VIDEOFOR_API_KEY для тестового сервера")
    url = os.getenv("APP_URL", "http://app:8000/api/videofor/events")
    headers = {"Authorization": f"Bearer {key}"} if args.bearer else {"X-API-Key": key}
    async with httpx.AsyncClient(headers=headers, timeout=5) as client:
        while True:
            scenario = args.scenario or random.choice(list(SCENARIOS))
            event = make_event(scenario, count=args.count)
            response = await client.post(url, json=event)
            response.raise_for_status()
            print(scenario, event["id"], response.status_code, flush=True)
            if args.once:
                return
            await asyncio.sleep(random.uniform(2, 8))


if __name__ == "__main__":
    asyncio.run(main())
