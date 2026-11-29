"""Compare two node-diarize-cuda images (e.g. pyannote.audio 4.0.7 vs 4.1.1) on the same audio: speed and agreement.

  python3 tools/bench_pyannote.py <image A> <image B> <audio file> [cuda|cpu]

Runs the node's own worker.diarize (DIARIZE_ENGINE=pyannote) in each image on a 16 kHz mono copy of the audio,
twice (the first loads the model), and prints the time of the second run, the speaker count and how much of the
audio both label alike (after mapping B's speakers to A's by overlap; 100 % = identical diarization)."""
import json
import os
import subprocess
import sys
import tempfile

A, B, AUDIO = sys.argv[1:4]
DEV = sys.argv[4] if len(sys.argv) > 4 else "cuda"
work = tempfile.mkdtemp()
os.chmod(work, 0o777)
subprocess.run(["docker", "run", "--rm", "-v", f"{os.path.abspath(AUDIO)}:/in:ro", "-v", f"{work}:/w", "--entrypoint",
                "ffmpeg", A, "-v", "error", "-i", "/in", "-ac", "1", "-ar", "16000", "-c:a", "pcm_f32le", "/w/a.wav"],
               check=True)
RUN = r"""
import json, time, worker
r = []
for _ in range(2):
    t = time.monotonic(); out = worker.diarize("/w/a.wav", 0.0, None, 0, 0, 0, None); r.append(time.monotonic() - t)
import pyannote.audio, torch
print(json.dumps({"pyannote": pyannote.audio.__version__, "torch": torch.__version__, "load_and_run_s": r[0],
                  "run_s": r[1], "audio_s": out["audio_s"], "turns": [[a, b, str(s)] for a, b, s in
                  [(t["start"], t["end"], t["speaker"]) if isinstance(t, dict) else t for t in out["turns"]]]}))
"""
gpu = ["--gpus", "all"] if DEV == "cuda" else []
res = {}
for name, img in (("A", A), ("B", B)):
    p = subprocess.run(["docker", "run", "--rm", *gpu, "-e", "DIARIZE_ENGINE=pyannote", "-e", f"DIARIZE_DEVICE={DEV}",
                        "-e", "API_KEY=x", "-e", "HOME=/tmp", "-v", f"{work}:/w", "-w", "/app", "--entrypoint", "python",
                        img, "-c", RUN], capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"{name} {img}: {p.stderr[-1500:]}")
    res[name] = json.loads(p.stdout.strip().splitlines()[-1])


def labels(turns, step=0.1, total=0):
    n = int(total / step) + 1
    lab = [None] * n
    for a, b, s in turns:
        for i in range(int(a / step), min(n, int(b / step))):
            lab[i] = s
    return lab


total = res["A"]["audio_s"]
la, lb = labels(res["A"]["turns"], total=total), labels(res["B"]["turns"], total=total)
pairs = {}
for x, y in zip(la, lb):
    if x and y:
        pairs[(x, y)] = pairs.get((x, y), 0) + 1
mapping = {}
for (x, y), _ in sorted(pairs.items(), key=lambda kv: -kv[1]):  # greedy: B speaker -> the A speaker it overlaps most
    if y not in mapping and x not in mapping.values():
        mapping[y] = x
same = sum(1 for x, y in zip(la, lb) if (x or None) == (mapping.get(y) if y else None))
for k in ("A", "B"):
    r = res[k]
    print(f"{k}: pyannote {r['pyannote']}, torch {r['torch']}: {r['run_s']:.1f} s for {r['audio_s']:.0f} s audio "
          f"(first {r['load_and_run_s']:.1f} s), speakers {len({t[2] for t in r['turns']})}, turns {len(r['turns'])}")
print(f"agreement {100 * same / len(la):.1f} % of the audio (0.1 s frames, speech and silence)")
