"""STT against Whisper loops (services/stt/patch.py), manual: needs a running STT and a 30 s WAV with music/no speech:
  python3 tests/test_stt_loop.py <stt base url> <wav> "<prompt>" [api key]
With a names prompt Whisper 0.8.3 at one temperature wrote e.g. "3x4, 5x4, 5x4, ..." (compression ratio 16, 500
characters a second); patched, no segment may fail faster-whisper's own compression-ratio check (2.4)."""
import json
import sys
import urllib.request
import uuid

url, wav, prompt = sys.argv[1:4]
key = sys.argv[4] if len(sys.argv) > 4 else "x"
bd = uuid.uuid4().hex
fields = {"model": "deepdml/faster-whisper-large-v3-turbo-ct2", "response_format": "verbose_json", "prompt": prompt}
body = b"".join(f'--{bd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
body += (f'--{bd}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n'
         .encode() + open(wav, "rb").read() + f"\r\n--{bd}--\r\n".encode())
req = urllib.request.Request(f"{url}/v1/audio/transcriptions", body,
                             {"Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={bd}"})
segs = json.load(urllib.request.urlopen(req, timeout=600))["segments"]
bad = [s for s in segs if s["compression_ratio"] > 2.4
       or len(s["text"]) > 30 and len(s["text"]) / max(0.01, s["end"] - s["start"]) > 40]
assert not bad, f"looped segments: {[(round(s['start'], 1), s['text'][:60]) for s in bad]}"
print(f"{len(segs)} segments, none looped")
print("STT LOOP OK")
