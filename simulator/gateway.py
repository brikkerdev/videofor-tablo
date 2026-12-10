"""HTTP-стенд для репетиции доставки областей без LED-матрицы."""
import asyncio

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse

app = FastAPI()
areas: dict[str, dict] = {}


@app.get("/connect.json")
def status():
    return {"connected": True, "width": 256, "height": 96}


@app.get("/sse.json")
async def sse():
    async def stream():
        while True:
            yield ": heartbeat\n\n"
            await asyncio.sleep(5)

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/message.json", status_code=204)
def message(batch: list[dict]):
    if not 1 <= len(batch) <= 4 or any("id" not in a or "msg" not in a for a in batch):
        raise HTTPException(400, "Ожидалось от 1 до 4 областей с id и msg")
    for area in batch:
        if area["msg"]:
            areas[area["id"]] = area
        else:
            areas.pop(area["id"], None)
    return Response(status_code=204)


@app.get("/areas")
def displayed():
    return [areas[key] for key in sorted(areas, key=int)]
