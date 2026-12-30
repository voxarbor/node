"""node-info /capabilities models built from service entries, no services needed:
  python3 tests/test_node_info.py
Audit 2026-11-28 #17: the remotion model carries "versions" as a list next to "settings" (the coordinator reads
models[].versions), #46: the stt model is the one the node really has."""
import importlib.util
import os

os.environ.setdefault("API_KEY", "x")
spec = importlib.util.spec_from_file_location("ni", os.path.join(os.path.dirname(__file__), "..", "services",
                                                                 "node-info", "app.py"))
ni = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ni)

gen = {"available": True, "healthy": True, "remotion": "4.0.545", "versions": ["4.0.545"], "device": "cpu",
       "busy": False, "paused": False, "bundles": ["a" * 64], "perf": {"fps": 3.1}, "slots": 1,
       "settings": {"type": "object", "properties": {"crf": {"type": "integer"}}}}
m = {x["id"]: x for x in ni.models({"gen": gen})}["remotion"]
assert m["versions"] == ["4.0.545"] and m["revision"] == "remotion@4.0.545", m
assert "versions" not in m["settings"], m["settings"]
assert m["fps"] == 3.1 and m["bundles"] == ["a" * 64] and m["slots"] == 1 and m["kind"] == "render", m
old = {k: v for k, v in gen.items() if k != "versions"}  # a gen before 0.1.x without "versions"
assert {x["id"]: x for x in ni.models({"gen": old})}["remotion"]["versions"] == ["4.0.545"]
assert "lease_s_max" not in m, m                       # an older gen: no lease offered
m = {x["id"]: x for x in ni.models({"gen": dict(gen, lease_s_max=86400)})}["remotion"]
assert m["lease_s_max"] == 86400, m
print("#17 models[].versions, #38 lease_s_max ok")
stt = {"available": True, "healthy": True, "model": "Systran/faster-whisper-small", "model_revision": "abc123"}
w = [x for x in ni.models({"stt": stt}) if x["kind"] == "stt"][0]
assert w["id"] == "whisper-small" and w["revision"] == "Systran/faster-whisper-small@abc123", w
assert [x for x in ni.models({"stt": dict(stt, model_installed=False)}) if x["kind"] == "stt"][0]["available"] is False
assert [x for x in ni.models({"stt": dict(stt, model_installed=None)}) if x["kind"] == "stt"][0]["available"] is True
print("#46 stt model = the node's own STT_MODEL, not offered when speaches lacks it ok")
# #38 through the real probe: gen /health -> services.gen -> models[remotion].lease_s_max (models() alone hid it)
ni.get = lambda url, auth=True, timeout=5: dict(gen, status="ok", lease_s_max=86400)
e = ni._probe("gen", "http://gen:8000", {}) if hasattr(ni, "_probe") else {}
assert e.get("lease_s_max") == 86400, e
assert {x["id"]: x for x in ni.models({"gen": e})}["remotion"]["lease_s_max"] == 86400
print("#38 lease_s_max from gen /health reaches models[] ok")
# the picture profile marks the revision (the coordinator joins only parts of one revision); the OS is passed on
new = dict(gen, remotion="4.0.547", versions=["4.0.547"], picture="bt709", platform="win32", inputs=["bundle", "file"])
m = {x["id"]: x for x in ni.models({"gen": new})}["remotion"]
assert m["revision"] == "remotion@4.0.547+bt709" and m["versions"] == ["4.0.547"] and m["platform"] == "win32", m
m = {x["id"]: x for x in ni.models({"gen": gen})}["remotion"]  # an older gen says neither
assert m["revision"] == "remotion@4.0.545" and "platform" not in m and "inputs" not in m, m
ni.get = lambda url, auth=True, timeout=5: dict(new, status="ok")
e = ni._probe("gen", "http://gen:8000", {})
assert e.get("picture") == "bt709" and e.get("platform") == "win32", e
m = {x["id"]: x for x in ni.models({"gen": e})}["remotion"]
assert m["revision"] == "remotion@4.0.547+bt709" and m["platform"] == "win32", m
assert m["inputs"] == ["bundle", "file"], m  # the coordinator sends files only to a node that says so
print("picture marks the revision, platform reaches services.gen and models[] ok")
# audit #86: services are probed in parallel: three that each answer in 2 s take about 2 s, not 6
import time as _t
ni.static_info = lambda: {}
ni.SERVICES = {"tts": "http://a", "translate": "http://b", "diarize": "http://c"}
ni.IMAGES = {k: "" for k in ni.SERVICES}
def slow_get(url, auth=True, timeout=5):
    _t.sleep(2)
    raise TimeoutError
ni.get, ni.host = slow_get, lambda: {}
t0 = _t.time()
try:
    ni.capabilities()
except Exception:  # noqa: BLE001  the rest of the answer needs real services; only the time matters here
    pass
assert _t.time() - t0 < 4.5, f"services probed one after another: {_t.time() - t0:.1f} s"
print("#86 services probed in parallel ok")
# node without Docker (VoxArbor Desktop, 0.18.18): only the services it runs, no KeyError, Windows host facts
import importlib.util as _iu
os.environ.update(ENABLED_SERVICES="stt,diarize", DIARIZE_URL="")
spec2 = _iu.spec_from_file_location("ni2", spec.origin)
ni2 = _iu.module_from_spec(spec2); spec2.loader.exec_module(ni2)
assert list(ni2.SERVICES) == ["stt"], ni2.SERVICES          # listed, and diarize's URL is empty
ni2.get = lambda url, auth=True, timeout=5: (_ for _ in ()).throw(OSError("down"))
info = ni2.static_info()                                     # was KeyError 'tts' without tts in SERVICES
assert info["tts"]["error"] == "LookupError" and info["translate"]["error"] == "LookupError", info
ni2.WINDOWS = True
ni2._windows_memory = lambda: {"MemTotal": 16 * 1024 ** 3, "MemAvailable": 8 * 1024 ** 3}
real_open = open
ni2.open = lambda f, *a, **k: (_ for _ in ()).throw(OSError("no /proc")) if str(f).startswith("/proc") else real_open(f, *a, **k)
ni2._HW.clear()
h = ni2.host()
assert h["ram_total_gb"] == 16.0 and h["ram_available_gb"] == 8.0 and h["os"], h
for k in ("ENABLED_SERVICES", "DIARIZE_URL"):
    os.environ.pop(k)
print("no Docker: ENABLED_SERVICES / empty URL, static_info without tts, Windows RAM and OS ok")
print("NODE INFO OK")

fr = {"available": True, "device": "cuda", "revision": "drbaph/FireRedTTS3-bf16", "license": "apache-2.0",
      "settings": {"type": "object", "x-voices": "ref", "properties": {"seed": {"type": "integer"}}}}
tts = {"available": True, "healthy": True, "engines": {"holos": {}, "fireredtts3": {}}, "fireredtts3": fr}
m = {x["id"]: x for x in ni.models({"tts": tts})}
assert m["fireredtts3"]["settings"]["x-voices"] == "ref" and m["fireredtts3"]["available"] is True, m["fireredtts3"]
assert m["fireredtts3"]["device"] == "cuda" and m["fireredtts3"]["vram_gb"] == 11.0, m["fireredtts3"]
assert not {x["id"] for x in ni.models({"tts": dict(tts, engines={"holos": {}})})} & {"fireredtts3"}
assert ni.models({"tts": dict(tts, fireredtts3=dict(fr, available=False))})[1]["available"] is False
print("fireredtts3 model ok")

# liltts: listed from what tts reports about it, beside holos; a tts without it (older) adds nothing
lt = {"revision": "skypro1111/liltts@b646ae3a5de2", "license": "mit",
      "settings": {"type": "object", "properties": {"style": {"type": "string", "enum": ["sad"]}}}}
tts = {"available": True, "healthy": True, "device": "cuda", "engines": {"holos": {}, "liltts": {}}, "liltts": lt}
m = {x["id"]: x for x in ni.models({"tts": tts})}
assert set(m) == {"holos", "liltts"} and m["liltts"]["kind"] == "tts" and m["liltts"]["engine"] == "liltts", m
assert (m["liltts"]["revision"], m["liltts"]["license"], m["liltts"]["settings"]) == (lt["revision"], "mit", lt["settings"])
assert m["liltts"]["device"] == "cuda" and 0 < m["liltts"]["vram_gb"] <= 1.0 and m["liltts"]["available"] is True, m
assert {x["id"] for x in ni.models({"tts": dict(tts, engines={"holos": {}})})} == {"holos"}
assert {x["id"] for x in ni.models({"tts": {k: v for k, v in tts.items() if k != "liltts"}})} == {"holos"}
# a node with liltts alone, or with no voice model at all, is never said to be Holos, also before its voice list is in
assert {x["id"] for x in ni.models({"tts": dict(tts, engines={"liltts": {}})})} == {"liltts"}
assert ni.models({"tts": dict(tts, engines={})}) == []
bare = {k: v for k, v in tts.items() if k != "engines"}
assert {x["id"] for x in ni.models({"tts": dict(bare, engine_queues={"liltts": {}})})} == {"liltts"}
ni.IMAGES = {"tts": ""}
for eng, want in ((["liltts"], "liltts"), ([], None), (["holos", "liltts"], "holos")):
    health = {"status": "ok", "engine_queues": {e: {} for e in eng}, "model_info": {"holos_revision": "a" * 40},
              **({"liltts": lt} if "liltts" in eng else {})}
    ni.get = lambda url, auth=True, timeout=5: health if url.endswith("/health") else {"text": "", "voices": {}}
    e = ni._probe("tts", "http://tts", {"tts": {"engines": {x: {} for x in eng}}})
    assert e["engine"] == want, (eng, e["engine"])
    if want == "liltts":
        assert e["model"].startswith("LilTTS") and e["model_revision"] == "b646ae3a5de2", e
    if want is None:
        assert e["model"] is None, e
print("liltts model ok")
