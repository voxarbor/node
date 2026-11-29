"""connector reader and caps_get (audit #59), no network:
docker run --rm -v $PWD/services/connector/app.py:/app/app.py:ro -v $PWD/tests/test_connect_caps.py:/t.py:ro \
  ghcr.io/voxarbor/node-connector:<tag> python /t.py
A slow local /capabilities (10 s) must not hold the next frames: a req right after caps_get is taken at once."""
import asyncio
import json
import sys
import time

sys.path.insert(0, "/app")
import app  # noqa: E402


class SlowGet:
    async def __aenter__(self):
        await asyncio.sleep(10)
        raise TimeoutError

    async def __aexit__(self, *a):
        return False


class HTTP:
    def get(self, *a, **k):
        return SlowGet()


class WS:
    def __init__(self, frames): self.frames = frames
    def __aiter__(self): return self
    async def __anext__(self):
        if not self.frames:
            await asyncio.sleep(30)
            raise StopAsyncIteration
        return self.frames.pop(0)


async def main():
    link = object.__new__(app.Link)
    link.ws = WS([json.dumps({"type": "caps_get"}), json.dumps({"type": "req", "id": 1, "method": "GET", "path": "/tts/x"})])
    link.http, link.caps_task, link.caps_hash, link.caps_sent = HTTP(), None, None, 0
    link.send_json = lambda f: None
    got = []
    link.on_req = lambda f: got.append(time.monotonic())
    t0 = time.monotonic()
    r = asyncio.create_task(link.reader())
    while not got and time.monotonic() - t0 < 12:
        await asyncio.sleep(0.05)
    r.cancel()
    assert got and got[0] - t0 < 1, f"req taken after {(got[0] - t0) if got else 'over 12'} s"
    print("#59 caps_get does not hold the reader ok")


asyncio.run(main())
