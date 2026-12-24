"""node-updater step(): a node that is always voicing still gets its update (UPDATER_BUSY_MAX_S), and a running
render is waited for before viewer work is refused. Docker, GitHub and the node are mocked:
  python3 tests/test_updater_drain.py"""
import importlib.util
import os
import subprocess
import tempfile

os.environ["UPDATER_CTL"] = ctl = tempfile.mkdtemp()
os.environ["UPDATER_BUSY_MAX_S"] = "3600"
spec = importlib.util.spec_from_file_location("updater", os.path.join(os.path.dirname(__file__), "..", "services",
                                                                      "updater", "updater.py"))
upd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upd)

now = [1_000_000.0]
upd.time.time = lambda: now[0]
node = {"streams": 2, "gen": (False, False), "paused": False}
upd.busy_streams = lambda: node["streams"]
upd.tts_idle = lambda: not node["streams"]
upd.gen_busy = lambda: node["gen"]
upd.desired = lambda: {"version": node.get("version", "v0.2.0"), "paused": node["paused"]}
upd.fetch_release = lambda tag, dest: {"files": {}, "images": {}}
p = type("P", (), {"wd": ctl, "files": [], "held": None, "tag": lambda self: "v0.1.0"})()
done = []
u = object.__new__(upd.Updater)
u.p, u.cache, u.prepared, u.pulled, u.idle_since = p, ctl, {}, set(), None
u.drain_since = u.render_since = u.wanted = None
u.st = upd.Status()
u.apply = lambda tag, man: done.append(tag)
pulls = []
u.pull = lambda tag, man, may_run: pulls.append(may_run()) or pulls[-1]
status = lambda: upd.read_json(os.path.join(ctl, "status.json"))


def step(after=0):
    now[0] += after
    u.step()
    return status()["state"]


# always voicing: nothing is downloaded for an hour, then regardless of the streams, and the pull is not aborted
assert step() == "waiting_window" and not pulls
assert step(3599) == "waiting_window" and not pulls
node["paused"] = True
assert step(10) == "paused" and not pulls           # pause still blocks, and the hour starts again after it
node["paused"] = False
assert step() == "waiting_window" and step(3599) == "waiting_window" and not pulls
node["gen"] = (True, True)                          # a render runs: it is waited for first, viewers are still served
assert step(2) == "waiting_window" and pulls == [True], (pulls, status())
assert status()["render_drain"] is True and not done          # gen takes no new part, the connector still forwards
assert step(3600) == "waiting_window" and not done
node["gen"] = (False, True)                         # rendered; its file is not fetched yet: now viewers are refused
assert step(15) == "draining" and not status().get("render_drain"), status()
step(700)                                           # the viewers' drain time bounds the rest
assert done == ["v0.2.0"] and pulls == [True], (done, status())
print("busy max, render drained first ok")

# a render that outlasts GEN_DRAIN_S: viewers get their drain time once, not a second render wait
done.clear()
u.drain_since = u.render_since = u.wanted = None
node.update(streams=0, gen=(True, True))
assert step() == "waiting_window" and status()["render_drain"] is True
assert step(upd.GEN_DRAIN_S + 1) == "draining" and not done
step(upd.DRAIN_S + 1)
assert done == ["v0.2.0"], (done, status())
print("render drain bounded ok")

# a pause during the render wait lets gen work again
done.clear()
u.drain_since = u.render_since = u.wanted = None
assert step() == "waiting_window" and status()["render_drain"] is True
node["paused"] = True
assert step(5) == "paused" and not status().get("render_drain") and u.render_since is None

# a new version asked for while draining for the previous one: its own hour, its own drain; live viewers are not cut
def fresh(**kw):
    done.clear()
    u.drain_since = u.render_since = u.wanted = None
    u.pulled.clear()
    node.update(streams=2, gen=(False, False), paused=False, version="v0.2.0", **kw)


fresh()
assert step() == "waiting_window" and step(3600) == "draining"
node["version"] = "v0.3.0"
assert step(300) == "waiting_window" and not done, status()      # viewers are accepted again while it waits
old = u.drain_since
assert step(3600) == "draining" and not done, (done, status())  # reported, and its drain time starts now
assert u.drain_since == now[0] != old and status()["draining_since"]
# the same during the render wait: gen takes parts again, nothing of the old wait is left
fresh()
node["gen"] = (True, False)
assert step() == "waiting_window" and step(3600) == "waiting_window" and status()["render_drain"] is True
node["version"] = "v0.3.0"
assert step(5) == "waiting_window" and not status().get("render_drain") and u.render_since is None, status()
print("new version starts its own wait ok")

# one missed gen /health must not refuse viewers for the whole render: back to the render wait
fresh()
node["streams"] = 0
assert step() == "draining"             # gen did not answer: looked idle
node["gen"] = (True, False)
assert step(15) == "waiting_window" and status()["render_drain"] is True and not done, status()
assert u.drain_since is None and not status().get("draining_since")
assert step(upd.GEN_DRAIN_S + 1) == "draining"      # still bounded by the render's own limit
step(upd.DRAIN_S + 1)
assert done == ["v0.2.0"], (done, status())
print("missed gen health ok")
print("UPDATER DRAIN OK")
