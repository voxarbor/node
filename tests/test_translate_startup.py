"""What node-translate deletes at start (audit 2026-12-24): the old models of a container's /cache, and nothing on a
node without Docker, where OPUS_DIR points elsewhere and "/cache" is C:\\cache. No models:
python tests/test_translate_startup.py  (finds services/translate next to tests/; needs fastapi), or in the image:
docker run --rm -e API_KEY=x -v $PWD/services/translate:/app:ro -v $PWD/tests/test_translate_startup.py:/t.py:ro \
  ghcr.io/voxarbor/node-translate:<tag> python /t.py"""
import asyncio
import os
import shutil
import sys

os.environ["API_KEY"] = "x"
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "translate"))
import app  # noqa: E402
import worker  # noqa: E402

deleted: list = []
shutil.rmtree = lambda path, **kw: deleted.append(path.replace(os.sep, "/"))


def start(opus_dir) -> list:
    deleted.clear()
    worker.OPUS_DIR = opus_dir
    asyncio.run(app._start())
    return list(deleted)


def test_desktop_does_not_clean_the_drive_root():
    assert start(r"D:\VoxArbor\models\opus-mt") == []


def test_docker_still_frees_old_models():
    assert start("/cache/opus-mt") == ["/cache/llm", "/cache/hub/models--JustFrederik--nllb-200-distilled-600M-ct2-int8"]


for test in (test_desktop_does_not_clean_the_drive_root, test_docker_still_frees_old_models):
    test()
    print(test.__name__, "ok")
print("TRANSLATE STARTUP OK")
