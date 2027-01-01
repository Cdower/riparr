#!/usr/bin/env python3
"""What happens when something outside Riparr stops working partway through.

A NAS that goes away in the middle of a film, a drive that stops answering, a database
that will not take a write, a restart at the worst moment. None of them may lose a
finished rip, file it twice, or leave the box unable to rip the next disc.

Uploads are also tried against a real Samba server where smbd and smbclient are
installed and this runs as root, because rename and overwrite are the server's to decide.

Run: python3 server/stability.test.py
"""
import glob
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

_tmp = tempfile.mkdtemp(prefix="riparr-stability-")
os.environ["RIPARR_DB"] = os.path.join(_tmp, "test.db")
os.environ["RIPARR_MOCK_CONTENT"] = "movie"
os.environ["RIPARR_APPLIANCE"] = "0"
os.environ["RIPARR_LIBRARY_MOUNT"] = os.path.join(_tmp, "library")   # never the real one
os.environ["RIPARR_MOCK_FAST"] = "1"

from riparr import db, music as MU, platform as P, rip, shares as SH, system as SY  # noqa: E402

# Its own, because this runs as root where there is a Samba to test against, and whatever
# root leaves in the folders the suites share is one the next suite can't write to.
P.STAGING = rip.STAGING = os.path.join(_tmp, "staging")
SH.MOCK_SHARE_ROOT = os.path.join(_tmp, "share")

failures = []


def check(name, got, want):
    if got == want:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s: got %r, wanted %r" % (name, got, want))
        failures.append(name)


def tool(name, script):
    path = os.path.join(_tmp, name)
    with open(path, "w") as f:
        f.write("#!/bin/bash\n" + script)
    os.chmod(path, 0o755)
    return path


def film(name="film.mkv", size=5000):
    d = tempfile.mkdtemp(dir=_tmp)
    path = os.path.join(d, name)
    with open(path, "wb") as f:
        f.write(os.urandom(size))
    return path


def listing():
    return sorted(os.path.relpath(os.path.join(d, f), SH.MOCK_SHARE_ROOT)
                  for d, _, files in os.walk(SH.MOCK_SHARE_ROOT) for f in files)


def staged(**fields):
    """A film that has been read and is waiting on the card."""
    row = dict(title="Film", kind="movie", state="transferring", output=rip.MKV, year=2001,
               fingerprint="fp-%s" % time.monotonic(), bytes_sent=0)
    row.update(fields)
    job_id = db.create_job(**row)
    if "local_path" not in fields:
        folder = os.path.join(rip.STAGING, "job-%d" % job_id)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "film.mkv")
        shutil.copy(film(), path)
        db.update_job(job_id, local_path=path)
    return db.get_job(job_id)


logging.disable(logging.CRITICAL)       # every failure below is on purpose
db.init()
db.set("setup_complete", True)
db.set("transfer_mode", "burst")
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
share = db.add_share("Media", "nas", "Media", None, None, make_default=True)
rip._staging_free = lambda: 64 * 2 ** 30
t = SH.Transport(db.default_share())

print("an upload carries its real name only once it is whole")
seen = []
real_send = SH.Transport._send


def spying_send(self, local, name, total, cancel):
    seen.append(name)
    return real_send(self, local, name, total, cancel)


SH.Transport._send = spying_send
check("the upload works", t.put(film(), "Movies/A/A.mkv")["ok"], True)
SH.Transport._send = real_send
check("under a hidden name", seen, ["Movies/A/.A.mkv.riparr-part"])
check("which is gone afterwards", listing(), ["nas/Media/Movies/A/A.mkv"])
SH.Transport.size, real_size = (lambda self, name: 17), SH.Transport.size
r = t.put(film(), "Movies/B/B.mkv")
SH.Transport.size = real_size
check("a short one is refused", (r["ok"], r["dropped"]), (False, False))
check("and nothing of it is left", listing(), ["nas/Media/Movies/A/A.mkv"])

print("a restart during an upload files the film once, under its own name")
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
job = staged()
rip._send_one(job)
first = db.get_job(job["id"])
check("an ordinary send", first["state"], "done")
name = first["remote_name"]
job = staged(title="Other", year=2002)
want = name.replace("Film (2001)", "Other (2002)")
db.update_job(job["id"], remote_name=want, state="verifying", bytes_sent=5000)
t.put(film(), want)                      # what the run before the restart had finished
rip.recover()
rip._send_one(db.get_job(job["id"]))
after = db.get_job(job["id"])
check("done", (after["state"], after["error"]), ("done", None))
check("at the same name", after["remote_name"], want)
check("with no warning about another disc", "already" in (after["warning"] or ""), False)

print("somebody else's film of that name is still left alone")
job = staged(title="Other", year=2002, disc_family="dvd")
rip._send_one(job)
check("the second copy gets a name of its own",
      db.get_job(job["id"])["remote_name"] != want, True)

print("a NAS that goes away mid-upload is waited for, and not for ever")
SH.Transport.put, real_put = (lambda self, *a, **k: {
    "ok": False, "error": "NT_STATUS_CONNECTION_RESET", "dropped": True}), SH.Transport.put
job = staged(title="Dropped")
for n in range(rip.DROPS_ALLOWED):
    rip._send_one(db.get_job(job["id"]))
row = db.get_job(job["id"])
check("still waiting to be sent", (row["state"], row["bytes_sent"]), ("transferring", 0))
check("still on the card", os.path.exists(row["local_path"]), True)
rip._send_one(db.get_job(job["id"]))
row = db.get_job(job["id"])
check("failed in the end", row["state"], "failed")
check("with the rip kept for Retry", os.path.exists(row["local_path"]), True)
SH.Transport.put = real_put
check("which works", rip.resume_transfer(job["id"])[0], True)
rip._send_one(db.get_job(job["id"]))
check("once the NAS does", db.get_job(job["id"])["state"], "done")

print("a library that is not mounted is not a library without the film")
mount = P.library_mount(db.default_share())
P.library_mounted, real_mounted = (lambda share=None: False), P.library_mounted
away = os.path.join(mount, ".riparr-incoming", "job-900", "film.mkv")
job = staged(title="Direct", local_path=away)
rip._send_one(job)
check("the sender waits", db.get_job(job["id"])["state"], "transferring")
db.update_job(job["id"], state="verifying")
rip.recover()
check("so does a restart", db.get_job(job["id"])["state"], "transferring")
P.library_mounted = lambda share=None: True
rip._send_one(db.get_job(job["id"]))
check("mounted and not there is a failure", db.get_job(job["id"])["state"], "failed")
P.library_mounted = real_mounted

print("a season knows which file belongs to which episode")


def season(name, where=None, extras=("Extra", "Extra"), **fields):
    """A season that has been read: one episode and some extras, each its own file."""
    job_id = db.create_job(title=name, kind="tv", state="transferring", output=rip.MKV,
                           fingerprint="fp-" + name, bytes_sent=0)
    base = where or os.path.join(rip.STAGING, "job-%d" % job_id)
    if where:
        base = os.path.join(where, ".riparr-incoming", "job-%d" % job_id)

    def row(n, **k):
        folder = os.path.join(base, "ep-%d" % n)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "t%d.mkv" % n)
        with open(path, "wb") as f:
            f.write(bytes([n]) * (1000 + n))
        return dict(k, title_index=n, index=n, state="ripped", path=path, bytes=1000 + n)

    plan = {"series": name, "season": 1,
            "episodes": [row(0, season=1, episode=1, episode_title="One")],
            "extras": [row(n, extra=True, include=True, name=x) for n, x in enumerate(extras, 1)]}
    db.update_job(job_id, episode_plan=plan, local_path=base, **fields)
    return db.get_job(job_id)


def rows_of(job):
    return rip.season_rows(db.episode_plan(db.get_job(job["id"])))


shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
job = season("Twins")
rip._send_one(job)
check("the season is filed", db.get_job(job["id"])["state"], "done")
check("two extras of one name are two files",
      len({x["remote_name"] for x in rows_of(job)}), 3)
check("and both are there", len([x for x in listing() if "Extra" in x]), 2)

lib = rip._library_root("tv")
os.makedirs(SH._mock_path(t.host, t.share, ""), exist_ok=True)
os.symlink(SH._mock_path(t.host, t.share, ""), P.LIBRARY_MOUNT)    # one share, seen both ways
db.set("transfer_mode", "direct")
real_mounted, P.library_mounted = P.library_mounted, lambda share=None: True
real_verify, drops = rip._verify, []


def dropping_verify(job, *a):
    if len(drops) < 2:
        drops.append(1)
        rip._share_dropped(job, t, "x", {"dropped": True, "error": "gone"})


rip._verify = dropping_verify
job = season("Direct Show", where=lib)
for _ in range(3):
    rip._send_one(db.get_job(job["id"]))
row = db.get_job(job["id"])
check("a share that drops after an episode was moved is picked up again",
      (row["state"], row["error"], len(drops)), ("done", None, 2))
check("with every file once", sorted(
    os.path.getsize(os.path.join(lib, x["remote_name"])) for x in rows_of(job)),
      [1000, 1001, 1002])
job = season("Cut Show", where=lib, extras=())
plan = db.episode_plan(job)
row = plan["episodes"][0]
row["sending_as"] = row["sending_to"] = name = rip._episode_name(job, rip._settings(), plan, row)
db.update_job(job["id"], episode_plan=plan)
os.makedirs(os.path.dirname(os.path.join(lib, name)), exist_ok=True)
os.replace(row["path"], os.path.join(lib, name))
rip._send_one(db.get_job(job["id"]))
check("so is a power cut between the move and writing it down",
      db.get_job(job["id"])["state"], "done")
rip._verify = real_verify

old = season("Box Set", where=lib, extras=())
new = season("Box Set", where=lib, extras=())
db.update_job(old["id"], state="failed", error="Carried on by job %d." % new["id"])
plan = db.episode_plan(new)
plan["episodes"][0]["path"] = db.episode_plan(old)["episodes"][0]["path"]
db.update_job(new["id"], episode_plan=plan, state="needs_input")
rip.sweep_incoming()
check("episodes another job is relying on are not swept",
      os.path.exists(plan["episodes"][0]["path"]), True)
db.update_job(new["id"], state="cancelled")
rip.sweep_incoming()
check("until it is done with them", os.path.exists(plan["episodes"][0]["path"]), False)
P.library_mounted = real_mounted
os.unlink(P.LIBRARY_MOUNT)
db.set("transfer_mode", "burst")

print("a name claimed and never used is given back")
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
first, second = season("Shared", extras=("Extra",)), season("Shared", extras=("Extra",))
for untouched in (True, False):
    # The share drops under the first season's extra, and the second is sent meanwhile.
    real_put = SH.Transport.put

    def put(self, path, name, **k):
        if "Extra" in name:
            return {"ok": False, "error": "gone", "dropped": True, "untouched": untouched}
        return real_put(self, path, name, **k)

    SH.Transport.put = put
    rip._send_one(db.get_job(first["id"]))
    SH.Transport.put = real_put
    check("the claim is %s" % ("dropped" if untouched else "kept when it may have been used"),
          "sending_to" in rows_of(first)[1], not untouched)
rip._send_one(db.get_job(second["id"]))
theirs = rows_of(second)[1]["remote_name"]
with open(SH._mock_path(t.host, t.share, t._remote(theirs)), "rb") as f:
    held = f.read()
rip._send_one(db.get_job(first["id"]))
check("both seasons are filed", [db.get_job(x["id"])["state"] for x in (first, second)],
      ["done", "done"])
check("under two names", rows_of(first)[1]["remote_name"] != theirs, True)
with open(SH._mock_path(t.host, t.share, t._remote(theirs)), "rb") as f:
    check("and the other disc's file is untouched", f.read() == held, True)

print("a share that answers everything but the one question")
job = staged(title="Deaf")
real_taken = SH.Transport.taken


def no_answer(self, name):
    raise SH.NoAnswer(name)


SH.Transport.taken = no_answer
for tries in range(1, 20):
    rip._send_one(db.get_job(job["id"]))
    if db.get_job(job["id"])["state"] == "failed":
        break
check("is given up on", tries, rip.DROPS_ALLOWED + 1)
check("with the film still there to retry", os.path.exists(job["local_path"]), True)
job = staged(title="Bonus", year=1999)
xs = []
for n in range(1, 4):
    x = os.path.join(os.path.dirname(job["local_path"]), "x%d.mkv" % n)
    shutil.copy(job["local_path"], x)
    xs.append({"index": n, "name": "Bit %d" % n, "state": "ripped", "path": x})
db.update_job(job["id"], extras=xs)
SH.Transport.taken = lambda self, name: no_answer(self, name) if "Bit 2" in name else (
    real_taken(self, name))
sent = []
SH.Transport.put = lambda self, path, name, **k: sent.append(
    os.path.basename(name)) or real_put(self, path, name, **k)
rip._send_one(db.get_job(job["id"]))
SH.Transport.put, SH.Transport.taken = real_put, real_taken
row = db.get_job(job["id"])
check("nor does it cost a film that has arrived",
      (row["state"], [x["state"] for x in rip.film_extras_of(row)], len(sent)),
      ("done", ["done", "failed", "done"], 3))
check("and the one that is missing is named", "Bit 2" in (row["warning"] or ""), True)

print("a file that arrived, was not checked, and then could not be sent again")
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
bonus = staged(title="Twice", year=2001, disc_family="dvd")
x = os.path.join(os.path.dirname(bonus["local_path"]), "x.mkv")
shutil.copy(bonus["local_path"], x)
db.update_job(bonus["id"], extras=[{"index": 1, "name": "Bit", "state": "ripped", "path": x}])
show = season("Twice Show", extras=())
for job in (bonus, show):
    def away(job, *a):
        rip._share_dropped(job, t, "x", {"dropped": True, "error": "gone"})

    real_verify, rip._verify = rip._verify, away
    SH.Transport.taken = lambda self, name: (no_answer(self, name) if "Bit" in name
                                             else real_taken(self, name))
    rip._send_one(db.get_job(job["id"]))
    rip._verify, SH.Transport.taken = real_verify, real_taken
    SH.Transport.put = lambda self, *a, **k: {"ok": False, "error": "gone", "dropped": True,
                                              "untouched": True}
    rip._send_one(db.get_job(job["id"]))
    SH.Transport.put = real_put
    rip._send_one(db.get_job(job["id"]))
check("is still this job's own", ([db.get_job(x["id"])["state"] for x in (bonus, show)],
      [x for x in listing() if "DVD" in x]), (["done", "done"], []))
check("and the extras come along when the share is back",
      [x for x in listing() if "Bit" in x],
      ["nas/Media/Movies/Twice (2001)/Featurettes/Bit.mkv"])

print("a share that can't say is not a share with nothing there")
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
job = staged(title="Mine", year=2003, disc_family="dvd")
rip._send_one(job)
theirs = db.get_job(job["id"])["remote_name"]
db.update_job(job["id"], remote_name=None, title="somebody's own copy")
job = staged(title="Mine", year=2003, disc_family="dvd")
answers = iter([True, False])
SH.Transport.reachable, real_reach = (lambda self: next(answers, True)), SH.Transport.reachable
rip._send_one(job)
row = db.get_job(job["id"])
check("no name is claimed", (row["state"], row["remote_name"]), ("transferring", None))
rip._send_one(db.get_job(job["id"]))
SH.Transport.reachable = real_reach
row = db.get_job(job["id"])
check("and theirs is not replaced", (row["state"], row["remote_name"] != theirs), ("done", True))

print("cancel in the last moment")
job = staged(title="Late", state="queued", local_path=None)
late = os.path.join(rip.STAGING, "job-%d" % job["id"])


def read_then_cancel(job, s, ev):
    os.makedirs(late, exist_ok=True)
    path = shutil.copy(film(), late)
    db.update_job(job["id"], local_path=path)
    rip.cancel(job["id"])
    return path


real_rip, rip._rip = rip._rip, read_then_cancel
real_identify, rip._identify = rip._identify, lambda j, s, c=None: j
rip._run_job(job)
rip._rip, rip._identify = real_rip, real_identify
check("is not undone by the hand-off", db.get_job(job["id"])["state"], "cancelled")
check("and the card is cleared", os.path.exists(late), False)
job = staged(title="Later")
SH.Transport.put, real_put = (lambda self, *a, **k: rip.cancel(job["id"]) and {
    "ok": False, "error": "NT_STATUS_IO_TIMEOUT", "dropped": True}), SH.Transport.put
rip._send_one(job)
SH.Transport.put = real_put
check("nor by a share that went away",
      (db.get_job(job["id"])["state"], os.path.exists(job["local_path"])), ("cancelled", False))

job = season("Held")
plan = db.episode_plan(job)
plan["hold"] = {"question": "Which season?"}
db.update_job(job["id"], episode_plan=plan, state="ripping")
held_job = dict(db.get_job(job["id"]), _plan=plan)
rip.cancel(job["id"])
try:
    rip._hold_after_rip(held_job)
    said = "held"
except rip.Cancelled:
    said = "cancelled"
check("nor by a season that needed a name", (said, db.get_job(job["id"])["state"]),
      ("cancelled", "cancelled"))

print("a film that was whole when the power went is sent")
db.set("rip_mode", rip.BOTH)
job = staged(title="Extras", state="ripping", phase="Extra 1 of 3", output=rip.MKV,
             extras=[{"index": 1, "name": "x", "state": "pending"}])
rip.recover()
db.set("rip_mode", "main")
check("and says what the disc still owes", [w in (db.get_job(job["id"])["warning"] or "")
      for w in ("1 of its extras was not read", "not backed up")], [True, True])
rip._add_warning(job["id"], "Another thing.")
check("which a later warning doesn't replace",
      "not backed up" in db.get_job(job["id"])["warning"], True)
check("not thrown away", (db.get_job(job["id"])["state"], os.path.exists(job["local_path"])),
      ("transferring", True))
db.update_job(job["id"], state="cancelled")

print("a failed rip clears the card, unless Retry could still send it")
job = staged(title="Half", state="ripping", local_path=None)
half = os.path.join(rip.STAGING, "job-%d" % job["id"])
os.makedirs(half, exist_ok=True)
shutil.copy(film(), half)
rip._drop_partial(job["id"])
check("half a rip goes", os.path.exists(half), False)
job = staged(title="Whole")
rip._drop_partial(job["id"])
check("a whole one stays", os.path.exists(job["local_path"]), True)
db.update_job(job["id"], state="failed")
rip.sweep_incoming()
check("and is not swept", os.path.exists(job["local_path"]), True)

print("a tool that goes quiet does not take the worker with it")


def listen(script, **k):
    started = time.monotonic()
    got = []
    out = rip._ToolOutput([tool("quiet", script)], **k)
    try:
        with out:
            got = list(out)
            got.append(out.wait())
    except (rip.Cancelled, rip._Silent) as e:
        got = type(e).__name__
    return got, time.monotonic() - started < 15, out.proc.poll() is not None


check("one that talks is heard", listen("echo a; echo b; exit 3\n"), (["a\n", "b\n", 3], True, True))
stop = threading.Event()
threading.Timer(0.5, stop.set).start()
check("cancel is heard in the silence", listen("exec sleep 60\n", cancelled=stop.is_set),
      ("Cancelled", True, True))
check("a deadline holds without a line to check it on", listen("exec sleep 60\n", deadline=1),
      ("_Silent", True, True))
check("silence has a limit", listen("exec sleep 60\n", stall=1), ("_Silent", True, True))
sizes = iter(range(3))
check("a growing file is not silence",
      listen("sleep 4\n", stall=1, grown=lambda: next(sizes, 99))[0] in ([0], "_Silent"), True)
P.stop_process, real_stop = (lambda proc, grace=1: real_stop(proc, grace=1)), P.stop_process
check("one that ignores SIGTERM is killed",
      listen("trap '' TERM\nwhile :; do sleep 0.2; done\n", deadline=1), ("_Silent", True, True))
P.stop_process = real_stop

print("a tray that never answers is given up on")
tool("eject", "exec sleep 60\n")
was_path, P.MOCK, real_timeout = os.environ["PATH"], False, P.TRAY_TIMEOUT
os.environ["PATH"], P.TRAY_TIMEOUT = _tmp + ":" + was_path, 1
started = time.monotonic()
r = P.eject()
check("eject comes back", (r["ok"], time.monotonic() - started < 10), (False, True))
tool("eject", "echo opened\n")
check("and an ordinary one is as it was", P.eject()["ok"], True)
os.environ["PATH"], P.MOCK, P.TRAY_TIMEOUT = was_path, True, real_timeout

print("a data CD that complains more than a pipe holds")
tool("bsdtar", "case $1 in -tv*) exit 0;; esac\nhead -c 300000 /dev/zero | tr '\\0' x >&2\n"
              "while [ $# -gt 1 ]; do [ \"$1\" = -C ] && : > \"$2/a.mp3\"; shift; done\nexit 1\n")
os.environ["PATH"], P.MOCK = _tmp + ":" + was_path, False
done = []


def copy():
    try:
        MU.copy_data_disc("/dev/null", tempfile.mkdtemp(dir=_tmp), threading.Event())
        done.append("copied")
    except MU.MusicFailed as e:
        done.append(len(str(e)) < 3000)


worker = threading.Thread(target=copy, daemon=True)
worker.start()
worker.join(20)
check("finishes, one way or the other", bool(done) and bool(done[0]), True)
os.environ["PATH"], P.MOCK = was_path, True

print("the threads outlive a database that will not answer")
for loop, source in ((rip._loop, "_next_startable_job"), (rip._send_loop, "_next_to_send")):
    calls, real, real_stop_ev = [], getattr(rip, source), rip._stop
    rip._stop = types.SimpleNamespace(is_set=lambda: len(calls) > 2, wait=lambda s: False)

    def broken():
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")
    setattr(rip, source, broken)
    try:
        loop()
        check("%s carries on" % loop.__name__, len(calls), 3)
    except sqlite3.Error:
        check("%s carries on" % loop.__name__, "died", 3)
    setattr(rip, source, real)
    rip._stop = real_stop_ev

tries = []


def third_time(**k):
    tries.append(k)
    if len(tries) < 3:
        raise sqlite3.OperationalError("disk I/O error")
    return "written"


real_stop_ev, rip._stop = rip._stop, types.SimpleNamespace(wait=lambda s: False)
check("how a job ended is written in the end", (rip._insist(third_time, a=1), len(tries)),
      ("written", 3))
rip._stop = real_stop_ev

print("the button and Auto Rip at the same moment start one job")
for row in db.list_jobs(limit=100):
    if row["state"] not in db.FINAL_STATES:
        db.update_job(row["id"], state="cancelled")
before = len(db.list_jobs(limit=100))
real_busy = db.drive_busy


def slow_busy():
    r = real_busy()
    time.sleep(0.3)                      # the width of the gap, so the race is certain
    return r


db.drive_busy = slow_busy
threads = [threading.Thread(target=rip.enqueue) for _ in range(2)]
[x.start() for x in threads]
[x.join() for x in threads]
db.drive_busy = real_busy
check("one", len(db.list_jobs(limit=100)) - before, 1)

print("cancel while a disc is being identified")
job = next(j for j in db.list_jobs(limit=100) if j["state"] not in db.FINAL_STATES)
real_identify = rip._identify


def identify(j, s, cancelled=None):
    rip.cancel(j["id"])
    db.update_job(j["id"], state="needs_input", question="Which film is this?")


rip._identify = identify
rip._run_job(job)
rip._identify = real_identify
check("stays cancelled", db.get_job(job["id"])["state"], "cancelled")

print("backups are whole or absent")
real_replace = os.replace


def power_cut(a, b):
    if str(b).endswith(".zip"):
        raise OSError("power cut")
    return real_replace(a, b)


had = len(SY.backups())
os.replace = power_cut
try:
    SY.create_backup()
except OSError:
    pass
os.replace = real_replace
check("half a backup is not listed", len(SY.backups()), had)
check("nor left behind", glob.glob(os.path.join(SY.BACKUP_DIR, "*.part")), [])
SY.create_backup()
good = SY.backups()[0]["name"]
check("a good one restores", SY.restore_backup(good)["ok"], True)
with open(os.path.join(SY.BACKUP_DIR, good), "r+b") as f:
    f.truncate(40)
r = SY.restore_backup(good)
check("a damaged one says so", (r["ok"], "damaged" in r["error"], r.get("missing")),
      (False, True, None))
check("a missing one is missing", SY.restore_backup("riparr_backup_no.zip")["missing"], True)

smbd = shutil.which("smbd") or ("/usr/sbin/smbd" if os.path.exists("/usr/sbin/smbd") else None)
if smbd and shutil.which("smbclient") and os.geteuid() == 0:
    print("the same uploads against a real Samba server")
    base = os.path.join(_tmp, "samba")
    lib = os.path.join(base, "lib")
    for d in ("lib", "state", "private", "lock", "cache", "pid", "ncalrpc"):
        os.makedirs(os.path.join(base, d))
    os.chmod(_tmp, 0o755)
    os.chmod(lib, 0o777)
    conf = os.path.join(base, "smb.conf")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with open(conf, "w") as f:
        f.write("""[global]
smb ports = %(port)d
interfaces = lo
bind interfaces only = yes
map to guest = Bad User
disable netbios = yes
load printers = no
private dir = %(b)s/private
lock directory = %(b)s/lock
state directory = %(b)s/state
cache directory = %(b)s/cache
pid directory = %(b)s/pid
ncalrpc dir = %(b)s/ncalrpc
[Media]
path = %(b)s/lib
guest ok = yes
read only = no
[NoDots]
path = %(b)s/lib
guest ok = yes
read only = no
veto files = /.*/
""" % {"b": base, "port": port})
    said = open(os.path.join(base, "said"), "w+")  # noqa: SIM115 -- as long as the server
    server = subprocess.Popen([smbd, "--foreground", "--no-process-group",
                               "--debug-stdout", "-s", conf],
                              start_new_session=True,      # it signals its whole group
                              # It shuts down when a stdin that is a pipe is closed.
                              stdin=subprocess.DEVNULL, stdout=said, stderr=said)
    P.MOCK, SH.SMBCLIENT = False, tool("smb", 'exec %s -p %d "$@"\n' % (shutil.which("smbclient"), port))
    try:
        t = SH.Transport({"host": "127.0.0.1", "path": "Media/Films"})
        for _ in range(50):
            if t.reachable() or SH.Transport({"host": "127.0.0.1", "path": "Media"}).reachable():
                break
            time.sleep(0.2)
        else:
            said.seek(0)
            print("  Samba never answered (exit %s):\n%s" % (server.poll(), said.read()[-3000:]))
        a, b = film(size=200000), film(size=90000)
        files = lambda: sorted(os.path.relpath(os.path.join(d, x), lib)  # noqa: E731
                               for d, _, fs in os.walk(lib) for x in fs)
        r = t.put(a, "It's A (1999)/A (1999).mkv")
        check("a new file", (r["ok"], r.get("error")), (True, None))
        check("has only its own name", files(), ["Films/It's A (1999)/A (1999).mkv"])
        r = t.put(b, "It's A (1999)/A (1999).mkv")
        check("a re-rip replaces it", (r["ok"], r.get("error")), (True, None))
        with open(b, "rb") as f, open(os.path.join(lib, files()[0]), "rb") as g:
            check("with the new bytes", f.read() == g.read(), True)
        check("and leaves nothing beside it", len(files()), 1)
        real_run = SH.Transport._run

        def old_server(self, command, *a, **k):
            if command.startswith("rename") and command.endswith(" -f"):
                return 1, "NT_STATUS_OBJECT_NAME_COLLISION", ""
            return real_run(self, command, *a, **k)

        SH.Transport._run = old_server
        r = t.put(a, "It's A (1999)/A (1999).mkv")
        SH.Transport._run = real_run
        check("a server with no replace-on-rename", (r["ok"], len(files())), (True, 1))
        r = SH.Transport({"host": "127.0.0.1", "path": "NoDots/Films"}).put(a, "D/D.mkv")
        check("a server that refuses dot names", (r["ok"], r.get("error")), (True, None))
        check("gets it under its own", "Films/D/D.mkv" in files(), True)
    finally:
        server.terminate()
        server.wait(timeout=10)
    r = t.put(a, "E/E.mkv")
    check("a server that is gone is a wait, not a refusal", (r["ok"], r["dropped"]), (False, True))
    P.MOCK = True
else:
    print("no Samba server here, so the real uploads were not tried")

print("")
shutil.rmtree(_tmp, ignore_errors=True)
if failures:
    print("%d FAILED: %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("all good")
