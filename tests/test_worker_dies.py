"""A model worker process that dies (OOM kill, native crash) is a 503, and the next call gets a new one, in tts,
translate and diarize. No models, no docker (fastapi, numpy, python-multipart): python3 tests/test_worker_dies.py"""
import asyncio
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures.process import BrokenProcessPool

SERVICES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")


async def check(service: str) -> None:
    import app
    import worker
    from fastapi import HTTPException

    worker.init = time.time   # no torch, no models
    if service == "tts":
        app.MODELS.init = time.time
        call, busy = app.run, lambda: app.MODELS.busy
    else:
        call, busy = app._run, lambda: app._busy
    assert await call(len, "abc") == 3
    for _ in range(2):   # the call in flight gets 503, and again after the next one
        try:
            await call(os._exit, 1)
            raise AssertionError("no error")
        except HTTPException as exc:
            assert exc.status_code == 503, exc.status_code
        assert await call(len, "abcd") == 4 and busy() == 0
    # it died while idle: nothing was running, so the next call gets a new worker and its answer, not a 503
    pool = app.MODELS.pool if service == "tts" else app._pool
    for p in list(pool._processes.values()):
        p.kill()
    await asyncio.sleep(0.5)
    assert await call(len, "abc") == 3 and busy() == 0
    # submitted once more, not for ever: a new pool that is broken at once is the 503
    made = []

    class Broken:
        def __init__(self, *a, **k):
            made.append(self)

        def submit(self, *a):
            raise BrokenProcessPool("dead")

    app.ProcessPoolExecutor = Broken
    if service == "tts":
        app.MODELS.pool = None
    else:
        app._pool = None
    try:
        await call(len, "abc")
        raise AssertionError("no error")
    except HTTPException as exc:
        assert exc.status_code == 503, exc.status_code
    assert len(made) == 2 and busy() == 0, len(made)
    print(service, "dead worker ok")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        os.environ.update(API_KEY="x", TTS_JOBS_DIR=tempfile.mkdtemp(), ENABLE_UI="false")
        sys.path.insert(0, os.path.join(SERVICES, sys.argv[1]))
        code = 1
        try:
            asyncio.run(check(sys.argv[1]))
            code = 0
        finally:   # no orphaned workers holding the output open
            for c in multiprocessing.active_children():
                c.kill()
            sys.stdout.flush()
            sys.stderr.flush()
            if code:
                traceback.print_exc()
            os._exit(code)
    for s in ("tts", "translate", "diarize"):
        subprocess.run([sys.executable, os.path.abspath(__file__), s], check=True, timeout=120)
    print("WORKER DIES OK")
