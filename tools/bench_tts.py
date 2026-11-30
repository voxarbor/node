"""Compare two node-tts images (e.g. torch 2.11 cu128 vs 2.15 cu132) on the same texts: speed and the audio.

  python3 tools/bench_tts.py <image A> <image B> [cuda|cpu] [rounds]

Each image synthesizes three Ukrainian texts with Holos (warm, best of 3) in its own container, `rounds` times
alternately (default 3), so a load that comes and goes hits both. Prints the warm time per round, the medians and the
audio lengths. Holos samples, so two runs of one image differ too: the SNR line shows A vs A and A vs B side by side
(about the same = no change in the sound)."""
import json
import os
import statistics
import subprocess
import sys
import tempfile

A, B = sys.argv[1:3]
DEV = sys.argv[3] if len(sys.argv) > 3 else "cuda"
ROUNDS = int(sys.argv[4]) if len(sys.argv) > 4 else 3
RUN = r"""
import json, sys, time
sys.path.insert(0, "/app")
import numpy as np, torch, worker
T = ["Добрий день! Сьогодні ми поговоримо про те, як працює розпізнавання мови і чому моделі іноді помиляються.",
     "У 2024 році в Україні було зареєстровано понад три тисячі нових компаній, що займаються штучним інтелектом.",
     "Коли наступного разу підеш до крамниці, купи, будь ласка, хліба, молока й трохи сиру на вечерю."]
res = {"torch": torch.__version__, "warm": [], "len": []}
for i, t in enumerate(T):
    times = []
    for _ in range(3):
        t0 = time.monotonic(); pcm, _ = worker.synthesize(t, None, 1.0, "multi", 0, False, "holos")
        times.append(time.monotonic() - t0)
    a = np.frombuffer(pcm, dtype=np.float32); np.save(f"/out/{i}.npy", a)
    res["warm"].append(min(times[1:])); res["len"].append(len(a))
print(json.dumps(res))
"""
work = tempfile.mkdtemp()
gpu = ["--gpus", "all"] if DEV == "cuda" else []


def run(img, out):
    os.makedirs(out); os.chmod(out, 0o777)
    p = subprocess.run(["docker", "run", "--rm", *gpu, "-e", "API_KEY=x", "-e", f"TTS_DEVICE={DEV}", "-e", "TTS_ENGINES=holos",
                        "-e", "HF_HOME=/cache/hf", "-e", "XDG_CACHE_HOME=/tmp/.cache", "-v", "bench-tts-cache:/cache",
                        "-v", f"{out}:/out", "--entrypoint", "python", img, "-c", RUN], capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"{img}: {p.stderr[-1500:]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


subprocess.run(["docker", "volume", "create", "bench-tts-cache"], capture_output=True)
subprocess.run(["docker", "run", "--rm", "-u", "0", "-v", "bench-tts-cache:/cache", "--entrypoint", "chown", A,
                "-R", "65534:65534", "/cache"], capture_output=True)
res = {"A": [], "B": []}
for k in range(ROUNDS):
    for name, img in (("A", A), ("B", B)):
        r = run(img, os.path.join(work, f"{name}{k}"))
        res[name].append(r)
        print(f"round {k + 1} {name} (torch {r['torch']}): warm {sum(r['warm']):.2f} s", flush=True)
for name in ("A", "B"):
    w = [sum(r["warm"]) for r in res[name]]
    print(f"{name}: median {statistics.median(w):.2f} s, audio samples {res[name][-1]['len']}")
CMP = r"""
import numpy as np, sys
def snr(x, y):
    a, b = np.load(x), np.load(y); n = min(len(a), len(b)); d = a[:n] - b[:n]
    return 10 * np.log10((a[:n] ** 2).sum() / max((d ** 2).sum(), 1e-20))
r = sys.argv[1:]
for i in range(3):
    print(f"text {i}: SNR A vs A {snr(f'/w/A0/{i}.npy', f'/w/A{len(r) and 1}/{i}.npy'):.1f} dB, A vs B {snr(f'/w/A0/{i}.npy', f'/w/B0/{i}.npy'):.1f} dB")
"""
if ROUNDS > 1:
    print(subprocess.run(["docker", "run", "--rm", "-u", "0", "-v", f"{work}:/w:ro", "--entrypoint", "python", A, "-c", CMP, "x"],
                         capture_output=True, text=True).stdout.strip())
