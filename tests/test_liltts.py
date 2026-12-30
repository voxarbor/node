"""liltts through node-tts with stubs (no torch, no weights, no stress models): on by default beside holos; voices and
aliases; the settings schema and its refusals; style, strength and speed passed through; what text reaches the model
(stress kept, no "++" length mark, laughter as written, none of its markup from a user's text); holos unchanged.
Needs fastapi, httpx, numpy, soundfile, python-multipart and ffmpeg; in the image:
  docker run --rm -e API_KEY=x -v $PWD/services/tts:/app:ro -v $PWD/tests/test_liltts.py:/t.py:ro \
    ghcr.io/voxarbor/node-tts:<tag> python /t.py
or with a venv: python tests/test_liltts.py (finds services/tts next to tests/)."""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import types
from concurrent.futures import ThreadPoolExecutor

import numpy as np

ACUTE, LONG = "\u0301", "\u02d0"
root = tempfile.mkdtemp()
holos = os.path.join(root, "holos")
os.makedirs(holos)
json.dump(["Speaker_1", "Speaker_12"], open(os.path.join(holos, "voices.json"), "w"))
os.environ.update(API_KEY="x", HOLOS_DIR=holos, TTS_CUSTOM_VOICES=os.path.join(root, "voices"),
                  TTS_JOBS_DIR=os.path.join(root, "jobs"), TMPDIR=root, ENABLE_UI="false",
                  TTS_LEXICON=os.path.join(root, "lexicon.txt"), LILTTS_REVISION="b646ae3a5de2218a204340fb03dd9fad7f134918")
os.environ.pop("TTS_ENGINES", None)
os.environ.pop("TTS_DEVICE", None)
tempfile.tempdir = None


def module(name, **attrs):
    sys.modules[name] = types.ModuleType(name)
    sys.modules[name].__dict__.update(attrs)


class UnreadableText(ValueError):
    pass


said: list = []   # (text, voice, controls) of every liltts speak call


def speak_stub(model, text, voice, **controls):
    if not re.search("[а-яіїєґ]", text, re.I):
        raise UnreadableText("nothing to pronounce")
    if any(len(w) > 60 for w in text.split()) or "ъ" in text:  # liltts: one word over its limit (ъ: a bit it cannot say)
        raise ValueError("a single word is too long to be spoken")
    said.append((text, voice, controls))
    return np.full(2400, 0.1, dtype=np.float32), []


module("torch", inference_mode=contextlib.nullcontext)
module("liltts")
module("liltts.checkpoint", load_checkpoint=lambda path, device="cpu": "model")
module("liltts.speak", speak=speak_stub)
module("liltts.text", UnreadableText=UnreadableText)
module("ukrainian_word_stress", StressSymbol=types.SimpleNamespace(CombiningAcuteAccent=ACUTE))
module("ipa_uk", ipa=lambda t: t)

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app" if os.path.isdir("/app") else os.path.join(here, "..", "services", "tts"))
import app  # noqa: E402
import worker  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def engines(value):
    env = {k: v for k, v in os.environ.items() if k != "TTS_ENGINES"}
    if value is not None:
        env["TTS_ENGINES"] = value
    p = subprocess.run([sys.executable, "-c", "import worker; print(','.join(worker.ENGINES), worker.DEFAULT_ENGINE)"],
                       cwd=sys.path[0], env=env, capture_output=True, text=True, check=True)
    return p.stdout.strip()


assert engines(None) == "holos,liltts holos", engines(None)
assert engines("holos") == "holos holos" and engines("holos,styletts2") == "holos,styletts2 holos"
print("default engines ok")


def stress_all(t):
    """stands for accentuk: a mark after the first vowel of every unmarked word (laughter syllables too)"""
    return re.sub(r"[\w'\u0301]+", lambda m: m.group(0) if ACUTE in m.group(0) else
                  re.sub("([аеєиіїоуюяАЕЄИІЇОУЮЯ])", "\\1" + ACUTE, m.group(0), count=1), t)


def verbalize_stub(part):
    """stands for accentuk's verbalizer: digits in words; a word of capitals it spells apart"""
    verbalized.append(part)
    part = re.sub(r"\d+", "кілька", part)
    return re.sub(r"\b[А-ЯІЇЄҐ]{2,}\b", lambda m: " ".join(m.group(0).lower()), part)


verbalized: list = []
worker._accent_uk = stress_all
worker._verbalize_accentuk = verbalize_stub
holos_said: list = []
worker._holos = lambda: lambda ps, voice, speed: (holos_said.append((ps, voice, speed)),
                                                  np.zeros(2400, dtype=np.float32))[1]
app.ProcessPoolExecutor = lambda *a, **k: ThreadPoolExecutor(1)  # the model worker without torch: same code path
api = TestClient(app.app, raise_server_exceptions=False)
H = {"Authorization": "Bearer x"}


def post(text, status=200, **kw):
    said.clear()
    r = api.post("/v1/audio/speech", headers=H, json={"input": text, "model": "liltts", "english": False, **kw})
    assert r.status_code == status, (r.status_code, r.text)
    return r


def heard():
    return " ".join(t for t, _, _ in said)


# voices, markup and settings as published
e = api.get("/v1/voices", headers=H).json()["engines"]["liltts"]
assert e["voices"] == ["Boyd", "Siren"] and e["default"] == "Boyd", e
assert e["aliases"] == {"male": "Boyd", "female": "Siren"}, e
assert {n: (m["gender"], m["label"]) for n, m in e["meta"].items()} == {
    "Boyd": ("male", "Boyd — чоловічий, зі стилями"), "Siren": ("female", "Siren — жіночий, зі стилями")}, e
ids = [m["id"] for m in e["markup"]]
assert "stress_long" not in ids and "respell" in ids and "pause" in ids, ids
laugh = next(m for m in e["markup"] if m["id"] == "laugh")
assert laugh["kind"] == "inline" and laugh["insert"] == " ха-ха-ха " and laugh["title"] and laugh["syntax"], laugh
props = e["settings"]["properties"]
assert set(props) == {"style", "style_strength"} and e["settings"]["additionalProperties"] is False, e["settings"]
assert props["style"]["enum"] == ["excited", "angry", "happy", "annoyed", "sad", "surprised", "thoughtful", "curious",
                                  "whispers", "shouting", "sarcastic", "laughing"] and "default" not in props["style"]
assert [props["style"]["x-titles"][s] for s in props["style"]["enum"]] == [
    "захват", "злість", "радість", "роздратування", "сум", "подив", "задума", "цікавість", "шепіт", "крик", "сарказм",
    "сміх"]
s = props["style_strength"]
assert (s["type"], s["minimum"], s["maximum"], s["default"]) == ("number", 0.5, 1.5, 1.0), s
assert all(p["x-audio"] is True for p in props.values())
assert "stress_long" in [m["id"] for m in api.get("/v1/voices", headers=H).json()["engines"]["holos"]["markup"]]
h = api.get("/health").json()
assert h["liltts"] == {"revision": "skypro1111/liltts@b646ae3a5de2", "license": "mit", "settings": e["settings"]}, h
assert "liltts" in h["engine_queues"]
print("voices, markup, settings schema ok")

# refusals name the allowed values
for bad, words in (({"style": "calm"}, ["excited", "laughing"]), ({"style": 1}, ["string"]),
                   ({"style_strength": 2}, ["0.5", "1.5"]), ({"style_strength": "1"}, ["number"]),
                   ({"speed": 1.2}, ["style", "style_strength"])):
    r = post("Привіт.", 422, settings=bad)
    assert all(w in r.json()["detail"] for w in words) and not said, (bad, r.text)
r = post("Привіт.", 422, voice="male2")
assert "male2" in r.json()["detail"]
os.makedirs(worker.CUSTOM_DIR)
json.dump({"id": "me", "model": "holos", "name": "Я", "gender": "male", "vector": [0.0] * 256, "sha256": "0" * 64},
          open(os.path.join(worker.CUSTOM_DIR, "me.json"), "w"))
r = post("Привіт.", 422, voice="custom:me")
assert "liltts" in r.json()["detail"] and "Boyd" in r.json()["detail"], r.text
r = api.put("/v1/voices/custom/x", headers=H, json={"model": "liltts", "name": "X", "gender": "male",
                                                     "sha256": "0" * 64, "consent_ref": "c"})
assert r.status_code == 422 and "liltts" in r.text and "Boyd" in r.text, r.text
os.remove(os.path.join(worker.CUSTOM_DIR, "me.json"))
print("422: style, strength, speed, unknown and custom voices ok")

# voice, style, strength and speed reach speak(); its own stress stays off
for voice, want in ((None, "Boyd"), ("male", "Boyd"), ("female", "Siren"), ("Siren", "Siren")):
    post("Привіт.", voice=voice)
    assert said[0][1] == want, said
assert said[0][2] == {"style": None, "style_strength": 1.0, "speed": 1.0, "auto_stress": False}, said
r = post("Привіт.", voice="female", speed=1.25, settings={"style": "whispers", "style_strength": 1.4})
assert said[0][2] == {"style": "whispers", "style_strength": 1.4, "speed": 1.25, "auto_stress": False}, said
assert r.headers["X-Engine"] == "liltts" and r.headers["X-Voice"] == "Siren"
print("voice, style, strength, speed ok")

# the text: stress kept (the user's too), "++" without its length mark, laughter as written
post("Старий замо+к і за++мок.")
assert f"замо{ACUTE}к" in heard() and f"за{ACUTE}мок" in heard() and LONG not in heard(), heard()
assert f"Стари{ACUTE}й" not in heard() and f"Ста{ACUTE}рий" in heard(), heard()
for laughter in ("Ха-ха-ха", "хе-хе", "х-х", "ХА-ХА"):
    post(f"Ну ти даєш, {laughter}! Оце так.")
    assert f", {laughter}!" in heard(), (laughter, heard())
post("Ну ти даєш, ха‑ха‑ха - оце так.")   # other hyphens (U+2011), " - " rules around it
assert "ха-ха-ха: " in heard(), heard()
post("Ха! Хата і хах.")
assert "Ха! " in heard() and f"Ха{ACUTE}та" in heard() and f"ха{ACUTE}х" in heard(), heard()
# laughter is never a call of its own: it goes with the sentence before it
long = "Дуже довге речення, яке саме по собі займає більше ніж сто знаків і тому стає окремою частиною тексту для озвучення."
post(f"{long} Ха-ха-ха!")
assert len(said) == 1 and said[0][0].endswith("Ха-ха-ха!"), said
# pause markup stays ours: the laughter after it is a call of its own
post("Стоп {пауза 1} ха-ха-ха.")
assert len(said) == 2, said
print("stress, length mark, laughter ok")

# a user's text never becomes liltts mark-up, with or without the Markdown cleanup
for clean in (True, False):
    post("Це *важливе* слово, 2*3, a*b і [speed=0.5]повільно[/speed] [тут].", clean=clean, brackets="aside")
    assert not set("*[]") & set(heard()) and "ва" in heard(), (clean, heard())
# the worker alone, past the API's bracket handling
said.clear()
worker.synthesize("*Оце* [speed=0.5]так[/speed].", None, 1.0, "multi", 0, False, "liltts")
assert not set("*[]") & set(heard()), heard()
post("...", 422)
post("abc — !", status=422)  # nothing liltts can read (the stub: no Ukrainian letters)
print("no mark-up from the user's text ok")

# capitals: laughter is still laughter after the verbalizer, which takes words of capitals apart
for text in ("Ну ти даєш, ХА-ХА-ХА! Оце так.", "Ой, ХА-ХА, не можу."):
    post(text, verbalize=True)
    assert "ха-ха" in heard().lower() and "х а" not in heard().lower() and "ХА" not in heard(), heard()
print("laughter in capitals ok")


def stream(text, engine="liltts", **kw):
    said.clear()
    holos_said.clear()
    r = api.post("/v1/audio/speech/stream", headers=H,
                 json={"text": text, "engine": engine, "response_format": "pcm", "verbalize": False, **kw})
    assert r.status_code == 200 and r.content, (r.status_code, r.text[:200])


def letters(t):
    return re.sub(r"[^а-яіїєґ]", "", t.lower())


# a word liltts cannot take in one go is cut; nothing it can read is lost with it, in one-shot and in stream (jobs: same)
token = "абвгд" * 120
text = f"Перше речення. Друге речення. Ось код: {token}"
for send in (post, stream):
    send(text)
    assert letters(heard()) == letters(text), heard()
    send("Добре речення. Тут ъ знак. Кінець.")
    assert letters(heard()) == letters("Добре речення. Тут знак. Кінець."), heard()
print("unreadable and overlong pieces ok")

# digits with verbalize off: liltts would spell them after our stress step, so ours spells them first
post("Маю 250 грн.", verbalize=False)
assert not re.search(r"\d", heard()) and f"кі{ACUTE}лька" in heard(), heard()
verbalized.clear()
post("Привіт, США.", verbalize=False)
assert not verbalized, verbalized
print("digits are stressed ok")

# stream and jobs: laughter over a segment's size stays with its sentence (before or after it); holos is cut as before
long = "Дуже довге речення, яке саме по собі займає понад дев'яносто знаків і тому стає окремим шматком."
assert 90 < len(long) < 101, len(long)
for text in (f"{long} Ха-ха-ха!", f"Ха-ха-ха! {long}", f"{long} Ха-ха-ха!\n\nДалі."):
    stream(text)
    assert not any(worker._LAUGHTER.fullmatch(t.strip(" .!")) for t, _, _ in said), said
stream(f"{long} Ха-ха-ха!", engine="holos")
assert len(holos_said) == 2, holos_said
segs, _ = app.speechtext.plan("Так. " + "Ха-ха! " * 500, keep_with=worker.only_laughter)
assert max(len(s["spoken"]) for s in segs) < 400, [len(s["spoken"]) for s in segs]
print("laughter in stream segments ok")

# warmup loads it
assert worker.warmup("liltts") is True
assert api.post("/v1/warmup?engine=liltts", headers=H).json()["engine"] == "liltts"

# holos gets what it got before: the IPA of the stressed text with its length mark, voice and speed; no liltts call
said.clear()
holos_said.clear()
r = api.post("/v1/audio/speech", headers=H, json={"input": "За++мок, ха-ха.", "english": False, "speed": 1.1})
assert r.status_code == 200 and r.headers["X-Engine"] == "holos" and not said, r.text
assert holos_said == [(f"За{ACUTE}{LONG}мок, ха{ACUTE}-ха{ACUTE}.", "Speaker_1", 1.1)], holos_said
r = api.post("/v1/audio/speech", headers=H, json={"input": "Так.", "settings": {"style": "sad"}})
assert r.status_code == 422 and "none" in r.text, r.text
print("holos unchanged ok")
