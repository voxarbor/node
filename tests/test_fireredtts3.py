"""fireredtts3 through node-tts against a fake ComfyUI (no GPU, no weights): the engine exists only with
FIRERED_COMFY_URL; custom voice install (recording + text), the workflow sent to ComfyUI, the reference uploaded once
and again when ComfyUI lost it, settings checked by the published schema, a failed prompt, cancel (the prompt is
dropped and interrupted), ComfyUI down -> 503, delete, start-up keeps the voices. Needs fastapi, httpx, numpy,
soundfile and ffmpeg; in the image:
  docker run --rm -e API_KEY=x -v $PWD/services/tts:/app:ro -v $PWD/tests/test_fireredtts3.py:/t.py:ro \
    ghcr.io/voxarbor/node-tts:<tag> python /t.py
or with a venv: python tests/test_fireredtts3.py (finds services/tts next to tests/)."""
import asyncio
import base64
import email.parser
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import soundfile as sf

SR = 24000


class Comfy(BaseHTTPRequestHandler):
    """The few ComfyUI routes the engine uses; state in class attributes."""
    files: dict = {}        # "subfolder/name" -> bytes
    uploads = 0
    prompts: list = []
    polls: dict = {}
    mode = "ok"             # ok | error | hang | broken (HTTP 500) | lost (restarted: no trace of it) | race (done as /queue is read)
    calls: list = []

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        C = Comfy
        C.calls.append(("GET", self.path))
        if self.path == "/object_info/FireRedTTS3VoiceClone":
            return self.reply(200, {"FireRedTTS3VoiceClone": {"input": {}}})
        if self.path == "/queue":
            running = [] if C.mode in ("lost", "race") else [[i, f"p{i}", {}, {}, []] for i in range(1, len(C.prompts) + 1)]
            return self.reply(200, {"queue_running": running, "queue_pending": []})
        if self.path.startswith("/view?") and "type=input" in self.path:
            q = dict(urllib.parse.parse_qsl(self.path.split("?", 1)[1]))
            data = C.files.get(f'{q["subfolder"]}/{q["filename"]}')
            return self.reply(200, data, "audio/wav") if data is not None else self.reply(404, {})
        if self.path.startswith("/history/") and C.mode == "broken":
            return self.reply(500, b"Internal Server Error: disk full", "text/plain")
        if self.path.startswith("/history/"):
            pid = self.path.rsplit("/", 1)[1]
            C.polls[pid] = C.polls.get(pid, 0) + 1
            if C.mode in ("hang", "lost") or C.polls[pid] < 2 or (C.mode == "race" and ("GET", "/queue") not in C.calls):   # running for one poll, then done
                return self.reply(200, {})
            if C.mode == "error":
                return self.reply(200, {pid: {"status": {"status_str": "error", "completed": False, "messages": [
                    ["execution_start", {}], ["execution_error", {"node_type": "FireRedTTS3VoiceClone",
                                                                  "exception_message": "CUDA out of memory"}]]},
                                              "outputs": {}}})
            return self.reply(200, {pid: {"status": {"status_str": "success", "completed": True, "messages": []},
                                          "outputs": {"4": {"audio": [{"filename": "ComfyUI_temp_x.flac",
                                                                       "subfolder": "", "type": "temp"}]}}}})
        if self.path.startswith("/view?"):
            assert "filename=ComfyUI_temp_x.flac" in self.path and "type=temp" in self.path, self.path
            buf = io.BytesIO()   # 1 s stereo FLAC at 48 kHz (resampled to 24 kHz)
            t = np.arange(2 * SR) / (2 * SR)
            sf.write(buf, np.stack([0.3 * np.sin(2 * np.pi * 220 * t)] * 2, axis=1), 2 * SR, format="FLAC")
            return self.reply(200, buf.getvalue(), "audio/flac")
        self.reply(404, {})

    def do_POST(self):
        C = Comfy
        body = self.rfile.read(int(self.headers["Content-Length"]))
        C.calls.append(("POST", self.path))
        if self.path == "/upload/image":
            msg = email.parser.BytesParser().parsebytes(
                b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
            form = {p.get_param("name", header="content-disposition"): p for p in msg.get_payload()}
            assert form["type"].get_payload() == "input" and form["overwrite"].get_payload() == "true"
            name = f'{form["subfolder"].get_payload()}/{form["image"].get_filename()}'
            C.files[name] = form["image"].get_payload(decode=True)
            C.uploads += 1
            return self.reply(200, {"name": form["image"].get_filename(), "subfolder": "voxarbor", "type": "input"})
        if self.path == "/prompt":
            prompt = json.loads(body)["prompt"]
            ref = prompt["2"]["inputs"]["audio"]
            if ref not in C.files:   # LoadAudio.validate_inputs
                return self.reply(400, {"error": {"type": "prompt_outputs_failed_validation"}, "node_errors": {
                    "2": {"errors": [{"message": "Custom validation failed for node",
                                      "details": f"audio - Invalid audio file: {ref}"}]}}})
            C.prompts.append(prompt)
            return self.reply(200, {"prompt_id": f"p{len(C.prompts)}", "number": len(C.prompts), "node_errors": {}})
        if self.path in ("/queue", "/interrupt", "/free"):
            return self.reply(200, b"", "text/plain")
        self.reply(404, {})


server = ThreadingHTTPServer(("127.0.0.1", 0), Comfy)
threading.Thread(target=server.serve_forever, daemon=True).start()

root = tempfile.mkdtemp()
holos = os.path.join(root, "holos")
os.makedirs(holos)
json.dump(["Speaker_1", "Speaker_12"], open(os.path.join(holos, "voices.json"), "w"))
os.environ.update(API_KEY="x", FIRERED_COMFY_URL=f"http://127.0.0.1:{server.server_port}/",
                  TTS_ENGINES="holos,fireredtts3", HOLOS_DIR=holos, TTS_CUSTOM_VOICES=os.path.join(root, "voices"),
                  TTS_JOBS_DIR=os.path.join(root, "jobs"), TMPDIR=root, ENABLE_UI="false")
tempfile.tempdir = None
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "tts"))
import app  # noqa: E402
import worker  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

assert worker.ENGINES == ("holos", "fireredtts3"), worker.ENGINES
off = subprocess.run([sys.executable, "-c", "import worker; print(','.join(worker.ENGINES))"], cwd=sys.path[0],
                     env={k: v for k, v in os.environ.items() if k != "FIRERED_COMFY_URL"}, capture_output=True, text=True)
assert off.stdout.strip() == "holos", off   # without its ComfyUI the engine does not exist
app.ProcessPoolExecutor = lambda *a, **k: ThreadPoolExecutor(1)  # the model worker without torch: same code path
api = TestClient(app.app, raise_server_exceptions=False)
H = {"Authorization": "Bearer x"}


def speak(voice, settings=None, text="Приві+т, це перевірка.", **kw):
    return api.post("/v1/audio/speech", headers=H, json={"input": text, "model": "fireredtts3", "voice": voice,
                                                          "settings": settings, "english": False, **kw})


# health and /v1/voices: the model is up, its schema published; no preset voices
h = api.get("/health").json()["fireredtts3"]
assert h["available"] is True and h["license"] == "apache-2.0" and h["settings"]["x-voices"] == "ref", h
assert set(h["settings"]["properties"]) == {"n_timesteps", "inference_cfg", "stop_threshold", "seed", "speed"}
e = api.get("/v1/voices", headers=H).json()["engines"]["fireredtts3"]
assert e["voices"] == [] and e["default"] is None and not any(m["id"] == "stress" for m in e["markup"]), e
assert worker.warmup("fireredtts3") is False   # nothing to warm up without a voice
r = speak("male")
assert r.status_code == 422 and "only custom voices" in r.text, r.text
print("health, voices ok")

# custom voice: a recording (any format ffmpeg reads) and its text
wav = os.path.join(root, "ref.wav")
subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=200:d=6", "-ar", "44100", wav],
               check=True)
raw = open(wav, "rb").read()
voice = {"model": "fireredtts3", "name": "Тест", "gender": "male", "ref_audio": base64.b64encode(raw).decode(),
         "ref_text": "Це тестовий запис.", "sha256": hashlib.sha256(raw).hexdigest(), "consent_ref": "test"}
assert api.put("/v1/voices/custom/fr1", headers=H, json=dict(voice, ref_text=None)).status_code == 422
assert api.put("/v1/voices/custom/fr1", headers=H, json=dict(voice, sha256="0" * 64)).status_code == 400
short = open(wav, "rb").read()[:44100 * 2]   # 1 s
r = api.put("/v1/voices/custom/fr1", headers=H, json=dict(voice, ref_audio=base64.b64encode(short).decode(),
                                                          sha256=hashlib.sha256(short).hexdigest()))
assert r.status_code == 422 and "short" in r.text, r.text


def ref_audio_manifest_is_refused():  # ffmpeg opens nothing but the upload (audit 2026-12-24)
    secret = os.path.join(root, "secret.m4a")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=200:d=6", secret], check=True)
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S" minBufferTime="PT1S"
 profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period><AdaptationSet mimeType="audio/mp4">
<Representation id="a" bandwidth="64000" codecs="mp4a.40.2"><BaseURL>{secret}</BaseURL></Representation>
</AdaptationSet></Period></MPD>""".encode()
    r = api.put("/v1/voices/custom/fr1", headers=H, json=dict(voice, ref_audio=base64.b64encode(mpd).decode(),
                                                              sha256=hashlib.sha256(mpd).hexdigest()))
    assert r.status_code == 422 and "not a readable audio file" in r.text and "ref-" not in r.text, r.text


ref_audio_manifest_is_refused()
r = api.put("/v1/voices/custom/fr1", headers=H, json=voice)
assert r.status_code == 200 and r.json()["status"] == "created", r.text
rec = json.load(open(os.path.join(worker.CUSTOM_DIR, "fr1.json")))
assert rec["model"] == "fireredtts3" and rec["ref_text"] == voice["ref_text"] and "vector" not in rec
assert "ref_audio" not in rec
info = sf.info(os.path.join(worker.CUSTOM_DIR, "fr1.wav"))
assert (info.samplerate, info.channels) == (24000, 1), info
assert api.get("/v1/voices/custom", headers=H).json()["voices"]["fr1"]["model"] == "fireredtts3"
e = api.get("/v1/voices", headers=H).json()["engines"]["fireredtts3"]
assert e["voices"] == ["custom:fr1"] and e["default"] == "custom:fr1", e
r = api.post("/v1/audio/speech", headers=H, json={"input": "Привіт.", "model": "holos", "voice": "custom:fr1"})
assert r.status_code == 422 and "fireredtts3" in r.text, r.text   # a voice of another model
print("voice install ok")

# settings checked by the schema
for bad in ({"num_step": 4}, {"seed": -1}, {"inference_cfg": 5}, {"speed": 2.0}, {"n_timesteps": 1.5}):
    r = speak("custom:fr1", bad)
    assert r.status_code == 422, (bad, r.status_code, r.text)
print("settings 422 ok")

# synthesis: the workflow ComfyUI gets, the reference uploaded once
r = speak("custom:fr1", {"seed": 7, "n_timesteps": 12})
assert r.status_code == 200 and r.content[:4] == b"RIFF", (r.status_code, r.text[:300])
assert abs(float(r.headers["X-Audio-Duration"]) - 1.0) < 0.05, r.headers
p = Comfy.prompts[-1]
assert {k: v["class_type"] for k, v in p.items()} == {"1": "FireRedTTS3LoadModel", "2": "LoadAudio",
                                                       "3": "FireRedTTS3VoiceClone", "4": "PreviewAudio"}, p
assert p["1"]["inputs"] == {"repo": "FireRedTTS3-bf16", "variant": "fireredtts3_base", "dtype": "auto",
                            "device": "auto", "attention": "sdpa", "download_if_missing": False}, p["1"]
ref = f"voxarbor/fr1-{voice['sha256'][:16]}.wav"
c = p["3"]["inputs"]
assert p["2"]["inputs"] == {"audio": ref} and c["prompt_audio"] == ["2", 0] and c["firered_model"] == ["1", 0]
assert c["text"] == "Привіт, це перевірка." and c["prompt_text"] == voice["ref_text"], c   # no stress marks
assert c["language"] == "Ukrainian" and c["do_tn"] is False and c["do_split"] is True, c
assert (c["seed"], c["n_timesteps"], c["inference_cfg"], c["stop_threshold"]) == (7, 12, 2.0, 0.5), c
assert p["4"]["inputs"] == {"audio": ["3", 0]}
assert Comfy.files[ref] == open(os.path.join(worker.CUSTOM_DIR, "fr1.wav"), "rb").read()
import speech  # noqa: E402
stretched, _stretch = [], speech.time_stretch
speech.time_stretch = lambda pcm, f: stretched.append(f) or _stretch(pcm, f)
r = speak("custom:fr1", {"speed": 1.25})
assert r.status_code == 200 and abs(float(r.headers["X-Audio-Duration"]) - 0.8) < 0.05, r.headers
# ffmpeg atempo, not librosa's phase vocoder: that one made sped-up phrases sound echoed, "in a pipe" (owner, 14.12)
assert stretched and abs(stretched[0] - 1.25) < 1e-6, stretched
# target_duration: one synthesis (a second one costs another ~10 s) and a time-stretch
n, stretched[:] = len(Comfy.prompts), []
r = speak("custom:fr1", target_duration=0.8)
assert r.status_code == 200 and len(Comfy.prompts) == n + 1, (r.status_code, len(Comfy.prompts) - n, r.text[:200])
assert abs(float(r.headers["X-Audio-Duration"]) - 0.8) < 0.02 and r.headers["X-Fit"] == "ok", r.headers
assert len(stretched) == 1 and abs(float(r.headers["X-Fit-Speed"]) - 1.25) < 0.01, (stretched, r.headers)
# request speed x settings.speed: one atempo pass, at most 2.0 in total (target_duration included)
stretched[:] = []
r = speak("custom:fr1", {"speed": 1.5}, speed=2.0, target_duration=0.3)
assert r.status_code == 200 and stretched == [2.0], (r.status_code, stretched, r.text[:200])
assert abs(float(r.headers["X-Audio-Duration"]) - 0.5) < 0.02 and r.headers["X-Fit"] == "overflow", r.headers
stretched[:] = []
assert speak("custom:fr1", {"speed": 0.5}, speed=0.5).status_code == 200 and stretched == [0.5], stretched  # atempo's floor
speech.time_stretch = _stretch
assert Comfy.uploads == 1, Comfy.uploads
print("workflow ok:", json.dumps(p, ensure_ascii=False))

# ComfyUI lost the file (its input folder cleaned): uploaded again, the prompt sent again
Comfy.files.clear()
r = speak("custom:fr1")
assert r.status_code == 200 and Comfy.uploads == 2 and ref in Comfy.files, (r.status_code, Comfy.uploads)
print("re-upload ok")

# a failed prompt: an error that names the node and the reason
Comfy.mode = "error"
r = speak("custom:fr1")
assert r.status_code == 500 and "CUDA out of memory" in r.json()["detail"], (r.status_code, r.text)
Comfy.mode = "broken"   # an HTTP error of ComfyUI: said as it is
r = speak("custom:fr1")
assert r.status_code == 500 and "HTTP 500" in r.json()["detail"] and "disk full" in r.json()["detail"], r.text
Comfy.mode = "error"
try:
    worker.synthesize("Привіт.", "custom:fr1", 1.0, "multi", 0, False, "fireredtts3")
    raise AssertionError("no error")
except RuntimeError as exc:
    assert "FireRedTTS3VoiceClone" in str(exc) and "CUDA out of memory" in str(exc), exc
print("execution error ok")

# ComfyUI restarted mid-prompt: neither in its history nor its queue -> 503 within seconds, not after 30 min
Comfy.mode, worker.FIRERED_TIMEOUT = "lost", 30
t1 = time.monotonic()
r = speak("custom:fr1")
assert r.status_code == 503 and "lost" in r.text and time.monotonic() - t1 < 8, (r.status_code, time.monotonic() - t1, r.text)
Comfy.mode, Comfy.calls = "race", []   # it finished between the two reads: the second /history has it
assert speak("custom:fr1").status_code == 200
Comfy.mode, worker.FIRERED_TIMEOUT = "ok", 1800
print("lost prompt ok")

# cancel: the client went away while ComfyUI works: the prompt is dropped from the queue and interrupted
Comfy.mode, Comfy.calls = "hang", []
res = {}


def cancelled_call():
    try:
        worker.call("tok1", worker.synthesize, "Привіт.", "custom:fr1", 1.0, "multi", 0, False, "fireredtts3")
    except worker.Cancelled as exc:
        res["exc"] = exc


t = threading.Thread(target=cancelled_call)
t.start()
time.sleep(1)
os.makedirs(worker.CANCEL_DIR, exist_ok=True)
open(os.path.join(worker.CANCEL_DIR, "tok1"), "w").close()
t.join(10)
assert "exc" in res and ("POST", "/queue") in Comfy.calls and ("POST", "/interrupt") in Comfy.calls, (res, Comfy.calls)
Comfy.mode = "ok"
print("cancel ok")

# its own lane: a long FireRed phrase neither blocks nor 429s Holos work, and /health counts each engine
real_verbalize, worker.verbalize = worker.verbalize, lambda t: t   # stands in for a Holos phrase: a job of that lane
real_queue_max, app.QUEUE_MAX = app.QUEUE_MAX, 1
Comfy.mode, worker.FIRERED_TIMEOUT = "hang", 4
t = threading.Thread(target=speak, args=("custom:fr1",))
t.start()
time.sleep(0.7)
t1 = time.monotonic()
r = api.post("/v1/text/verbalize", headers=H, json={"text": "раз"})
assert r.status_code == 200 and time.monotonic() - t1 < 2, (r.status_code, time.monotonic() - t1, r.text)
assert speak("custom:fr1").status_code == 429   # its own queue is full
h = api.get("/health").json()
assert h["busy"] == 1 and h["queue_max"] == 1 and h["loaded"] is True, h
assert h["engine_queues"] == {"holos": {"busy": 0, "queue_max": 1}, "fireredtts3": {"busy": 1, "queue_max": 1}}, h
t.join(20)
Comfy.mode, worker.FIRERED_TIMEOUT, app.QUEUE_MAX = "ok", 1800, real_queue_max
print("own lane ok")

# warmup loads fireredtts3 also while the Holos worker is up
n = len(Comfy.prompts)
app.FIRERED.pool, app._comfy_holds = None, False
with TestClient(app.app) as live:   # one event loop, so the warm-up task runs on
    assert live.post("/v1/warmup?engine=fireredtts3", headers=H).status_code == 200
    for _ in range(100):
        if len(Comfy.prompts) > n and app.FIRERED.busy == 0:
            break
        time.sleep(0.1)
assert len(Comfy.prompts) == n + 1 and app.MODELS.pool is not None, (len(Comfy.prompts), n)
print("warmup ok")

# idle: after FIRERED_IDLE_UNLOAD s with no job ComfyUI is told once to unload; not while a job is recent
assert speak("custom:fr1").status_code == 200
t0 = app.FIRERED.last_used
time.sleep(1.1)
assert api.post("/v1/text/verbalize", headers=H, json={"text": "раз"}).status_code == 200   # Holos: not its clock
assert app.FIRERED.last_used == t0 < app.MODELS.last_used
worker.verbalize = real_verbalize
assert asyncio.run(app.comfy_idle(t0 + 10)) is False and ("POST", "/free") not in Comfy.calls
assert asyncio.run(app.comfy_idle(t0 + app.FIRERED_IDLE_UNLOAD + 1)) is True and ("POST", "/free") in Comfy.calls
assert asyncio.run(app.comfy_idle(t0 + app.FIRERED_IDLE_UNLOAD + 60)) is False  # told once until a job runs again
print("idle unload ok")

# a replaced or deleted voice leaves ComfyUI's input folder: ComfyUI cannot delete a file, so silence is written over it
# (by the reaper: PUT and DELETE do not wait for ComfyUI)
silent = lambda name: not np.any(sf.read(io.BytesIO(Comfy.files[name]))[0])
forget = lambda: asyncio.run(app.comfy_forget())   # the reaper's step
markers = lambda: [f for f in os.listdir(worker.CUSTOM_DIR) if f.endswith(".forget")]
other = os.path.join(root, "other.wav")
subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=300:d=5", other], check=True)
raw2 = open(other, "rb").read()
voice2 = dict(voice, ref_audio=base64.b64encode(raw2).decode(), sha256=hashlib.sha256(raw2).hexdigest())
ref2 = f"voxarbor/fr2-{voice['sha256'][:16]}.wav"
assert api.put("/v1/voices/custom/fr2", headers=H, json=voice).status_code == 200
assert speak("custom:fr2").status_code == 200 and not silent(ref2)
assert api.put("/v1/voices/custom/fr2", headers=H, json=voice2).status_code == 200   # replaced
forget()
assert silent(ref2), "the old recording is still in ComfyUI"
assert speak("custom:fr2").status_code == 200
new = f"voxarbor/fr2-{voice2['sha256'][:16]}.wav"
# a phrase still waiting in ComfyUI needs the recording: nothing is written over it until the lane is free
Comfy.mode, worker.FIRERED_TIMEOUT = "hang", 3
t = threading.Thread(target=speak, args=("custom:fr2",))
t.start()
time.sleep(0.7)
assert api.delete("/v1/voices/custom/fr2", headers=H).status_code == 200
forget()
assert app.FIRERED.busy == 1 and not silent(new) and markers(), "silenced under a waiting phrase"
t.join(20)
Comfy.mode, worker.FIRERED_TIMEOUT = "ok", 1800
forget()
assert silent(new) and not markers()
assert api.put("/v1/voices/custom/fr2", headers=H, json=voice2).status_code == 200   # the same one again
assert speak("custom:fr2").status_code == 200 and not silent(new), "the worker did not send it again"
assert api.delete("/v1/voices/custom/fr2", headers=H).status_code == 200
assert api.put("/v1/voices/custom/fr2", headers=H, json=voice2).status_code == 200   # back before the reaper came
forget()
assert not silent(new) and not markers(), "a voice installed again was silenced"
assert api.delete("/v1/voices/custom/fr2", headers=H).status_code == 200
forget()
n = len(Comfy.files)
assert api.put("/v1/voices/custom/fr3", headers=H, json=voice).status_code == 200   # never used: nothing to overwrite
assert api.delete("/v1/voices/custom/fr3", headers=H).status_code == 200
forget()
assert len(Comfy.files) == n and not markers()
print("forgotten recordings ok")

# a ComfyUI that takes the connection and never answers: PUT and DELETE do not wait for it, nor for the reaper's try
mute = socket.socket()
mute.bind(("127.0.0.1", 0))
mute.listen(16)
real_url, worker.FIRERED_URL = worker.FIRERED_URL, f"http://127.0.0.1:{mute.getsockname()[1]}"
assert api.put("/v1/voices/custom/fr4", headers=H, json=voice).status_code == 200
assert api.delete("/v1/voices/custom/fr4", headers=H).status_code == 200
reaping = threading.Thread(target=forget)   # holds the lane's lock for its 10 s
reaping.start()
time.sleep(0.5)
for call in (lambda: api.put("/v1/voices/custom/fr4", headers=H, json=voice),
             lambda: api.delete("/v1/voices/custom/fr4", headers=H)):
    t1 = time.monotonic()
    r = call()
    assert r.status_code == 200 and time.monotonic() - t1 < 1, (r.status_code, time.monotonic() - t1, r.text)
reaping.join(30)
mute.close()
worker.FIRERED_URL = real_url
forget()
assert not markers()
print("voice PUT / DELETE do not wait ok")

# cancel files left behind (a dead worker, a call that had just ended) do not pile up
os.makedirs(worker.CANCEL_DIR, exist_ok=True)
for name in ("old", "new"):
    open(os.path.join(worker.CANCEL_DIR, name), "w").close()
os.utime(os.path.join(worker.CANCEL_DIR, "old"), (0, 0))
app.drop_stale_cancels(time.time())
assert os.listdir(worker.CANCEL_DIR) == ["new"], os.listdir(worker.CANCEL_DIR)
print("stale cancel files ok")

# ComfyUI down: 503 (after the retry window), and /health says so
worker.FIRERED_RETRY_S = 1
server.shutdown()
server.server_close()
r = speak("custom:fr1")
assert r.status_code == 503, (r.status_code, r.text)
worker.FIRERED_RETRY_S = 20   # /health does not sit out the retry window: node-info gives it 3 s
app._firered_state["at"] = 0
t1 = time.monotonic()
assert api.get("/health").json()["fireredtts3"]["available"] is False
assert time.monotonic() - t1 < 2, time.monotonic() - t1
print("comfyui down: 503 ok")

# start-up drops voices of the retired OmniVoice only; delete
json.dump({"id": "ov1", "model": "omnivoice", "name": "x", "gender": "male", "sha256": "0" * 64, "consent_ref": "t"},
          open(os.path.join(worker.CUSTOM_DIR, "ov1.json"), "w"))
assert app.drop_retired_voices() == 1 and set(worker.custom_voices()) == {"fr1"}
assert api.delete("/v1/voices/custom/fr1", headers=H).status_code == 200
assert not os.path.exists(os.path.join(worker.CUSTOM_DIR, "fr1.wav"))
assert speak("custom:fr1").status_code == 422
print("delete ok")

# ComfyUI was down at the delete: its copy is overwritten once it is back
ref1 = f"voxarbor/fr1-{voice['sha256'][:16]}.wav"
assert not silent(ref1)
server = ThreadingHTTPServer(("127.0.0.1", server.server_port), Comfy)
threading.Thread(target=server.serve_forever, daemon=True).start()
asyncio.run(app.comfy_forget())
assert silent(ref1) and not [f for f in os.listdir(worker.CUSTOM_DIR) if f.endswith(".forget")]
print("forgotten once ComfyUI is back ok")
print("FIREREDTTS3 OK")
