"""node-updater (docs/updater.md): brings this node to the version the coordinator asks for, only from a signed
GitHub release of voxarbor/node: downloads while no viewer streams, drains the running work, and rolls back if the
node does not come up healthy.

Inputs (volume updater-ctl, written by the connector): desired.json {version, mode, now, paused, received_at} and
busy.json {streams, viewers, at}. Output: status.json (node-info shows it in /capabilities.updater, the connector sends its
state and seq in every ping). The coordinator can only name a version; files, digests and the signature come from
GitHub and are verified here.
"""
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

VERSION = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")).read().strip()
REPO = os.environ.get("UPDATER_REPO", "voxarbor/node")
CTL = os.environ.get("UPDATER_CTL", "/ctl")
ENV_MODE = os.environ.get("UPDATER_MODE", "auto").strip().lower()
HEALTH_MIN = float(os.environ.get("UPDATER_HEALTH_MIN", "10"))
WINDOW_S = float(os.environ.get("UPDATER_WINDOW_S", "120"))
DRAIN_S = float(os.environ.get("UPDATER_DRAIN_S", "600"))  # longest wait for running tasks before an update
# an update that has waited this long no longer waits for a moment without streams to download (an always-busy node)
BUSY_MAX_S = float(os.environ.get("UPDATER_BUSY_MAX_S", "3600"))
ALLOW_DOWNGRADE = os.environ.get("UPDATER_ALLOW_DOWNGRADE", "") == "1"
GENTLE = os.environ.get("NODE_MODE", "") == "gentle"
TOKEN = os.environ.get("API_KEY", "")
GATEWAY = os.environ.get("GATEWAY_URL", "http://gateway:8080")
TTS = os.environ.get("TTS_HEALTH_URL", "http://tts:8000/health")
GEN = os.environ.get("GEN_HEALTH_URL", "http://gen:8000/health")
NODE_INFO = os.environ.get("NODE_INFO_HEALTH_URL", "http://node-info:8000/health")
# the gateway is recreated when it has not answered this long while node-info does (a Windows reboot once started it
# with no network at all: the node was connected but sent no capabilities and got no update, 2026-12-09)
GATEWAY_HEAL_S = float(os.environ.get("UPDATER_GATEWAY_HEAL_S", "180"))
GATEWAY_HEAL_EVERY = 600.0  # at most one recreation per 10 min
# /gen work outlives a viewer drain: a part renders for minutes, its result waits for the coordinator up to
# GEN_OUTPUT_TTL_S (2 h); the update waits for gen up to this long
GEN_DRAIN_S = float(os.environ.get("UPDATER_GEN_DRAIN_S", "10800"))
CONNECTOR = os.environ.get("CONNECTOR_HEALTH_URL", "http://connector:8000/health")
RELEASE_FILES = ("compose.yaml", "compose.gpu.yaml", "Caddyfile", "prune.sh")
WORKFLOW = ".github/workflows/release.yml"
OIDC = "https://token.actions.githubusercontent.com"
MODES = ("auto", "notify", "off")
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
DIGEST_RE = re.compile(r"^(?P<repo>[a-z0-9./_-]+)@sha256:[0-9a-f]{64}$")
# images a release may bring: our own and the two pinned upstream ones (STT, gateway); always by digest
ALLOWED_REPOS = re.compile(r"^(ghcr\.io/voxarbor/node-[a-z0-9-]+|ghcr\.io/speaches-ai/speaches|caddy)$")


def log(*a):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), *a, flush=True)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ver(tag):
    m = TAG_RE.match(tag or "")
    return tuple(map(int, m.groups())) if m else None


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def http_json(url, headers=None, timeout=15):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout) as r:
        return json.loads(r.read())


def run(cmd, timeout=3600, check=True, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])}…: {(r.stderr or r.stdout).strip()[-400:]}")
    return r


# ---------------------------------------------------------------- how the owner runs compose ---------------------
class Project:
    """Reads this container's compose labels: project name, working dir, compose files, env file. The node folder
    is mounted into the updater; host paths are made visible at the same absolute path (symlinks), so compose
    resolves ./Caddyfile etc. exactly as on the host."""
    held = None  # compose files that did not start the node in a roll back: ran_files() instead

    def __init__(self):
        me = json.loads(run(["docker", "inspect", socket.gethostname()]).stdout)[0]
        self.container = me["Id"]
        self.image = me["Config"]["Image"]
        lb = me["Config"]["Labels"]
        self.name = lb["com.docker.compose.project"]
        self.wd = lb["com.docker.compose.project.working_dir"]
        self.label_files = lb["com.docker.compose.project.config_files"].split(",")
        self.files = self.label_files  # reload_files keeps it current
        self.env_file = (lb.get("com.docker.compose.project.environment_file") or "").split(",")[0] \
            or os.path.join(self.wd, ".env")
        for m in me.get("Mounts", []):
            src, dst = m.get("Source"), m.get("Destination")
            if m.get("Type") == "bind" and src and dst and src != dst and not os.path.exists(src):
                os.makedirs(os.path.dirname(src), exist_ok=True)
                os.symlink(dst, src)

    def ran_files(self):
        """the files this container was made with, without those gone from the node folder since (the first, the base,
        always stays)"""
        return self.label_files[:1] + [f for f in self.label_files[1:] if os.path.dirname(f) != self.wd or os.path.exists(f)]

    def reload_files(self):
        """self.files as the owner's own `docker compose` would take them now, not as they were when this container
        was made: COMPOSE_FILE of .env; else ran_files(), with a compose.override.yaml put next to a lone compose.yaml.
        A list that failed in a roll back (held) is not used again before the next release (step)"""
        if not os.path.exists(self.env_file):
            raise RuntimeError(f"{self.env_file} is not visible to the updater: mount it (docs/updater.md) or set UPDATER_MODE=off")
        listed = (self.env_get("COMPOSE_FILE") or "").strip("\"'")
        if listed and "$" not in listed:  # variables are compose's to expand
            sep = (self.env_get("COMPOSE_PATH_SEPARATOR") or "").strip("\"'") or ":"
            files = [os.path.normpath(os.path.join(self.wd, f)) for f in listed.split(sep) if f]
        else:
            files = self.ran_files()
            override = os.path.join(self.wd, "compose.override.yaml")
            if files == [os.path.join(self.wd, "compose.yaml")] and os.path.exists(override):
                files.append(override)
        if files == self.held:
            files = self.ran_files()
        for p in files:
            if not os.path.exists(p):
                raise RuntimeError(f"{p} is not visible to the updater: mount it (docs/updater.md) or set UPDATER_MODE=off")
        if files != self.files:
            log("compose files:", ", ".join(files))
        self.files = files

    def compose(self, files=None, extra_env=None):
        cmd = ["docker", "compose", "-p", self.name, "--project-directory", self.wd, "--env-file", self.env_file]
        for f in files or self.files:
            cmd += ["-f", f]
        env = dict(os.environ, **(extra_env or {}))
        for k in ("NODE_MODE", "API_KEY", "UPDATER_MODE"):  # never let our own env override the owner's .env
            env.pop(k, None)
        return cmd, env

    def env_get(self, key):
        value = None
        for line in open(self.env_file):
            if line.startswith(key + "="):  # the last line counts, as for compose; an inline comment is not part of it
                value = re.split(r"\s+#", line.split("=", 1)[1], maxsplit=1)[0].strip()
        return value

    def tag(self):
        return self.env_get("VOXARBOR_NODE_TAG")

    def set_tag(self, tag):
        self.env_write("VOXARBOR_NODE_TAG", tag)

    def env_write(self, key, value):
        """set (value) or remove (None) one KEY= line of the owner's .env; nothing else changes"""
        lines = open(self.env_file).read().splitlines()
        out, done = [], False
        for line in lines:
            if line.startswith(key + "="):
                if value is None:
                    continue
                line, done = f"{key}={value}", True
            out.append(line)
        if value is not None and not done:
            out.append(f"{key}={value}")
        st = os.stat(self.env_file)
        # mkstemp: a unique file created 0600, so the token is never readable by others while .env is rewritten
        fd, tmp = tempfile.mkstemp(prefix=".env.", dir=os.path.dirname(self.env_file) or ".")
        try:
            with open(fd, "w") as f:
                f.write("\n".join(out) + "\n")
                os.fchown(f.fileno(), st.st_uid, st.st_gid)  # the owner must keep running docker compose himself
                os.fchmod(f.fileno(), st.st_mode & 0o7777)
            os.replace(tmp, self.env_file)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    def own(self, path):
        """files and folders the updater creates in the node folder belong to the folder's owner, not root"""
        st = os.stat(self.wd)
        paths = [path]
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                paths += [os.path.join(root, x) for x in dirs + files]
        for n in paths:
            try:
                os.lchown(n, st.st_uid, st.st_gid)
            except OSError:
                pass


# ---------------------------------------------------------------- status -----------------------------------------
class Status:
    def __init__(self):
        self.path = os.path.join(CTL, "status.json")
        old = read_json(self.path, {}) or {}
        self.d = {"version": VERSION, "mode": ENV_MODE, "state": "idle", "desired": None, "available": None,
                  "error": None, "seq": int(old.get("seq", 0)), "last_update": old.get("last_update"),
                  "failed": old.get("failed", {}), "pending_self": old.get("pending_self"), "warnings": []}
        self.save()

    def set(self, **kw):
        public = ("mode", "state", "desired", "available", "error", "last_update", "warnings", "draining_since", "blocked")
        if any(self.d.get(k) != v for k, v in kw.items() if k in public):
            self.d["seq"] += 1
        self.d.update(kw)
        self.save()

    def save(self):
        write_json(self.path, {**self.d, "at": now_iso()})


# ---------------------------------------------------------------- release ----------------------------------------
TRUSTED_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trusted_root.json")


class SignatureError(RuntimeError):
    """the release's signature could not be checked (network) or is not valid"""


def verify_signature(blob, bundle, tag):
    """cosign keyless: our release workflow at that tag. First offline with the trusted root built into this image,
    then (a root too old for a newer certificate) through live TUF, 3 tries with a pause; no fallback to unsigned."""
    identity = f"https://github.com/{REPO}/{WORKFLOW}@refs/tags/{tag}"
    base = ["cosign", "verify-blob", blob, "--bundle", bundle, "--certificate-identity", identity,
            "--certificate-oidc-issuer", OIDC]
    if os.path.exists(TRUSTED_ROOT):
        r = run(base + ["--trusted-root", TRUSTED_ROOT], check=False, timeout=120)
        if r.returncode == 0:
            return
        err = (r.stderr or r.stdout).strip()
        if INVALID.search(err):  # wrong identity / signature / digest: a newer trust root would not change that
            log("signature check failed:", err[-500:])
            raise SignatureError("invalid: " + err[-200:])
        log("offline signature check failed, trying live TUF:", err[-200:])
    last = ""
    for attempt in range(3):
        r = run(base, check=False, timeout=300)
        if r.returncode == 0:
            return
        last = (r.stderr or r.stdout).strip()
        if not NETWORK.search(last):
            break  # a real verification failure: retrying will not help
        time.sleep(20 * (attempt + 1))
    log("signature check failed:", last[-500:])
    raise SignatureError(("network: " if NETWORK.search(last) else "invalid: ") + last[-200:])


INVALID = re.compile(r"expected SAN|expected issuer|invalid signature|signature.*(mismatch|did not verify)|digest", re.I)
NETWORK = re.compile(r"connection reset|timed out|timeout|no such host|connection refused|TUF|tls|EOF|unreachable", re.I)


def human(exc) -> str:
    """a short Ukrainian line for the admin panel; the full error goes to the log"""
    t = str(exc)
    if isinstance(exc, SignatureError) and t.startswith("network"):
        return "Не вдалося перевірити підпис оновлення: немає зв'язку з Sigstore, повторю пізніше"
    if isinstance(exc, SignatureError):
        return "Підпис оновлення недійсний: оновлення не встановлено"
    if NETWORK.search(t) or "urlopen" in t or "Read timed out" in t:
        return "Немає зв'язку з GitHub або реєстром образів, повторю пізніше"
    return t[:200]


def _fetch_release(tag, dest):
    """Downloads the release's node files + manifest, verifies the signature (cosign keyless, our workflow on that
    tag) and every file's sha256. Returns the manifest. Everything is downloaded into <dest>.part and moved to <dest>
    only after all checks passed: a failed check leaves nothing in the cache that a later step could trust."""
    base = f"https://github.com/{REPO}/releases/download/{tag}/"  # deterministic: no GitHub API (60 requests/h)
    final, dest = dest, dest.rstrip("/") + ".part"
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)

    def get(name):
        with urllib.request.urlopen(base + name, timeout=120) as r, open(os.path.join(dest, name), "wb") as f:
            shutil.copyfileobj(r, f)

    get("manifest.json")
    get("manifest.json.sigstore.json")
    verify_signature(os.path.join(dest, "manifest.json"), os.path.join(dest, "manifest.json.sigstore.json"), tag)
    man = read_json(os.path.join(dest, "manifest.json"))
    if man.get("version") != tag:
        raise RuntimeError(f"manifest is for {man.get('version')}, not {tag}")
    for ref, dref in list(man.get("images", {}).items()) + (
            [(man["opus_image"]["ref"], man["opus_image"]["digest_ref"])] if man.get("opus_image") else []):
        m = DIGEST_RE.match(dref or "")
        if not m or not ALLOWED_REPOS.match(m["repo"]) or ref.rsplit(":", 1)[0] != m["repo"]:
            raise RuntimeError(f"manifest image not allowed: {ref} -> {dref}")
    for name, sha in man["files"].items():
        if name not in RELEASE_FILES:
            raise RuntimeError(f"unexpected file {name}")
        get(name)
        if hashlib.sha256(open(os.path.join(dest, name), "rb").read()).hexdigest() != sha:
            raise RuntimeError(f"{name}: sha256 mismatch")
    shutil.rmtree(final, ignore_errors=True)
    os.replace(dest, final)
    return man


def fetch_release(tag, dest):
    try:
        return _fetch_release(tag, dest)
    except BaseException:
        shutil.rmtree(dest.rstrip("/") + ".part", ignore_errors=True)  # unverified downloads go, never into dest
        raise


# ---------------------------------------------------------------- node load --------------------------------------
def busy_streams():
    """active coordinator streams, or None when unknown (connector silent for > 30 s)"""
    b = read_json(os.path.join(CTL, "busy.json"))
    if not b or time.time() - float(b.get("at", 0)) > 30:
        return None
    return int(b.get("viewers", 0))  # viewer work only, not /gen or /capabilities


def tts_idle():
    try:
        h = http_json(TTS, timeout=10)
        return not h.get("busy") and not sum((h.get("jobs") or {}).values())
    except Exception:  # noqa: BLE001
        return True  # tts not running is not a reason to wait


def gen_busy():
    """audit #16: (a part renders, something else waits: a queued part or a result not fetched yet); gen 0.1.8+
    cancels its queue while draining, so "queued" clears by itself"""
    try:
        h = http_json(GEN, timeout=10)
    except Exception:  # noqa: BLE001
        return False, False  # gen off or not running: nothing to wait for
    return bool(h.get("running")), bool(h.get("queued") or h.get("unfetched"))


def driver_version():
    """the NVIDIA driver of this node as node-info sees it (nvidia-smi under compose.gpu.yaml), or None"""
    try:
        caps = http_json(f"{GATEWAY}/capabilities", {"Authorization": f"Bearer {TOKEN}"}, timeout=20)
    except Exception:  # noqa: BLE001
        return None
    return ((caps.get("node") or {}).get("gpu_driver")) or None


def driver_too_old(have, need):
    """'570.86.15' < '580' -> True; unknown versions are not judged"""
    def num(v):
        return [int(x) for x in re.findall(r"\d+", str(v))[:3]]
    return bool(have and need and num(have) < num(need))


def desired():
    d = read_json(os.path.join(CTL, "desired.json"), {}) or {}
    return d


def effective_mode(d):
    cm = (d.get("mode") or "auto").lower()
    em = ENV_MODE if ENV_MODE in MODES else "auto"
    cm = cm if cm in MODES else "auto"
    return max(em, cm, key=MODES.index)  # the stricter wins: the owner of the machine can always say off


# ---------------------------------------------------------------- the update ------------------------------------
class Updater:
    _recover_at = 0.0  # no roll back is tried again before this time.monotonic()

    def __init__(self):
        self.st = Status()
        self.p = Project()
        self.cache = os.path.join(self.p.wd, ".updater")
        self.prepared = {}  # tag -> manifest (verified, files in cache/<tag>)
        self.pulled = set()  # tags whose images are local
        self.idle_since = None
        self.gw_down, self.gw_healed = None, 0.0  # gateway_watch
        self.drain_since = None
        self.render_since = None  # waiting for a running render, before viewer work is refused
        self.wanted = None  # (tag, since): how long this update has been waiting
        self._repaired = None  # release whose opus models were checked (repair)
        self._repair_at = 0.0

    def files_for(self, tag):
        """the owner's compose files with the release's own ones taken from the verified cache"""
        out = []
        for f in self.p.files:
            b = os.path.basename(f)
            out.append(os.path.join(self.cache, tag, b) if os.path.dirname(f) == self.p.wd and b in RELEASE_FILES else f)
        return out

    def images(self, tag, man):
        cmd, env = self.p.compose(self.files_for(tag), {"VOXARBOR_NODE_TAG": tag})
        refs = run(cmd + ["config", "--images"], env=env).stdout.split()
        need = {}
        for ref in sorted(set(refs)):
            if ref in man["images"]:
                need[ref] = man["images"][ref]
            elif not run(["docker", "image", "inspect", ref], check=False).returncode == 0:
                raise RuntimeError(f"{ref} is neither in the release manifest nor present locally")
        return need

    def opus_pin_fix(self, man):
        """an old installer wrote OPUS_MODELS_TAG=1 into .env, which overrides compose's newer default: a pin lower
        than the release's models version is removed (a higher one, set on purpose, stays)"""
        pin, want = self.p.env_get("OPUS_MODELS_TAG"), str(man.get("opus_models_tag", "1"))
        if pin and pin.isdigit() and want.isdigit() and int(pin) < int(want):
            self.p.env_write("OPUS_MODELS_TAG", None)
            log(f"removed the stale OPUS_MODELS_TAG={pin} from .env (release models: {want})")

    def opus_have(self):
        cmd, env = self.p.compose()
        r = run(cmd + ["run", "--rm", "--no-deps", "--entrypoint", "cat", "translate",
                       "/cache/opus-mt/.models-version"], check=False, env=env, timeout=300)
        return r.stdout.strip() or None

    def opus_install(self, man):
        """copies the release's Opus-MT models into the translate volume (init-opus), with the manifest's version"""
        want = str(man.get("opus_models_tag", "1"))
        cmd, env = self.p.compose(extra_env={"OPUS_MODELS_TAG": want})
        run(cmd + ["--profile", "init", "run", "--rm", "init-opus"], env=env, timeout=1800)

    def opus_needed(self, man):
        want = str(man.get("opus_models_tag", "1"))
        cmd, env = self.p.compose()
        services = run(cmd + ["--profile", "init", "config", "--services"], env=env, check=False).stdout.split()
        if "translate" not in services or "init-opus" not in services:
            return False  # a node (or a test stand) without the Opus-MT models volume
        return self.opus_have() != want

    def pull(self, tag, man, may_run):
        """pulls by digest and tags; stops (returns False) as soon as may_run() says no"""
        need = self.images(tag, man)
        if self.opus_needed(man) and man.get("opus_image"):
            need[man["opus_image"]["ref"]] = man["opus_image"]["digest_ref"]
        for ref, dref in need.items():
            if run(["docker", "image", "inspect", dref], check=False).returncode == 0:
                run(["docker", "tag", dref, ref])
                continue
            proc = subprocess.Popen(["docker", "pull", "-q", dref], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True)
            while proc.poll() is None:
                time.sleep(2)
                if not may_run():
                    proc.send_signal(signal.SIGINT)
                    proc.wait(30)
                    return False
            if proc.returncode:
                raise RuntimeError(f"pull {dref}: {proc.stderr.read()[-300:]}")
            run(["docker", "tag", dref, ref])
        return True

    def healthy(self, tag):
        try:
            caps = http_json(f"{GATEWAY}/capabilities", {"Authorization": f"Bearer {TOKEN}"}, timeout=20)
        except Exception as exc:  # noqa: BLE001
            return False, f"capabilities: {type(exc).__name__}"
        if caps.get("product_version") != tag:
            return False, f"node reports {caps.get('product_version')}"
        svcs = caps.get("services") or {}
        bad = [k for k, s in svcs.items() if s.get("available") and not s.get("healthy")]
        if bad:
            return False, "unhealthy: " + ",".join(bad)
        # audit #10: a service this node runs (compose, active profiles) that does not answer is a failed update too
        missing = [k for k in self.required_services() if not (svcs.get(k) or {}).get("available")]
        if missing:
            return False, "not running: " + ",".join(missing)
        try:
            c = http_json(CONNECTOR, timeout=10)
            # Fable #7: a coordinator or network outage right after the update says nothing about the release;
            # only a refusal (revoked token, bad code) or a connector that does not run fails it
            if c.get("enabled") and not c.get("connected") and c.get("refused", True):
                return False, "connector not connected"
        except Exception as exc:  # noqa: BLE001
            return False, f"connector: {type(exc).__name__}"
        return True, None

    def required_services(self):
        """the gateway services this node's compose (with its profiles and scale-0 overrides) really runs"""
        cmd, env = self.p.compose()
        r = run(cmd + ["config", "--format", "json"], env=env, check=False)
        try:
            cfg = json.loads(r.stdout).get("services", {})
        except ValueError:
            return []
        return [n for n, c in cfg.items() if n in ("stt", "tts", "translate", "diarize", "fetch", "gen")
                and c.get("scale", 1) != 0 and (c.get("deploy") or {}).get("replicas", 1) != 0]

    def up(self, files=None):
        cmd, env = self.p.compose(files)
        services = [s for s in run(cmd + ["config", "--services"], env=env).stdout.split() if s != "updater"]
        run(cmd + ["up", "-d", "--pull", "never"] + services, env=env, timeout=1800)

    def apply(self, tag, man):
        cur = self.p.tag()
        prev = os.path.join(self.cache, "prev")
        shutil.rmtree(prev, ignore_errors=True)
        os.makedirs(prev)
        for n in RELEASE_FILES:
            if os.path.exists(os.path.join(self.p.wd, n)):
                shutil.copy2(os.path.join(self.p.wd, n), prev)
        write_json(os.path.join(prev, "tag.json"), {"tag": cur, "opus_pin": self.p.env_get("OPUS_MODELS_TAG")})
        write_json(os.path.join(prev, "pending.json"), {"from": cur, "to": tag, "at": now_iso()})  # audit #9
        self.st.set(state="updating", error=None)
        log(f"updating {cur} -> {tag}")
        try:
            for n in man["files"]:
                dst = os.path.join(self.p.wd, n)
                shutil.copyfile(os.path.join(self.cache, tag, n), dst)  # an existing file keeps owner and mode
                if n.endswith(".sh"):
                    os.chmod(dst, 0o755)
                self.p.own(dst)
            self.p.own(self.cache)
            self.p.set_tag(tag)
            self.opus_pin_fix(man)
            if self.opus_needed(man):
                self.opus_install(man)
            self.up()
            self.st.set(state="checking")
            deadline, ok_since, why = time.time() + HEALTH_MIN * 60, None, "timeout"
            while time.time() < deadline:
                ok, why = self.healthy(tag)
                ok_since = (ok_since or time.time()) if ok else None
                if ok_since and time.time() - ok_since >= 30:
                    break
                time.sleep(10)
            else:
                raise RuntimeError(f"not healthy after {HEALTH_MIN:.0f} min: {why}")
        except Exception as exc:  # noqa: BLE001
            log("update failed:", exc, "- rolling back to", cur)
            try:
                self.roll_back(prev)
            finally:  # a roll back that raised (full disk) is retried by the loop; the release has failed all the same
                failed = dict(self.st.d.get("failed") or {}, **{tag: now_iso()})
                self.st.set(state="rolled_back", error=str(exc)[:300], failed=failed,
                            last_update={"from": cur, "to": tag, "ok": False, "at": now_iso(), "error": str(exc)[:300]})
            return
        os.remove(os.path.join(prev, "pending.json"))
        self.st.set(state="idle", error=None,
                    last_update={"from": cur, "to": tag, "ok": True, "at": now_iso(), "error": None})
        log(f"updated to {tag}")
        self.gateway_sync()
        cmd, env = self.p.compose()
        pr = run(["sh", os.path.join(self.p.wd, "prune.sh")], check=False,
                 env=dict(env, COMPOSE=shlex.join(cmd)), timeout=1800)
        log("prune:", (pr.stdout or pr.stderr).strip().splitlines()[-1:] or "")
        self.replace_self()

    def roll_back(self, prev):
        """the previous release files, tag and Opus pin back, the node up again (also after an interrupted update);
        pending.json stays until the node is up, so the loop tries again (recover_interrupted)"""
        for n in RELEASE_FILES:
            if os.path.exists(os.path.join(prev, n)):
                shutil.copy2(os.path.join(prev, n), os.path.join(self.p.wd, n))
        old = read_json(os.path.join(prev, "tag.json"), {}) or {}
        if old.get("tag"):
            self.p.set_tag(old["tag"])
        if (self.p.env_get("OPUS_MODELS_TAG") or None) != (old.get("opus_pin") or None):
            self.p.env_write("OPUS_MODELS_TAG", old.get("opus_pin") or None)
        # .env may name files the node never ran with (a GPU added without an `up`: the old version has no such images
        # here): then the files it did run with
        listed, ran = self.p.files, self.p.ran_files()
        for files in [listed] if listed == ran else [listed, ran]:
            try:
                self.up(files)
                break
            except Exception as exc2:  # noqa: BLE001
                log("rollback up failed with", ", ".join(files) + ":", exc2)
        else:
            self._recover_at = time.monotonic() + 300
            return
        if files != listed:
            self.p.held, self.p.files = listed, files
        self.gateway_sync()
        with contextlib.suppress(OSError):
            os.remove(os.path.join(prev, "pending.json"))

    def recover_interrupted(self):
        """audit #9: an update cut off between changing the files and its health check (restart, power loss, SIGTERM)
        left the new tag in .env while the containers may still be the old ones: roll it back; the next step retries.
        Also a roll back that did not bring the node up: again every 5 min, the steps go on meanwhile"""
        prev = os.path.join(self.cache, "prev")
        pend = read_json(os.path.join(prev, "pending.json"))
        if not pend:
            return False
        change = (pend.get("from"), pend.get("to"))
        if self.p.tag() not in change:  # another version was installed by hand since: nothing to roll back
            log(f"dropped the leftover of the update {change[0]} -> {change[1]}: the node is on {self.p.tag()}")
            os.remove(os.path.join(prev, "pending.json"))
            return False
        if time.monotonic() < self._recover_at:
            return False
        log(f"the update {change[0]} -> {change[1]} did not end: rolling back")
        self.roll_back(prev)
        last = self.st.d.get("last_update") or {}
        if last.get("ok") is False and (last.get("from"), last.get("to")) == change:
            return True  # told already; the state is the step's
        self.st.set(state="rolled_back", error="interrupted update rolled back",
                    last_update={"from": pend.get("from"), "to": pend.get("to"), "ok": False, "at": now_iso(),
                                 "error": "interrupted"})
        return True

    def gateway_watch(self, now=None):
        """Checked once a minute: a gateway that does not answer /health for GATEWAY_HEAL_S while node-info answers is
        recreated (docker compose up -d --no-deps --force-recreate gateway; same image and settings). Not during an
        update (it recreates containers itself), and not when node-info is unreachable too (then it is this
        container's own network). Returns True when it recreated the gateway."""
        now = time.time() if now is None else now
        if self.st.d.get("state") in ("updating", "checking"):
            self.gw_down = None
            return False

        def alive(url):
            try:
                return http_json(url, timeout=10).get("status") == "ok"
            except Exception:  # noqa: BLE001
                return False

        if alive(f"{GATEWAY}/health"):
            self.gw_down = None
            return False
        if not alive(NODE_INFO):
            return False
        self.gw_down = self.gw_down or now
        if now - self.gw_down < GATEWAY_HEAL_S or now - self.gw_healed < GATEWAY_HEAL_EVERY:
            return False
        cmd, env = self.p.compose()
        r = run(cmd + ["up", "-d", "--no-deps", "--force-recreate", "gateway"], check=False, env=env, timeout=300)
        log(f"gateway did not answer for {now - self.gw_down:.0f} s (node-info did): recreated it",
            "ok" if r.returncode == 0 else f"failed: {(r.stderr or r.stdout).strip()[-300:]}")
        self.gw_healed, self.gw_down = now, None
        return r.returncode == 0

    def gateway_sync(self, only_when_quiet=False):
        """The gateway (Caddy, admin API off) reads its Caddyfile only at start, and through a single-file bind mount
        it keeps seeing the old file after an update replaced it (a new inode): its /gen route was missing for a day
        on a node (2026-11-27). When the file the gateway container sees differs from the node's Caddyfile, restart
        the gateway (~1 s). Returns True when it restarted."""
        ids = run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={self.p.name}",
                   "--filter", "label=com.docker.compose.service=gateway"], check=False).stdout.split()
        try:
            host = open(os.path.join(self.p.wd, "Caddyfile"), encoding="utf-8").read()
        except OSError:
            return False
        if not ids:
            return False
        r = run(["docker", "exec", ids[0], "cat", "/etc/caddy/Caddyfile"], check=False)
        if r.returncode == 0 and hashlib.sha256(r.stdout.encode()).digest() == hashlib.sha256(host.encode()).digest():
            return False
        if only_when_quiet and (busy_streams() or not tts_idle()):
            return False  # viewers on the node: the next check (5 min) does it
        if run(["docker", "restart", ids[0]], check=False).returncode == 0:
            log("gateway restarted: it was running an older Caddyfile")
            return True
        return False

    def replace_self(self):
        """a container cannot recreate itself through compose: a one-shot copy of the new updater image does it,
        with this container's mounts (--volumes-from) and the same compose arguments"""
        cmd, env = self.p.compose()
        new = next((ref for ref in run(cmd + ["config", "--images"], env=env).stdout.split() if "/node-updater:" in ref), None)
        if not new or new == self.p.image:
            return
        self.st.set(pending_self=now_iso())
        log("replacing myself with", new)
        run(["docker", "run", "-d", "--rm", "--pull", "never", "--volumes-from", self.p.container, "--network", "none",
             "-e", "UPDATER_REPLACE=" + json.dumps(cmd), "--entrypoint", "python", new, "updater.py", "replace"])

    # ------------------------------------------------------------ main loop
    def repair(self, cur):
        """the node runs release `cur`, but its Opus-MT models are older than that release's: report it, and in an
        idle window (not paused, mode not off) pull the models image by digest and copy the models"""
        if not ver(cur) or self._repaired == cur or time.monotonic() - self._repair_at < 60:
            return
        self._repair_at = time.monotonic()  # each check starts a short container: at most once a minute
        try:
            # only a manifest verified in this process: one left on disk may come from a failed signature check
            man = self.prepared.get(cur)
            if not man:
                man = self.prepared[cur] = fetch_release(cur, os.path.join(self.cache, cur))
            if not self.opus_needed(man):
                self._repaired = cur
                self.st.set(warnings=[])
                return
            have, want = self.opus_have(), str(man.get("opus_models_tag"))
            self.st.set(warnings=[f"opus models {have} on the node, release {cur} has {want}"])
            if effective_mode(desired()) == "off" or desired().get("paused"):
                return
            quiet = busy_streams() in (0, None) and tts_idle()
            self.idle_since = (self.idle_since or time.time()) if quiet else None
            if self.idle_since is None or time.time() - self.idle_since < WINDOW_S:
                return
            log(f"repair: opus models {have} -> {want}")
            self.opus_pin_fix(man)
            oi = man.get("opus_image")
            if oi:
                run(["docker", "pull", "-q", oi["digest_ref"]], timeout=3600)
                run(["docker", "tag", oi["digest_ref"], oi["ref"]])
            self.opus_install(man)
            cmd, env = self.p.compose()
            run(cmd + ["restart", "translate"], env=env, timeout=300)
            pr = run(["sh", os.path.join(self.p.wd, "prune.sh")], check=False, env=dict(env, COMPOSE=shlex.join(cmd)),
                     timeout=1800)
            log("repair done; prune:", (pr.stdout or pr.stderr).strip().splitlines()[-1:] or "")
            self._repaired = cur
            self.st.set(warnings=[])
        except Exception as exc:  # noqa: BLE001
            log("repair:", exc)

    def step(self):
        d = desired()
        mode = effective_mode(d)
        tag = d.get("version")
        cur = self.p.tag()
        self.st.set(mode=mode, desired=tag)
        if d.get("paused"):
            self.drain_end()
            self.wanted = None
            self.st.set(state="paused")
            self.idle_since = None
            return
        # cur may be "latest" (nodes of the coordinator's old installer): any signed release then pins it
        if not ver(cur):
            self.st.set(warnings=[f"VOXARBOR_NODE_TAG={cur} in .env is not a release version: "
                                  + ("updating to the coordinator's " + tag if ver(tag) else "waiting for the coordinator's version")])
        if not ver(tag) or tag == cur:
            self.drain_end()  # the wish may have gone away while draining
            self.wanted = None
            self.st.set(state="idle", available=None)
            self.repair(cur)
            return
        if ver(cur) and ver(tag) < ver(cur) and not ALLOW_DOWNGRADE:  # e.g. a coordinator that has not caught up yet
            self.st.set(state="idle", available=None, error=f"desired {tag} is older than {cur}: ignored")
            return
        failed_at = (self.st.d.get("failed") or {}).get(tag)
        if failed_at and not (d.get("now") and d.get("received_at", "") > failed_at):
            self.st.set(state="rolled_back")
            return
        self.st.set(available=tag)
        if mode == "off" or (mode == "notify" and not d.get("now")):
            self.drain_end()
            self.wanted = None
            self.st.set(state="available")
            return
        if not self.wanted or self.wanted[0] != tag:
            self.drain_end()  # a drain begun for another version is not this one's
            self.wanted = (tag, time.time())
        if self.p.held:  # a release goes with the files .env names, its images are pulled for them
            self.p.held = None
            self.p.reload_files()
            self.pulled.clear()
        since = self.wanted[1]
        overdue = lambda: time.time() - since >= BUSY_MAX_S
        streams = busy_streams()
        quiet = streams == 0 and tts_idle()
        self.idle_since = (self.idle_since or time.time()) if quiet else None
        in_window = self.idle_since is not None and time.time() - self.idle_since >= WINDOW_S
        if tag not in self.prepared:
            self.st.set(state="downloading")
            self.prepared[tag] = fetch_release(tag, os.path.join(self.cache, tag))
        man = self.prepared[tag]
        # a release whose GPU images need a newer NVIDIA driver (e.g. CUDA 13.2: >= 580) is not installed on a GPU node
        # with an older one: it waits with a clear message instead of starting containers that cannot use the GPU
        need = man.get("gpu_min_driver")
        if need and any(os.path.basename(f) == "compose.gpu.yaml" for f in self.p.files):
            have = driver_version()
            if driver_too_old(have, need):  # "available" as before (the coordinator knows it) + why it waits
                self.st.set(state="available", blocked="gpu_driver",
                            error=f"{tag} needs NVIDIA driver {need} or newer for its GPU images (CUDA 13.2); this node "
                                  f"has {have}: update the driver, the update then goes on by itself")
                return
        if self.st.d.get("blocked"):
            self.st.set(blocked=None, error=None)
        if tag not in self.pulled:
            # downloads do not compete with live work: only while no stream runs (gentle: only in the idle window),
            # unless the update has waited BUSY_MAX_S
            ok_now = overdue() or (in_window if GENTLE else streams == 0)
            if not ok_now:
                self.st.set(state="waiting_window")
                return
            self.st.set(state="downloading")
            if not self.pull(tag, man, lambda: (overdue() or busy_streams() == 0) and not desired().get("paused")):
                self.st.set(state="waiting_window")
                return
            self.pulled.add(tag)
        # drain: ask the coordinator for no new tasks (state "draining" in /capabilities and every ping, the connector
        # refuses new requests), let the running ones finish, then update; after DRAIN_S the update goes anyway
        if self.drain_since is None:
            # a running render first (it may take hours): gen takes no new part (render_drain), viewers are still served
            if gen_busy()[0]:
                self.render_since = self.render_since or time.time()
                if time.time() - self.render_since < GEN_DRAIN_S:
                    self.st.set(state="waiting_window", render_drain=True)
                    return
            self.st.set(render_drain=None)
            self.drain_since = time.time()
            self.st.set(state="draining", draining_since=now_iso(), drain_timeout_s=int(DRAIN_S))
            log(f"draining before the update to {tag} (up to {DRAIN_S:.0f} s)")
            return  # audit #43: "quiet" above is from before the pull; decide in the next step, after the drain is seen
        d = desired()  # fresh, right before the change: the wish or a pause may have changed while draining
        if d.get("paused") or d.get("version") != tag:
            self.drain_end()
            return
        quiet = busy_streams() == 0 and tts_idle()
        waited = time.time() - self.drain_since
        rendering, waiting = gen_busy()  # viewers are not enough: /gen jobs and their files too (#16)
        render_since = self.render_since or self.drain_since
        if rendering and time.time() - render_since < GEN_DRAIN_S:
            # gen did not answer when the drain began and looked idle: back to the render wait, viewers are served
            self.drain_end()
            self.render_since = render_since
            self.st.set(state="waiting_window", render_drain=True)
            return
        if (not quiet or waiting) and waited < DRAIN_S:
            return  # a queue or an unfetched file gets the viewers' drain time
        self.drain_end()
        self.apply(tag, man)

    def drain_end(self):
        self.drain_since = self.render_since = None
        self.st.set(draining_since=None, drain_timeout_s=None, render_drain=None)

    def join_code_cleanup(self):
        """the one-time join code has no use after the connector enrolled: it leaves .env"""
        if not self.p.env_get("NODE_JOIN_CODE"):
            return
        try:
            c = http_json(CONNECTOR, timeout=10)
        except Exception:  # noqa: BLE001
            return
        if c.get("enrolled") and c.get("connected"):
            self.p.env_write("NODE_JOIN_CODE", None)
            log("removed the used NODE_JOIN_CODE from .env")

    _engines_done, _engines_quiet = False, None  # its own quiet window: idle_since belongs to step() and repair()

    def engines_default(self):
        """install.sh copied .env.example's TTS_ENGINES=holos into every node's .env, where it overrides compose's
        default (holos,liltts). Exactly that value is removed, once: after WINDOW_S of quiet tts is recreated with the
        new default and only then the line leaves, so whatever fails is tried again. Any other value, and one written
        later, is the owner's."""
        done = os.path.join(self.cache, "engines-default")
        if self._engines_done or os.path.exists(done):
            self._engines_done = True
            return
        if self.p.env_get("TTS_ENGINES") == "holos":
            d = desired()
            quiet = busy_streams() in (0, None) and tts_idle()  # one look may fall between two phrases of a viewer
            self._engines_quiet = (self._engines_quiet or time.time()) if quiet else None
            if effective_mode(d) == "off" or d.get("paused") or not quiet or time.time() - self._engines_quiet < WINDOW_S:
                return  # a later turn of the loop
            self._engines_quiet = None  # a failure below waits for a fresh window
            cmd, env = self.p.compose(extra_env={"TTS_ENGINES": "holos,liltts"})  # over the .env line, for now
            if "tts" in run(cmd + ["config", "--services"], env=env).stdout.split():
                run(cmd + ["up", "-d", "--no-deps", "--pull", "never", "tts"], env=env, timeout=600)
            self.p.env_write("TTS_ENGINES", None)
            log("removed the installer's TTS_ENGINES=holos from .env: the default is holos,liltts now")
        os.makedirs(self.cache, exist_ok=True)
        open(done, "w").close()
        self.p.own(self.cache)
        self._engines_done = True

    # services removed from the node (owner 2026-11-26: OmniVoice): their containers, data volumes, images, .env words
    RETIRED = {"tts-omnivoice": {"volume": "omnivoice-models", "image": "ghcr.io/voxarbor/node-tts-omnivoice-cuda",
                                 "env": {"COMPOSE_PROFILES": "omnivoice", "TTS_ENGINES": "omnivoice"}}}

    def retired_cleanup(self):
        for svc, r in self.RETIRED.items():
            ids = run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.p.name}",
                       "--filter", f"label=com.docker.compose.service={svc}"], check=False).stdout.split()
            if ids and run(["docker", "rm", "-f", *ids], check=False).returncode == 0:
                log("removed the container of the retired service", svc)
            vol = f"{self.p.name}_{r['volume']}"
            if run(["docker", "volume", "inspect", vol], check=False).returncode == 0 \
                    and run(["docker", "volume", "rm", vol], check=False).returncode == 0:
                log("removed the volume of the retired service", vol)
            imgs = run(["docker", "images", "-q", r["image"]], check=False).stdout.split()
            if imgs and run(["docker", "rmi", "-f", *sorted(set(imgs))], check=False).returncode == 0:
                log("removed the images of the retired service", r["image"])
            for key, word in r["env"].items():
                val = self.p.env_get(key) or ""
                items = [x for x in val.replace(" ", "").split(",") if x]
                if word in items:
                    self.p.env_write(key, ",".join(x for x in items if x != word) or None)
                    log(f"removed {word} from {key} in .env")

    def loop(self):
        log(f"node-updater {VERSION}, project {self.p.name} in {self.p.wd}, mode {ENV_MODE}")
        try:
            self.retired_cleanup()
        except Exception as exc:  # noqa: BLE001
            log("retired cleanup:", exc)
        if self.st.d.get("pending_self") and not os.path.exists(os.path.join(self.cache, "prev", "pending.json")):
            # first start after replacing myself: the previous updater image is free now, prune it too (not before a
            # roll back: .env still names the new release, the images of the previous one would go)
            cmd, env = self.p.compose()
            pr = run(["sh", os.path.join(self.p.wd, "prune.sh")], check=False, env=dict(env, COMPOSE=shlex.join(cmd)),
                     timeout=1800)
            log("prune after self-replacement:", (pr.stdout or pr.stderr).strip().splitlines()[-1:] or "")
            self.st.set(pending_self=None)
        errors, gw_check, gw_watch = 0, 0.0, 0.0
        while True:
            try:
                before = self.p.files
                self.p.reload_files()
                if self.p.files != before:
                    self.pulled.clear()  # another file may bring other images (a GPU added): apply() does not pull
                self.recover_interrupted()
                self.step()
                self.join_code_cleanup()
                self.engines_default()
                if time.time() - gw_watch > 60:
                    gw_watch = time.time()
                    self.gateway_watch()
                if time.time() - gw_check > 300:  # a Caddyfile newer than the running gateway (updated before 0.5.1)
                    gw_check = time.time()
                    self.gateway_sync(only_when_quiet=True)
                errors = 0
            except Exception as exc:  # noqa: BLE001
                errors += 1
                pause = min(900, 60 * 2 ** (errors - 1))  # 1, 2, 4, 8, 15 min
                log(f"error (retry in {pause} s):", exc)
                self.st.set(state="error", error=f"{human(exc)} (повтор через {pause // 60} хв)")
                time.sleep(pause)
            time.sleep(15)


def replace():
    """helper mode (one-shot container of the new image): recreate the updater service, then exit"""
    cmd = json.loads(os.environ["UPDATER_REPLACE"])
    me = json.loads(run(["docker", "inspect", socket.gethostname()]).stdout)[0]
    for m in me.get("Mounts", []):
        src, dst = m.get("Source"), m.get("Destination")
        if m.get("Type") == "bind" and src and dst and src != dst and not os.path.exists(src):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.symlink(dst, src)
    time.sleep(3)
    env = {k: v for k, v in os.environ.items() if k not in ("NODE_MODE", "API_KEY", "UPDATER_MODE")}
    r = run(cmd + ["up", "-d", "--no-deps", "--pull", "never", "updater"], check=False, env=env)
    log("replace:", r.returncode, (r.stderr or r.stdout).strip()[-300:])


if __name__ == "__main__":
    if sys.argv[1:] == ["replace"]:
        replace()
        sys.exit(0)
    os.makedirs(CTL, exist_ok=True)
    os.chown(CTL, 65534, 65534)  # the connector (nobody) writes desired.json / busy.json here
    if ENV_MODE == "off":
        st = Status()
        st.set(mode="off", state="off")
        log("UPDATER_MODE=off: reporting only")
        while True:
            d = desired()
            st.set(desired=d.get("version"))
            time.sleep(30)
    Updater().loop()
