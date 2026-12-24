"""POST /v1/voices/encode on a stranger's file (audit 2026-12-24): ffmpeg opens nothing but that file, names no local
folder in its error and does not outlive the request; DELETE of a custom voice takes only the ids PUT takes. No models
(the encoder is faked). Needs fastapi, httpx, numpy, soundfile and ffmpeg (with its DASH demuxer); in the image:
  docker run --rm -e API_KEY=x -v $PWD/services/tts:/app:ro -v $PWD/tests/test_voice_encode.py:/t.py:ro \
    ghcr.io/voxarbor/node-tts:<tag> python /t.py
or with a venv: python tests/test_voice_encode.py (finds services/tts next to tests/)."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

root = tempfile.mkdtemp()
os.environ.update(API_KEY="x", HOLOS_DIR=root, TTS_CUSTOM_VOICES=os.path.join(root, "voices"),
                  TTS_JOBS_DIR=os.path.join(root, "jobs"), ENABLE_UI="false")
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "tts"))
import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


async def encoder(fn, wav, **kw):
    return {"vector": [0.0] * 256, "duration_s": os.path.getsize(wav) / 48000, "warnings": []}


app.run = encoder
api = TestClient(app.app)
H = {"Authorization": "Bearer x"}


def make(name, *codec):
    path = os.path.join(root, name)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=200:d=6", *codec, path], check=True)
    return path


def encode(data):
    return api.post("/v1/voices/encode", headers=H, files={"audio": ("a", data)})


def encode_refuses_a_manifest_that_names_a_neighbouring_file():
    secret = make("secret.m4a")  # the DASH demuxer opens .m4a/.mp4 only
    manifest = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S" minBufferTime="PT1S"
 profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period><AdaptationSet mimeType="audio/mp4">
<Representation id="a" bandwidth="64000" codecs="mp4a.40.2"><BaseURL>{secret}</BaseURL></Representation>
</AdaptationSet></Period></MPD>"""
    r = encode(manifest.encode())
    assert r.status_code == 422 and "not a readable audio file" in r.text, (r.status_code, r.text[:200])


def encode_reads_ordinary_recordings():
    for name in ("a.wav", "a.mp3", "a.m4a", "a.webm", "a.ogg", "a.flac", "a.aac", "a.wma", "a.aiff"):
        r = encode(open(make(name), "rb").read())
        assert r.status_code == 200 and r.json()["duration_s"] > 5, (name, r.status_code, r.text[:300])


def encode_error_has_no_local_path():
    r = encode(b"not audio at all" * 100)
    assert r.status_code == 422 and "not a readable audio file" in r.text, r.text
    assert tempfile.gettempdir() not in r.text and "enc-" not in r.text, r.text
    assert api.get("/v1/lexicon", headers=H).json()["path"] == os.path.basename(app.lexicon.PATH)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def encode_kills_a_decoder_that_does_not_end():
    bin_dir, pidfile = os.path.join(root, "bin"), os.path.join(root, "pid")
    os.makedirs(bin_dir)
    with open(os.path.join(bin_dir, "ffmpeg"), "w") as f:
        f.write(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 40\n")
    os.chmod(os.path.join(bin_dir, "ffmpeg"), 0o755)
    path, limit = os.environ["PATH"], getattr(app, "DECODE_S", None)
    os.environ["PATH"] = bin_dir + os.pathsep + path
    try:
        app.DECODE_S = 1
        started = time.monotonic()
        r = encode(b"x" * 100)
        assert r.status_code == 422 and "took over" in r.text, (r.status_code, r.text)
        assert time.monotonic() - started < 20 and not alive(int(open(pidfile).read()))

        async def cancelled():  # the request goes away while ffmpeg still runs
            os.remove(pidfile)
            app.DECODE_S = 30
            task = asyncio.create_task(app._wav_of(os.path.join(root, "in"), os.path.join(root, "out.wav"), 1))
            while not os.path.exists(pidfile) or not open(pidfile).read().strip():
                await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.wait([task])
            assert not alive(int(open(pidfile).read()))

        asyncio.run(cancelled())
    finally:
        os.environ["PATH"], app.DECODE_S = path, limit


def delete_refuses_an_id_put_would_refuse():
    os.makedirs(app.worker.CUSTOM_DIR, exist_ok=True)
    for name in ("Other File", "v1"):
        with open(os.path.join(app.worker.CUSTOM_DIR, f"{name}.json"), "w") as f:
            json.dump({"id": name}, f)
    r = api.delete("/v1/voices/custom/Other File", headers=H)
    assert r.status_code == 404, (r.status_code, r.text)
    assert os.path.isfile(os.path.join(app.worker.CUSTOM_DIR, "Other File.json"))
    assert api.delete("/v1/voices/custom/v1", headers=H).status_code == 200


for test in (encode_refuses_a_manifest_that_names_a_neighbouring_file, encode_reads_ordinary_recordings,
             encode_error_has_no_local_path, encode_kills_a_decoder_that_does_not_end,
             delete_refuses_an_id_put_would_refuse):
    test()
    print(test.__name__, "ok")
shutil.rmtree(root)
print("VOICE ENCODE OK")
