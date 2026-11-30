"""Why is Holos on one node-tts-cuda image slower or different than on another? Runs the same seeded synthesis under
a few torch settings in both images and prints the time and how close each result is to image A's default.

  python3 tools/diag_tts_gpu.py <image A> <image B> [cuda|cpu]

Seeded (torch.manual_seed before every synthesis): the Holos noise is the same in every run, so "SNR vs A default"
measures only the numeric difference (A default vs itself shows the run-to-run floor of the GPU kernels).
Variants: default; tf32_off (matmul and cuDNN in full FP32); benchmark (cudnn.benchmark=True); no_cudnn."""
import json
import os
import subprocess
import sys
import tempfile

A, B = sys.argv[1:3]
DEV = sys.argv[3] if len(sys.argv) > 3 else "cuda"
RUN = r"""
import json, sys, time
sys.path.insert(0, "/app")
import numpy as np, torch, worker
V = sys.argv[1]
if V == "tf32_off":
    torch.backends.cuda.matmul.allow_tf32 = False; torch.backends.cudnn.allow_tf32 = False
elif V == "benchmark":
    torch.backends.cudnn.benchmark = True
elif V == "no_cudnn":
    torch.backends.cudnn.enabled = False
info = {"torch": torch.__version__, "cuda": torch.version.cuda, "cudnn": torch.backends.cudnn.version(),
        "matmul_tf32": torch.backends.cuda.matmul.allow_tf32, "cudnn_tf32": torch.backends.cudnn.allow_tf32,
        "matmul_precision": torch.get_float32_matmul_precision(), "benchmark": torch.backends.cudnn.benchmark,
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None}
for k in ("fp32_precision",):
    for name, obj in (("matmul", getattr(torch.backends.cuda, "matmul", None)), ("cudnn_conv", getattr(torch.backends.cudnn, "conv", None))):
        if obj is not None and hasattr(obj, k):
            info[f"{name}_{k}"] = getattr(obj, k)
T = "Добрий день! Сьогодні ми поговоримо про те, як працює розпізнавання мови і чому моделі іноді помиляються."
times = []
for i in range(6):
    torch.manual_seed(0); np.random.seed(0)
    if DEV == "cuda": torch.cuda.synchronize()
    t0 = time.monotonic(); pcm, _ = worker.synthesize(T, None, 1.0, "multi", 0, False, "holos")
    if DEV == "cuda": torch.cuda.synchronize()
    times.append(time.monotonic() - t0)
    a = np.frombuffer(pcm, dtype=np.float32)
    np.save(f"/out/{V}-{i}.npy", a)
info.update(first_s=times[0], warm_s=sorted(times[1:])[2], samples=len(a))
print(json.dumps(info))
""".replace("DEV", repr(DEV))
work = tempfile.mkdtemp()
gpu = ["--gpus", "all"] if DEV == "cuda" else []
subprocess.run(["docker", "volume", "create", "bench-tts-cache"], capture_output=True)
subprocess.run(["docker", "run", "--rm", "-u", "0", "-v", "bench-tts-cache:/cache", "--entrypoint", "chown", A, "-R",
                "65534:65534", "/cache"], capture_output=True)
res = {}
for name, img in (("A", A), ("B", B)):
    out = os.path.join(work, name)
    os.makedirs(out); os.chmod(out, 0o777)
    for v in ("default", "tf32_off", "benchmark", "no_cudnn"):
        p = subprocess.run(["docker", "run", "--rm", *gpu, "-e", "API_KEY=x", "-e", f"TTS_DEVICE={DEV}", "-e", "TTS_ENGINES=holos",
                            "-e", "HF_HOME=/cache/hf", "-e", "XDG_CACHE_HOME=/tmp/.cache", "-v", "bench-tts-cache:/cache",
                            "-v", f"{out}:/out", "--entrypoint", "python", img, "-c", RUN, v], capture_output=True, text=True)
        if p.returncode:
            print(f"{name} {v}: failed: {p.stderr[-600:]}")
            continue
        res[(name, v)] = json.loads(p.stdout.strip().splitlines()[-1])
first = next(iter(res.values()), {})
for name in ("A", "B"):
    r = res.get((name, "default"), {})
    print(f"{name}: torch {r.get('torch')} cuda {r.get('cuda')} cudnn {r.get('cudnn')} gpu {r.get('gpu')} | defaults: "
          + ", ".join(f"{k}={r[k]}" for k in r if "tf32" in k or "precision" in k or k == "benchmark"))
CMP = r"""
import json, sys, numpy as np
def snr(x, y):
    a, b = np.load(x), np.load(y); n = min(len(a), len(b)); d = a[:n] - b[:n]
    return round(float(10 * np.log10((a[:n] ** 2).sum() / max((d ** 2).sum(), 1e-30))), 1)
ref = "/w/A/default-1.npy"
out = {}
for name in ("A", "B"):
    for v in ("default", "tf32_off", "benchmark", "no_cudnn"):
        try:
            out[f"{name} {v}"] = [snr(ref, f"/w/{name}/{v}-{i}.npy") for i in (2, 5)]
        except OSError:
            pass
print(json.dumps(out))
"""
p = subprocess.run(["docker", "run", "--rm", "-u", "0", "-v", f"{work}:/w:ro", "--entrypoint", "python", A, "-c", CMP],
                   capture_output=True, text=True)
snrs = json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else {}
print(f"{'image variant':22} {'warm s':>7} {'first s':>8}  SNR vs A default (dB, two runs)")
for (name, v), r in res.items():
    print(f"{name + ' ' + v:22} {r['warm_s']:7.2f} {r['first_s']:8.2f}  {snrs.get(f'{name} {v}')}")
