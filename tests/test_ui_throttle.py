"""The web UI's login throttle counts failed logins per peer address; X-Forwarded-For only behind a proxy (audit
2026-12-24). Needs starlette and httpx:  python tests/test_ui_throttle.py  (finds services/tts next to tests/); in the
image: docker run --rm -v $PWD/services/tts:/app:ro -v $PWD/tests/test_ui_throttle.py:/t.py:ro
ghcr.io/voxarbor/node-tts:<tag> python /t.py"""
import importlib
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "tts"))
import ui  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def logins(addresses) -> list:
    """status of one wrong password per X-Forwarded-For value, on a fresh UI"""
    api = TestClient(ui.build(None, "pw", "key"))
    return [api.post("/auth/login", json={"username": "voice", "password": "no"},
                     headers={"X-Forwarded-For": a}).status_code for a in addresses]


def throttle_ignores_a_made_up_forwarded_for():
    got = logins(f"10.0.0.{i}" for i in range(5))
    assert got[-1] == 429, got


def throttle_uses_it_behind_a_proxy():
    os.environ["TTS_UI_BEHIND_PROXY"] = "true"
    importlib.reload(ui)
    got = logins(f"10.0.0.{i}" for i in range(5))
    assert 429 not in got, got  # five people behind the proxy, one mistake each
    got = logins(["junk, 10.0.0.1", "other, 10.0.0.1", "10.0.0.1", "x, 10.0.0.1"])  # the proxy appends the last one
    assert got[-1] == 429, got


os.environ.pop("TTS_UI_BEHIND_PROXY", None)
importlib.reload(ui)
for test in (throttle_ignores_a_made_up_forwarded_for, throttle_uses_it_behind_a_proxy):
    test()
    print(test.__name__, "ok")
print("UI THROTTLE OK")
