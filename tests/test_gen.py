"""/gen Remotion Render end to end: bundles the fixture (tests/remotion-fixture), serves it as the coordinator's media,
runs the gen image and checks info / video parts / concat / audio / errors / cancel / idempotency / cache / busy.
  python3 tests/test_gen.py <gen image>        e.g. ghcr.io/voxarbor/node-gen:<tag> or a local build
Needs docker (and network for npm on the first run) and the host's ffmpeg (psnr). Stdlib only. Leaves nothing running."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import wave

IMAGE = sys.argv[1]
HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "remotion-fixture")
NODE = "node:22.23.5-bookworm-slim"
NET, KEY, PORT = "gentest", "gentest-key", 18780
work = tempfile.mkdtemp(prefix="gen-test-")
os.chmod(work, 0o777)
cache = os.path.join(work, "cache")  # gen's /cache where it must survive a restart: a folder, so no volume to remove
os.makedirs(cache)
os.chmod(cache, 0o777)

MEM_BASE, MEM_THREAD = 1e9, 0.3e9  # server.mjs: the measured process memory of a part, and of each thread


def sh(*cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        raise SystemExit(f"{' '.join(cmd[:4])}… exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}")
    return r.stdout


def docker_rm(*names):
    subprocess.run(["docker", "rm", "-f", *names], capture_output=True)


# 1. the fixture bundle: tar.gz with package.json (the remotion version) and the `remotion bundle` folder
media = os.path.join(work, "media")
os.makedirs(media)
def build_bundle(old=None):
    """the fixture bundle (Remotion of tests/remotion-fixture); old: the same built with another Remotion version"""
    swap = (f" && (for i in 1 2 3; do npm install --no-save --no-audit --no-fund remotion@{old} @remotion/bundler@{old}"
            f" >/tmp/npm.log 2>&1 && exit 0; sleep 10; done; tail -20 /tmp/npm.log; exit 1)"
            f" && node -e \"const f='package.json',p=JSON.parse(require('fs').readFileSync(f));"
            f"p.dependencies.remotion=p.dependencies['@remotion/bundler']='{old}';"
            f"require('fs').writeFileSync(f,JSON.stringify(p))\"") if old else ""
    sh("docker", "run", "--rm", "--cpus", "4", "-v", f"{FIX}:/src:ro", "-v", f"{work}:/out", NODE, "sh", "-c",
       "cp -r /src /tmp/f && cd /tmp/f && (for i in 1 2 3; do npm ci --no-audit --no-fund >/tmp/npm.log 2>&1 && exit 0; "
       "sleep 5; done; tail -20 /tmp/npm.log; exit 1)" + swap + " && mkdir -p public "
       "&& node -e \"const fs=require('fs');const sr=48000,n=sr*4,b=Buffer.alloc(44+n*2);b.write('RIFF',0);"
       "b.writeUInt32LE(36+n*2,4);b.write('WAVEfmt ',8);b.writeUInt32LE(16,16);b.writeUInt16LE(1,20);b.writeUInt16LE(1,22);"
       "b.writeUInt32LE(sr,24);b.writeUInt32LE(sr*2,28);b.writeUInt16LE(2,32);b.writeUInt16LE(16,34);b.write('data',36);"
       "b.writeUInt32LE(n*2,40);for(let i=0;i<n;i++)b.writeInt16LE(Math.round(8000*Math.sin(2*Math.PI*440*i/sr)),44+i*2);"
       "fs.writeFileSync('public/tone.wav',b)\" && node bundle.mjs /tmp/pack/build >/dev/null "
       "&& cp package.json /tmp/pack/ && tar -czf /out/bundle.tgz -C /tmp/pack . && chmod 644 /out/bundle.tgz")
    data = open(os.path.join(work, "bundle.tgz"), "rb").read()
    sha = hashlib.sha256(data).hexdigest()
    os.rename(os.path.join(work, "bundle.tgz"), os.path.join(media, sha))
    print(f"bundle {sha[:12]} {len(data) / 1e6:.1f} MB" + (f" (remotion {old})" if old else ""))
    return sha, data


SHA, raw = build_bundle()
OLD_SHA, old_raw = build_bundle("4.0.545")   # a bundle of the previous Remotion: refused since gen 0.3.0

# 2. a fake coordinator media endpoint and the gen service on one network
subprocess.run(["docker", "network", "create", NET], capture_output=True)
docker_rm("gentest-media", "gentest-gen")
ctl = os.path.join(work, "ctl")
os.makedirs(ctl)
os.chmod(ctl, 0o777)
sh("docker", "run", "-d", "--rm", "--cpus", "1", "--name", "gentest-media", "--network", NET, "-v", f"{media}:/m:ro", "python:3.12.12-slim",
   "python", "-m", "http.server", "8000", "-d", "/m")


def start_gen(*extra, limits=("--cpus", "3", "--memory", "4g")):
    docker_rm("gentest-gen")
    sh("docker", "run", "-d", "--rm", "--name", "gentest-gen", "--network", NET, "-p", f"127.0.0.1:{PORT}:8000",
       *limits, "--cpu-shares", "128", "-e", f"API_KEY={KEY}", "-e", "GEN_MEDIA_URL=http://gentest-media:8000",
       "-e", "TTS_URL=http://nowhere:1", "-v", f"{ctl}:/ctl:ro", *extra, IMAGE)
    for _ in range(60):
        try:
            return json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2))
        except OSError:
            time.sleep(1)
    raise SystemExit(sh("docker", "logs", "gentest-gen"))


LAT = []  # seconds per GET /v1/jobs/{id} while parts render


def call(method, path, body=None):
    t = time.time()
    try:
        return _call(method, path, body)
    finally:
        if method == "GET" and path.startswith("/v1/jobs/"):
            LAT.append(time.time() - t)


def _call(method, path, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", json.dumps(body).encode() if body is not None else None,
                                 {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def health():
    return json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=5))


def job(jid, **settings):
    return {"id": jid, "model": "remotion", "kind": "render", "settings": {"composition": "Fixture", **settings},
            "inputs": [{"role": "bundle", "sha256": SHA, "mime": "application/gzip", "bytes": len(raw)}]}


def wait(jid, timeout=900):
    t = time.time()
    while time.time() - t < timeout:
        st, b = call("GET", f"/v1/jobs/{jid}")
        j = json.loads(b)
        if j["status"] in ("done", "error", "canceled"):
            return j
        time.sleep(1)
    raise AssertionError(f"{jid} timed out: {j}")


def fetch(sha, path):
    st, b = call("GET", f"/v1/files/{sha}")
    assert st == 200, st
    open(path, "wb").write(b)
    assert hashlib.sha256(b).hexdigest() == sha


# the picture every node must give, whichever way it takes the frames; the concat of the coordinator keeps one header
PICTURE = {"pix_fmt": "yuv420p", "color_range": "tv", "color_space": "bt709", "color_transfer": "bt709",
           "color_primaries": "bt709", "sample_aspect_ratio": "1:1"}


def probe(path, pix_fmt="yuv420p"):
    """the picture fields and the hash of the H.264 / H.265 header, by the image's ffprobe"""
    out = sh("docker", "run", "--rm", "--cpus", "1", "--network", "none", "--entrypoint", "sh", "-v", f"{work}:/w:ro",
             IMAGE, "-c", "F=/app/node_modules/@remotion/compositor-linux-x64-gnu; LD_LIBRARY_PATH=$F $F/ffprobe -v error "
             "-select_streams v:0 -show_data_hash md5 -show_entries stream=width,height,extradata_hash,"
             f"{','.join(PICTURE)} -of json /w/{os.path.basename(path)}")
    p = json.loads(out)["streams"][0]
    assert {k: p.get(k) for k in PICTURE} == dict(PICTURE, pix_fmt=pix_fmt), (os.path.basename(path), p)
    assert p["extradata_hash"].startswith("MD5:"), p
    return p


def video(jid, name, **settings):
    assert call("POST", "/v1/jobs", job(jid, **{"part": "video", "crf": 23, **settings}))[0] == 202
    j = wait(jid)
    assert j["status"] == "done", j
    f = os.path.join(work, name)
    fetch(j["outputs"][0]["sha256"], f)
    assert call("DELETE", f"/v1/jobs/{jid}")[0] == 200
    return f


def same_pixels(a, b, least=float("inf")):  # least: dB of PSNR
    r = subprocess.run(["ffmpeg", "-hide_banner", "-threads", "4", "-i", a, "-i", b, "-lavfi", "psnr", "-f", "null", "-"],
                       capture_output=True, text=True)
    db = re.search(r"average:(inf|[0-9.]+)", r.stderr)
    assert r.returncode == 0 and db and float(db[1]) >= least, (os.path.basename(a), os.path.basename(b), r.stderr[-600:])
    return float(db[1])


def given(data):
    """a file of the job's, kept by the coordinator: (sha256, size)"""
    sha = hashlib.sha256(data).hexdigest()
    open(os.path.join(media, sha), "wb").write(data)
    return sha, len(data)


def with_files(jid, files, **settings):
    """a job with files apart from its bundle: {path: (sha256, size)}; its end"""
    body = job(jid, **{"composition": "Given", "crf": 23, **settings})
    body["inputs"] += [{"role": "file", "sha256": sha, "bytes": size, "mime": "application/octet-stream", "path": p}
                       for p, (sha, size) in files.items()]
    st, b = call("POST", "/v1/jobs", body)
    assert st == 202, (st, b)
    return wait(jid)


def output(j, name):
    assert j["status"] == "done", j
    f = os.path.join(work, name)
    fetch(j["outputs"][0]["sha256"], f)
    assert call("DELETE", f"/v1/jobs/{j['id']}")[0] == 200
    return f


def colour(path):
    """the RGB of one pixel of the first frame, rounded: red (254, 0, 0) reads as (255, 0, 0)"""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", "crop=2:2:10:10,format=rgb24", "-frames:v", "1",
                        "-f", "rawvideo", "-"], capture_output=True, check=True)
    return tuple(min(255, (v + 8) // 16 * 16) for v in r.stdout[:3])


RED, BLUE, GREY = (255, 0, 0), (0, 0, 255), (128, 128, 128)


def loudest(path):
    with wave.open(path) as w:
        data = w.readframes(w.getnframes())
    return max(abs(int.from_bytes(data[i:i + 2], "little", signed=True)) for i in range(0, len(data), 2))


def looks_like(draft, full, width, height):
    """PSNR of the draft against the full picture made that size: it is the same picture, not a cut of it"""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-threads", "4", "-i", draft, "-i", full, "-lavfi",
                        f"[1:v]scale={width}:{height}[r];[0:v][r]psnr", "-f", "null", "-"], capture_output=True, text=True)
    db = re.search(r"average:(inf|[0-9.]+)", r.stderr)
    assert r.returncode == 0 and db and float(db[1]) >= 28, (os.path.basename(draft), r.stderr[-600:])


def ctl_write(name, data):  # atomically, as the connector does: gen must never read a half-written file
    with open(os.path.join(ctl, name + ".tmp"), "w") as f:
        json.dump(data, f)
    os.replace(os.path.join(ctl, name + ".tmp"), os.path.join(ctl, name))


def temp():  # the parts' temp folders
    return sh("docker", "exec", "gentest-gen", "sh", "-c", "ls -A /cache/tmp 2>/dev/null || true").split()


def no_temp():
    end = time.time() + 5
    while temp():
        assert time.time() < end, f"left in /cache/tmp: {temp()}"
        time.sleep(0.2)


# the environment of the running render.mjs ([.] keeps this shell itself out)
CHILD_ENV = ("for p in /proc/[0-9]*; do grep -q 'render[.]mjs' $p/cmdline 2>/dev/null && tr '\\0' '\\n' < $p/environ; "
             "done; true")


try:
    h = start_gen()
    assert h["remotion"] == "4.0.547" and h["versions"] == ["4.0.547"], h
    assert h["slots"] == 1 and h["bundles"] == [], h
    assert h["picture"] == "bt709" and h["platform"] == "linux", h
    assert h["inputs"] == ["bundle", "file"], h
    # errors before any work
    st, b = call("POST", "/v1/jobs", job("bad1", foo=1))
    assert st == 422 and b"settings.foo" in b, (st, b)
    st, b = call("POST", "/v1/jobs", job("bad2", crf=99))
    assert st == 422, (st, b)
    st, b = call("POST", "/v1/jobs", job("bad3", remotion_version="4.0.100"))
    assert st == 422 and b"unsupported_remotion_version" in b, (st, b)
    st, b = call("POST", "/v1/jobs", job("bad4", gl="vulkan"))
    assert st == 422, (st, b)
    for n, scale in enumerate((0.2, 1.5, "0.5")):
        st, b = call("POST", "/v1/jobs", job(f"bad5-{n}", scale=scale))
        assert st == 422 and b"settings.scale" in b, (st, b)
    # crf 0: Remotion refuses it for h264 (lossless H.264 does not play everywhere), so it is not taken at all
    for n, settings in enumerate(({"crf": 0}, {"crf": 0, "codec": "h264"})):
        st, b = call("POST", "/v1/jobs", job(f"bad6-{n}", **settings))
        assert st == 422 and b"settings.crf" in b, (st, b)
    # a file's path stays inside the bundle, on Windows too; two files never share one
    bad = ["../x", "public/../../x", "/etc/x", "public\\x", "C:/x", "public//x", "public/nul", "public/con.txt",
           "public/a.", "public/a ", "", None]
    for n, p in enumerate(bad + [["public/a", "public/A"]]):
        body = job(f"bad7-{n}")
        body["inputs"] += [{"role": "file", "sha256": "a" * 64, "path": one} for one in (p if isinstance(p, list) else [p])]
        st, b = call("POST", "/v1/jobs", body)
        assert st == 422 and b"inputs" in b, (p, st, b)
    body = job("bad8")
    body["inputs"] += [{"role": "file", "sha256": "../x", "path": "public/a"}]
    assert call("POST", "/v1/jobs", body)[0] == 422
    print("validation ok")

    # info (fetches and caches the bundle)
    assert call("POST", "/v1/jobs", job("r-1-0-1", part="info"))[0] == 202
    assert call("POST", "/v1/jobs", job("r-1-0-1", part="info"))[0] == 202  # the same id again: the same job
    j = wait("r-1-0-1")
    assert j["status"] == "done", j
    assert j["outputs"][0]["frames_total"] == 120 and j["outputs"][0]["fps"] == 30, j
    assert json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health"))["bundles"] == [SHA]
    print("info ok, bundle cached")

    # retry ids of the coordinator (2026-11-28): render r-<job>-<part>-<try>-a<k>, generation g-<id>-<k>; each is a
    # job of its own (not the earlier attempt's state); the longest allowed id is 100 characters
    long_id = "r-" + "9" * 90 + "-1-1-a12"
    long_id = long_id[:100]
    for jid in ("r-1-0-1-a1", "r-1-0-1-a2", "g-77-1", long_id):
        assert call("POST", "/v1/jobs", job(jid, part="info"))[0] == 202, jid
        j = wait(jid)
        assert j["id"] == jid and j["status"] == "done" and j["outputs"][0]["frames_total"] == 120, j
        st, b = call("DELETE", f"/v1/jobs/{jid}")
        assert st == 200, (jid, st, b)
    st, b = call("POST", "/v1/jobs", job("r-" + "9" * 100, part="info"))
    assert st == 422 and b"id:" in b, (st, b)
    print("retry ids (r-…-a<k>, g-…-<k>, 100 characters) ok")

    # two video parts, then concat -c copy and ffprobe
    for n, fr, conc in ((1, [0, 59], 0), (2, [60, 119], 64)):  # 64 > the container's 3 CPUs: clamped, not an error
        assert call("POST", "/v1/jobs", job(f"r-1-{n}-1", part="video", frames=fr, crf=23, concurrency=conc))[0] == 202
    parts = []
    for n in (1, 2):
        j = wait(f"r-1-{n}-1")
        assert j["status"] == "done", j
        o = j["outputs"][0]
        assert o["frames"] == 60 and o["frames_total"] == 120 and o["mime"] == "video/mp4", o
        f = os.path.join(work, f"p{n}.mp4")
        fetch(o["sha256"], f)
        parts.append(f)
        assert call("DELETE", f"/v1/jobs/r-1-{n}-1")[0] == 200
    heads = [probe(p) for p in parts]
    no_temp()
    open(os.path.join(work, "list.txt"), "w").write("".join(f"file '/w/{os.path.basename(p)}'\n" for p in parts))
    sh("docker", "run", "--rm", "--entrypoint", "sh", "-v", f"{work}:/w", IMAGE, "-c",
       "F=/app/node_modules/@remotion/compositor-linux-x64-gnu; LD_LIBRARY_PATH=$F $F/ffmpeg -v error -y -f concat "
       "-safe 0 -i /w/list.txt -c copy /tmp/all.mp4 && LD_LIBRARY_PATH=$F $F/ffprobe -v error -count_frames "
       "-select_streams v:0 -show_entries stream=nb_read_frames,width,height -of json /tmp/all.mp4 > /w/probe.json")
    pr = json.load(open(os.path.join(work, "probe.json")))["streams"][0]
    assert int(pr["nb_read_frames"]) == 120 and pr["width"] == 320, pr
    print(f"video parts + concat ok (120 frames); GET /v1/jobs/<id> while rendering: max {max(LAT):.2f} s")
    assert max(LAT) < 5, f"status requests blocked during a render: max {max(LAT):.1f} s"

    # the two ways Remotion takes a frame: shared memory (Linux) and screenshots (GEN_SHARED_MEMORY=0, as a Windows
    # node always does) give the same pixels and the same header; an odd size is encoded even, with square pixels
    hevc = video("r-h265-1", "h265.mp4", codec="h265", frames=[0, 29])
    odd = video("r-odd-1", "odd.mp4", composition="Odd", frames=[0, 9])
    clears = [("h264", "yuv420p"), ("h265", "yuv420p"), ("h264", "yuv444p")]
    def clear(k):
        return [video(f"r-clear-{k}-{c}-{f}", f"clear-{k}-{c}-{f}.mp4", composition="Clear", codec=c, pix_fmt=f)
                for c, f in clears]
    seen = clear("shm")
    # a draft (settings.scale): each side of the video the even number nearest to side x scale, square pixels; 0.33 is
    # no whole number of pixels, which Remotion's own scale cannot draw
    full = video("r-full", "full.mp4", frames=[0, 9])
    one = video("r-one", "one.mp4", frames=[0, 9], scale=1)
    assert probe(one)["extradata_hash"] == probe(full)["extradata_hash"], "scale 1 is the full picture"
    same_pixels(full, one)
    DRAFTS = [("Fixture", 0.5, 160, 90), ("Fixture", 0.33, 106, 60), ("Fixture", 0.25, 80, 46), ("Odd", 0.5, 160, 90),
              ("Clear", 0.33, 106, 60)]
    def drafts(k):
        made = []
        for n, (comp, scale, width, height) in enumerate(DRAFTS):
            assert call("POST", "/v1/jobs", job(f"r-d{k}-{n}", composition=comp, scale=scale, frames=[0, 9], crf=23))[0] == 202
            j = wait(f"r-d{k}-{n}")
            assert j["status"] == "done", (comp, scale, j)
            o = j["outputs"][0]
            assert (o["width"], o["height"]) == (width, height), (comp, scale, o)
            f = output(j, f"draft-{k}-{n}.mp4")
            p = probe(f)
            assert (p["width"], p["height"]) == (width, height), (comp, scale, p)
            made.append(f)
        return made
    small = drafts("shm")
    looks_like(small[0], full, 160, 90)
    looks_like(small[1], full, 106, 60)
    looks_like(small[2], full, 80, 46)
    assert call("POST", "/v1/jobs", job("r-di", part="info", scale=0.5))[0] == 202
    j = wait("r-di")
    assert (j["outputs"][0]["width"], j["outputs"][0]["height"]) == (320, 180), j  # the composition's own size
    start_gen("-e", "GEN_SHARED_MEMORY=0")
    for normal, shots in ((parts[0], video("r-s-1", "s1.mp4", frames=[0, 59])),
                          (hevc, video("r-s-2", "s265.mp4", codec="h265", frames=[0, 29])),
                          (odd, video("r-s-3", "sodd.mp4", composition="Odd", frames=[0, 9]))):
        a, b = probe(normal), probe(shots)
        assert a["extradata_hash"] == b["extradata_hash"], (os.path.basename(normal), a, b)
        same_pixels(normal, shots)
        print(f"{os.path.basename(normal)}: {a['width']}x{a['height']} {a['extradata_hash']}, screenshots the same")
    assert (a["width"], a["height"]) == (320, 180), a  # Odd is 321x181
    # a page with no background: screenshots keep its transparency, which must end up on black as in the raw frames
    # (the blend rounds differently by one step, hence not "inf")
    for (codec, pix_fmt), normal, shots in zip(clears, seen, clear("png")):
        assert probe(normal, pix_fmt)["extradata_hash"] == probe(shots, pix_fmt)["extradata_hash"]
        print(f"no background, {codec} {pix_fmt}: {same_pixels(normal, shots, least=60):.1f} dB between the paths")
    for (comp, scale, width, height), normal, shots in zip(DRAFTS, small, drafts("png")):
        assert probe(normal)["extradata_hash"] == probe(shots)["extradata_hash"], (comp, scale)
        db = same_pixels(normal, shots, least=45)
        print(f"draft {comp} x{scale}: {width}x{height}, {db:.1f} dB between the paths")
    assert heads[0]["extradata_hash"] == heads[1]["extradata_hash"], heads  # one header for the concat
    print("exact picture (yuv420p, tv, bt709, SAR 1:1) on both capture paths: h264, h265, odd size ok")
    start_gen()

    # audio of a range and of the whole composition (WAV)
    assert call("POST", "/v1/jobs", job("r-1-a-1", part="audio"))[0] == 202
    j = wait("r-1-a-1")
    assert j["status"] == "done" and j["outputs"][0]["mime"] == "audio/wav", j
    assert abs(j["outputs"][0]["seconds"] - 4.0) < 0.05, j
    assert j["frames_done"] == j["frames"] == 120, j
    # a sound part tells its progress while it runs: render.mjs itself, a job on stdin
    with tarfile.open(os.path.join(media, SHA)) as t:
        t.extractall(os.path.join(work, "unpacked"), filter="data")
    req = {"serveUrl": "/b/build", "composition": "Fixture", "part": "audio", "concurrency": 3, "gl": "swangle",
           "output": "/tmp/a.wav"}
    told = [json.loads(line) for line in sh(
        "docker", "run", "--rm", "-i", "--cpus", "3", "--memory", "4g", "--network", "none", "-v",
        f"{work}/unpacked:/b:ro", "--entrypoint", "node", IMAGE, "render.mjs", input=json.dumps(req)).splitlines()]
    assert told[-1]["type"] == "done" and "progress" in [m["type"] for m in told[:-1]], told
    assert [m for m in told if m["type"] == "progress"][-1]["frames_done"] == 120, told
    print("audio ok, its progress is told")

    # files apart from the bundle: in a serve folder of the part's own, so no other job ever sees them
    red, blue = given(b"#ff0000"), given(b"#0000ff")
    at = "public/given/color.txt"
    assert colour(output(with_files("r-f-red", {at: red}), "red.mp4")) == RED
    assert colour(output(with_files("r-f-blue", {at: blue}), "blue.mp4")) == BLUE
    assert colour(output(with_files("r-f-none", {}), "none.mp4")) == GREY
    os.remove(os.path.join(media, red[0]))  # cached by sha256: not asked for again
    assert colour(output(with_files("r-f-red2", {at: red}), "red2.mp4")) == RED
    no_temp()
    # a file in place of one of the bundle's: that job's alone, the cached bundle is not written
    silence = os.path.join(work, "silence.wav")
    with wave.open(silence, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(48000), w.writeframes(bytes(48000 * 4 * 2))
    mute = given(open(silence, "rb").read())
    quiet = output(with_files("r-f-mute", {"public/tone.wav": mute}, part="audio", composition="Fixture"), "quiet.wav")
    loud = output(with_files("r-f-tone", {}, part="audio", composition="Fixture"), "loud.wav")
    assert loudest(quiet) == 0 and loudest(loud) > 1000, (loudest(quiet), loudest(loud))
    # a missing file ends the part at once, named by its path and sha256
    j = with_files("r-f-gone", {"public/given/gone.png": ("c" * 64, 10)})
    assert j["status"] == "error" and j["error_code"] == "input_unavailable", j
    assert "public/given/gone.png" in j["error"] and "c" * 64 in j["error"], j
    assert j["ended_at"] - j["started_at"] < 6, j
    # 2000 files with long names: a body far over a bundle-only job's
    many = {f"public/many/{'я' * 100}{n}.txt": blue for n in range(1999)}
    assert colour(output(with_files("r-f-many", {**many, at: blue}), "many.mp4")) == BLUE
    no_temp()
    # where the system cannot link (another volume, FAT) the files are copied
    other = os.path.join(work, "other-volume")
    os.makedirs(other)
    os.chmod(other, 0o777)
    start_gen("-v", f"{other}:/cache/files")
    assert colour(output(with_files("r-f-copy", {at: blue}), "copy.mp4")) == BLUE
    assert open(os.path.join(other, blue[0]), "rb").read() == b"#0000ff"
    # one limit for bundles and files (here 1 KB): what the running part uses stays, the rest goes, oldest first
    start_gen("-e", "GEN_CACHE_GB=0.000001")
    green = given(b"#00ff00")
    open(os.path.join(media, red[0]), "wb").write(b"#ff0000")
    assert colour(output(with_files("r-f-e1", {at: red}), "e1.mp4")) == RED
    assert colour(output(with_files("r-f-e2", {at: green, "public/given/other.txt": blue}), "e2.mp4")) == (0, 255, 0)
    kept = sh("docker", "exec", "gentest-gen", "ls", "/cache/files").split()
    assert sorted(kept) == sorted([green[0], blue[0]]), kept
    assert sh("docker", "exec", "gentest-gen", "ls", "/cache/bundles").split() == [SHA]
    start_gen()
    # crf 0 is still h265's
    assert probe(video("r-crf0", "crf0.mp4", codec="h265", crf=0, frames=[0, 4]))["width"] == 320
    print("files apart from the bundle: own serve folder, cache, missing, 2000, copy, eviction ok; crf 0 ok")

    # frames out of range: error with frames_total
    call("POST", "/v1/jobs", job("r-1-x-1", frames=[100, 200]))
    j = wait("r-1-x-1")
    assert j["status"] == "error" and j["error_code"] == "frames_out_of_range" and j["frames_total"] == 120, j
    call("POST", "/v1/jobs", {**job("r-1-y-1"), "settings": {"composition": "Nope"}})
    j = wait("r-1-y-1")
    assert j["status"] == "error" and j["error_code"] == "no_composition", j
    print("render errors ok")

    # cancel a running part
    # (crf 0 is refused by Remotion for h264: such a part fails within a second and nothing running is canceled)
    call("POST", "/v1/jobs", job("r-1-c-1", frames=[0, 119], crf=1, concurrency=1))
    for _ in range(120):
        if json.loads(call("GET", "/v1/jobs/r-1-c-1")[1])["status"] == "running":
            break
        time.sleep(0.5)
    child, end = {}, time.time() + 30
    while not child and time.time() < end:
        out = sh("docker", "exec", "gentest-gen", "sh", "-c", CHILD_ENV)
        child = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    own = child.get("TMPDIR", "")  # the part's own temp folder, on the cache disk; never the node token (Fable #8)
    assert own.startswith("/cache/tmp/") and child.get("TEMP") == own == child.get("TMP"), child
    assert "API_KEY" not in child and temp() == [os.path.basename(own)], (child, temp())
    assert json.loads(call("GET", "/v1/jobs/r-1-c-1")[1])["status"] == "running"
    st, b = call("DELETE", "/v1/jobs/r-1-c-1")
    assert st == 200 and json.loads(b)["status"] == "canceled", (st, b)
    time.sleep(2)
    ps = sh("docker", "exec", "gentest-gen", "sh", "-c", "ps -eo comm | grep -c chrome || true").strip()
    assert ps == "0", f"chrome still running: {ps}"
    no_temp()
    print("cancel ok")

    # busy: viewers on the node -> a new part waits (paused), then runs
    ctl_write("busy.json", {"viewers": 1, "at": time.time()})
    call("POST", "/v1/jobs", job("r-1-b-1", part="info"))
    time.sleep(7)
    j = json.loads(call("GET", "/v1/jobs/r-1-b-1")[1])
    assert j["status"] == "paused" and j["busy_reason"] == "serving viewers", j
    os.remove(os.path.join(ctl, "busy.json"))
    assert wait("r-1-b-1")["status"] == "done"
    print("busy ok")

    # #38 lease: a part nobody asks about for lease_s is canceled (the coordinator gave it to another node);
    # a part without lease_s waits on. #16: health counts results not fetched yet.
    h = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health"))
    assert h.get("lease_s_max") == 86400 and "unfetched" in h, h
    assert call("POST", "/v1/jobs", {**job("r-l-1", part="info"), "lease_s": 30})[0] == 422  # under 60
    ctl_write("busy.json", {"viewers": 1, "at": time.time()})
    assert call("POST", "/v1/jobs", {**job("r-l-1", part="info"), "lease_s": 60})[0] == 202
    assert call("POST", "/v1/jobs", job("r-l-2", part="info"))[0] == 202
    for _ in range(14):        # 70 s: keep the viewer "on" (busy.json older than 30 s counts as unknown)
        ctl_write("busy.json", {"viewers": 1, "at": time.time()})
        time.sleep(5)
    j = json.loads(_call("GET", "/v1/jobs/r-l-1")[1])
    assert j["status"] == "canceled" and j["error_code"] == "lease_expired", j
    j = json.loads(_call("GET", "/v1/jobs/r-l-2")[1])
    assert j["status"] in ("paused", "queued"), j
    os.remove(os.path.join(ctl, "busy.json"))
    assert wait("r-l-2")["status"] == "done"
    print("#38 lease: an unasked part is canceled, one without lease_s waits ok")

    # the 4.0.545 transition is over (gen 0.3.0): its bundles are refused, the fixture's renders with 4.0.547
    body = {**job("r-old-1", frames=[0, 9]), "inputs": [{"role": "bundle", "sha256": OLD_SHA, "bytes": len(old_raw)}]}
    assert call("POST", "/v1/jobs", body)[0] == 202
    j = wait("r-old-1")
    assert j["status"] == "error" and j["error_code"] == "unsupported_remotion_version", j
    st, b = call("POST", "/v1/jobs", job("r-old-2", remotion_version="4.0.545"))
    assert st == 422 and b"unsupported_remotion_version" in b, (st, b)
    assert call("POST", "/v1/jobs", job("r-new-1", frames=[0, 119]))[0] == 202
    j = wait("r-new-1")
    assert j["status"] == "done" and j["remotion"] == "4.0.547" and j["outputs"][0]["frames"] == 120, j
    print(f"Remotion 4.0.547 only: a 4.0.545 bundle is refused, 4.0.547 renders ok "
          f"({120 / (j['ended_at'] - j['started_at']):.1f} fps)")

    # #83: a body arriving in two chunks that split one Ukrainian letter keeps the letter (the composition id comes
    # back in Remotion's "no composition" error)
    import socket
    body = json.dumps({**job("r-utf-1", part="info"), "settings": {"composition": "Фікстура"}}, ensure_ascii=False).encode()
    cut = body.index("Ф".encode()) + 1
    sk = socket.create_connection(("127.0.0.1", PORT))
    sk.sendall(f"POST /v1/jobs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body[:cut])
    time.sleep(0.5)
    sk.sendall(body[cut:])
    assert b" 202 " in sk.recv(4096).split(b"\r\n")[0]
    sk.close()
    j = wait("r-utf-1")
    assert j["error_code"] == "no_composition" and "Фікстура" in j["error"], j
    print("#83 a letter split between chunks stays whole ok")

    # Fable #2: while the node drains, a queued part is handed back (canceled, error_code draining), not kept waiting
    ctl_write("status.json", {"state": "draining"})
    assert call("POST", "/v1/jobs", job("r-dr-1", part="info"))[0] == 202
    j = wait("r-dr-1", timeout=30)
    assert j["status"] == "canceled" and j["error_code"] == "draining", j
    os.remove(os.path.join(ctl, "status.json"))
    print("draining: queued part handed back ok")
    # the updater's step before that: a render runs elsewhere, no new part here while viewers are still served
    ctl_write("status.json", {"state": "waiting_window", "render_drain": True})
    assert call("POST", "/v1/jobs", job("r-dr-2", part="info"))[0] == 202
    j = wait("r-dr-2", timeout=30)
    assert j["status"] == "canceled" and j["error_code"] == "draining", j
    os.remove(os.path.join(ctl, "status.json"))
    print("render_drain: queued part handed back ok")

    # Fable #8: a bundle with a symbolic link (a way out of the bundle for the page) is refused
    lk = tempfile.mkdtemp(dir=work)
    os.symlink("/ctl/status.json", os.path.join(lk, "leak.json"))
    open(os.path.join(lk, "index.html"), "w").write("<html></html>")
    tgz = os.path.join(work, "link.tgz")
    subprocess.run(["tar", "-czf", tgz, "-C", lk, "."], check=True)
    lraw = open(tgz, "rb").read(); lsha = hashlib.sha256(lraw).hexdigest()
    os.rename(tgz, os.path.join(media, lsha))
    body = {**job("r-link-1", part="info"), "inputs": [{"role": "bundle", "sha256": lsha, "bytes": len(lraw)}]}
    assert call("POST", "/v1/jobs", body)[0] == 202
    j = wait("r-link-1")
    assert j["status"] == "error" and j["error_code"] == "input_corrupt" and "symbolic" in j["error"], j
    print("bundle with a symbolic link refused ok")

    # large bundles (~320 MB, three cold downloads from an HTTP/1.0 server that closes the connection): the
    # download must not take gen down (undici's fetch did, 3 of 6 times at 600 MB)
    for k in range(3):
        big = os.path.join(work, "big.tgz")
        pack = os.path.join(work, "pack")
        os.makedirs(pack, exist_ok=True)
        with tarfile.open(os.path.join(media, SHA)) as t:
            t.extractall(pack, filter="data")
        open(os.path.join(pack, "padding.bin"), "wb").write(os.urandom(320 * 1024 * 1024))
        sh("tar", "-cf", big, "-C", pack, ".")
        braw = open(big, "rb").read()
        bsha = hashlib.sha256(braw).hexdigest()
        os.rename(big, os.path.join(media, bsha))
        sh("rm", "-rf", pack)
        body = {**job(f"r-big-{k}", part="info"), "inputs": [{"role": "bundle", "sha256": bsha, "bytes": len(braw)}]}
        assert call("POST", "/v1/jobs", body)[0] == 202
        j = wait(f"r-big-{k}")
        assert j["status"] == "done" and j["fetched_bytes"] == len(braw), j
        assert json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health"))["status"] == "ok"
        os.remove(os.path.join(media, bsha))
    print("large bundles ok (3 x 320 MB)")

    # a job's file where the bundle has a folder, or inside one of its files: its own code and words, nothing lost quietly
    for n, path in enumerate(("public", "public/tone.wav/x.txt")):
        j = with_files(f"r-cl-{n}", {path: given(b"#fff")})
        assert j["status"] == "error" and j["error_code"] == "input_clash" and path in j["error"], j
        assert ("folder" if path == "public" else "file at public/tone.wav") in j["error"], j
    print("a file where the bundle has a folder or a file ok")

    # a part canceled right after it was given does not go on: the slot is free at once, though the media server is slow
    sh("docker", "exec", "-d", "gentest-media", "python", "-c",
       "import http.server as s, time\nclass H(s.BaseHTTPRequestHandler):\n def do_GET(self): time.sleep(60)\n"
       "s.ThreadingHTTPServer(('', 8001), H).serve_forever()")
    start_gen("-e", "GEN_MEDIA_URL=http://gentest-media:8001")
    for k in range(40):
        assert call("POST", "/v1/jobs", job(f"r-x-{k}"))[0] == 202
        time.sleep(k % 10 * 0.0005)  # 0-5 ms into its start
        assert call("DELETE", f"/v1/jobs/r-x-{k}")[0] == 200
        end = time.time() + 2
        while health()["running"]:
            assert time.time() < end, f"the canceled part r-x-{k} goes on"
            time.sleep(0.05)
    print("a part canceled as it starts ok")

    # GEN_PAUSE=1: paused in health, the cache survives a restart
    h = start_gen("-e", "GEN_PAUSE=1")
    assert h["paused"] and h["busy"] and h["bundles"] == [], h  # a new container without the cache volume
    print("GEN_PAUSE ok")

    # audit #22: two parts with the same bytes share one file; deleting the first keeps the second's file
    h = start_gen("-v", f"{cache}:/cache")  # still empty: a clean cache for this part
    for jid in ("r-d-1", "r-d-2"):
        assert call("POST", "/v1/jobs", job(jid, part="audio"))[0] == 202
    o1, o2 = wait("r-d-1")["outputs"][0], wait("r-d-2")["outputs"][0]
    assert o1["sha256"] == o2["sha256"], (o1, o2)
    assert call("DELETE", "/v1/jobs/r-d-1")[0] == 200
    fetch(o2["sha256"], os.path.join(work, "shared.wav"))
    assert call("DELETE", "/v1/jobs/r-d-2")[0] == 200
    assert call("GET", f"/v1/files/{o2['sha256']}")[0] == 404  # gone with the last job
    print("#22 shared output survives the first delete ok")

    # audit #11: too little disk for the output -> disk_full and no partial file; leftovers of a previous run go
    sh("docker", "exec", "gentest-gen", "sh", "-c", f"mkdir -p /cache/bundles/.{'a' * 64}.1.part /cache/bundles/.{'b' * 64}.7.dir /cache/files/.{'c' * 64}.3.part /cache/tmp/old")
    h = start_gen("-v", f"{cache}:/cache", "-e", "GEN_MIN_FREE_GB=100000")
    assert h["bundles"] == [SHA], h  # the cached bundle is kept
    left = sh("docker", "exec", "gentest-gen", "sh", "-c", "ls -A /cache/bundles /cache/out /cache/files 2>/dev/null || true").split()
    assert not [x for x in left if x.endswith((".part", ".dir"))], left
    assert temp() == [], temp()  # a temp folder of a previous run goes too
    call("POST", "/v1/jobs", job("r-f-1", part="video", frames=[0, 29]))
    j = wait("r-f-1")
    assert j["status"] == "error" and j["error_code"] == "disk_full", j
    out = sh("docker", "exec", "gentest-gen", "sh", "-c", "ls -A /cache/out 2>/dev/null || true").split()
    assert not out, out
    print("#11 disk_full before rendering, no partial file, startup cleanup ok")

    # defaults without caps (0.18.6): cores from the machine, concurrency also bounded by RAM; and the compose file
    # gives gen cpu_shares 128 and no cpu / memory limit unless GEN_CPUS / GEN_MEM are set
    h = start_gen(limits=())
    nproc = int(sh("docker", "run", "--rm", "alpine:3.20", "nproc").strip())
    ram = int(sh("docker", "run", "--rm", "alpine:3.20", "sh", "-c", "awk '/MemTotal/ {print $2}' /proc/meminfo")) * 1024
    assert h["cores"] == nproc, (h["cores"], nproc)
    holds = int((ram * 0.9 - MEM_BASE) // MEM_THREAD)  # threads by their measured cost, not one a GB
    assert h["concurrency_default"] == max(1, min(nproc, holds)), (h["concurrency_default"], nproc, ram)
    h = start_gen(limits=("--cpus", "3", "--memory", "4g"))
    assert h["cores"] == 3 and h["concurrency_default"] == 3 and abs(h["memory_gb"] - 4.3) < 0.1, h
    root = os.path.dirname(HERE)
    env = dict(os.environ, NODE_TOKEN="x", COMPOSE_PROFILES="gen")
    for k in ("GEN_CPUS", "GEN_MEM"):
        env.pop(k, None)
    for files in (["compose.yaml"], ["compose.yaml", "compose.gpu.yaml"]):
        cfg = json.loads(sh("docker", "compose", *[a for f in files for a in ("-f", os.path.join(root, f))],
                            "--project-directory", root, "config", "--format", "json", env=env))["services"]["gen"]
        lim = cfg["deploy"]["resources"]["limits"]
        assert cfg["cpu_shares"] == 128 and float(lim.get("cpus", 0)) == 0 and int(lim.get("memory", 0)) == 0, (files, cfg)
    print("defaults: all cores, RAM-bound concurrency, cpu_shares 128, no compose caps ok")

    # memory: threads by what is free beyond the host's reserve, a running part given back before the host runs out,
    # half the threads after a process was killed for memory. The host's and the cgroup's numbers are the test's own
    fake = os.path.join(work, "fake")
    os.makedirs(fake)
    os.chmod(fake, 0o755)

    def put(name, text):
        with open(os.path.join(fake, name + ".tmp"), "w") as f:
            f.write(text)
        os.replace(os.path.join(fake, name + ".tmp"), os.path.join(fake, name))

    def available(gb):
        put("meminfo", f"MemTotal: 65000000 kB\nMemAvailable: {int(gb * 1e9 / 1024)} kB\n")

    def until(jid, *statuses, timeout=120):
        end = time.time() + timeout
        while (j := json.loads(call("GET", f"/v1/jobs/{jid}")[1]))["status"] not in statuses:
            assert time.time() < end, j
            time.sleep(0.5)
        return j

    def threads(jid):
        log = subprocess.run(["docker", "logs", "gentest-gen"], capture_output=True, text=True).stdout
        return int(log.split(f"job {jid} renders with ")[1].split()[0])

    put("memory.max", "max\n")
    put("memory.events", "oom 0\noom_kill 0\n")
    available(4.5)
    fakes = ("-v", f"{fake}:/fake:ro", "-e", "GEN_MEMINFO=/fake/meminfo", "-e", "GEN_CGROUP=/fake")
    h = start_gen(*fakes)
    assert h["busy"] and h["busy_reason"] == "not enough free memory: 4.5 GB", h
    assert call("POST", "/v1/jobs", job("r-m-1", part="info"))[0] == 202
    j = until("r-m-1", "paused", timeout=20)
    assert j["busy_reason"] == "not enough free memory: 4.5 GB", j
    available(4 + (MEM_BASE + 2.5 * MEM_THREAD) / 1e9)  # the reserve, and room for two threads
    assert wait("r-m-1", timeout=60)["status"] == "done"
    assert threads("r-m-1") == 2 < h["concurrency_default"], (threads("r-m-1"), h["concurrency_default"])
    print("memory: no part without room beyond the reserve, fewer threads with little ok")

    # a video among the job's files: its part costs 2.5 GB more, and waits as for a busy machine until there is room
    sha, size = given(b"not really a video")
    body = job("r-m-v", composition="Given")
    body["inputs"] += [{"role": "file", "sha256": sha, "bytes": size, "mime": "video/mp4", "path": "public/clip.mp4"}]
    available(4 + (MEM_BASE + 2.5 * MEM_THREAD) / 1e9)
    assert call("POST", "/v1/jobs", body)[0] == 202
    j = until("r-m-v", "paused", timeout=60)
    assert j["busy_reason"].startswith("not enough free memory") and health()["busy_reason"] == j["busy_reason"], j
    available(30)
    assert wait("r-m-v", timeout=60)["status"] == "done"
    print("memory: a part with a video waits for more room ok")

    # one canceled at any moment of its start, while memory is short, holds nothing: the next part renders
    available(6.5)
    for n in range(20):
        assert call("POST", "/v1/jobs", {**body, "id": f"r-m-c{n}"})[0] == 202
        time.sleep(0.003 * n)
        call("DELETE", f"/v1/jobs/r-m-c{n}")
    assert call("POST", "/v1/jobs", job("r-m-after", part="info"))[0] == 202
    assert wait("r-m-after", timeout=60)["status"] == "done"
    print("memory: a part canceled as it is put back holds nothing ok")

    available(30)
    assert call("POST", "/v1/jobs", job("r-m-2", composition="Slow", concurrency=1))[0] == 202
    until("r-m-2", "running")
    available(1)
    time.sleep(5)  # a dip does not stop it
    available(30)
    time.sleep(2)
    assert until("r-m-2", "running", "canceled", "error", "done")["status"] == "running"
    t = time.time()
    available(1)
    j = wait("r-m-2", timeout=60)
    assert j["status"] == "canceled" and j["error_code"] == "low_memory" and j["error"] == "not enough free memory: 1.0 GB", j
    assert 9 <= time.time() - t < 20, time.time() - t
    time.sleep(2)
    assert sh("docker", "exec", "gentest-gen", "sh", "-c", "ps -eo comm | grep -c chrome || true").strip() == "0"
    no_temp()
    print("memory: the running part given back after 10 s under 1.5 GB ok")

    available(30)
    assert call("POST", "/v1/jobs", job("r-m-3", composition="Slow"))[0] == 202
    until("r-m-3", "running")
    time.sleep(3)
    put("memory.events", "oom 1\noom_kill 1\n")  # and the kill itself
    sh("docker", "exec", "gentest-gen", "sh", "-c",
       "for p in /proc/[0-9]*; do grep -q 'render[.]mjs' $p/cmdline 2>/dev/null && kill -9 ${p#/proc/}; done; true")
    j = wait("r-m-3", timeout=60)
    assert j["status"] == "error" and j["error_code"] == "render_failed" and j["error"].startswith("out of memory"), j
    assert call("POST", "/v1/jobs", job("r-m-4", part="info"))[0] == 202
    assert wait("r-m-4", timeout=60)["status"] == "done"
    assert threads("r-m-4") == max(1, threads("r-m-3") // 2), (threads("r-m-3"), threads("r-m-4"))
    print("memory: a kill for memory is the node's failure, then half the threads ok")

    # under a limit (GEN_MEM) the default follows the measured cost
    put("memory.max", f"{int((MEM_BASE + 2.5 * MEM_THREAD) / 0.9)}\n")
    put("memory.current", "50000000\n")
    h = start_gen(*fakes)
    assert h["concurrency_default"] == 2 and not h["busy"], h
    print("memory: a limit holds as many threads as their cost says ok")
    print("GEN OK")
except BaseException:
    print(subprocess.run(["docker", "logs", "--tail", "40", "gentest-gen"], capture_output=True, text=True).stdout[-4000:])
    raise
finally:
    docker_rm("gentest-gen", "gentest-media")
    subprocess.run(["docker", "network", "rm", NET], capture_output=True)
