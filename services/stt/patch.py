"""Patch speaches' /v1/audio/transcriptions call (speaches 0.8.3) against Whisper loops on music and silence.

speaches passes one temperature (0.0) to faster-whisper, which turns off its fallback: a window whose text fails
compression_ratio 2.4 / log_prob -1 is kept as it is, e.g. "5x4, 5x4, ..." 500 characters a second after a prompt
of names. With the list faster-whisper's own default uses, such a window is decoded again warmer; a request that
asks for another temperature keeps it. condition_on_previous_text=False: a loop does not carry into the next window.
The build fails if the upstream code no longer matches, so a speaches upgrade cannot silently drop the change."""
import sys

path = sys.argv[1]
src = open(path, encoding="utf-8").read()
old = """                temperature=temperature,
                vad_filter=effective_vad_filter,
                hotwords=hotwords,
            )"""
new = """                temperature=[temperature, 0.2, 0.4, 0.6, 0.8, 1.0] if temperature == 0 else temperature,
                condition_on_previous_text=False,
                vad_filter=effective_vad_filter,
                hotwords=hotwords,
            )"""
if src.count(old) != 1:
    sys.exit(f"{path}: the transcribe() call changed upstream; update services/stt/patch.py")
open(path, "w", encoding="utf-8").write(src.replace(old, new))
print("speaches patched: temperature fallback, condition_on_previous_text=False")
