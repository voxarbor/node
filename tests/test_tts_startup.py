"""`uvicorn app:app` (a node without Docker, no main()) still starts the jobs runner and the idle reaper; worker temp
files follow TMPDIR. No models:
docker run --rm -e API_KEY=x -v $PWD/services/tts:/app:ro -v $PWD/tests/test_tts_startup.py:/t.py:ro ghcr.io/voxarbor/node-tts:<tag> python /t.py"""
import asyncio
import os
import sys
import tempfile

os.environ["TTS_JOBS_DIR"] = tempfile.mkdtemp()
os.environ["TMPDIR"] = tmp = tempfile.mkdtemp()
tempfile.tempdir = None  # re-read TMPDIR
sys.path.insert(0, "/app")
import app  # noqa: E402
import worker  # noqa: E402

assert worker.DEVICE_FILE == os.path.join(tmp, "tts-device") and worker.CANCEL_DIR == os.path.join(tmp, "tts-cancel")


async def main() -> None:
    async with app.app.router.lifespan_context(app.app):
        await asyncio.sleep(0)
        names = {t.get_coro().__qualname__ for t in asyncio.all_tasks()}
        assert {"_reaper", "Jobs._runner", "Jobs._sweeper"} <= names, names
asyncio.run(main())
print("tts startup OK")
