"""Runs in a child process: torch and the models live only here, so stopping the process returns all memory.
Text pipeline follows the HF Spaces patriotyk/styletts2-ukrainian and patriotyk/HolosTTS (app.py): sentence split,
stress marks, IPA (ipa_uk), then the acoustic model. Engines: "holos" and "liltts" (both PyTorch; liltts takes the
stressed text itself, not IPA) and "styletts2" (multi/single).
The fireredtts3 worker (init_firered) only verbalizes and talks to a local ComfyUI: no torch, no stress marks."""

import glob
import json
import os
import tempfile
import re
import sys
import time
import functools
import types
from unicodedata import normalize

import lexicon

SAMPLE_RATE = 24000
VOICES_DIR = os.environ.get("VOICES_DIR", "/opt/space/voices")
SINGLE_STYLE = os.environ.get("SINGLE_STYLE", "/opt/space/filatov.pt")
MODEL_REPOS = {
    "multi": "patriotyk/styletts2_ukrainian_multispeaker_hifigan",  # renamed on HF (2026-12; the old name redirects)
    "single": "patriotyk/styletts2_ukrainian_single",
}
HOLOS_DIR = os.environ.get("HOLOS_DIR", "/opt/holos")  # holos.pt, voices.pt, voices.json, voice_encoder.pt
LILTTS_DIR = os.environ.get("LILTTS_DIR", "/opt/liltts")  # liltts.pt, pinned at image build
# Engines on offer: HolosTTS and LilTTS by default; StyleTTS2 is opt-in (its preset voices are named after real
# narrators: check the rights before using them publicly). TTS_ENGINES="holos,liltts,styletts2" enables all three.
# FireRedTTS3 (VoxArbor Desktop plugin comfyui-fireredtts3): synthesis by a local ComfyUI running the custom nodes
# Saganaki22/FireRedTTS3-ComfyUI; it exists only with FIRERED_COMFY_URL (Desktop sets it and adds it to TTS_ENGINES).
FIRERED_URL = os.environ.get("FIRERED_COMFY_URL", "").rstrip("/")
_KNOWN = ("holos", "liltts", "styletts2") + (("fireredtts3",) if FIRERED_URL else ())
# LILTTS=off (the owner's opt-out, install.sh --no-liltts) wins over TTS_ENGINES: nothing takes its place, a node that
# had liltts alone has no engine
_wanted = tuple(e for e in os.environ.get("TTS_ENGINES", "holos,liltts").replace(" ", "").split(",") if e in _KNOWN)
ENGINES = tuple(e for e in _wanted or ("holos",) if e != "liltts" or os.environ.get("LILTTS", "").lower() != "off")
DEFAULT_ENGINE = os.environ.get("TTS_DEFAULT_ENGINE", "holos")
if ENGINES and DEFAULT_ENGINE not in ENGINES:
    DEFAULT_ENGINE = ENGINES[0]
# Favorite voices per engine, in order (the first is the default): "alias=Voice;alias=Voice;...".
# voice="male"/"male2"/"female"/... picks them; omitted = "male".
def _favorites(env: str, default: str) -> dict[str, str]:
    pairs = (item.split("=", 1) for item in os.environ.get(env, default).split(";") if "=" in item)
    return {k.strip().lower(): v.strip() for k, v in pairs}


ALIASES = {
    "styletts2": _favorites("TTS_VOICES_STYLETTS2", "male=Денис Денисенко;male2=Матвій Ніколаєв;female=Марина Панас"),
    "holos": _favorites("TTS_VOICES_HOLOS", "male=Speaker_1;male2=Speaker_36;male3=Speaker_56;female=Speaker_12;female2=Speaker_30"),
    "liltts": _favorites("TTS_VOICES_LILTTS", "male=Boyd;female=Siren"),
    "fireredtts3": {},  # no preset voices: the base model only clones a recording (custom voices)
}
LILTTS_VOICES = ("Boyd", "Siren")  # voice_names of the pinned checkpoint
_STYLES = {"excited": "захват", "angry": "злість", "happy": "радість", "annoyed": "роздратування", "sad": "сум",
           "surprised": "подив", "thoughtful": "задума", "curious": "цікавість", "whispers": "шепіт",
           "shouting": "крик", "sarcastic": "сарказм", "laughing": "сміх"}  # style_names of the checkpoint: titles
# "settings" of model liltts (speed is the request's own)
LILTTS_SETTINGS = {"type": "object", "additionalProperties": False, "properties": {
    "style": {"type": "string", "enum": list(_STYLES), "x-titles": _STYLES, "title": "Емоція", "x-audio": True,
              "description": "how the phrase is said; omitted: neutral"},
    "style_strength": {"type": "number", "minimum": 0.5, "maximum": 1.5, "default": 1.0, "title": "Сила емоції",
                       "x-audio": True, "description": "1: as in the recordings; less is calmer, more is stronger"}}}
# What /v1/audio/speech "settings" takes for model fireredtts3 (JSON Schema, published in /capabilities models): the
# generation inputs of the node FireRedTTS3VoiceClone (same ranges and defaults) plus speed. "x-voices": "ref": its
# voices are made from a recording and its text (PUT /v1/voices/custom with ref_audio, ref_text).
FIRERED_SETTINGS = {"type": "object", "additionalProperties": False, "x-voices": "ref", "properties": {
    "n_timesteps": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10, "title": "Кроки", "x-audio": True,
                    "description": "flow-matching steps per audio patch: more is slower, rarely better"},
    "inference_cfg": {"type": "number", "minimum": 0, "maximum": 4, "default": 2.0, "title": "Точність до голосу",
                      "x-audio": True, "description": "classifier-free guidance of the flow head; 0 turns it off"},
    "stop_threshold": {"type": "number", "minimum": 0.05, "maximum": 0.95, "default": 0.5, "title": "Поріг кінця",
                       "x-audio": True, "description": "stop-token probability that ends a sentence; higher allows "
                                                       "longer audio"},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647, "default": 42, "title": "Зерно (0 — випадкове)",
             "x-audio": True, "description": "0: random; the same seed gives the same audio"},
    "speed": {"type": "number", "minimum": 0.5, "maximum": 1.5, "default": 1.0, "title": "Швидкість", "x-audio": True,
              "description": "tempo (time-stretch after synthesis), times the request's speed"}}}
FIRERED_GEN_KEYS = ("n_timesteps", "inference_cfg", "stop_threshold", "seed")  # what FireRedTTS3VoiceClone takes
# FireRedTTS3LoadModel: the bf16 weights the plugin installs under ComfyUI/models/fireredtts3/drbaph_FireRedTTS3-bf16,
# base variant (cloning with a language tag; instruct clones only Chinese/English); never downloads by itself
FIRERED_LOADER = {"repo": "FireRedTTS3-bf16", "variant": "fireredtts3_base", "dtype": "auto", "device": "auto",
                  "attention": "sdpa", "download_if_missing": False}
FIRERED_TIMEOUT = 1800  # s for one prompt: the first one loads ~7 GB of weights; ComfyUI may be busy with others
FIRERED_RETRY_S = 20  # s a restarting ComfyUI may not answer before a call is 503
FIRERED_QUEUE_CHECK_S = 2  # how often a prompt with no history yet is looked up in ComfyUI's queue
STRESS = os.environ.get("TTS_STRESS", "accentuk")  # accentuk | word-stress
ACCENTUK_MODE = os.environ.get("ACCENTUK_MODE", "light")  # light (CT2 INT8) | full (FP32 + spaCy TRF)
VERBALIZER = os.environ.get("TTS_VERBALIZER", "accentuk")  # accentuk (span model) | m2m100 (seq2seq, slower)
ACUTE = "\u0301"
PAUSE_CHARS = "[\ue00a-\ue1f4]"  # explicit pauses, see speech.PAUSE_RE (10 ms steps from U+E000)
LONG = "\u02d0"  # IPA length mark: "++" in text = stressed and lengthened vowel (за++мок -> ˈzaːmɔk)
_holos_model = None
_accentuk = None
_frontend = None
_models: dict = {}
_styles: dict = {}
_stressify = None
_verbalizer = None
NEEDS_VERBALIZING = re.compile(r"\d|\b[A-ZА-ЯІЇЄҐ]{2,}\b|\b[IVX]\b|[№%$€₴]")  # single Latin I/V/X: Roman numeral


_ABC = "абвгґдеєжзиіїйклмнопрстуфхцчшщьюя"


def _uk_sorted(names) -> list[str]:
    return sorted(names, key=lambda n: [_ABC.find(c) if c in _ABC else 100 + ord(c) for c in n.lower()])


@functools.cache
def _holos_voice_names() -> tuple[str, ...]:
    names = json.load(open(os.path.join(HOLOS_DIR, "voices.json")))  # written at image build from voices.pt
    return tuple(sorted(names, key=lambda n: (not n.startswith("Speaker_"), int(n[8:]) if n[8:].isdigit() else 0, n)))


def voice_names(engine: str = "styletts2") -> list[str]:
    """Preset voices, read from files only (no ML imports: the API process calls this)."""
    if engine == "fireredtts3":
        return []
    if engine == "holos":
        return list(_holos_voice_names())
    if engine == "liltts":
        return list(LILTTS_VOICES)
    return _uk_sorted(os.path.basename(p)[:-3] for p in glob.glob(os.path.join(VOICES_DIR, "*.pt")))


# Custom voices (zero-shot, from a reference recording): one JSON file per voice {id, model, name, gender, sha256,
# consent_ref, created} plus a Holos vector[256], or for fireredtts3 ref_text and the recording <id>.wav next to it;
# installed by the coordinator with PUT /v1/voices/custom/{id}. Requests use "custom:<id>".
CUSTOM_DIR = os.environ.get("TTS_CUSTOM_VOICES", "/cache/custom-voices")


def custom_voices() -> dict[str, dict]:
    """{id: voice record}, read from files only (no ML imports: the API process calls this)."""
    out = {}
    for p in sorted(glob.glob(os.path.join(CUSTOM_DIR, "*.json"))):
        try:
            v = json.load(open(p, encoding="utf-8"))
            out[v["id"]] = v
        except (OSError, ValueError, KeyError):
            continue
    return out


def custom_vector(voice_id: str) -> list[float]:
    try:
        return json.load(open(os.path.join(CUSTOM_DIR, f"{voice_id}.json"), encoding="utf-8"))["vector"]
    except (OSError, KeyError):
        raise ValueError(f"unknown custom voice {voice_id!r}; see GET /v1/voices") from None


def custom_model(voice_id: str) -> str | None:
    """the model a custom voice belongs to ("holos": a vector, "fireredtts3": a recording); None if there is none"""
    try:
        return json.load(open(os.path.join(CUSTOM_DIR, f"{voice_id}.json"), encoding="utf-8")).get("model", "holos")
    except (OSError, ValueError):
        return None


def resolve_voice(engine: str, voice: str | None) -> str:
    """None/"male"/"male2"/"female"/... -> the engine's favorites; "custom:<id>" (Holos); else a preset name."""
    voice = (voice or "male").strip()
    if voice.startswith("custom:") and engine == "liltts":
        raise ValueError("model liltts takes no custom voices: voice Boyd (male) or Siren (female)")
    if voice.startswith("custom:"):
        owner = custom_model(voice[7:])
        if owner is None:
            raise ValueError(f"unknown custom voice {voice[7:]!r}; see GET /v1/voices")
        if owner != engine:
            raise ValueError(f"custom voice {voice[7:]!r} belongs to model {owner}: use model {owner}")
        return voice
    names = voice_names(engine)
    if not names:
        raise ValueError(f"model {engine} has only custom voices: voice custom:<id>; see GET /v1/voices")
    voice = ALIASES.get(engine, {}).get(voice.lower()) or voice
    if voice not in names:
        raise ValueError(f"unknown {engine} voice {voice!r}; see GET /v1/voices")
    return voice


def _cached_first(load):
    """Load from the local HF cache without network calls; go online only if something is missing.
    (Online loads re-validate every file and can hang on the HF CDN even when everything is cached.)"""
    from huggingface_hub import constants

    constants.HF_HUB_OFFLINE = True
    try:
        return load()
    except Exception:
        constants.HF_HUB_OFFLINE = False
        return load()
    finally:
        constants.HF_HUB_OFFLINE = False


CANCEL_DIR = os.path.join(tempfile.gettempdir(), "tts-cancel")  # the API process drops a file named after a call's token when its client is gone
_call_token: str | None = None


class Cancelled(Exception):
    """The client of this call went away: stop instead of finishing work nobody will receive."""


def call(token: str, fn, *args):
    """Run fn(*args) in the worker as the call `token`; synthesize() checks cancelled() between sentence parts."""
    global _call_token
    _call_token = token
    try:
        if cancelled():
            raise Cancelled(token)
        return fn(*args)
    finally:
        _call_token = None
        try:
            os.remove(os.path.join(CANCEL_DIR, token))
        except OSError:
            pass


def cancelled() -> bool:
    return bool(_call_token) and os.path.exists(os.path.join(CANCEL_DIR, _call_token))


DEVICE_FILE = os.path.join(tempfile.gettempdir(), "tts-device")  # the device the worker really uses, read by /health (the API process stays torch-free)


def device() -> str:
    """TTS_DEVICE=cuda (GPU image + compose.gpu.yaml) when torch sees a GPU, else cpu."""
    import torch

    return "cuda" if os.environ.get("TTS_DEVICE", "cpu") == "cuda" and torch.cuda.is_available() else "cpu"


_light = False  # the fireredtts3 worker: it verbalizes and waits for ComfyUI


def init_firered() -> None:
    """Start of the fireredtts3 worker. torch stays out of it (ctranslate2 and transformers import it when they find
    it, ~1 GB with the stress models, which this worker does not need either: see _verbalize_accentuk)."""
    global _light
    _light = True
    sys.modules["torch"] = None


def init() -> None:
    import torch

    torch.set_num_threads((lambda n: max(1, n // 2) if os.environ.get("NODE_MODE") == "gentle" else n)(int(os.environ.get("TORCH_THREADS", "4"))))  # NODE_MODE=gentle: half
    try:
        with open(DEVICE_FILE, "w") as f:
            f.write(device())
    except OSError:
        pass


STANZA_WANTED = os.path.join(tempfile.gettempdir(), "tts-stanza-wanted")  # the worker misses stanza's models: the API process downloads them and removes this


def _stress():
    """word -> word with its stress: the word-stress fork, or _plain_stress while its stanza models are not here
    (their ~190 MB inside a phrase held every other phrase)"""
    global _stressify
    if _stressify is None and not os.path.exists(STANZA_WANTED):
        _stressify = _load_stressifier()
        if _stressify is None:
            try:
                open(STANZA_WANTED, "w").close()
            except OSError:  # a full disk: no reason to fail the phrase
                pass
    return _stressify or _plain_stress


def fetch_stanza() -> None:
    """In a process of its own (app.fetch_stanza): the worker stops when idle, and a cut file starts from zero."""
    import stanza

    stanza.download("uk", processors="tokenize,pos,mwt", logging_level="WARN")


def _load_stressifier():
    """The Stressifier from what is on the disk, None when something is missing (it would download it)."""
    from huggingface_hub import constants
    from stanza.resources.common import DEFAULT_MODEL_DIR  # STANZA_RESOURCES_DIR
    from ukrainian_word_stress import Stressifier

    if not (os.path.isfile(os.path.join(DEFAULT_MODEL_DIR, "resources.json"))
            and os.path.isdir(os.path.join(DEFAULT_MODEL_DIR, "uk", "pos"))):
        return None
    constants.HF_HUB_OFFLINE = True  # a download cut midway leaves some of the models
    try:
        return Stressifier()
    except Exception as exc:
        print(f"stanza models not loaded: {exc!r}"[:300], flush=True)
        return None
    finally:
        constants.HF_HUB_OFFLINE = False


@functools.cache
def _stress_dict():
    from importlib.resources import files

    import marisa_trie

    trie = marisa_trie.BytesTrie()
    trie.load(str(files("ukrainian_word_stress") / "data" / "stress.trie"))
    return trie


def _plain_stress(t: str) -> str:
    """What Stressifier does without stanza: its dictionary, then its neural accentor. Only a word with several
    possible stresses is not told apart by its part of speech."""
    import ukrainian_accentor
    from ukrainian_word_stress.stressify_ import find_accent_positions

    def one(m):
        w = m.group(0)
        if ACUTE in w or not _VOWELS & set(w):
            return w
        at = find_accent_positions(_stress_dict(), {"text": w})
        for i in sorted(at, reverse=True):
            w = w[:i] + ACUTE + w[i:]
        return w if at else ukrainian_accentor.process(w, mode="stress")
    return _WORD.sub(one, t)


def _accent_uk(text: str) -> str:
    global _accentuk
    if _accentuk is None:
        from accentuk import Accentor

        _accentuk = Accentor(mode=ACCENTUK_MODE)
    return _accentuk.stress(text).text


_WORD = re.compile(r"[\w'\u0301]+")
_VOWELS = set("аеєиіїоуюяАЕЄИІЇОУЮЯ")


def _keep_user_stress(src: str, out: str) -> str:
    """Words the user marked with "+" keep the user's stress, whatever the stressifier chose."""
    bare = lambda w: w.replace(ACUTE, "").replace(LONG, "").lower()
    words = _WORD.findall(src)
    if not any(ACUTE in w for w in words):
        return out
    if len(_WORD.findall(out)) == len(words):  # by position: one word marked twice differently keeps both marks
        it = iter(words)

        def pos(m):
            w = next(it)
            return w if ACUTE in w and bare(w) == bare(m.group(0)) else m.group(0)
        return _WORD.sub(pos, out)
    marked = {bare(w): w for w in words if ACUTE in w}  # the stressifier changed the words: match by spelling
    return _WORD.sub(lambda m: marked.get(bare(m.group(0)), m.group(0)), out)


_NOT_ON_VOWEL = re.compile(f"(?<![аеєиіїоуюяАЕЄИІЇОУЮЯ]){ACUTE}")  # accentuk sometimes stresses й ("й́ти")


def stress(t: str) -> str:
    """Put U+0301 after the stressed vowel of every word; user marks ("+" already turned into U+0301) win."""
    if STRESS == "accentuk":
        out = _NOT_ON_VOWEL.sub("", _keep_user_stress(t, _accent_uk(t.replace(ACUTE, "").replace(LONG, ""))))
        # words the lexicon/models left unmarked: the word-stress fork's neural accentor guesses them
        def guess(m):
            w = m.group(0)
            if ACUTE in w or sum(c in _VOWELS for c in w) < 2:
                return w
            return _stress()(w)
        return _WORD.sub(guess, out)
    return _NOT_ON_VOWEL.sub("", _stress()(t))


def _model(name: str):
    if name not in _models:
        import torch
        from styletts2_inference.models import StyleTTS2

        _models[name] = _cached_first(lambda: StyleTTS2(hf_path=MODEL_REPOS[name], device="cpu"))
        if name == "single":
            _styles["single"] = torch.load(SINGLE_STYLE)
    return _models[name]


def _style(model: str, voice: str | None):
    import torch

    if model == "single":
        return _styles["single"]
    if voice not in _styles:
        path = os.path.join(VOICES_DIR, f"{voice}.pt")
        if not os.path.isfile(path):
            raise ValueError(f"unknown voice: {voice}")
        _styles[voice] = torch.load(path)
    return _styles[voice]


def split_to_parts(text: str, group: bool = True, group_chars: int = 20) -> list[str]:
    """Sentence split from the Spaces: break on .?!: followed by a space; parts up to group_chars are merged."""
    text = re.sub(r"(\w+[^.,!:?\-])\n", r"\1. ", text)
    text = text.replace("\n", " ")
    parts, last = [""], len(text) - 1
    for i, s in enumerate(text):
        parts[-1] += s
        if s in ".?!:" and i < last and text[i + 1] == " ":
            if group and len(parts[-1]) <= group_chars:
                continue
            parts.append("")
    return parts


def _verbalize_m2m100(part: str, download: bool = True) -> str:
    """download=False: only when its 1.9 GB are on the node (OSError otherwise)"""
    global _verbalizer
    if _verbalizer is None:
        import ctranslate2
        from huggingface_hub import snapshot_download
        from transformers import M2M100Tokenizer

        get = _cached_first if download else lambda load: load()
        path = get(lambda: snapshot_download("skypro1111/m2m100-ukr-verbalization-ct2",
                                             allow_patterns=["*.bin", "*.json"], local_files_only=not download))
        tok = get(lambda: M2M100Tokenizer.from_pretrained("skypro1111/m2m100-ukr-verbalization",
                                                          local_files_only=not download))
        tok.src_lang = "uk"
        _verbalizer = (ctranslate2.Translator(path, device="cpu", compute_type="int8"), tok)
    translator, tok = _verbalizer
    source = tok.convert_ids_to_tokens(tok.encode(part))
    res = translator.translate_batch([source], target_prefix=[[tok.lang_code_to_token["uk"]]],
                                     beam_size=1, num_hypotheses=1)
    return tok.decode(tok.convert_tokens_to_ids(res[0].hypotheses[0][1:]))


def _no_stress():
    """An accentuk engine that marks nothing: Frontend then loads only its verbalizer (~150 MB instead of ~1 GB)."""
    from pathlib import Path

    assets = os.environ.get("ACCENTUK_ASSETS") or Path.home() / ".cache" / "accentuk"
    return types.SimpleNamespace(asset_dir=Path(assets), dataset_id=2, model_version="", coverage_manifest_hash="",
                                 close=lambda: None,
                                 stress=lambda t, **_: types.SimpleNamespace(text=t, tokens=[], warnings=[]))


def _verbalize_accentuk(part: str) -> str:
    global _frontend
    if _frontend is None:
        from accentuk import Frontend

        _frontend = Frontend(mode=ACCENTUK_MODE, engine=_no_stress() if _light else None)
    return _frontend.prepare(part).text.replace(ACUTE, "")  # stress is placed later, with user marks


_PLUS = re.compile(r"(?<=\d) ?\+ ?(?=\d)|(?<!\S)\+(?!\S)")  # "13 + 14", "13+14": a sum, not a stress mark
_NUMBER = r"\d+(?:[  ]\d{3})*"
_SPOKEN = re.compile(_NUMBER + r"(?:[.,:]\d+)*(?:-[\w'ʼ’]+)?|[\w'ʼ’]+(?:-[\w'ʼ’]+)*")  # "1 000", "20-х": one each


def _plus(t: str) -> str:
    return _PLUS.sub(" плюс ", t).replace("  ", " ")


_DIGITS = "нуль один два три чотири п'ять шість сім вісім дев'ять".split()


def _read_each(pattern: str, read, t: str) -> str:
    """t with every match of pattern read on its own, apart from the letters next to it"""
    def one(m):
        before, after = t[:m.start()][-1:], t[m.end():][:1]
        return " " * before.isalnum() + read(m.group(0)) + " " * after.isalnum()
    return re.sub(pattern, one, t).replace("  ", " ")


def verbalize(text: str) -> str:
    verb = _verbalize_m2m100 if VERBALIZER == "m2m100" else _verbalize_accentuk
    out = []
    for part in split_to_parts(_plus(text), group=False):
        part = part.strip()
        if not part:
            continue
        # Verbalizers also paraphrase words and mangle "+" stress marks, so only sentences with digits or
        # abbreviations go through one, with "+" removed and restored on the same words afterwards.
        if not NEEDS_VERBALIZING.search(part):
            out.append(part)
            continue
        stressed = {w.replace("+", ""): w for w in re.findall(r"[\w'ʼ’+]*\+[\w'ʼ’+]*", part)}
        bare = part.replace("+", "")
        # "90-ті" (speech.english: 90s): the verbalizer only knows "90-х", read "дев'яностих" -> "дев'яності"
        bare = re.sub(r"(?<!\w)(\d+)-ті(?!\w)", lambda m: re.sub(r"их$", "і", verb(f"{m.group(1)}-х").strip(" .")), bare)
        done = verb(bare)
        if len(_SPOKEN.findall(done)) < len(_SPOKEN.findall(bare)):
            # a number swallowed or glued to the next word ("ар 1" -> "ар", "11 ер" -> "одинадцятогоер"):
            # read every number as a plain cardinal instead
            print(f"verbalizer lost a word, numbers as cardinals: {done[:80]!r}", flush=True)
            bare = re.sub(_NUMBER, lambda m: verb(m.group(0)).strip(" ."), bare)
            done = verb(bare)
        if re.search(r"\d", done) and VERBALIZER != "m2m100":
            # digits left over are not spoken at all (IPA drops them): a missing/failed span model must not
            # silence numbers, so fall back to the seq2seq verbalizer for this sentence
            print(f"verbalizer left digits: {done[:80]!r}", flush=True)
            try:
                done = _verbalize_m2m100(bare, download=False)
            except Exception:  # not on this node: every number as a plain cardinal
                done = _read_each(r"\d+", lambda n: verb(n).strip(" ."), done)
            done = _read_each(r"\d", lambda d: _DIGITS[int(d)], done)
        for plain, marked in stressed.items():
            done = re.sub(rf"(?<![\w'ʼ’]){re.escape(plain)}(?![\w'ʼ’])", marked, done)
        out.append(done)
    return " ".join(out)


def _prepare(t: str, use_lexicon: bool = True) -> str:
    from ukrainian_word_stress import StressSymbol

    t = t.strip().replace('"', "")
    t = _plus(t)  # without the verbalizer too: "+" between numbers is not a stress mark
    t = lexicon.apply(t) if use_lexicon else t  # user stress lexicon (whole words, phrases, regex contexts) before automatic stress
    # "++" = stress plus the IPA length mark, which ipa_uk passes through and both engines' vocabularies know:
    # HolosTTS barely lengthens some stressed vowels in running speech (за́мок sounded like замок).
    t = t.replace("++", StressSymbol.CombiningAcuteAccent + LONG).replace("+", StressSymbol.CombiningAcuteAccent)
    t = normalize("NFKC", t)
    # The stress dictionary only knows the ASCII apostrophe: "пʼятсот"/"п’ятсот" were missed and guessed wrong.
    t = re.sub(r"[ʼ’‘`]", "'", t)
    t = re.sub(r"[᠆‐‑‒–—―⁻₋−⸺⸻]", "-", t)
    if t[-1] not in ".?!:-,;…":  # a piece cut by a pause ends with "," (continuation), see synthesize
        t += "."
    t = re.sub(r" - ", ": ", t)
    return stress(t)


def _holos():
    """Returns generate(phonemes, voice, speed) -> float32 numpy audio at 24 kHz."""
    global _holos_model
    if _holos_model is None:
        import numpy as np

        import torch
        from holos.models import HolosTTS

        # PyTorch FP32 only (owner: quality first; the ONNX/INT8 builds were removed from the image in 0.10.2)
        m = HolosTTS(os.path.join(HOLOS_DIR, "holos.pt"), device=device(),
                     voices_path=os.path.join(HOLOS_DIR, "voices.pt"))

        def gen(ps, voice, speed):
            if voice.startswith("custom:"):
                voice = torch.tensor(custom_vector(voice[7:]), dtype=torch.float32)
            with torch.inference_mode():
                return m.generate(ps, voice, speed=speed).squeeze().cpu().numpy().astype(np.float32)
        _holos_model = gen
    return _holos_model


_liltts_model = None


def _liltts():
    """Returns generate(stressed text, voice, speed, settings) -> float32 numpy audio at 24 kHz, empty when the text
    holds nothing liltts can read."""
    global _liltts_model
    if _liltts_model is None:
        import numpy as np
        import torch
        from liltts.checkpoint import load_checkpoint
        from liltts.speak import speak
        from liltts.text import UnreadableText

        m = load_checkpoint(os.path.join(LILTTS_DIR, "liltts.pt"), device=device())

        def gen(text, voice, speed, settings):
            s, nothing = settings or {}, np.zeros(0, dtype=np.float32)
            try:
                with torch.inference_mode():
                    # auto_stress=False: the text carries our stress marks (its own stressifier is another fork)
                    wav, _ = speak(m, text, voice, style=s.get("style"), speed=speed, auto_stress=False,
                                   style_strength=float(s.get("style_strength", 1.0)))
            except UnreadableText:
                return nothing
            except ValueError as exc:  # a word over its limit (a pasted key, a long number): in halves, nothing else lost
                halves = _halves(text)
                if not halves:
                    print(f"liltts: skipped {text!r}: {exc}"[:200], flush=True)
                    return nothing
                return np.concatenate([gen(half, voice, speed, settings) for half in halves])
            return wav.astype(np.float32)
        _liltts_model = gen
    return _liltts_model


# written laughter as liltts knows it (liltts.speak), here also with the stress marks our models put on it
_LAUGHTER = re.compile(r"(?<![\w\u0301])х[ае]?\u0301?(?:-х[ае]?\u0301?)*(?![\w\u0301])", re.I)


def _liltts_text(stressed: str) -> str:
    """The stressed text as liltts takes it: without the "++" length mark, without its mark-up (*word* stress,
    [speed=...]) that a user's text must not reach, laughter without stress marks (it is known by its letters)."""
    text = re.sub(r"[*\[\]]", " ", stressed.replace(LONG, ""))
    text = _LAUGHTER.sub(lambda m: m.group(0).replace(ACUTE, ""), text)
    return re.sub(r" {2,}", " ", text).strip()


def _halves(text: str) -> list[str]:
    """Two shorter pieces: cut at the space nearest the middle, else in the middle of the word; [] for one character."""
    spaces = [i for i in range(1, len(text) - 1) if text[i] == " "]
    at = min(spaces, key=lambda i: abs(i - len(text) // 2)) if spaces else len(text) // 2
    if at and text[at:at + 1] == ACUTE:  # the mark stays with its vowel
        at += 1
    return [p for p in (text[:at].strip(), text[at:].strip()) if p] if 0 < at < len(text) else []


def only_laughter(part: str) -> bool:
    words = [w for w in (x.strip(".,!?…:;—–-\"'«»()") for x in part.split()) if w]
    return bool(words) and all(_LAUGHTER.fullmatch(w) for w in words)


def _join_laughter(parts: list[str]) -> list[str]:
    """liltts never says written laughter on its own: a part that is only laughter goes with the one before it."""
    out: list[str] = []
    for part in parts:
        if out and only_laughter(part):
            out[-1] += " " + part.strip()
        else:
            out.append(part)
    return out


class Unavailable(Exception):
    """a backend service (the local ComfyUI of fireredtts3) does not answer: the API maps it to 503"""


class ComfyError(RuntimeError):
    """ComfyUI refused or failed something of fireredtts3: the API answers 500 with this text"""

    def __init__(self, message: str, code: int = 0, body: str = ""):
        super().__init__(message)
        self.code, self.body = code, body  # of an HTTP error


def _comfy(path: str, body: bytes | None = None, ctype: str = "application/json", timeout: float = 30,
           retry_s: float | None = None) -> bytes:
    """One call to ComfyUI; it restarting or down (refused, reset, timeout) for retry_s (FIRERED_RETRY_S) ->
    Unavailable. retry_s=0: one try, for callers that must answer now."""
    import urllib.error
    import urllib.request

    deadline = time.monotonic() + (FIRERED_RETRY_S if retry_s is None else retry_s)
    while True:
        req = urllib.request.Request(FIRERED_URL + path, body, {"Content-Type": ctype} if body is not None else {},
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as exc:  # as it is it does not even cross the process boundary
            text = exc.read().decode(errors="replace")
            raise ComfyError(f"fireredtts3: ComfyUI {path.split('?')[0]}: HTTP {exc.code}: {text[:300]}",
                             exc.code, text) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            if time.monotonic() >= deadline:
                raise Unavailable(f"fireredtts3: ComfyUI unavailable: {getattr(exc, 'reason', exc)}") from None
            time.sleep(2)


_firered_uploaded: dict[str, int] = {}  # name in ComfyUI's input -> the voice record (mtime) it was sent for


def firered_name(voice_id: str, sha256: str) -> str:
    """The recording's file in ComfyUI's input/voxarbor/."""
    return f"{voice_id}-{sha256[:16]}.wav"


def _comfy_upload(fname: str, wav: bytes, **kw) -> None:
    """POST /upload/image takes any file."""
    import uuid

    b = uuid.uuid4().hex
    body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in (("type", "input"), ("subfolder", "voxarbor"), ("overwrite", "true")))
    body += (f'--{b}\r\nContent-Disposition: form-data; name="image"; filename="{fname}"\r\n'
             f"Content-Type: audio/wav\r\n\r\n").encode() + wav + f"\r\n--{b}--\r\n".encode()
    _comfy("/upload/image", body, f"multipart/form-data; boundary={b}", **kw)


def firered_upload(voice_id: str) -> str:
    """The voice's recording into ComfyUI's input/voxarbor/; its LoadAudio name. Named by the voice's sha256 and sent
    once per worker and voice record: a voice installed again is sent again (its file may have been overwritten)."""
    path = os.path.join(CUSTOM_DIR, f"{voice_id}.json")
    fname = firered_name(voice_id, json.load(open(path, encoding="utf-8"))["sha256"])
    stamp = os.stat(path).st_mtime_ns
    if _firered_uploaded.get(fname) != stamp:
        _comfy_upload(fname, open(os.path.join(CUSTOM_DIR, f"{voice_id}.wav"), "rb").read(), timeout=60)
        _firered_uploaded[fname] = stamp
    return f"voxarbor/{fname}"


def firered_forget(fname: str) -> None:
    """A recording this node no longer has: ComfyUI cannot delete an input file, so silence is written over it (if it
    was ever sent there). Raises when ComfyUI cannot be asked."""
    import io
    import urllib.parse
    import wave

    try:
        _comfy("/view?" + urllib.parse.urlencode({"filename": fname, "subfolder": "voxarbor", "type": "input"}),
               timeout=10, retry_s=0)
    except ComfyError as exc:
        if exc.code == 404:
            return
        raise
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, SAMPLE_RATE, 0, "NONE", ""))
        w.writeframes(bytes(SAMPLE_RATE // 5))  # 0.1 s
    _comfy_upload(fname, buf.getvalue(), timeout=10, retry_s=0)


def firered_workflow(text: str, ref: str, ref_text: str, settings: dict | None) -> dict:
    """ComfyUI API-format prompt: load model -> clone the reference voice (Ukrainian, no text normalization: the
    node verbalizes itself) -> PreviewAudio (a FLAC in ComfyUI's temp folder, cleared when ComfyUI starts)."""
    gen = {k: FIRERED_SETTINGS["properties"][k]["default"] for k in FIRERED_GEN_KEYS}
    gen.update({k: v for k, v in (settings or {}).items() if k in FIRERED_GEN_KEYS})
    return {
        "1": {"class_type": "FireRedTTS3LoadModel", "inputs": dict(FIRERED_LOADER)},
        "2": {"class_type": "LoadAudio", "inputs": {"audio": ref}},
        "3": {"class_type": "FireRedTTS3VoiceClone", "inputs": {
            "firered_model": ["1", 0], "prompt_audio": ["2", 0], "text": text, "prompt_text": ref_text,
            "language": "Ukrainian", **gen, "max_audio_seconds": 64.0, "do_tn": False, "do_split": True,
            "cross_fade_ms": 50.0}},
        "4": {"class_type": "PreviewAudio", "inputs": {"audio": ["3", 0]}},
    }


def _firered_speak(text: str, voice_id: str, settings: dict | None):
    """One text piece through ComfyUI -> float32 mono PCM at 24 kHz. The worker runs one call at a time, so the
    node sends ComfyUI one prompt at a time; a cancelled call interrupts it."""
    import io
    import urllib.parse

    import numpy as np
    import soundfile as sf

    ref_text = json.load(open(os.path.join(CUSTOM_DIR, f"{voice_id}.json"), encoding="utf-8"))["ref_text"]
    for attempt in (0, 1):
        ref = firered_upload(voice_id)
        body = json.dumps({"prompt": firered_workflow(text, ref, ref_text, settings), "client_id": "voxarbor-node"})
        try:
            pid = json.loads(_comfy("/prompt", body.encode()))["prompt_id"]
            break
        except ComfyError as exc:
            if attempt == 0 and exc.code == 400 and ref in exc.body:  # ComfyUI lost the file (another install, cleanup)
                _firered_uploaded.pop(ref.split("/", 1)[1], None)
                continue
            raise
    deadline = time.monotonic() + FIRERED_TIMEOUT
    check_queue = time.monotonic() + FIRERED_QUEUE_CHECK_S
    history = lambda: json.loads(_comfy(f"/history/{pid}")).get(pid)
    while True:
        h = history()
        if h:  # in the history once it finished (done or failed)
            break
        if time.monotonic() > check_queue:
            q = json.loads(_comfy("/queue"))
            if not any(item[1] == pid for item in q.get("queue_running", []) + q.get("queue_pending", [])):
                h = history()  # it may have finished between the two reads
                if h:
                    break
                raise Unavailable("fireredtts3: ComfyUI lost the prompt (restarted?)")
            check_queue = time.monotonic() + FIRERED_QUEUE_CHECK_S
        if cancelled() or time.monotonic() > deadline:
            _comfy("/queue", json.dumps({"delete": [pid]}).encode())  # still waiting: dropped
            _comfy("/interrupt", json.dumps({"prompt_id": pid}).encode())  # running: stopped
            if cancelled():
                raise Cancelled("client gone")
            raise ComfyError(f"fireredtts3: no audio after {FIRERED_TIMEOUT} s")
        time.sleep(0.3)
    st = h.get("status") or {}
    if st.get("status_str") == "error":
        err = next((m[1] for m in st.get("messages", []) if m and m[0] == "execution_error"), {})
        raise ComfyError(f"fireredtts3: {err.get('node_type', 'ComfyUI')}: {err.get('exception_message', st)}"[:400])
    out = (h.get("outputs") or {}).get("4", {}).get("audio") or []
    if not out:
        raise ComfyError("fireredtts3: ComfyUI returned no audio")
    f = out[0]
    q = urllib.parse.urlencode({"filename": f["filename"], "subfolder": f.get("subfolder", ""),
                                "type": f.get("type", "temp")})
    audio, sr = sf.read(io.BytesIO(_comfy(f"/view?{q}", timeout=120)), dtype="float32", always_2d=False)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if sr != SAMPLE_RATE:  # ffmpeg: librosa's resampler brings numba and scipy (~200 MB) into this worker
        import speech

        audio = np.frombuffer(speech.from_rate(audio.astype(np.float32).tobytes(), sr), np.float32)
    return np.asarray(audio, dtype=np.float32)


def firered_speed(speed: float, settings: dict | None) -> float:
    """The request's speed times the voice setting: the one atempo pass of a phrase, within 0.5 (atempo's floor) .. 2."""
    return min(2.0, max(0.5, speed * float((settings or {}).get("speed", 1.0))))


def synthesize(text: str, voice: str | None, speed: float, model: str, pause_ms: int,
               do_verbalize: bool, engine: str = "styletts2", use_lexicon: bool = True,
               settings: dict | None = None) -> tuple[bytes, dict]:
    """Returns (float32 mono PCM at 24 kHz as bytes, info)."""
    import numpy as np

    started = time.monotonic()
    firered = engine == "fireredtts3"
    if firered:  # plain text: no stress marks or IPA (numbers are spelled out by the verbalizer)
        voice = resolve_voice("fireredtts3", voice)
        speed = firered_speed(speed, settings)

        def generate(ps):
            wav = _firered_speak(ps, voice[7:], settings)
            if speed != 1.0 and len(wav):  # ffmpeg atempo: librosa's phase vocoder made speech sound echoed
                import speech

                wav = np.frombuffer(speech.time_stretch(wav.astype(np.float32).tobytes(), speed), np.float32)
            return wav
        group = 10 ** 6  # one prompt per piece: the clone node splits sentences itself
    elif engine == "holos":
        holos, voice = _holos(), resolve_voice("holos", voice)
        generate = lambda ps: holos(ps, voice, speed)
        group = 100  # HolosTTS Space merges sentences up to 100 chars
    elif engine == "liltts":
        liltts, voice = _liltts(), resolve_voice("liltts", voice)
        generate = lambda ps: liltts(ps, voice, speed, settings)
        group = 100
    else:
        import torch

        tts = _model(model)
        voice = None if model == "single" else resolve_voice("styletts2", voice)
        style = _style(model, voice)

        def generate(ps):
            with torch.no_grad():
                return tts(tts.tokenizer.encode(ps), speed=speed, s_prev=style).cpu().numpy().astype(np.float32)
        group = 20
    pause = np.zeros(int(SAMPLE_RATE * pause_ms / 1000), dtype=np.float32)
    silence = lambda ms: np.zeros(int(SAMPLE_RATE * ms / 1000), dtype=np.float32)
    chunks, parts, said, explicit = [], [], [], 0
    # explicit pause markup (private characters from speech.normalize) is cut out before the verbalizer sees it
    tokens = re.split(f"({PAUSE_CHARS})", text)
    for n, piece in enumerate(tokens):
        if re.fullmatch(PAUSE_CHARS, piece):
            explicit += (ord(piece) - 0xE000) * 10
            continue
        if not piece.strip(" ,.;:—–-\n"):
            continue
        piece = _before_pause(piece, tokens, n)
        # liltts would spell digits itself, after our stress step: unstressed
        if do_verbalize or (engine == "liltts" and re.search(r"\d", piece)):
            if engine == "liltts":  # "ХА-ХА" would go through the verbalizer as an abbreviation
                piece = _LAUGHTER.sub(lambda m: m.group(0).capitalize() if "-" in m.group(0) and re.search("Х[АЕ]", m.group(0))
                                      else m.group(0), piece)
            piece = verbalize(piece)
        said.append(piece)
        sentences = split_to_parts(piece, group_chars=group)
        for part in _join_laughter(sentences) if engine == "liltts" else sentences:
            if cancelled():
                raise Cancelled("client gone")
            if not part.strip():
                continue
            if firered:
                stressed = ps = re.sub(r"\++", "", part).strip()
            elif engine == "liltts":
                stressed = ps = _liltts_text(_prepare(part, use_lexicon))
            else:
                from ipa_uk import ipa

                stressed = _prepare(part, use_lexicon)
                ps = ipa(stressed)
            if not ps:
                continue
            wav = generate(ps)
            if not len(wav):
                continue
            if explicit:
                chunks.append(silence(explicit))
                explicit = 0
            elif chunks and len(pause):
                chunks.append(pause)
            chunks.append(wav)
            parts.append(stressed)
    if not parts:
        raise ValueError("nothing to synthesize")
    if explicit:
        chunks.append(silence(explicit))
    text = " ".join(said)
    audio = np.concatenate(chunks)
    peak = float(np.abs(audio).max())
    if peak > 0.99:
        audio = audio * (0.99 / peak)
    elapsed = time.monotonic() - started
    duration = len(audio) / SAMPLE_RATE
    return audio.tobytes(), {"text": text, "stressed": parts, "engine": engine, "voice": voice or "single",
                             "duration_s": round(duration, 2), "elapsed_s": round(elapsed, 2),
                             "rtf": round(elapsed / duration, 3)}


def warmup(engine: str = DEFAULT_ENGINE) -> bool:
    """Load the engine and the text models with a tiny phrase (the UI calls it when a page opens)."""
    voice = None
    if engine == "fireredtts3":  # only custom voices: warm up with the first one, if any
        voice = next((f"custom:{k}" for k, v in custom_voices().items() if v.get("model") == engine), None)
        if voice is None:
            return False
    synthesize("Привіт.", voice, 1.0, "multi", 0, True, engine)
    return True


def _before_pause(piece: str, tokens: list[str], n: int) -> str:
    """Text right before an explicit pause without its own punctuation is read as unfinished (comma), not as the
    end of a sentence."""
    piece = piece.rstrip()
    if n + 1 < len(tokens) and re.fullmatch(PAUSE_CHARS, tokens[n + 1]) and piece and piece[-1] not in ".?!:;,…-—":
        piece += ","
    return piece


def prepare(text: str, do_verbalize: bool, use_lexicon: bool = True) -> dict:
    """Show what the model will read: verbalized text and the stressed sentence parts; explicit pauses are shown as
    "{пауза 0.8}" both in the text and as items of their own in "stressed"."""
    shown, stressed = [], []
    tokens = re.split(f"({PAUSE_CHARS})", text)
    for n, piece in enumerate(tokens):
        if re.fullmatch(PAUSE_CHARS, piece):
            mark = "{пауза %s}" % f"{(ord(piece) - 0xE000) / 100:g}"
            shown.append(mark)
            stressed.append(mark)
            continue
        if not piece.strip(" ,.;:—–-\n"):
            continue
        piece = _before_pause(piece, tokens, n)
        if do_verbalize:
            piece = verbalize(piece)
        shown.append(piece.strip())
        stressed += [_prepare(p, use_lexicon) for p in split_to_parts(piece) if p.strip()]
    return {"text": " ".join(shown), "stressed": stressed}


_encoder = None


def encode_voice(wav_path: str) -> dict:
    """Reference recording (24 kHz mono WAV) -> Holos voice vector + quality warnings. Runs in the worker process."""
    global _encoder
    import numpy as np
    import soundfile as sf
    import torch
    from holos.models import VoiceEncoder

    if _encoder is None:
        _encoder = VoiceEncoder(os.path.join(HOLOS_DIR, "voice_encoder.pt"), device=device())
    x, sr = sf.read(wav_path, dtype="float32")
    if x.ndim > 1:
        x = x.mean(1)
    dur = len(x) / sr
    warnings = []
    if dur < 10:
        warnings.append({"code": "short", "detail": f"{dur:.0f} s: 15-30 s of continuous speech gives a closer voice"})
    if dur > 90:
        warnings.append({"code": "long", "detail": "only the first 90 s are used"})
        x = x[: int(90 * sr)]
    peak = float(np.abs(x).max()) if len(x) else 0.0
    clip = float((np.abs(x) > 0.985).mean()) if len(x) else 0.0
    if clip > 0.001:
        warnings.append({"code": "clipping", "detail": f"{clip:.1%} of samples are clipped: record quieter"})
    frame = int(0.03 * sr)
    n = len(x) // frame
    rms_db = 20 * np.log10(np.sqrt((x[: n * frame].reshape(n, frame) ** 2).mean(1)) + 1e-9) if n else np.array([-120.0])
    loud = float(np.percentile(rms_db, 90))
    if loud < -35:
        warnings.append({"code": "quiet", "detail": f"speech level {loud:.0f} dBFS: record louder or closer"})
    snr = float(np.percentile(rms_db, 90) - np.percentile(rms_db, 10))
    if snr < 20:
        warnings.append({"code": "noisy", "detail": f"speech/background ~{snr:.0f} dB: background noise or music"})
    voiced = rms_db > (np.percentile(rms_db, 90) - 25)
    if n and voiced.mean() < 0.4:
        warnings.append({"code": "little_speech", "detail": f"speech in {voiced.mean():.0%} of the recording"})

    def enc(seg):  # the encoder reads files (it resamples and builds the mel itself)
        tmp = wav_path + ".part.wav"
        sf.write(tmp, seg, sr)
        try:
            return _encoder(tmp)
        finally:
            os.remove(tmp)

    with torch.inference_mode():
        vec = enc(x).squeeze().float().cpu()
        speakers = None
        if dur >= 15:  # several speakers: the parts of one recording should give close vectors
            k = 3
            parts = [enc(x[i * len(x) // k:(i + 1) * len(x) // k]).squeeze().float().cpu()[:128] for i in range(k)]
            sims = [float(torch.nn.functional.cosine_similarity(a, b, dim=0)) for i, a in enumerate(parts) for b in parts[i + 1:]]
            speakers = round(min(sims), 3)
            if speakers < SPEAKER_SIM_MIN:
                warnings.append({"code": "several_speakers",
                                 "detail": f"parts of the recording sound like different voices (similarity {speakers})"})
    return {"vector": [round(float(v), 6) for v in vec.tolist()], "duration_s": round(dur, 2),
            "peak": round(peak, 3), "speech_level_db": round(loud, 1), "snr_db": round(snr, 1),
            "part_similarity": speakers, "warnings": warnings}


SPEAKER_SIM_MIN = float(os.environ.get("TTS_SPEAKER_SIM_MIN", "0.80"))  # one voice ~0.98, two voices ~0.40 (2026-11-14)
