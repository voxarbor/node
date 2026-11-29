"""connector round-robin (audit #61), no network:
docker run --rm -v $PWD/services/connector/app.py:/app/app.py:ro -v $PWD/tests/test_connect_rr.py:/t.py:ro \
  ghcr.io/voxarbor/node-connector:<tag> python /t.py
Finished streams leave the round-robin list; on a long session it held every id ever seen."""
import asyncio
import sys

sys.path.insert(0, "/app")
import app  # noqa: E402


class WS:
    def __init__(self): self.sent = 0
    async def send(self, x): self.sent += 1


async def main():
    link = object.__new__(app.Link)
    link.ws, link.control, link.wake = WS(), app.collections.deque(), asyncio.Event()
    link.streams, link.out, link.rr = {}, {}, app.collections.deque()
    w = asyncio.create_task(link.writer())
    for sid in range(1, 501):
        st = app.Stream(sid, 1)
        link.streams[sid] = st; link.rr.append(sid)
        link.queue_data(st, b"x" * 10)
        link.close_stream(st, {"type": "res_end", "id": sid})
        await asyncio.sleep(0)
    for _ in range(100):
        if not link.out:
            break
        await asyncio.sleep(0.01)
    w.cancel()
    assert link.ws.sent == 1000, link.ws.sent
    assert len(link.rr) == 0, f"{len(link.rr)} finished stream ids still in the round-robin"
    print("#61 round-robin holds live streams only ok")


asyncio.run(main())
