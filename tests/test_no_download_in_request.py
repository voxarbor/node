"""No request waits for a model to download (audit 2026-12-24): stanza's 190 MB held every phrase of a new node, the
punctuation model's 1.1 GB every translation, m2m100's 1.9 GB a phrase with a digit left. Stubs, no models, no
network. Needs fastapi and huggingface_hub: python tests/test_no_download_in_request.py  (finds services/ next to tests/)"""
import asyncio
import os
import re
import subprocess
import sys
import tempfile
import types

SERVICES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")
ACUTE = "\u0301"


# ---- tts ------------------------------------------------------------------------------------------------------------
class Stressifier:
    """the word-stress fork's: needs every file of FILES, downloads the missing ones unless the hub is offline"""

    def __init__(self):
        loads.append(1)
        if any(not os.path.isfile(os.path.join(RES, f)) for f in FILES):
            assert HUB.HF_HUB_OFFLINE, "it would download inside a phrase"
            raise OSError("not in the cache")

    def __call__(self, w):
        return "stanza:" + w


class Download:
    """subprocess.Popen of a download: runs until .returncode is set"""
    made: list = []

    def __init__(self, args, cwd):
        module, function = re.fullmatch(r"import (\w+); (\w+\.\w+)\(\)", args[2]).groups()
        assert args[:2] == [sys.executable, "-c"] and os.path.isfile(os.path.join(cwd, module + ".py")), (args, cwd)
        self.function, self.returncode = function, None
        self.made.append(self)

    def poll(self):
        return self.returncode


FILES = ("resources.json", "uk/pos/iu.pt", "uk/pretrain/conll17.pt")
RES = ""
HUB = types.SimpleNamespace(HF_HUB_OFFLINE=False)
loads: list = []


def put(*names):
    for f in names:
        os.makedirs(os.path.dirname(os.path.join(RES, f)), exist_ok=True)
        open(os.path.join(RES, f), "w").close()


def fresh(app, *files):
    """a new worker process on a node that has these files"""
    global RES
    RES = tempfile.mkdtemp(dir=ROOT)
    put(*files)
    loads.clear()
    Download.made.clear()
    app.subprocess.Popen = Download
    app._stanza, app._stanza_at = None, 0.0
    app.worker._stressify = None
    app.worker.STANZA_WANTED = os.path.join(RES, "wanted")

    def download(*a, **kw):
        raise AssertionError("a download in the worker")

    def module(name, **what):
        sys.modules[name] = types.ModuleType(name)
        vars(sys.modules[name]).update(what)
    module("stanza", download=download)
    module("stanza.resources")
    module("stanza.resources.common", DEFAULT_MODEL_DIR=RES)
    module("ukrainian_word_stress", Stressifier=Stressifier)
    module("ukrainian_word_stress.stressify_",
           find_accent_positions=lambda trie, parse: {"сервер": [2]}.get(parse["text"], []))
    module("ukrainian_accentor", process=lambda w, mode: "neural:" + w)
    module("huggingface_hub", constants=HUB)
    app.worker._stress_dict = lambda: None


def said(app, text):
    return app.worker._stress()(text)


def a_word_gets_its_stress_while_stanza_downloads(app):
    fresh(app)
    assert said(app, "сервер") == f"се{ACUTE}рвер" and said(app, "крипер") == "neural:крипер"
    assert said(app, f"кри{ACUTE}пер") == f"кри{ACUTE}пер"  # the user's own mark stays
    app.fetch_stanza(1000)
    app.fetch_stanza(9000)
    assert [d.function for d in Download.made] == ["worker.fetch_stanza"], "one download at a time"
    put(*FILES)
    Download.made[0].returncode = 0
    app.fetch_stanza(9030)
    assert said(app, "сервер") == "stanza:сервер" and len(loads) == 1


def a_node_that_has_stanza_uses_it_at_once(app):
    fresh(app, *FILES)
    assert said(app, "сервер") == "stanza:сервер" and not HUB.HF_HUB_OFFLINE
    app.fetch_stanza(1000)
    assert not Download.made


def a_half_downloaded_stanza_is_not_loaded(app):
    fresh(app, *FILES[:2])
    assert said(app, "крипер") == said(app, "крипер") == "neural:крипер" and not HUB.HF_HUB_OFFLINE
    assert len(loads) == 1, "tried again for every word"
    app.fetch_stanza(1000)
    assert len(Download.made) == 1


def a_failed_stanza_download_does_not_fail_the_phrase(app):
    fresh(app)
    said(app, "крипер")
    app.fetch_stanza(1000)
    Download.made[0].returncode = 1
    app.fetch_stanza(1030)
    assert said(app, "крипер") == "neural:крипер" and len(Download.made) == 1
    app.fetch_stanza(1601)
    assert len(Download.made) == 2


def reads(app, left, m2m100=None):
    """what verbalize() makes of "Є 25 і X7." when the span model leaves digits; m2m100: its answer when cached"""
    asked = []

    def spans(part):   # one number alone it reads; `left`: how it does the whole sentence
        return {"25": "двадцять п'ять", "7": "7"}.get(part, left)

    def snapshot(repo, local_files_only=False, **kw):
        asked.append(local_files_only)
        raise OSError("not in the cache")

    fresh(app)
    sys.modules["huggingface_hub"].snapshot_download = snapshot
    sys.modules["ctranslate2"] = types.ModuleType("ctranslate2")
    sys.modules["transformers"] = types.ModuleType("transformers")
    sys.modules["transformers"].M2M100Tokenizer = None
    real, app.worker._verbalize_accentuk, app.worker._verbalizer = app.worker._verbalize_accentuk, spans, None
    seq2seq = app.worker._verbalize_m2m100
    if m2m100:
        app.worker._verbalize_m2m100 = lambda part, download=True: m2m100
    try:
        got = app.worker.verbalize("Є 25 і X7.")
    finally:
        app.worker._verbalize_accentuk, app.worker._verbalize_m2m100 = real, seq2seq
    assert all(asked), "a download in the worker"
    return got


def leftover_digits_without_m2m100_are_spoken(app):
    assert reads(app, "Є 25 і X7.") == "Є двадцять п'ять і X сім."
    assert reads(app, "Є двадцять п'ять і ікс сім.") == "Є двадцять п'ять і ікс сім."


def a_cached_m2m100_is_still_used(app):
    assert reads(app, "Є 25 і X7.", "Є двадцять п'ять і ікс сім.") == "Є двадцять п'ять і ікс сім."


# ---- translate ------------------------------------------------------------------------------------------------------
class Request:
    async def is_disconnected(self):
        return False


async def worker_answers(fn, *args, request=None):
    return [["Так."], "opus"] if fn.__name__ == "translate" else ["Так."]


def status(app, coro):
    try:
        asyncio.run(coro)
        return 200
    except app.HTTPException as exc:
        return exc.status_code


def ask(app, text="так"):
    return status(app, app.punctuate(app.PunctuateRequest(text=text), Request()))


def new_node(app):
    app.punct.ready = lambda: False
    app._run, app.subprocess.Popen = worker_answers, Download
    app._fetch, app._fetch_at = None, 0.0
    Download.made.clear()


def punctuate_answers_503_at_once_while_the_model_downloads(app):
    new_node(app)
    assert ask(app) == 503 and len(Download.made) == 1
    req = app.TranslateRequest(text="yes", source="en", punctuate=True)
    assert status(app, app.translate(req, Request())) == 503
    app.punct.ready = lambda: True
    assert ask(app) == 200


def translation_goes_on_meanwhile(app):
    new_node(app)
    assert ask(app) == 503
    assert status(app, app.translate(app.TranslateRequest(text="yes", source="en"), Request())) == 200


def one_download_at_a_time(app):
    new_node(app)
    assert [ask(app) for _ in range(3)] == [503] * 3 and len(Download.made) == 1
    Download.made[0].returncode = 1   # it failed: not again for a minute
    assert ask(app) == 503 and len(Download.made) == 1
    app._fetch_at -= 61
    assert ask(app) == 503 and len(Download.made) == 2
    assert [d.function for d in Download.made] == ["punct.fetch"] * 2


def the_model_is_there_only_with_all_its_files(app):
    snap = os.path.join(os.environ["HF_HOME"], "hub", "models--" + app.punct.REPO.replace("/", "--"), "snapshots",
                        app.punct.REVISION)
    os.makedirs(snap)
    assert not app.punct.ready()
    for name in ("config.yaml", "sp.model"):
        open(os.path.join(snap, name), "w").close()
    assert not app.punct.ready()
    open(os.path.join(snap, "model.onnx"), "w").close()
    assert app.punct.ready()


TESTS = {"tts": (a_word_gets_its_stress_while_stanza_downloads, a_node_that_has_stanza_uses_it_at_once,
                 a_half_downloaded_stanza_is_not_loaded, a_failed_stanza_download_does_not_fail_the_phrase,
                 leftover_digits_without_m2m100_are_spoken, a_cached_m2m100_is_still_used),
         "translate": (the_model_is_there_only_with_all_its_files,
                       punctuate_answers_503_at_once_while_the_model_downloads, translation_goes_on_meanwhile,
                       one_download_at_a_time)}

if __name__ == "__main__":
    if len(sys.argv) > 1:   # one service per process: both have an app.py and a worker.py
        sys.path.insert(0, os.path.join(SERVICES, sys.argv[1]))
        with tempfile.TemporaryDirectory() as ROOT:
            os.environ.update(API_KEY="x", HF_HOME=ROOT, ENABLE_UI="false")
            import app as service
            for test in TESTS[sys.argv[1]]:
                test(service)
                print(test.__name__, "ok")
        sys.exit()
    for name in TESTS:
        subprocess.run([sys.executable, os.path.abspath(__file__), name], check=True)
    print("NO DOWNLOAD IN A REQUEST OK")
