#!/usr/bin/env python3
"""GET /metrics: off by default, its own token, right numbers, and cheap to ask for.

Run: python3 server/metrics.test.py
"""
import asyncio, os, re, sys, tempfile, threading, time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
tmp = tempfile.mkdtemp()
os.environ["RIPARR_DB"] = os.path.join(tmp, "test.db")
os.environ["RIPARR_APPLIANCE"] = "0"
os.environ["RIPARR_LIBRARY_MOUNT"] = tmp
os.environ.pop("RIPARR_AUTH_TOKEN", None)
os.environ.pop("RIPARR_METRICS_TOKEN", None)

from riparr import db, main, metrics as MET, platform as P, system as SY
db.init()
SY.init()
db.create_user("admin", "password1")

failures = []
def check(name, got, want):
    ok = got == want
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  got=%r want=%r" % (got, want)))
    if not ok: failures.append(name)


def get(path, token=None):
    """(status, headers, body) for one GET through the whole app."""
    hdrs = [(b"authorization", b"Bearer " + token.encode())] if token else []
    scope = {"type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": hdrs, "server": ("127.0.0.1", 9797), "client": ("127.0.0.1", 1)}
    out = {"body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode(): v.decode() for k, v in msg["headers"]}
        else:
            out["body"] += msg.get("body", b"")

    asyncio.run(main.app(scope, receive, send))
    return out["status"], out["headers"], out["body"].decode()


def scrape():
    """A fresh page, as {series: value}."""
    P._ttl_clear()
    return {k: float(v) for k, v in (l.rsplit(" ", 1) for l in MET.render().splitlines()
                                     if not l.startswith("#"))}


print("who may read it")
check("off by default: a 404, not the page's shell", get("/metrics")[0], 404)
check("an empty bearer does not open an unset token", get("/metrics", " ")[0], 404)
os.environ["RIPARR_METRICS_TOKEN"] = "scrape-me"
check("no token is refused", get("/metrics")[0], 401)
check("a wrong token is refused", get("/metrics", "nope")[0], 401)
st, h, body = get("/metrics", "scrape-me")
check("the token opens it", st, 200)
check("with the content type Prometheus expects", h["content-type"], MET.CONTENT_TYPE)
check("the metrics token opens nothing else", get("/api/status", "scrape-me")[0], 401)
os.environ["RIPARR_AUTH_TOKEN"] = "gate"
check("the gate token does not open metrics", get("/metrics", "gate")[0], 401)
check("the gate does not block the metrics token", get("/metrics", "scrape-me")[0], 200)
del os.environ["RIPARR_AUTH_TOKEN"]

print("the format")
sample = re.compile(r'^riparr_[a-z_]+(\{[a-z]+="[^"\\]*"\})? -?[0-9.]+$')
lines = body.splitlines()
check("every line is a comment or a sample",
      [l for l in lines if not l.startswith("# ") and not sample.match(l)], [])
check("the page ends in a newline", body.endswith("\n"), True)
typed = [l.split()[2] for l in lines if l.startswith("# TYPE")]
check("each metric is declared once", len(typed), len(set(typed)))
check("a metric with nothing to say is not declared",
      "riparr_rip_typical_duration_seconds" in typed, False)

print("the numbers")
for took in (100, 300):
    db.create_job(state="done", disc_family="dvd", started_at=1000, finished_at=1000 + took)
bad = db.create_job(state="failed", title="Secret Film")
db._typical_changed()
SY._BY_NAME["cleanup"] = ("cleanup", "x", 1, lambda: 1 / 0, "Housekeeping")
SY.run_task("backup"); SY.run_task("cleanup")
m = scrape()
check("jobs are counted by state", (m['riparr_jobs{state="done"}'], m['riparr_jobs{state="failed"}']), (2, 1))
check("a state with no jobs is a zero, not a gap", m['riparr_jobs{state="ripping"}'], 0)
check("the typical rip is the median", m['riparr_rip_typical_duration_seconds{disc="dvd"}'], 200)
check("a kind never ripped is left out", 'riparr_rip_typical_duration_seconds{disc="uhd"}' in m, False)
check("a task that worked", m['riparr_task_last_success{task="backup"}'], 1)
check("a task that failed", m['riparr_task_last_success{task="cleanup"}'], 0)
check("a task that never ran is left out", 'riparr_task_last_success{task="key"}' in m, False)
check("the library is there", (m["riparr_library_available"], m["riparr_library_free_bytes"] > 0), (1, True))
check("no titles leak", "Secret" in MET.render(), False)
db.update_job(bad, state="queued")
check("a retried job leaves `failed`", scrape()['riparr_jobs{state="failed"}'], 0)

print("the cost")
ran = []
db.conn().set_trace_callback(ran.append)
db.job_counts()
db.conn().set_trace_callback(None)
plan = " ".join(r["detail"] for r in db.conn().execute("EXPLAIN QUERY PLAN " + ran[0]))
check("job counts never read the table itself", "COVERING INDEX" in plan, True)


def forbidden(*a, **k):
    raise AssertionError("a scrape must not do this")


with (mock.patch.multiple(P, MOCK=False, _run=forbidden, optical_drives=forbidden,
                          _capabilities=forbidden),
      mock.patch.object(P.OPT, "_open", forbidden)):
    check("on real hardware: no subprocess, no command to the drive",
          "riparr_optical_drives" in scrape(), True)

asked = []
counts = db.job_counts
db.job_counts = lambda: asked.append(1) or counts()
P._ttl_clear()
for _ in range(5):
    get("/metrics", "scrape-me")
check("five scrapes at once do the work once", len(asked), 1)
db.job_counts = counts

print("a NAS that stopped answering")
release, stuck = threading.Event(), []
status = P.library_status
P.library_status = lambda s=None: stuck.append(1) or release.wait(30) and status()
P.LIBRARY_WAIT, P.LIBRARY_FRESH = 0.5, 0
P.library_probe_forget()
t0 = time.monotonic()
m = scrape()
first = time.monotonic() - t0
t0 = time.monotonic()
m = scrape(); m = scrape()
check("the first scrape waits, then comes back anyway", 0.4 < first < 5, True)
check("the ones after it do not wait again", time.monotonic() - t0 < 0.4, True)
check("and says the library is not available", m["riparr_library_available"], 0)
check("with everything else still there", m["riparr_staging_free_bytes"] > 0, True)
check("one stuck thread, however many scrapes", len(stuck), 1)
release.set()
[p[0].join(5) for p in P._library_probes.values()]
P.library_status = status
P.LIBRARY_WAIT = 5
check("it recovers when the NAS does", scrape()["riparr_library_available"], 1)
P.LIBRARY_FRESH = 60
P.library_status = lambda s=None: stuck.append(1) or status()
P._library_probes.clear()
del stuck[:]
P.library_probe(); P.library_probe(); scrape()
check("one answer serves everybody who asks within a few seconds", len(stuck), 1)
P.LIBRARY_FRESH = 0
P.library_status = lambda s=None: time.sleep(1.5) or status()
check("a NAS that is only slow is not called unavailable",
      scrape()["riparr_library_available"], 1)
P.library_status = status

print()
if failures:
    print("FAILED: " + ", ".join(failures))
    sys.exit(1)
print("all good")
