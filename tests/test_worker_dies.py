"""A model worker process that dies (OOM kill, native crash) is a 503, and the next call gets a new one, in tts,
translate and diarize; one that hangs is ended, one that is only slow is not (audit 2026-12-24). No models, no docker (fastapi, numpy, python-multipart): python3 tests/test_worker_dies.py"""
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


class Gone:
    """the request of a client that leaves after `s` seconds"""

    def __init__(self, s):
        self.at = time.monotonic() + s

    async def is_disconnected(self):
        return time.monotonic() > self.at


def service_of(service):
    """the same names for the three services: run, pool, busy, limit (the longest a call may run, in reaper looks)"""
    import app

    if service == "tts":
        def limit(looks):
            app.MODELS.hang_s = looks * 30
        return app, app.run, lambda: app.MODELS.pool, lambda: app.MODELS.busy, limit

    def limit(looks):
        app.HANG_S = looks * 30
    return app, app._run, lambda: app._pool, lambda: app._busy, limit


async def outcome(call):
    """what a call gives, or its HTTP status"""
    try:
        return await asyncio.wait_for(call, 40)
    except Exception as exc:
        return getattr(exc, "status_code", repr(exc))


async def until(what, s=20):
    end = time.monotonic() + s
    while not what() and time.monotonic() < end:
        await REAL_SLEEP(0.05)
    return what()


REAL_SLEEP, REAL_WAIT_FOR = asyncio.sleep, asyncio.wait_for


async def an_abandoned_hung_call_does_not_stop_the_reaper(service):
    app, run, pool, busy, limit = service_of(service)
    app.IDLE_TTL = 0.5
    assert await run(len, "abc") == 3
    hung = list(pool()._processes.values())[0]
    assert await outcome(run(time.sleep, 600, request=Gone(0))) == 499
    assert await until(lambda: pool() is None and not hung.is_alive()), "the hung process stays"
    assert await run(len, "abc") == 3
    assert await until(lambda: pool() is None), "the reaper unloads nothing any more"


async def a_hung_call_without_a_client_is_ended_after_the_cap(service):   # /v1/warmup, a job
    app, run, pool, busy, limit = service_of(service)
    limit(10)   # 2 s here
    started = time.monotonic()
    assert await asyncio.gather(outcome(run(time.sleep, 600)), outcome(run(len, "abc"))) == [503, 503]
    assert time.monotonic() - started > 1.5, "ended before the cap"
    assert await run(len, "abcd") == 4 and busy() == 0


async def diarize_answers_again_after_four_hung_calls(service):
    app, run, pool, busy, limit = service_of(service)
    limit(10)
    calls = [asyncio.create_task(outcome(run(time.sleep, 600))) for _ in range(app.QUEUE_MAX)]
    await REAL_SLEEP(0.5)
    assert await outcome(run(len, "abc")) == 429
    assert set(await asyncio.gather(*calls)) == {503} and await run(len, "abc") == 3


async def a_slow_queue_is_not_killed(service):   # 4 calls of 1 s: together longer than the cap, none of them alone
    app, run, pool, busy, limit = service_of(service)
    await run(len, "abc")
    limit(15)   # 3 s here
    assert await asyncio.gather(*(outcome(run(time.sleep, 1)) for _ in range(4))) == [None] * 4


async def a_slow_load_whose_client_left_finishes(service):
    app, run, pool, busy, limit = service_of(service)
    pid = await run(os.getpid)
    assert await outcome(run(time.sleep, 4, request=Gone(0))) == 499
    await REAL_SLEEP(1)   # the reaper looks a few times while nobody waits
    assert await run(os.getpid) == pid, "the worker was replaced: the model loads from the start again"


async def a_hung_process_that_cannot_be_killed_does_not_cost_the_next_worker(service):   # stuck in a driver
    app, run, pool, busy, limit = service_of(service)
    tried = []
    kill, app._kill, app.IDLE_TTL = app._kill, tried.append, 0.5
    await run(len, "abc")
    hung = list(pool()._processes.values())[0]
    assert await outcome(run(time.sleep, 600, request=Gone(0))) == 499
    assert await until(lambda: tried) and pool() is None
    app._kill, app.IDLE_TTL = kill, 600
    limit(5)   # 1 s here
    pid = await run(os.getpid)
    await REAL_SLEEP(3)
    again = await outcome(run(os.getpid))
    hung.kill()   # it would outlive the test
    assert again == pid, "the old call's age was counted against the new worker"


async def the_fireredtts3_lane_has_no_cap(service):
    app, *_ = service_of(service)
    app.FIRERED.init, lane = time.time, app.FIRERED
    assert lane.hang_s is None and app.MODELS.hang_s == 1800
    call = asyncio.create_task(outcome(app.run(time.sleep, 4, on=lane)))
    assert await until(lambda: lane.ticks > 5) and lane.first
    assert await call is None


ALL = [an_abandoned_hung_call_does_not_stop_the_reaper, a_hung_call_without_a_client_is_ended_after_the_cap,
       a_slow_queue_is_not_killed, a_slow_load_whose_client_left_finishes,
       a_hung_process_that_cannot_be_killed_does_not_cost_the_next_worker]
HANGS = {"tts": [the_fireredtts3_lane_has_no_cap] + ALL, "translate": ALL,
         "diarize": [diarize_answers_again_after_four_hung_calls] + ALL[1:3]}   # it does not watch its client


async def hangs(service) -> None:
    import worker

    app, run, pool, busy, limit = service_of(service)
    worker.init = time.time   # no torch, no models
    if service == "tts":
        app.MODELS.init = time.time
    app.asyncio.sleep = lambda s: REAL_SLEEP(0.2 if s >= 30 else s)   # the reaper looks every 0.2 s
    app.asyncio.wait_for = lambda what, s: REAL_WAIT_FOR(what, 1 if s == 60 else s)
    reaper = asyncio.create_task(app._reaper())
    for test in HANGS[service]:
        app.IDLE_TTL = 600
        await test(service)
        assert not reaper.done() and busy() == 0
        limit(1000)
        print(service, test.__name__, "ok")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        os.environ.update(API_KEY="x", TTS_JOBS_DIR=tempfile.mkdtemp(), ENABLE_UI="false")
        sys.path.insert(0, os.path.join(SERVICES, sys.argv[1]))
        code = 1
        try:
            asyncio.run({"dies": check, "hangs": hangs}[sys.argv[2]](sys.argv[1]))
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
        for part in ("dies", "hangs"):
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run([sys.executable, os.path.abspath(__file__), s, part], check=True, timeout=120,
                               env={**os.environ, "TMPDIR": tmp, "DIARIZE_WORK": tmp})
    print("WORKER DIES OK")
