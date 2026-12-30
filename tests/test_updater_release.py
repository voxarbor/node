"""node-updater release handling, docker and GitHub mocked (no network, no containers):
  python3 tests/test_updater_release.py [path/to/updater.py]
Audit 2026-11-28: #4 (a manifest left by a failed signature check must never be used), #29 (.env rewrites never
readable by others)."""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile

scratch = tempfile.TemporaryDirectory()        # every folder below goes with it
tempfile.tempdir = scratch.name
UPD = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "..", "services", "updater",
                                                          "updater.py")
spec = importlib.util.spec_from_file_location("updater", UPD)
upd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upd)
calls = []
upd.run = lambda cmd, timeout=3600, check=True, env=None: (calls.append(" ".join(cmd)),
                                                            subprocess.CompletedProcess(cmd, 0, "", ""))[1]
EVIL = "ghcr.io/voxarbor/node-models-opus@sha256:" + "e" * 64

# ---------- #4: a failed signature check leaves no manifest that a later step trusts ----------
wd = tempfile.mkdtemp()
cache = os.path.join(wd, ".updater")
man = {"version": "v9.9.9", "files": {}, "images": {}, "opus_models_tag": "9",
       "opus_image": {"ref": "ghcr.io/voxarbor/node-models-opus:9", "digest_ref": EVIL}}
upd.http_json = lambda url, headers=None, timeout=15: {"assets": [
    {"name": "manifest.json", "browser_download_url": "x://manifest.json"},
    {"name": "manifest.json.sigstore.json", "browser_download_url": "x://bundle"}]}


class Resp:
    def __init__(self, data): self.data = data
    def __enter__(self): import io; return io.BytesIO(self.data)
    def __exit__(self, *a): return False


upd.urllib.request.urlopen = lambda url, timeout=120: Resp(json.dumps(man).encode() if "manifest" in url else b"{}")


def bad_signature(*a):
    raise RuntimeError("signature: invalid")


upd.verify_signature = bad_signature
try:
    upd.fetch_release("v9.9.9", os.path.join(cache, "v9.9.9"))
    raise AssertionError("fetch_release accepted an unverified release")
except RuntimeError:
    pass
left = [os.path.join(r, f) for r, _, fs in os.walk(wd) for f in fs]
assert not left, f"unverified files left in the cache: {left}"

# an attacker's (or a half-checked) manifest on disk: repair must not pull from it
os.makedirs(os.path.join(cache, "v9.9.9"))
json.dump(man, open(os.path.join(cache, "v9.9.9", "manifest.json"), "w"))
p = object.__new__(upd.Project)
p.name, p.wd, p.env_file = "voxarbor-node", wd, os.path.join(wd, ".env")
u = object.__new__(upd.Updater)
u.p, u.cache, u.prepared, u._repaired, u._repair_at, u.idle_since = p, cache, {}, None, -1e9, 0.0
u.st = type("S", (), {"set": lambda self, **kw: None, "d": {}})()
u.opus_have = lambda: "1"
u.opus_needed = lambda m: True
u.repair("v9.9.9")
assert not [c for c in calls if EVIL in c], f"repair used an unverified manifest: {calls}"
print("#4 unverified manifest never used ok")

# ---------- #29: .env rewritten with a 022 umask is never readable by others ----------
os.umask(0o022)
env = os.path.join(wd, ".env")
open(env, "w").write("NODE_TOKEN=secret\nCOMPOSE_PROFILES=fetch\n")
os.chmod(env, 0o600)
seen = []
real_open = open


def watch_open(path, mode="r", *a, **kw):  # the mode of a file the updater creates, right when it is created
    f = real_open(path, mode, *a, **kw)
    if "w" in mode and (isinstance(path, int) or ".env" in os.path.basename(str(path))):
        seen.append(stat.S_IMODE(os.fstat(f.fileno()).st_mode))
    return f


upd.open = watch_open
p.env_write("COMPOSE_PROFILES", "fetch,gen")
del upd.open
assert seen and all(m & 0o077 == 0 for m in seen), [oct(m) for m in seen]
assert stat.S_IMODE(os.stat(env).st_mode) == 0o600 and "gen" in open(env).read()
assert not [f for f in os.listdir(wd) if f.startswith(".env") and f != ".env"], os.listdir(wd)
print("#29 .env temp file 0600 ok")

# ---------- #10: a service the node runs must be up after an update ----------
upd.TOKEN = "x"
caps = {"product_version": "v9.9.9", "services": {"tts": {"available": False, "healthy": False},
                                                  "translate": {"available": True, "healthy": True}}}
upd.http_json = lambda url, headers=None, timeout=15: caps if "capabilities" in url else {"enabled": True, "connected": True}
u.required_services = lambda: ["tts", "translate"]
ok, why = u.healthy("v9.9.9")
assert not ok and "tts" in (why or ""), (ok, why)
caps["services"]["tts"] = {"available": True, "healthy": True}
assert u.healthy("v9.9.9") == (True, None)
print("#10 a required service that is down fails the update ok")

# Fable #7: the coordinator away during the check is not a failed release; a refusal of this node is
conn = {"enabled": True, "connected": False, "refused": False, "last_error": "ClientConnectorError: ..."}
upd.http_json = lambda url, headers=None, timeout=15: caps if "capabilities" in url else dict(conn)
assert u.healthy("v9.9.9") == (True, None), u.healthy("v9.9.9")
conn["refused"] = True
assert u.healthy("v9.9.9")[0] is False
print("#7 a coordinator outage does not roll a good release back; a refusal does ok")

# ---------- #43: the drain decides with fresh numbers in a later step ----------
wish = {"version": "v9.9.9"}
upd.desired = lambda: dict(wish)
upd.effective_mode = lambda d: "auto"
streams = [0]
tts_free = [True]
upd.busy_streams = lambda: streams[0]
upd.tts_idle = lambda: tts_free[0]
upd.WINDOW_S = 0
applied = []
u.p.tag = lambda: "v9.9.8"
u.st = type("S", (), {"set": lambda self, **kw: None, "d": {}})()
u.prepared, u.pulled, u.drain_since, u.idle_since = {"v9.9.9": {"files": {}}}, {"v9.9.9"}, None, None
u.render_since = u.wanted = None
u.apply = lambda tag, man: applied.append(tag)
u.drain_end = lambda: setattr(u, "drain_since", None)
u.repair = lambda cur: None
u.step()                       # quiet before: the drain starts, nothing is applied in the same step
assert not applied, "applied in the step that only started draining"
tts_free[0] = False            # a TTS job started meanwhile
u.step()
assert not applied, "applied while TTS was busy"
tts_free[0] = True
wish["paused"] = True          # and then the coordinator paused the node
u.step()
assert not applied and u.drain_since is None, "applied although paused"
wish.pop("paused")
u.step(); u.step()
assert applied == ["v9.9.9"], applied
print("#43 drain: fresh check, pause respected ok")

# ---------- #16: no viewers is not enough: /gen parts and their unfetched results hold the update ----------
# a running part may hold it up to GEN_DRAIN_S; a queue or an unfetched file only the viewers' DRAIN_S (Fable #2)
gen = {"running": "part-1", "queued": 0, "unfetched": 0}
upd.http_json = lambda url, timeout=10: dict(gen) if "gen" in url else {}
applied.clear()
wish["version"] = "v9.9.9"
u.drain_since = None
upd.DRAIN_S, upd.GEN_DRAIN_S = 100, 10800
u.step()                        # the render is waited for first, viewers not refused yet (0.18.24)
assert not applied and u.drain_since is None, "applied, or draining, while a /gen part was rendering"
gen.update(running=None, unfetched=1)
u.step()                        # rendered: starts draining
u.drain_since -= 50             # 50 s into the drain
u.step()
assert not applied, "applied while a /gen result waited for the coordinator"
u.drain_since -= 100            # 150 s: an unfetched file does not hold it longer than DRAIN_S
u.step()
assert applied == ["v9.9.9"], applied
print("#16 drain waits for a rendering part; a queue or unfetched file only the viewers' drain time ok")

# ---------- GPU driver: a release whose GPU images need a newer driver waits with a reason, then goes on ----------
states = []
u.st = type("S", (), {"set": lambda self, **kw: (states.append(kw), self.d.update(kw)), "d": {}})()
u.p.files = ["/node/compose.yaml", "/node/compose.gpu.yaml"]
u.prepared, u.pulled, u.drain_since = {"v9.9.9": {"files": {}, "gpu_min_driver": "580"}}, set(), None
pulled = []
u.pull = lambda tag, man, may_run: pulled.append(tag) or True
upd.busy_streams, upd.tts_idle = (lambda: 0), (lambda: True)
upd.driver_version = lambda: "570.86.15"
applied.clear()
u.step()
assert not pulled and u.st.d.get("blocked") == "gpu_driver" and "580" in u.st.d.get("error", ""), u.st.d
assert u.st.d.get("state") == "available", u.st.d
upd.driver_version = lambda: "596.36"
u.step()
assert pulled == ["v9.9.9"] and not u.st.d.get("blocked") and not u.st.d.get("error"), (pulled, u.st.d)
u.p.files = ["/node/compose.yaml"]           # a CPU node is never held by the GPU driver
assert upd.driver_too_old("570.86.15", "580") and not upd.driver_too_old("580.65.06", "580")
assert not upd.driver_too_old(None, "580") and not upd.driver_too_old("596.36", None)
print("GPU driver older than the release needs: the update waits with a reason, then goes on ok")

# ---------- gateway self-heal (2026-12-09): no answer from the gateway while node-info answers -> recreated ----------
up = {"gateway": False, "node-info": True}
upd.http_json = lambda url, headers=None, timeout=15: ({"status": "ok"} if up["node-info" if "node-info" in url else "gateway"]
                                                      else (_ for _ in ()).throw(OSError("no answer")))
calls.clear()
u.st = type("S", (), {"set": lambda self, **kw: self.d.update(kw), "d": {"state": "idle"}})()
u.gw_down, u.gw_healed = None, 0.0
u.p.compose = lambda files=None, extra_env=None: (["docker", "compose"], {})
t = 10_000.0
assert u.gateway_watch(now=t) is False                      # first miss: wait
assert u.gateway_watch(now=t + 120) is False                # 2 min: still waiting
assert u.gateway_watch(now=t + 200) is True                 # over 3 min: recreated
assert any("up -d --no-deps --force-recreate gateway" in c for c in calls), calls
calls.clear()
assert u.gateway_watch(now=t + 300) is False and u.gateway_watch(now=t + 500) is False   # not again within 10 min
up["node-info"] = False                                     # updater's own network is gone: not the gateway's fault
assert u.gateway_watch(now=t + 2000) is False and u.gateway_watch(now=t + 2400) is False and not calls, calls
up.update(gateway=True, **{"node-info": True})
assert u.gateway_watch(now=t + 2500) is False and u.gw_down is None
print("gateway self-heal: recreated after 3 min without an answer, once per 10 min, not when node-info is down ok")

# ---------- #9: an update cut off mid-way (SIGTERM, power) is rolled back at the next start ----------
wd2 = tempfile.mkdtemp()
env2 = os.path.join(wd2, ".env")
open(env2, "w").write("VOXARBOR_NODE_TAG=v1.0.0\nOPUS_MODELS_TAG=2\n")
for n in ("compose.yaml", "Caddyfile"):
    open(os.path.join(wd2, n), "w").write("old " + n)
cache2 = os.path.join(wd2, ".updater")
os.makedirs(os.path.join(cache2, "v2.0.0"))
for n in ("compose.yaml", "Caddyfile"):
    open(os.path.join(cache2, "v2.0.0", n), "w").write("new " + n)
p2 = object.__new__(upd.Project)
p2.name, p2.wd, p2.env_file = "voxarbor-node", wd2, env2
p2.own = lambda path: None
p2.files = p2.label_files = [os.path.join(wd2, "compose.yaml")]
u2 = object.__new__(upd.Updater)
u2.p, u2.cache = p2, cache2
u2.st = type("S", (), {"set": lambda self, **kw: None, "d": {}})()
u2.opus_needed = lambda m: False
u2.gateway_sync = lambda only_when_quiet=False: False


def killed_up(files=None):
    raise SystemExit("SIGTERM")  # not an Exception: the in-process rollback does not run


u2.up = killed_up
try:
    u2.apply("v2.0.0", {"files": {"compose.yaml": "", "Caddyfile": ""}, "opus_models_tag": "3"})
except SystemExit:
    pass
assert "VOXARBOR_NODE_TAG=v2.0.0" in open(env2).read()   # the disk says new, the containers are old
u3 = object.__new__(upd.Updater)                          # the updater starts again
u3.p, u3.cache, u3.st = p2, cache2, u2.st
u3.up, u3.gateway_sync = (lambda files=None: None), (lambda only_when_quiet=False: False)
assert u3.recover_interrupted() is True
e = open(env2).read()
assert "VOXARBOR_NODE_TAG=v1.0.0" in e and "OPUS_MODELS_TAG=2" in e, e
assert open(os.path.join(wd2, "compose.yaml")).read() == "old compose.yaml"
assert u3.recover_interrupted() is False                  # done once
print("#9 interrupted update rolled back at the next start (tag, files, opus pin) ok")


# ---------- 24.12 L1, L9: a roll back that did not bring the node up is tried again ----------
class Stop(BaseException):
    """ends loop() from the fake sleep"""


def node(tag="v1.0.0"):
    """a node folder on `tag` with v2.0.0 and v3.0.0 in the cache; up() and healthy() are the test's"""
    d = tempfile.mkdtemp()
    open(os.path.join(d, ".env"), "w").write(f"VOXARBOR_NODE_TAG={tag}\n")
    open(os.path.join(d, "compose.yaml"), "w").write("compose " + tag)
    for t in ("v2.0.0", "v3.0.0"):
        os.makedirs(os.path.join(d, ".updater", t))
        open(os.path.join(d, ".updater", t, "compose.yaml"), "w").write("compose " + t)
    q = object.__new__(upd.Project)
    q.name, q.wd, q.env_file, q.own = "voxarbor-node", d, os.path.join(d, ".env"), lambda path: None
    q.files = q.label_files = [os.path.join(d, "compose.yaml")]
    n = object.__new__(upd.Updater)
    n.p, n.cache, n.st = q, os.path.join(d, ".updater"), upd.Status()
    n.st.d.update(last_update=None, failed={}, pending_self=None)
    n.prepared = {t: {"files": {"compose.yaml": ""}} for t in ("v2.0.0", "v3.0.0")}
    n.pulled, n.drain_since, n.render_since, n.wanted, n.idle_since = {"v2.0.0", "v3.0.0"}, None, None, None, None
    n.gw_down, n.gw_healed = None, 0.0
    n.opus_needed, n.gateway_sync, n.repair = (lambda m: False), (lambda only_when_quiet=False: False), (lambda cur: None)
    n.replace_self, n.retired_cleanup, n.join_code_cleanup, n.gateway_watch = (lambda: None,) * 4
    n.ups, n.up_files = [], []

    def up(files=None):
        n.ups.append(q.tag())
        n.up_files.append([os.path.basename(f) for f in files or q.files])
        if q.tag() in n.broken:
            raise RuntimeError("the docker daemon does not answer")
    n.up, n.broken, n.healthy = up, set(), lambda t: (False, "broken release")
    n.pending = os.path.join(n.cache, "prev", "pending.json")
    n.compose = lambda: open(os.path.join(d, "compose.yaml")).read()
    return n


upd.CTL = tempfile.mkdtemp()
upd.HEALTH_MIN = 0                            # a release that does not get healthy fails at once
upd.desired = lambda: dict(wish)
upd.effective_mode = lambda d: "auto"
upd.busy_streams, upd.tts_idle, upd.gen_busy = (lambda: 0), (lambda: True), (lambda: (False, False))


def loop(n, turns):
    """`turns` turns of the main loop; returns the pauses of its sleeps"""
    slept = []

    def sleep(s):
        slept.append(s)
        if slept.count(15) == turns:
            raise Stop
    real, upd.time.sleep = upd.time.sleep, sleep
    try:
        n.loop()
    except Stop:
        pass
    finally:
        upd.time.sleep = real
    return slept


# a_rollback_whose_up_fails_keeps_pending_and_is_retried, a_retry_does_not_change_last_update_or_seq
wish = {"version": "v2.0.0"}
n = node()
n.broken = {"v1.0.0"}
n.apply("v2.0.0", n.prepared["v2.0.0"])
assert n.ups == ["v2.0.0", "v1.0.0"] and os.path.exists(n.pending), (n.ups, "pending.json gone: nobody starts the node again")
assert n.st.d["state"] == "rolled_back" and "v2.0.0" in n.st.d["failed"], n.st.d
loop(n, 1)
assert len(n.ups) == 2 and n._recover_at > upd.time.monotonic() + 290, "tried again at once, not after 5 min"
last, seq = dict(n.st.d["last_update"]), n.st.d["seq"]
n._recover_at = 0.0                           # 5 min later, still broken
loop(n, 1)
assert n.ups[2:] == ["v1.0.0"] and os.path.exists(n.pending), n.ups
n._recover_at, n.broken = 0.0, set()          # and 5 min later Docker works
loop(n, 2)
assert n.ups[3:] == ["v1.0.0"] and not os.path.exists(n.pending), n.ups
assert (n.st.d["last_update"], n.st.d["seq"]) == (last, seq), (n.st.d, last, seq)
print("L1 a roll back that did not start the node is tried again every 5 min, told once ok")

# a_newer_release_goes_on_while_the_rollback_is_stuck: its backup is still the old version
n = node()
n.broken = {"v1.0.0"}
n.apply("v2.0.0", n.prepared["v2.0.0"])
wish = {"version": "v3.0.0"}
n.healthy = lambda t: (True, None)
real_deadline, upd.HEALTH_MIN = upd.HEALTH_MIN, 10
clock = [upd.time.time()]
real_time, upd.time.time = upd.time.time, lambda: clock.__setitem__(0, clock[0] + 20) or clock[0]
try:
    loop(n, 2)                                # drains, then installs
finally:
    upd.time.time, upd.HEALTH_MIN = real_time, real_deadline
assert n.p.tag() == "v3.0.0" and n.compose() == "compose v3.0.0" and not os.path.exists(n.pending), (n.p.tag(), n.ups)
assert upd.read_json(os.path.join(n.cache, "prev", "tag.json"))["tag"] == "v1.0.0"
assert open(os.path.join(n.cache, "prev", "compose.yaml")).read() == "compose v1.0.0"
assert n.st.d["last_update"]["ok"] is True, n.st.d
print("L1 a stuck roll back does not hold a newer release, the backup stays the old version ok")

# a_restore_error_is_retried: a full disk during the roll back must not leave the node idle on the new tag
wish = {"version": "v2.0.0"}
n = node()
copy2, full = upd.shutil.copy2, [True]


def copy2_full(src, dst, **kw):
    if full[0] and os.path.dirname(src).endswith("prev"):
        raise OSError(28, "No space left on device")
    return copy2(src, dst, **kw)


upd.shutil.copy2 = copy2_full
try:
    loop(n, 2)                                # drains; installs, fails, cannot roll back
    assert n.p.tag() == "v2.0.0" and "v2.0.0" in n.st.d["failed"], (n.p.tag(), n.st.d)
    loop(n, 1)
    assert n.st.d["state"] == "error" and os.path.exists(n.pending), n.st.d
    full[0] = False
    loop(n, 1)
finally:
    upd.shutil.copy2 = copy2
assert n.p.tag() == "v1.0.0" and n.compose() == "compose v1.0.0" and not os.path.exists(n.pending), n.p.tag()
assert n.ups[-1] == "v1.0.0" and n.st.d["state"] == "rolled_back", (n.ups, n.st.d)
assert n.st.d["last_update"]["error"].startswith("not healthy"), n.st.d
print("L1 a roll back stopped by a full disk is tried again and ends on the old version ok")

# no prune before the roll back: .env names the new release then, the old images would go
n = node("v2.0.0")
os.makedirs(os.path.dirname(n.pending))
upd.write_json(n.pending, {"from": "v1.0.0", "to": "v2.0.0"})
upd.write_json(os.path.join(n.cache, "prev", "tag.json"), {"tag": "v1.0.0"})
n.st.d["pending_self"] = "x"
calls.clear()
wish = {"version": "v1.0.0"}
loop(n, 1)
assert n.p.tag() == "v1.0.0" and not [c for c in calls if "prune.sh" in c], calls
print("L1 no prune while an update waits for its roll back ok")

# a_hand_installed_version_drops_the_leftover_pending
n = node("v3.0.0")
os.makedirs(os.path.dirname(n.pending))
upd.write_json(n.pending, {"from": "v1.0.0", "to": "v2.0.0"})
upd.write_json(os.path.join(n.cache, "prev", "tag.json"), {"tag": "v1.0.0"})
assert n.recover_interrupted() is False
assert n.p.tag() == "v3.0.0" and not n.ups and not os.path.exists(n.pending), (n.p.tag(), n.ups)
print("L9 a version installed by hand is not rolled back by a leftover of an older update ok")

# ---------- 24.12 L2: the compose files are those of the node now, not of the day the updater's container was made ----------
def names(n):
    n.p.reload_files()
    return [os.path.relpath(f, n.p.wd) for f in n.p.files]


def put(n, *files, env=""):
    for f in files:
        open(os.path.join(n.p.wd, f), "w").write("services: {}\n")
    open(n.p.env_file, "w").write("VOXARBOR_NODE_TAG=v1.0.0\n" + env)


# gpu_file_from_env_wins (quotes, ./, an inline comment and another separator as compose reads them)
n = node()
for line in ("COMPOSE_FILE=compose.yaml:compose.gpu.yaml", "COMPOSE_FILE='./compose.yaml:compose.gpu.yaml'  # GPU",
             'COMPOSE_PATH_SEPARATOR=";"\nCOMPOSE_FILE="compose.yaml;compose.gpu.yaml"',
             f"COMPOSE_FILE={n.p.wd}/compose.yaml:{n.p.wd}/compose.gpu.yaml"):
    n.p.files = n.p.label_files
    put(n, "compose.gpu.yaml", "compose.override.yaml", env=line + "\n")
    assert names(n) == ["compose.yaml", "compose.gpu.yaml"], (line, n.p.files)
# explicit_files_without_COMPOSE_FILE_are_kept, one outside the node folder too
other = os.path.join(tempfile.mkdtemp(), "mine.yaml")
open(other, "w").write("services: {}\n")
n = node()
n.p.label_files = [os.path.join(n.p.wd, f) for f in ("compose.yaml", "compose.gpu.yaml")] + [other]
put(n, "compose.gpu.yaml", "compose.override.yaml")
n.p.reload_files()
assert n.p.files == n.p.label_files, n.p.files
# a_deleted_override_is_dropped_and_a_new_one_picked_up
n = node()
n.p.label_files = [os.path.join(n.p.wd, f) for f in ("compose.yaml", "compose.override.yaml")]
assert names(n) == ["compose.yaml"]
put(n, "compose.override.yaml")
assert names(n) == ["compose.yaml", "compose.override.yaml"]
n.p.label_files = n.p.label_files[:1]
assert names(n) == ["compose.yaml", "compose.override.yaml"]
# the base file is never dropped: compose with only the rest would recreate the node without its volumes
n.p.label_files = [os.path.join(n.p.wd, f) for f in ("compose.yaml", "compose.override.yaml")]
os.remove(os.path.join(n.p.wd, "compose.yaml"))
try:
    raise AssertionError(names(n))
except RuntimeError as e:
    assert "compose.yaml is not visible" in str(e)
# a_missing_COMPOSE_FILE_entry_is_an_error_not_an_exit; mended, the node goes on, and the new file's images are pulled
wish = {"version": "v2.0.0"}
n = node()
put(n, env="COMPOSE_FILE=compose.yaml:compose.gpu.yaml\n")
assert loop(n, 1) == [60, 15] and n.st.d["state"] == "error" and "compose.gpu.yaml" in n.st.d["error"], n.st.d
put(n, "compose.gpu.yaml", env="COMPOSE_FILE=compose.yaml:compose.gpu.yaml\n")
pulled = []
n.pull = lambda tag, man, may_run: pulled.append([os.path.basename(f) for f in n.p.files]) or True
loop(n, 1)
assert pulled == [["compose.yaml", "compose.gpu.yaml"]] and n.st.d["state"] == "draining", (pulled, n.st.d)
print("L2 compose files: .env first, else the label's that still exist; a missing one is an error, not an exit ok")

# ---------- 24.12 L10: a node folder with a space; replacing itself never pulls ----------
# prune_with_a_space_keeps_current_images: the real prune.sh, called as the updater does, with a fake docker
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
n = node()
spaced = os.path.join(n.p.wd, "my node's folder")
os.makedirs(os.path.join(spaced, "bin"))
upd.shutil.copy(os.path.join(root, "prune.sh"), spaced)
log_file = os.path.join(spaced, "docker.log")
open(log_file, "w").close()
open(os.path.join(spaced, "bin", "docker"), "w").write("""#!/bin/sh
echo "$*" >> "$LOG"
case "$*" in
  compose*"config --images") [ "$4" = --project-directory ] && [ "$5" = "$WANT" ] || exit 1
                             echo ghcr.io/voxarbor/node-tts:v1.0.0 ;;
  "images --format"*) echo ghcr.io/voxarbor/node-tts:v1.0.0; echo ghcr.io/voxarbor/node-tts:v0.9.0 ;;
esac
""")
os.chmod(os.path.join(spaced, "bin", "docker"), 0o755)
n.p.wd, n.p.env_file, n.p.files = spaced, os.path.join(spaced, ".env"), [os.path.join(spaced, "compose.yaml")]
open(n.p.env_file, "w").write("VOXARBOR_NODE_TAG=v1.0.0\n")
os.environ.update(PATH=os.path.join(spaced, "bin") + ":" + os.environ["PATH"], LOG=log_file, WANT=spaced)
fake_run, seen = upd.run, []


def run_prune(cmd, timeout=3600, check=True, env=None):
    if cmd[0] != "sh":
        return fake_run(cmd, timeout, check, env)
    seen.append(subprocess.run(cmd, env=env, capture_output=True, text=True))
    return seen[-1]


upd.run = run_prune
n.st.d["pending_self"] = "x"                  # the first start after replacing itself prunes
wish = {"version": "v1.0.0"}
n.p.label_files = n.p.files
open(n.p.files[0], "w").write("services: {}\n")
loop(n, 1)
removed = [x for x in open(log_file).read().splitlines() if x.startswith("image rm")]
assert seen[0].returncode == 0 and removed == ["image rm ghcr.io/voxarbor/node-tts:v0.9.0"], (seen, removed)
print("L10 prune.sh of a node in a folder with a space removes the old images and keeps the current ones ok")

# replace_self_never_pulls: the new image is here by its digest; a pull by tag would take whatever the registry has
upd.run = lambda cmd, timeout=3600, check=True, env=None: (calls.append(" ".join(cmd)), subprocess.CompletedProcess(
    cmd, 0, "ghcr.io/voxarbor/node-updater:v2.0.0\n", ""))[1]
n.p.image, n.p.container = "ghcr.io/voxarbor/node-updater:v1.0.0", "abc"
calls.clear()
upd.Updater.replace_self(n)
assert [c for c in calls if c.startswith("docker run ")][0].startswith("docker run -d --rm --pull never "), calls
print("L10 replacing itself never pulls ok")

# ---------- 24.12 M1: a roll back with files the node never ran with falls back to those it did ----------
# a_failed_update_with_a_new_gpu_file_rolls_back_to_the_files_the_node_ran_with
CPU, GPU = ["compose.yaml"], ["compose.yaml", "compose.gpu.yaml"]
wish = {"version": "v2.0.0"}
n = node()
put(n, "compose.gpu.yaml", env="COMPOSE_FILE=compose.yaml:compose.gpu.yaml\n")
plain_up = n.up


def up_gpu(files=None):
    plain_up(files)
    if n.up_files[-1] == GPU and n.p.tag() == "v1.0.0":
        raise RuntimeError("No such image: node-tts-cuda:v1.0.0")


n.up, pulled = up_gpu, []
n.pull = lambda tag, man, may_run: pulled.append((tag, [os.path.basename(f) for f in n.p.files])) or True
loop(n, 2)                                    # drains, installs, fails
assert list(zip(n.ups, n.up_files)) == [("v2.0.0", GPU), ("v1.0.0", GPU), ("v1.0.0", CPU)], (n.ups, n.up_files)
assert not os.path.exists(n.pending) and n.st.d["state"] == "rolled_back", n.st.d
seen_files = []
n.gateway_watch = lambda: seen_files.append(names(n))
loop(n, 1)                                    # the node stays on what works: no other `up`, the gateway's heal uses it too
assert seen_files == [CPU] and len(n.ups) == 3, (seen_files, n.ups)
wish = {"version": "v3.0.0"}                  # the next release is pulled and installed with the files of .env again
n.healthy = lambda t: (True, None)
real_deadline, upd.HEALTH_MIN = upd.HEALTH_MIN, 10
clock = [upd.time.time()]
real_time, upd.time.time = upd.time.time, lambda: clock.__setitem__(0, clock[0] + 20) or clock[0]
try:
    loop(n, 2)
finally:
    upd.time.time, upd.HEALTH_MIN = real_time, real_deadline
assert pulled[-1] == ("v3.0.0", GPU) and (n.ups[-1], n.up_files[-1]) == ("v3.0.0", GPU), (pulled, n.ups, n.up_files)
# both lists fail: the roll back stays pending
wish = {"version": "v2.0.0"}
n = node()
put(n, "compose.gpu.yaml", env="COMPOSE_FILE=compose.yaml:compose.gpu.yaml\n")
n.p.reload_files()
n.broken = {"v1.0.0"}
n.apply("v2.0.0", n.prepared["v2.0.0"])
assert n.up_files == [GPU, GPU, CPU] and os.path.exists(n.pending) and not n.p.held, (n.up_files, n.p.held)
print("M1 a GPU file added to .env does not keep the roll back from starting the node ok")

# the last line of a key counts, as for compose; a COMPOSE_FILE with a variable is compose's to expand: the label's files
n = node()
put(n, "compose.gpu.yaml", env="COMPOSE_FILE=gone.yaml\nCOMPOSE_FILE=compose.yaml:compose.gpu.yaml\n")
assert names(n) == GPU and n.p.env_get("COMPOSE_FILE") == "compose.yaml:compose.gpu.yaml"
put(n, env="COMPOSE_FILE=compose.yaml:${EXTRA}\n")
assert names(n) == CPU
print("L-a, L-b .env: the last line counts, a COMPOSE_FILE with a variable leaves the label's files ok")

# the wall clock set back an hour does not hold the next roll back
n = node()
n.broken = {"v1.0.0"}
n.apply("v2.0.0", n.prepared["v2.0.0"])
n.broken = set()
real_time, real_mono = upd.time.time, upd.time.monotonic
upd.time.time, upd.time.monotonic = (lambda: real_time() - 3600), (lambda: real_mono() + 301)
try:
    assert n.recover_interrupted() is True and not os.path.exists(n.pending)
finally:
    upd.time.time, upd.time.monotonic = real_time, real_mono
print("L-d the 5 minutes do not depend on the wall clock ok")
print("UPDATER RELEASE OK")

# ---------- the installer's old TTS_ENGINES=holos leaves .env once, so compose's default (holos,liltts) applies ----------
HOLOS = "NODE_TOKEN=x\nTTS_ENGINES=holos   # as installed\n"
clock, fail_once, done_cmds = [1000.0], [], []
upd.time.time, upd.WINDOW_S = (lambda: clock[0]), 120.0


def compose_run(cmd, timeout=3600, check=True, env=None):
    line = " ".join(cmd)
    for word in list(fail_once):
        if word in line:
            fail_once.remove(word)
            raise RuntimeError("the docker daemon does not answer")
    done_cmds.append((line, (env or {}).get("TTS_ENGINES"), open(current.p.env_file).read()))
    return subprocess.CompletedProcess(cmd, 0, "gateway\ntts\n" if line.endswith("config --services") else "", "")


def engines_node(env_text):
    global current
    current = node()
    open(current.p.env_file, "w").write(env_text)
    done_cmds.clear()
    return current


def env_of(n):
    return open(n.p.env_file).read()


def ups():
    return [c for c in done_cmds if c[0].endswith("up -d --no-deps --pull never tts")]


def look(n, after=0.0):
    clock[0] += after
    n.engines_default()


upd.run = compose_run
upd.tts_idle = lambda: True
n = engines_node(HOLOS)
look(n)                                   # the first quiet look: a viewer may only be between two phrases
look(n, upd.WINDOW_S - 1)
assert env_of(n) == HOLOS and not ups(), (env_of(n), done_cmds)
upd.tts_idle = lambda: False              # someone is voicing: the window starts over
look(n, 1)
upd.tts_idle = lambda: True
look(n, 1)
look(n, upd.WINDOW_S - 1)
assert env_of(n) == HOLOS and not ups(), (env_of(n), done_cmds)
look(n, 1)
assert env_of(n) == "NODE_TOKEN=x\n", env_of(n)
assert [c[1:] for c in ups()] == [("holos,liltts", HOLOS)], done_cmds   # recreated first, the line removed after
done_cmds.clear()
open(n.p.env_file, "a").write("TTS_ENGINES=holos\n")   # the owner turns liltts off afterwards: his choice
look(n)
again = object.__new__(upd.Updater)                    # also after a restart of the updater
again.p, again.cache = n.p, n.cache
look(again, 1000)
look(again, 1000)
assert "TTS_ENGINES=holos" in env_of(n) and not done_cmds, (env_of(n), done_cmds)
n = engines_node(HOLOS + "LILTTS=off\n")              # switched off: the step neither needs nor touches it
look(n)
look(n, upd.WINDOW_S)
assert env_of(n) == "NODE_TOKEN=x\nLILTTS=off\n", env_of(n)
for word in ("up -d", "config --services"):            # compose fails once: the line stays and it is tried again
    n = engines_node(HOLOS)
    fail_once[:] = [word]
    look(n)
    try:
        look(n, upd.WINDOW_S)
        raise AssertionError("no error")
    except RuntimeError:
        pass
    assert env_of(n) == HOLOS and not os.path.exists(os.path.join(n.cache, "engines-default")), env_of(n)
    look(n, 60)                                        # a fresh window after the failure
    assert not ups(), done_cmds
    look(n, upd.WINDOW_S)
    assert env_of(n) == "NODE_TOKEN=x\n" and len(ups()) == 1, (word, env_of(n), done_cmds)
for own in ("TTS_ENGINES=holos,styletts2\n", "TTS_ENGINES=styletts2\n", "NODE_TOKEN=x\n"):
    n = engines_node(own)
    look(n)
    look(n, 1000)
    assert env_of(n) == own and not done_cmds, (own, env_of(n), done_cmds)
print("engines default: recreated after a quiet window, then the line removed; failures retried; owner's choice kept ok")
