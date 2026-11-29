"""connector cancel and idle (Fable #5, #6), no network:
docker run --rm -v $PWD/services/connector/app.py:/app/app.py:ro -v $PWD/tests/test_connect_cancel.py:/t.py:ro \
  ghcr.io/voxarbor/node-connector:<tag> python /t.py"""
import asyncio
import json
import sys
import time

sys.path.insert(0, "/app")
import app  # noqa: E402

app.updater_brief = lambda: None


class WS:
    def __init__(self, frames): self.frames = frames
    def __aiter__(self): return self
    async def __anext__(self):
        if not self.frames:
            await asyncio.sleep(30)
            raise StopAsyncIteration
        return self.frames.pop(0)


async def hang(*a):
    await asyncio.sleep(3600)


async def main():
    # #5: max 1 stream; req 1, cancel 1 and req 2 read in one turn: req 2 is taken, not too_many_streams
    link = object.__new__(app.Link)
    link.ws = WS([json.dumps(x) for x in ({"type": "req", "id": 1, "method": "GET", "path": "/tts/a"},
                                         {"type": "cancel", "id": 1},
                                         {"type": "req", "id": 2, "method": "GET", "path": "/tts/b"})])
    link.streams, link.rr, link.max_streams = {}, app.collections.deque(), 1
    link.out, link.wake = {}, asyncio.Event()
    link.run = lambda s, f, m, p: hang()
    refused = []
    real_fail = link.fail
    link.fail = lambda s, code, detail: (refused.append((s.id, code)), real_fail(s, code, detail))
    r = asyncio.create_task(link.reader())
    await asyncio.sleep(0.3)
    r.cancel()
    assert (2, "too_many_streams") not in refused and 2 in link.streams, refused
    print("#5 a req right after a cancel is taken ok")

    # #6: a request with deadline_ms is not cut by the idle rule
    s = app.Stream(9, 1)
    s.task = asyncio.create_task(hang()); s.last = time.monotonic() - 10 * app.IDLE_S
    s.deadline = True
    link.streams = {9: s}
    link.heartbeat, link.last_rx, link.control, link.caps_task = 10, time.monotonic(), app.collections.deque(), None
    link.send_json = lambda f: None
    link.send_caps = lambda force=False: asyncio.sleep(0)
    t = asyncio.create_task(link.ticker())
    await asyncio.sleep(1.5)
    t.cancel()
    assert not s.idle and not s.task.cancelled(), "a request with deadline_ms was cut as idle"
    print("#6 deadline_ms requests are not cut as idle ok")
    print("CONNECT CANCEL OK")


asyncio.run(main())
