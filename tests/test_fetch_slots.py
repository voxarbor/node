"""/v1/audio frees its slot when anything fails before the stream starts (audit 2026-12-24: after 4 such failures the
service answered 429 until restart). No YouTube, no yt-dlp. Needs fastapi:  python tests/test_fetch_slots.py  (finds
services/fetch next to tests/), or in the image: docker run --rm -e API_KEY=x -v $PWD/services/fetch:/app:ro
-v $PWD/tests/test_fetch_slots.py:/t.py:ro ghcr.io/voxarbor/node-fetch:<tag> python /t.py"""
import asyncio
import os
import shutil
import sys
import tempfile

os.environ.update(API_KEY="x", FETCH_MIN_INTERVAL_S="0")
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "fetch"))
import app  # noqa: E402


class Request:
    async def json(self):
        return {"url": "https://www.youtube.com/watch?v=aaaaaaaaaaa"}


def broken(*a, **kw):
    raise OSError(28, "No space left on device")


def failed_start(module, name):
    """audio() with module.name failing: it raises, and the slot is free again"""
    real = getattr(module, name)
    setattr(module, name, broken)
    try:
        asyncio.run(app.audio(Request()))
    except OSError:
        pass
    else:
        raise AssertionError(f"{name} failed, audio() did not")
    finally:
        setattr(module, name, real)
    assert app._busy == 0, f"{app._busy} slot(s) still taken after {name} failed"


def a_full_disk_frees_the_slot():
    failed_start(app.tempfile, "mkdtemp")


def a_cookies_copy_that_fails_frees_the_slot_and_the_folder():
    app.COOKIES = __file__
    tempfile.tempdir = root = tempfile.mkdtemp()
    try:
        failed_start(app.shutil, "copyfile")
        assert not os.listdir(root), os.listdir(root)
    finally:
        app.COOKIES, tempfile.tempdir = "", None
        shutil.rmtree(root)


def a_yt_dlp_that_does_not_start_frees_the_slot():
    failed_start(app.asyncio, "create_subprocess_exec")


for test in (a_full_disk_frees_the_slot, a_cookies_copy_that_fails_frees_the_slot_and_the_folder,
             a_yt_dlp_that_does_not_start_frees_the_slot):
    app._busy = 0
    test()
    print(test.__name__, "ok")
print("FETCH SLOTS OK")
