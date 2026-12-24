"""services/stt/patch.py: both changes apply, applying again changes nothing, and the patched faster-whisper decoder
opens nothing but the upload (audit 2026-12-24). Needs faster-whisper 1.1.1, av and ffmpeg; in the built image:
  docker run --rm -v $PWD/services/stt:/p:ro -v $PWD/tests/test_stt_patch.py:/t.py:ro \
    ghcr.io/voxarbor/node-stt:<tag> python3 /t.py
or with a venv: python tests/test_stt_patch.py (finds services/stt next to tests/)."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
PATCH = "/p/patch.py" if os.path.isfile("/p/patch.py") else os.path.join(here, "..", "services", "stt", "patch.py")
UPSTREAM = """            segments, info = whisper.transcribe(
                audio,
                temperature=temperature,
                vad_filter=effective_vad_filter,
                hotwords=hotwords,
            )
"""
root = tempfile.mkdtemp()
# a copy of the installed faster-whisper: the patch goes to this one, the installed package stays as it is
shutil.copytree(os.path.dirname(importlib.util.find_spec("faster_whisper").origin),
                os.path.join(root, "faster_whisper"), ignore=shutil.ignore_patterns("__pycache__", "assets"))
AUDIO = os.path.join(root, "faster_whisper", "audio.py")
STT = os.path.join(root, "stt.py")
env = dict(os.environ, PYTHONPATH=root, PYTHONDONTWRITEBYTECODE="1")


def run_patch():
    return subprocess.run([sys.executable, PATCH, STT], env=env, capture_output=True, text=True)


def decode(path):
    """decode_audio of the patched copy on a file object, as speaches calls it; its own process: a crash is a result"""
    code = ("import sys; from faster_whisper import audio; assert audio.__file__ == sys.argv[2], audio.__file__;"
            " print(len(audio.decode_audio(open(sys.argv[1], 'rb'))))")
    return subprocess.run([sys.executable, "-c", code, path, AUDIO], env=env, capture_output=True, text=True)


def make(name):
    path = os.path.join(root, name)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=200:d=6", path], check=True)
    return path


def patch_applies_to_both_files_and_twice():
    open(STT, "w").write(UPSTREAM)
    r = run_patch()
    assert r.returncode == 0, r.stderr
    once = open(STT).read(), open(AUDIO).read()
    assert "condition_on_previous_text=False" in once[0] and "container_options={" in once[1]
    r = run_patch()
    assert r.returncode == 0 and (open(STT).read(), open(AUDIO).read()) == once, r.stderr


def patched_decode_refuses_a_manifest():
    secret = make("secret.m4a")  # the DASH demuxer opens .m4a/.mp4 only
    manifest = os.path.join(root, "upload.wav")
    open(manifest, "w").write(f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S" minBufferTime="PT1S"
 profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period><AdaptationSet mimeType="audio/mp4">
<Representation id="a" bandwidth="64000" codecs="mp4a.40.2"><BaseURL>{secret}</BaseURL></Representation>
</AdaptationSet></Period></MPD>""")
    r = decode(manifest)
    assert r.returncode == 1 and "av.error" in r.stderr, (r.returncode, r.stdout, r.stderr[-400:])


def patched_decode_reads_flv_and_mpg():  # and the ordinary ones
    for name in ("a.flv", "a.mpg", "a.wav", "a.mp3", "a.m4a", "a.webm", "a.ogg", "a.flac"):
        r = decode(make(name))
        assert r.returncode == 0 and int(r.stdout) > 5 * 16000, (name, r.returncode, r.stderr[-400:])


for test in (patch_applies_to_both_files_and_twice, patched_decode_refuses_a_manifest,
             patched_decode_reads_flv_and_mpg):
    test()
    print(test.__name__, "ok")
shutil.rmtree(root)
print("STT PATCH OK")
