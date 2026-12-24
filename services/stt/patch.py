"""Two changes to the upstream speaches 0.8.3 code; argument: its routers/stt.py.

1. /v1/audio/transcriptions against Whisper loops on music and silence. speaches passes one temperature (0.0) to
faster-whisper, which turns off its fallback: a window whose text fails compression_ratio 2.4 / log_prob -1 is kept as
it is, e.g. "5x4, 5x4, ..." 500 characters a second after a prompt of names. With the list faster-whisper's own default
uses, such a window is decoded again warmer; a request that asks for another temperature keeps it.
condition_on_previous_text=False: a loop does not carry into the next window.

2. faster-whisper's decode_audio (found in this Python) opens nothing but the uploaded file: a DASH manifest or a
playlist sent as audio named other files and URLs, which PyAV then read.

The build fails if the upstream code no longer matches, so a speaches upgrade cannot silently drop a change; a file
already patched is left as it is."""
import importlib.util
import os
import sys


def patch(path, old, new, what):
    src = open(path, encoding="utf-8").read()
    if new in src:
        return
    if src.count(old) != 1:
        sys.exit(f"{path}: the {what} call changed upstream; update services/stt/patch.py")
    open(path, "w", encoding="utf-8").write(src.replace(old, new))


patch(sys.argv[1], """                temperature=temperature,
                vad_filter=effective_vad_filter,
                hotwords=hotwords,
            )""", """                temperature=[temperature, 0.2, 0.4, 0.6, 0.8, 1.0] if temperature == 0 else temperature,
                condition_on_previous_text=False,
                vad_filter=effective_vad_filter,
                hotwords=hotwords,
            )""", "transcribe()")
# container_options, never options=: those also go to the streams, and PyAV then crashes the process on FLV/MPEG-PS
patch(os.path.join(os.path.dirname(importlib.util.find_spec("faster_whisper").origin), "audio.py"),
      'av.open(input_file, mode="r", metadata_errors="ignore")',
      'av.open(input_file, mode="r", metadata_errors="ignore", container_options={\n'
      '        "protocol_whitelist": "file,pipe",\n'
      '        "format_whitelist": "mov,matroska,ogg,wav,w64,mp3,flac,aac,asf,avi,flv,mpegts,mpeg,aiff,caf,amr,ac3,"\n'
      '                            "eac3,dts,au,wv,ape,tta,mpc,mpc8"})', "av.open()")
print("speaches patched: temperature fallback, condition_on_previous_text=False, only the upload is opened")
