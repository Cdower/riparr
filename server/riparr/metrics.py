"""
GET /metrics: what the box is doing, in the Prometheus text format.

Off unless RIPARR_METRICS_TOKEN is set, and then only for a scraper that sends it as a
bearer token. It is a token of its own because a scraper cannot sign in, and because the
one that reads numbers should not also open the API (RIPARR_AUTH_TOKEN).

The box is a 1 GHz ARMv7 board with a rip to get on with, so this does not reuse
/api/status, which shells out to `iw` and asks the drive what is in it. Everything here
is a row count answered from an index, a median `db` already remembers, a statvfs or a
directory listing: no subprocess, no command to the drive, no write to the card. The
page is rendered at most once per `CACHE_SECONDS`, however many scrapers ask. The format
is a few lines of text, so there is no client library either.

The library is the one thing that can be slow: a statvfs on a share whose NAS has gone
away can block for minutes. It is asked on a thread of its own, one at a time, and a
check gets `LIBRARY_WAIT` to answer before the library is reported as unavailable. That is
long enough for a NAS waking its disks and short enough for Prometheus's own 10 s
timeout. It is counted from when the check began, so a dead NAS holds up one scrape, not
every one.
"""
import threading
import time

from . import __version__, db, platform as P, system as SY

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
CACHE_SECONDS = 10
LIBRARY_WAIT = 5.0
FAMILIES = ("dvd", "bluray", "uhd", "cd")

_probe_lock = threading.Lock()
_probe = None                 # (thread, answer dict, when to stop waiting)


def _library():
    """`P.library_status()`, or None when it does not answer in time."""
    global _probe
    with _probe_lock:
        if _probe is None or not _probe[0].is_alive():
            answer = {}
            t = threading.Thread(target=lambda: answer.update(P.library_status()),
                                 name="riparr-metrics-library", daemon=True)
            _probe = (t, answer, time.monotonic() + LIBRARY_WAIT)
            t.start()
        t, answer, deadline = _probe
    t.join(max(0, deadline - time.monotonic()))
    return None if t.is_alive() else answer or None


def _families():
    """Every metric as (name, help, [(labels, value)]). All of them are gauges: a retry
    moves a job out of `failed`, so even the finished counts can go down."""
    yield "riparr_info", "The running version.", [({"version": __version__}, 1)]

    counts = db.job_counts()
    yield ("riparr_jobs", "Jobs in the database, by state.",
           [({"state": s}, counts.get(s, 0)) for s in db.ACTIVE_STATES + db.FINAL_STATES])

    typical = [(f, db.typical_job_seconds(kind=f)[0]) for f in FAMILIES]
    yield ("riparr_rip_typical_duration_seconds",
           "Median start-to-finish time of the last 20 successful jobs, by kind of disc.",
           [({"disc": f}, s) for f, s in typical if s is not None])

    st = P.storage_status()
    if not st.get("error"):
        yield ("riparr_staging_free_bytes", "Free space where rips are staged.",
               [({}, st["free_bytes"])])
        yield ("riparr_staging_size_bytes", "Size of the filesystem rips are staged on.",
               [({}, st["total_bytes"])])

    lib = _library()
    yield ("riparr_library_available",
           "1 if the default library share is mounted, writable and answering.",
           [({}, int(bool(lib and lib["mounted"])))])
    if lib and lib["free_bytes"] is not None:
        yield ("riparr_library_free_bytes", "Free space on the default library share.",
               [({}, lib["free_bytes"])])

    yield ("riparr_optical_drives", "Optical drives the system can see.",
           [({}, P.optical_drive_count())])

    ran = [t for t in SY.task_list() if t["last_execution"]]
    yield ("riparr_task_last_success", "1 if the scheduled task's last run succeeded.",
           [({"task": t["name"]}, int(t["last_error"] is None)) for t in ran])
    yield ("riparr_task_last_run_timestamp_seconds",
           "When the scheduled task last finished.",
           [({"task": t["name"]}, t["last_execution"]) for t in ran])


@P._ttl(CACHE_SECONDS)
def render():
    """The whole page. Label values are all Riparr's own words, so none needs escaping."""
    out = []
    for name, text, samples in _families():
        if not samples:
            continue
        out.append("# HELP %s %s" % (name, text))
        out.append("# TYPE %s gauge" % name)
        for labels, value in samples:
            tags = ",".join('%s="%s"' % kv for kv in labels.items())
            out.append("%s%s %s" % (name, "{%s}" % tags if tags else "", value))
    return "\n".join(out) + "\n"
