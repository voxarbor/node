"""Text translation API (to Ukrainian): Opus-MT tc-big on CTranslate2 (see worker); other pairs: 422 pair_unavailable.

The model runs in a worker process started on the first request and stopped after IDLE_TTL seconds idle.
POST /v1/translate {text | segments[], source: "auto"|ISO|FLORES-200 code, target: "uk"} keeps segment order.
"""

import asyncio
import multiprocessing
import os
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, model_validator

import punct
import worker

API_KEY = os.environ["API_KEY"]
IDLE_TTL = int(os.environ.get("IDLE_TTL", "600"))
MAX_CHARS = 50_000

app = FastAPI(title="translate")
bearer = HTTPBearer(auto_error=False)
_pool: ProcessPoolExecutor | None = None
_last_used = 0.0
_busy = 0  # jobs submitted and not finished
_calls: list = []  # futures of the worker, oldest first
_first, _ticks = None, 0  # the oldest unfinished one, for how many looks of the reaper (a clock counts a PC's sleep)
HANG_S = 1800  # as long as the gateway waits for an answer (response_header_timeout): nobody can get this one any more
_lock = asyncio.Lock()
QUEUE_MAX = int(os.environ.get("QUEUE_MAX", "8"))
# Sentence split for free text: after .!?… (plus closing quotes/brackets) followed by space; newlines kept apart.
SENTENCE = re.compile(r"(?<=[.!?…])[\"'»”)\]]*\s+")


def auth(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    if not cred or not secrets.compare_digest(cred.credentials, API_KEY):
        raise HTTPException(401, "invalid api key")


def _kill(pool) -> None:
    for p in list((pool._processes or {}).values()):
        p.kill()


async def _shutdown(pool) -> None:
    """Stops an idle worker, off the event loop: the API stays responsive meanwhile. One still on a call whose client
    left gets a minute more: a hung one would hold the reaper for ever."""
    try:
        await asyncio.wait_for(asyncio.to_thread(pool.shutdown), 60)
    except asyncio.TimeoutError:
        _kill(pool)


def _end_hung() -> None:
    """Every 30 s. The worker runs one call at a time, so the oldest unfinished one is running (the one behind it says
    so too). Not ended because its client left: a slow computer may still be loading the model for the next call."""
    global _first, _ticks
    _calls[:] = [f for f in _calls if not f.done()]
    first = _calls[0] if _calls else None
    _first, _ticks = first, _ticks + 1 if first is _first else 0
    if first and _pool and _ticks * 30 > HANG_S:
        _kill(_pool)  # its calls get 503, the next one a new worker


async def _reaper() -> None:
    global _pool
    while True:
        await asyncio.sleep(30)
        _end_hung()
        async with _lock:
            if not _pool or _busy or time.monotonic() - _last_used <= IDLE_TTL:
                continue
            pool, _pool = _pool, None
            _calls.clear()  # not the next worker's
        await _shutdown(pool)


@app.on_event("startup")
async def _start() -> None:
    asyncio.create_task(_reaper())
    # only in a node's container volume: without Docker (Windows) "/cache" is a folder of the drive's root, not ours
    if worker.OPUS_DIR.startswith("/cache/"):
        # 0.13.1 kept an EuroLLM GGUF (5.6 GB) in this volume; LLM translation was removed in 0.13.2 (owner): free it
        import shutil
        shutil.rmtree("/cache/llm", ignore_errors=True)
        # NLLB-200 (CC-BY-NC) was removed in 0.18.17 (owner): its weights (~600 MB-1.2 GB) leave the cache too
        for d in ("models--JustFrederik--nllb-200-distilled-600M-ct2-int8",):
            shutil.rmtree(os.path.join("/cache", "hub", d), ignore_errors=True)


def _opus_version() -> str | None:
    """The Opus-MT models version copied into the volume by init-opus (None: not copied yet, or an older copy)."""
    try:
        return open(os.path.join(worker.OPUS_DIR, ".models-version")).read().strip() or None
    except OSError:
        return None



class _Perf:
    """speed from real work over the last hour: units done (audio seconds / sentences) per second of work"""
    def __init__(self, window: float = 3600):
        import collections
        self.window, self.items = window, collections.deque()

    def add(self, units: float, seconds: float) -> None:
        import time as _t
        if units > 0 and seconds > 0:
            self.items.append((_t.monotonic(), units, seconds))

    def summary(self) -> dict:
        import time as _t
        cut = _t.monotonic() - self.window
        while self.items and self.items[0][0] < cut:
            self.items.popleft()
        u, s = sum(x[1] for x in self.items), sum(x[2] for x in self.items)
        return {"jobs": len(self.items), "units": round(u, 1), "seconds": round(s, 1),
                "per_second": round(u / s, 2) if s else None, "window_s": int(self.window)}


PERF = _Perf()

@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "settings": worker.SETTINGS, "fallback_model": None,  # NLLB-200 removed in 0.18.17; the key stays (contract)
            "loaded": _pool is not None, "idle_ttl": IDLE_TTL,
            "busy": _busy, "queue_max": QUEUE_MAX, "engine": "opus", "perf": PERF.summary(),
            "punctuation_model": punct.REPO, "punctuation_revision": punct.REVISION,
            "opus_models_version": _opus_version(),
            "opus_pairs": sorted(d for d in (os.listdir(worker.OPUS_DIR) if os.path.isdir(worker.OPUS_DIR) else [])
                                 if os.path.isfile(os.path.join(worker.OPUS_DIR, d, "model.bin")))}


@app.get("/v1/languages", dependencies=[Depends(auth)])
async def languages() -> dict:
    return {"languages": worker.LANGS, "note": "any FLORES-200 code (e.g. ukr_Cyrl) is accepted too"}


def _settings(settings: dict | None) -> dict:
    """settings against worker.SETTINGS: known keys only, types and ranges (422 otherwise)"""
    props = worker.SETTINGS["properties"]
    for k, v in (settings or {}).items():
        spec = props.get(k)
        if spec is None:
            raise HTTPException(422, f"settings.{k}: not a translation setting ({sorted(props)})")
        isnum = isinstance(v, (int, float)) and not isinstance(v, bool)
        if not isnum or (spec["type"] == "integer" and not isinstance(v, int)):
            raise HTTPException(422, f"settings.{k}: {spec['type']} expected")
        if not spec["minimum"] <= v <= spec["maximum"]:
            raise HTTPException(422, f"settings.{k}: {spec['minimum']}..{spec['maximum']}")
    return settings or {}


class TranslateRequest(BaseModel):
    text: str | None = None
    segments: list[str] | None = None
    source: str = "auto"
    target: str = "uk"
    beam_size: int = Field(2, ge=1, le=5)
    punctuate: bool = Field(False, description="Restore punctuation first (auto-captions, raw STT text)")
    settings: dict | None = Field(None, description="the model's settings by the JSON Schema in /capabilities models "
                                                     "(beam_size overrides the field above, max_length, repetition_penalty)")

    @model_validator(mode="after")
    def _one_input(self):
        if (self.text is None) == (self.segments is None):
            raise ValueError("send exactly one of 'text' or 'segments'")
        size = len(self.text or "") + sum(len(s) for s in self.segments or [])
        if size > MAX_CHARS:
            raise ValueError(f"input longer than {MAX_CHARS} characters")
        return self


def _died(pool) -> HTTPException:
    """A worker process died (OOM kill, native crash): its pool never works again, the next call starts a new one."""
    global _pool
    if _pool is pool:
        _pool = None
    return HTTPException(503, "the model worker died, retry")


async def _run(fn, *args, request: Request | None = None):
    """Run fn(*args) in the model worker process (started on demand). At most QUEUE_MAX jobs wait or run (429
    above that); a job still waiting when its HTTP client disconnects is dropped instead of computed."""
    global _pool, _last_used, _busy
    async with _lock:
        if _busy >= QUEUE_MAX:
            raise HTTPException(429, f"busy: {QUEUE_MAX} jobs queued, retry later")
        for again in (True, False):
            if _pool is None:
                _pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn"), initializer=worker.init)
            pool = _pool
            try:
                future = pool.submit(fn, *args)
                break
            except BrokenProcessPool:  # it died while idle: nothing was lost, a new one takes the job (once)
                error = _died(pool)
                if not again:
                    raise error from None
        _busy += 1
        _calls.append(future)
    try:
        waiter = asyncio.wrap_future(future)
        while request is not None:
            done, _ = await asyncio.wait([waiter], timeout=1)
            if done:
                break
            if await request.is_disconnected():
                future.cancel()  # no effect once the worker has started it
                waiter.add_done_callback(lambda f: f.cancelled() or f.exception())  # nobody waits for how it ends
                raise HTTPException(499, "client disconnected")
        return await waiter
    except BrokenProcessPool:
        raise _died(pool) from None
    finally:
        _busy -= 1
        _last_used = time.monotonic()


_fetch: subprocess.Popen | None = None  # downloads the punctuation model
_fetch_at = 0.0


async def _punctuate(text: str | None, segments: list[str] | None, request: Request) -> list[str]:
    """worker.punctuate. While its model is not here: 503 at once, and a process of its own downloads it (1.1 GB
    inside a request held every translation; text without punctuation would be translated and voiced worse)."""
    global _fetch, _fetch_at
    if not await asyncio.to_thread(punct.ready):
        if _fetch is None or (_fetch.poll() is not None and time.monotonic() - _fetch_at > 60):
            _fetch = subprocess.Popen([sys.executable, "-c", "import punct; punct.fetch()"],
                                      cwd=os.path.dirname(os.path.abspath(__file__)))
            _fetch_at = time.monotonic()
        raise HTTPException(503, "the punctuation model is being downloaded, retry later")
    return await _run(worker.punctuate, text, segments, request=request)


def _split(text: str) -> list[tuple[str, str]]:
    """Free text -> [(sentence, separator after it)], so the translation keeps paragraphs and line breaks."""
    parts = []
    for line, nl in re.findall(r"([^\n]*)(\n*)", text):
        if not line and not nl:
            continue
        pieces = [p for p in SENTENCE.split(line)]
        for i, p in enumerate(pieces):
            parts.append((p.strip(), (" " if i < len(pieces) - 1 else "") + (nl if i == len(pieces) - 1 else "")))
    return parts


class PunctuateRequest(BaseModel):
    text: str | None = None
    segments: list[str] | None = None

    @model_validator(mode="after")
    def _one_input(self):
        if (self.text is None) == (self.segments is None):
            raise ValueError("send exactly one of 'text' or 'segments'")
        if len(self.text or "") + sum(len(s) for s in self.segments or []) > MAX_CHARS:
            raise ValueError(f"input longer than {MAX_CHARS} characters")
        return self


@app.post("/v1/punctuate", dependencies=[Depends(auth)])
async def punctuate(req: PunctuateRequest, request: Request) -> dict:
    """Text without punctuation (YouTube auto-captions, raw STT) -> punctuation, capitals, sentence boundaries.
    text -> {text, sentences}; segments (caption lines) -> {segments}: the same lines, punctuated with the context
    of their neighbours, word counts kept so timings stay aligned. 47 languages (uk, ru, en, pl, de, ...)."""
    started = time.monotonic()
    out = await _punctuate(req.text, req.segments, request)
    body = {"segments": out} if req.segments is not None else {"text": " ".join(out), "sentences": out}
    return {**body, "elapsed_ms": round((time.monotonic() - started) * 1000)}


@app.post("/v1/translate", dependencies=[Depends(auth)])
@app.post("/translate", dependencies=[Depends(auth)], include_in_schema=False)
async def translate(req: TranslateRequest, request: Request) -> dict:
    st = _settings(req.settings)  # before any work: a bad setting is a 422 at once
    started = time.monotonic()
    if req.punctuate:
        if req.segments is not None:
            req.segments = await _punctuate(None, req.segments, request)
        else:
            req.text = " ".join(await _punctuate(req.text, None, request))
    if req.segments is not None:
        units = [(s.strip(), "") for s in req.segments]
    else:
        units = _split(req.text)
    sentences = [u for u, _ in units if u]
    try:
        target = worker.lang_code(req.target)
        if req.source == "auto":
            detected = worker.detect(" ".join(sentences)[:2000]) if sentences else req.target
            source = worker.lang_code(detected)
        else:
            detected, source = None, worker.lang_code(req.source)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    if not sentences or source == target:
        translated, model = sentences, None  # nothing to do, keep the input
    else:
        try:
            t0 = time.monotonic()
            translated, model = await _run(worker.translate, sentences, source, target,
                                            st.get("beam_size", req.beam_size), st.get("max_length", worker.MAX_TOKENS),
                                            st.get("repetition_penalty", 1.1), request=request)
            PERF.add(len(sentences), time.monotonic() - t0)
        except worker.PairUnavailable as exc:  # the request is fine, this node lacks the pair: X-Error-Code tells the
            raise HTTPException(422, str(exc), headers={"X-Error-Code": "pair_unavailable"})  # coordinator to try another
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    it = iter(translated)
    outs = [next(it) if u else "" for u, _ in units]
    body = {"source": source, "detected": detected, "target": target, "model": model,
            "elapsed_ms": round((time.monotonic() - started) * 1000)}
    if req.segments is not None:
        body["segments"] = outs
    else:
        body["text"] = "".join(o + sep for o, (_, sep) in zip(outs, units)).strip()
    return body
