"""node-tts with liltts as the only engine (a light node) and with it switched off (LILTTS=off), with stubs: no Holos
files at all; the voice list, health, warmup, aliases, custom-voice endpoints, lexicon and stress work; off never
falls back to Holos. Needs fastapi, httpx, numpy, soundfile, python-multipart and ffmpeg; in the image:
  docker run --rm -e API_KEY=x -v $PWD/services/tts:/app:ro -v $PWD/tests/test_liltts_only.py:/t.py:ro \
    ghcr.io/voxarbor/node-tts:<tag> python /t.py
or with a venv: python tests/test_liltts_only.py (finds services/tts next to tests/)."""
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import time
import types
from concurrent.futures import ThreadPoolExecutor

import numpy as np

ACUTE = "\u0301"
OFF = sys.argv[1:] == ["off"]
root = tempfile.mkdtemp()
os.environ.update(API_KEY="x", HOLOS_DIR="/nonexistent", TTS_CUSTOM_VOICES=os.path.join(root, "voices"),
                  TTS_JOBS_DIR=os.path.join(root, "jobs"), TMPDIR=root, ENABLE_UI="false",
                  TTS_LEXICON=os.path.join(root, "lexicon.txt"), TTS_ENGINES="liltts", TTS_DEFAULT_ENGINE="liltts",
                  LILTTS="off" if OFF else "")
os.environ.pop("TTS_DEVICE", None)
tempfile.tempdir = None
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "tts"))


def module(name, **attrs):
    sys.modules[name] = types.ModuleType(name)
    sys.modules[name].__dict__.update(attrs)


said: list = []


def speak_stub(model, text, voice, **controls):
    said.append((text, voice))
    return np.full(2400, 0.1, dtype=np.float32), []


module("torch", inference_mode=contextlib.nullcontext)
module("liltts")
module("liltts.checkpoint", load_checkpoint=lambda path, device="cpu": "model")
module("liltts.speak", speak=speak_stub)
module("liltts.text", UnreadableText=type("UnreadableText", (ValueError,), {}))
module("ukrainian_word_stress", StressSymbol=types.SimpleNamespace(CombiningAcuteAccent=ACUTE))

import app  # noqa: E402
import worker  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

worker._accent_uk = lambda t: re.sub(r"[\w'\u0301]+", lambda m: m.group(0) if ACUTE in m.group(0) else
                                     re.sub("([аеєиіїоуюяАЕЄИІЇОУЮЯ])", "\\1" + ACUTE, m.group(0), count=1), t)
worker._verbalize_accentuk = lambda part: re.sub(r"\d+", "кілька", part)
app.ProcessPoolExecutor = lambda *a, **k: ThreadPoolExecutor(1)  # the model worker without torch: same code path
H = {"Authorization": "Bearer x"}
VEC = {"name": "Я", "gender": "male", "vector": [0.0] * 256, "sha256": app.vector_sha256([0.0] * 256),
       "consent_ref": "c"}


def engines(**env):
    base = {k: v for k, v in os.environ.items() if k not in ("TTS_ENGINES", "TTS_DEFAULT_ENGINE", "LILTTS")}
    p = subprocess.run([sys.executable, "-c", "import worker; print(','.join(worker.ENGINES) + '|' + worker.DEFAULT_ENGINE)"],
                       cwd=sys.path[0], env={**base, **env}, capture_output=True, text=True, check=True)
    return p.stdout.strip()


with TestClient(app.app, raise_server_exceptions=False) as api:
    def get(path, **kw):
        r = api.get(path, headers=H, **kw)
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r.json()

    def speech(status=200, **body):
        said.clear()
        r = api.post("/v1/audio/speech", headers=H, json=body)
        assert r.status_code == status, (body, r.status_code, r.text)
        return r

    health, voices, custom = get("/health"), get("/v1/voices"), get("/v1/voices/custom")
    assert custom == {"zero_shot": False, "finetune": False, "voices": {}}, custom  # no Holos: no voice from a recording
    r = api.put("/v1/voices/custom/me", headers=H, json=VEC)
    assert r.status_code == 409 and "holos" in r.json()["detail"], r.text
    r = api.post("/v1/voices/encode", headers=H, files={"audio": ("a.wav", b"RIFF" + bytes(100))})
    assert r.status_code == 409 and "holos" in r.json()["detail"], r.text
    assert api.delete("/v1/voices/custom/none", headers=H).status_code == 404

    if not OFF:
        assert worker.ENGINES == ("liltts",) and worker.DEFAULT_ENGINE == "liltts"
        assert list(voices["engines"]) == ["liltts"] and voices["default_engine"] == "liltts", voices
        assert voices["default_voice"] == "Boyd", voices
        assert voices["engines"]["liltts"]["aliases"] == {"male": "Boyd", "female": "Siren"}
        assert health["status"] == "ok" and list(health["engine_queues"]) == ["liltts"] and "liltts" in health, health
        for q in ("", "?engine=liltts", "?engine=holos"):
            assert api.post("/v1/warmup" + q, headers=H).json()["engine"] == "liltts", q
        for _ in range(100):
            if said:
                break
            time.sleep(0.05)
        assert said, "warmup loaded nothing"
        assert speech(input="Привіт.").headers["X-Voice"] == "Boyd" and said[0][1] == "Boyd"
        for body in ({"voice": "female"}, {"voice": "Siren", "model": "liltts"}):
            assert speech(input="Привіт.", **body).headers["X-Voice"] == "Siren"
        speech(422, input="Привіт.", engine="holos")
        r = api.post("/v1/lexicon", headers=H, json={"rule": "замок => замо+к"})
        assert r.status_code == 200, r.text
        speech(input="Старий замок.")
        assert f"замо{ACUTE}к" in said[0][0] and f"Ста{ACUTE}рий" in said[0][0], said
        out = api.post("/v1/text/prepare", headers=H, json={"text": "Замок і 5 веж.", "verbalize": True}).json()
        assert f"замо{ACUTE}к" in out["stressed"][0].lower() and "кі" in out["stressed"][0], out
        said.clear()
        r = api.post("/v1/audio/speech/stream", headers=H, json={"text": "Замок.", "response_format": "pcm"})
        assert r.status_code == 200 and r.content and said[0][1] == "Boyd", (r.status_code, said)
        r = api.post("/v1/jobs", headers=H, json={"text": "Замок.", "response_format": "wav"})
        assert r.status_code == 202, r.text
        for _ in range(200):
            job = get(f"/v1/jobs/{r.json()['id']}")
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        assert job["status"] == "done", job
        print("liltts alone: voices, health, warmup, aliases, custom voices, lexicon, stress, stream, jobs ok")
    else:
        assert worker.ENGINES == (), worker.ENGINES  # never Holos in its place
        assert voices["engines"] == {} and voices["default_engine"] is None and voices["default_voice"] is None, voices
        assert health["status"] == "ok" and health["engine_queues"] == {} and "liltts" not in health, health
        for q in ("", "?engine=liltts"):
            assert api.post("/v1/warmup" + q, headers=H).json() == {"loaded": False, "engine": None}, q
        for body in ({}, {"model": "liltts"}, {"engine": "holos"}):
            r = speech(422, input="Привіт.", **body)
            assert "no voice model" in r.json()["detail"], r.text
        r = api.post("/v1/jobs", headers=H, json={"text": "Привіт."})
        assert r.status_code == 422, r.text
        assert not said
        print("LILTTS=off with no other engine: no engines, clean answers ok")

if not OFF:
    assert engines(LILTTS="off") == "holos|holos"
    assert engines(LILTTS="OFF", TTS_ENGINES="holos,liltts,styletts2") == "holos,styletts2|holos"
    assert engines(LILTTS="off", TTS_ENGINES="liltts,styletts2", TTS_DEFAULT_ENGINE="liltts") == "styletts2|styletts2"
    assert engines(LILTTS="") == "holos,liltts|holos"
    assert engines(TTS_ENGINES="liltts") == "liltts|liltts"  # the default follows the only engine
    print("LILTTS=off wins over TTS_ENGINES ok")
    p = subprocess.run([sys.executable, os.path.abspath(__file__), "off"], capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    print(p.stdout.strip())
