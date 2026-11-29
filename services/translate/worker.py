"""Runs in a child process: the models live only here, so stopping the process frees their memory.

Routing: to Ukrainian from a language with an Opus-MT tc-big model (CTranslate2 int8, converted once by
convert_opus.sh into /cache/opus-mt) -> that model (~5x faster than NLLB on this CPU, its 57k vocabulary is cheap to
decode); everything else -> NLLB-200 distilled (CTranslate2 int8, 256k vocabulary, ~40 ms per output token here).
"""

import os
import re
from collections import OrderedDict

NLLB = {  # name -> (HF repo, pinned revision)
    "nllb-600m": ("JustFrederik/nllb-200-distilled-600M-ct2-int8", "302d78f00e6fdb50a1064059df7c392b735e9d05"),
}
OPUS_DIR = "/cache/opus-mt"
OPUS_TO_UK = {  # source ISO -> Opus-MT tc-big pair (target token >>ukr<<)
    "en": "en-zle", "de": "de-zle", "ru": "zle-zle", "be": "zle-zle", "pl": "zlw-zle", "cs": "zlw-zle",
    "sk": "zlw-zle", "fr": "fr-zle", "es": "es-zle", "it": "it-zle", "pt": "pt-zle",
}
# ISO 639-1 -> NLLB (FLORES-200) codes; NLLB codes themselves are accepted too.
LANGS = {
    "uk": "ukr_Cyrl", "en": "eng_Latn", "ru": "rus_Cyrl", "pl": "pol_Latn", "de": "deu_Latn", "fr": "fra_Latn",
    "es": "spa_Latn", "it": "ita_Latn", "pt": "por_Latn", "nl": "nld_Latn", "cs": "ces_Latn", "sk": "slk_Latn",
    "be": "bel_Cyrl", "bg": "bul_Cyrl", "sr": "srp_Cyrl", "hr": "hrv_Latn", "sl": "slv_Latn", "ro": "ron_Latn",
    "hu": "hun_Latn", "lt": "lit_Latn", "lv": "lvs_Latn", "et": "est_Latn", "fi": "fin_Latn", "sv": "swe_Latn",
    "no": "nob_Latn", "nb": "nob_Latn", "da": "dan_Latn", "el": "ell_Grek", "tr": "tur_Latn", "ka": "kat_Geor",
    "hy": "hye_Armn", "kk": "kaz_Cyrl", "az": "azj_Latn", "he": "heb_Hebr", "ar": "arb_Arab", "fa": "pes_Arab",
    "hi": "hin_Deva", "zh": "zho_Hans", "ja": "jpn_Jpan", "ko": "kor_Hang", "vi": "vie_Latn", "id": "ind_Latn",
    "th": "tha_Thai",
}
ISO = {v: k for k, v in LANGS.items()}
MAX_TOKENS = 400
# what /v1/translate "settings" accepts (JSON Schema, published in /capabilities models for opus-mt and nllb-200)
SETTINGS = {"type": "object", "additionalProperties": False, "properties": {
    "beam_size": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2,
                  "description": "beam search width: wider is a little better and slower"},
    "max_length": {"type": "integer", "minimum": 16, "maximum": MAX_TOKENS, "default": MAX_TOKENS,
                   "description": "most tokens of one translated sentence (longer output is cut)"},
    "repetition_penalty": {"type": "number", "minimum": 1.0, "maximum": 1.5, "default": 1.1,
                           "description": "above 1 discourages repeated words"}}}
PH = re.compile(r"\bN\d+\b")  # glossary placeholders in /translate input
MAX_LOADED = int(os.environ.get("TRANSLATE_MAX_MODELS", "3"))
THREADS = (lambda n: max(1, n // 2) if os.environ.get("NODE_MODE") == "gentle" else n)(int(os.environ.get("TRANSLATE_THREADS", "4")))  # NODE_MODE=gentle: half
_models: "OrderedDict[str, tuple]" = OrderedDict()  # name -> (translator, encode, decode), least recently used first


def init() -> None:
    import ctranslate2  # noqa: F401  (imported here so the idle API process stays light)


def _get(name: str):
    if name in _models:
        _models.move_to_end(name)
        return _models[name]
    import ctranslate2

    if name.startswith("opus:"):
        import sentencepiece as spm

        path = f"{OPUS_DIR}/{name[5:]}"
        src, tgt = spm.SentencePieceProcessor(f"{path}/source.spm"), spm.SentencePieceProcessor(f"{path}/target.spm")
        tokens = lambda text: src.encode(text, out_type=str)
        decode = lambda tokens: tgt.decode(tokens)
    else:
        from huggingface_hub import snapshot_download
        from tokenizers import Tokenizer

        repo, rev = NLLB[name]
        kw = dict(revision=rev, allow_patterns=["*.bin", "*.json", "*.txt"])
        try:  # cached copy without network (online loads re-check the HF CDN, which can hang)
            path = snapshot_download(repo, local_files_only=True, **kw)
        except Exception:
            path = snapshot_download(repo, **kw)
        tok = Tokenizer.from_file(os.path.join(path, "tokenizer.json"))
        tokens = lambda text: tok.encode(text, add_special_tokens=False).tokens
        decode = lambda tokens: tok.decode([tok.token_to_id(t) for t in tokens], skip_special_tokens=True)
    _models[name] = (ctranslate2.Translator(path, device="cpu", compute_type="int8", intra_threads=THREADS), tokens, decode)
    while len(_models) > MAX_LOADED:
        _models.popitem(last=False)
    return _models[name]


_lid = None
# Prior for the usual video sources: short Russian lines otherwise come out as Bulgarian/Serbian.
COMMON = {"en", "ru", "uk", "pl", "de", "fr", "es", "it", "pt"}


def detect(text: str) -> str:
    """ISO code of the most likely supported language (langid probabilities x prior)."""
    global _lid
    if _lid is None:
        import py3langid.langid as langid

        _lid = langid._load_identifier(norm_probs=True)
    scores = {lang: float(p) * (3.0 if lang in COMMON else 1.0) for lang, p in _lid.rank(text) if lang in LANGS}
    return max(scores, key=scores.get) if scores else "en"


def nllb_code(lang: str) -> str:
    code = LANGS.get(lang.lower(), lang)
    if not re.fullmatch(r"[a-z]{3}_[A-Z][a-z]{3}", code):
        raise ValueError(f"unsupported language: {lang}")
    return code


class PairUnavailable(ValueError):
    """this node cannot translate the pair (no Opus-MT model and NLLB is off): another node may (audit #40)"""


def route(source: str, target: str) -> str:
    """Model name for a pair of NLLB codes."""
    pair = OPUS_TO_UK.get(ISO.get(source, "")) if target == "ukr_Cyrl" else None
    if pair and os.path.isfile(f"{OPUS_DIR}/{pair}/model.bin") and os.environ.get("TRANSLATE_OPUS", "1") == "1":
        return "opus:" + pair
    if not nllb_enabled():
        raise PairUnavailable(f"{source} -> {target} needs NLLB-200, which is off (CC-BY-NC license: non-commercial "
                         f"use only); set TRANSLATE_NLLB=1 to enable it, or translate from a language with an "
                         f"Opus-MT model to Ukrainian")
    return os.environ.get("TRANSLATE_MODEL", "nllb-600m")


def nllb_enabled() -> bool:
    """NLLB-200 is CC-BY-NC (non-commercial), so it is opt-in."""
    return os.environ.get("TRANSLATE_NLLB", "0") == "1"


def punctuate(text: str | None, segments: list[str] | None) -> list[str]:
    """Punctuation + capitals + sentence boundaries (punct.py): text -> sentences; segments -> same lines."""
    import punct

    return punct.punctuate(text) if text is not None else punct.punctuate_segments(segments)


def translate(texts: list[str], source: str, target: str, beam_size: int, max_length: int = MAX_TOKENS,
              repetition_penalty: float = 1.1) -> tuple[list[str], str]:
    """texts: non-empty sentences/segments, all in `source` (NLLB code). Returns (translations, model name)."""
    name = route(source, target)
    tr, tokens, decode = _get(name)
    opus = name.startswith("opus:")
    # audit #65: the model reads at most MAX_TOKENS; a longer segment is translated in word-bounded pieces that are
    # joined again (its end used to be cut off silently)
    pieces, owner = [], []
    for i, t in enumerate(texts):
        for p in _pieces(t, lambda x: len(tokens(x))):
            pieces.append(p); owner.append(i)
    parts, name = _translate(pieces, source, target, beam_size, max_length, repetition_penalty, name, tr, tokens, decode)
    out = [""] * len(texts)
    for i, p in zip(owner, parts):
        out[i] = f"{out[i]} {p}".strip()
    return out, name


def _pieces(text: str, ntok, limit: int = MAX_TOKENS - 8) -> list[str]:
    if ntok(text) <= limit:
        return [text]
    out, cur, n = [], [], 0
    for w in text.split():
        k = ntok(w)
        if cur and n + k > limit:
            out.append(" ".join(cur)); cur, n = [], 0
        cur.append(w); n += k
    return out + [" ".join(cur)] if cur else out


def _translate(texts, source, target, beam_size, max_length, repetition_penalty, name, tr, tokens, decode):
    opus = name.startswith("opus:")
    encode = lambda t: ([">>ukr<<"] if opus else [source]) + tokens(t)[:MAX_TOKENS] + ["</s>"]
    batch = [encode(t) for t in texts]
    results = tr.translate_batch(batch, target_prefix=None if opus else [[target]] * len(batch), beam_size=beam_size,
                                 max_decoding_length=max_length, max_batch_size=16,
                                 repetition_penalty=repetition_penalty)
    out = [decode([t for t in r.hypotheses[0] if t != target]).strip() for r in results]
    # placeholders (N0, N1 … = glossary terms the coordinator puts back) must survive exactly once: a sentence that
    # lost or doubled one gets a second, wider search; the first hypothesis that keeps them all wins
    bad = [i for i, (s, o) in enumerate(zip(texts, out)) if sorted(PH.findall(s)) != sorted(PH.findall(o))]
    if bad:
        again = tr.translate_batch([batch[i] for i in bad], target_prefix=None if opus else [[target]] * len(bad),
                                   beam_size=6, num_hypotheses=6, max_decoding_length=max_length,
                                   repetition_penalty=repetition_penalty)
        for i, r in zip(bad, again):
            want = sorted(PH.findall(texts[i]))
            for hyp in r.hypotheses:
                cand = decode([t for t in hyp if t != target]).strip()
                if sorted(PH.findall(cand)) == want:
                    out[i] = cand
                    break
    return out, name
