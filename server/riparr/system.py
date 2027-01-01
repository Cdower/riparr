"""
The four things the System pages report on: events, scheduled tasks, log files, backups.

These exist because an appliance with no screen has to be able to answer "what has this
thing been doing?" from the web interface alone. The *arrs settled this shape years ago
and it is worth copying wholesale (see DECISIONS.md D12): a rolling event log, a table
of recurring tasks with last/next execution, downloadable log files, and dated backups.

Two appliance-specific constraints shape everything here:

  * **The SD card is the enemy.** Every write is a write to flash that will eventually
    wear out, so the log files are small and few, the event table is capped and trimmed
    on a schedule, and nothing polls tightly.
  * **Power gets pulled.** The scheduler keeps its state in SQLite (WAL, D4) rather than
    in memory, so "last execution" survives a yank and tasks do not all stampede at once
    on the next boot.
"""
import glob
import io
import json
import logging
import logging.handlers
import os
import tempfile
import threading
import time
import zipfile

from . import db
from . import platform as P
from . import shares as SH

# Everything lives beside the database, so one directory is the whole appliance state.
DATA_DIR = os.path.dirname(db.DB_PATH)
LOG_DIR = os.path.join(DATA_DIR, "logs")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")

# systemd's RuntimeDirectory= for the service: tmpfs on every systemd system, owned by
# the service account, and already in use for the MakeMKV-installer handshake. It is the
# "memory" home for the log files. Not /tmp: riparr.service sets PrivateTmp=, which hands
# the service a bind of the host's /tmp, and Raspberry Pi OS keeps that on the card.
RUNDIR = "/run/riparr"

# The `log_files` setting. Anything else is read as "card".
LOG_MODES = ("card", "memory", "off")

# Small and few, deliberately. 1 MB x 5 is about a fortnight of ordinary operation and
# caps the log directory at 10 MB across both files -- see the SD-card note above.
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 5

EVENT_CAP = 5000          # rows kept in the events table; trimmed by Clean Up Events
BACKUP_KEEP = 5           # dated backups kept; the oldest is dropped past this

log = logging.getLogger("riparr")


def component(name):
    """A child logger whose name becomes the Component column on the Events page.

    Prowlarr's Events table is only useful because every row says which part of the app
    spoke. A single "riparr" for everything would make the column dead weight.
    """
    return logging.getLogger("riparr." + name)


# ─────────────────────────────── events ───────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id        INTEGER PRIMARY KEY,
  at        INTEGER NOT NULL,
  level     TEXT NOT NULL,
  component TEXT NOT NULL,
  message   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events(at DESC);

CREATE TABLE IF NOT EXISTS task_runs (
  name        TEXT PRIMARY KEY,
  last_start  INTEGER,
  last_end    INTEGER,
  last_error  TEXT
);

CREATE TABLE IF NOT EXISTS task_history (
  id        INTEGER PRIMARY KEY,
  name      TEXT NOT NULL,
  queued_at INTEGER NOT NULL,
  started_at INTEGER,
  ended_at  INTEGER,
  trigger   TEXT NOT NULL,
  error     TEXT
);
CREATE INDEX IF NOT EXISTS task_history_at ON task_history(queued_at DESC);
"""


class DbHandler(logging.Handler):
    """Mirrors the Python log into SQLite so the Events page has something to show.

    Attached alongside the file handler rather than instead of it: the file is what you
    download and send to someone, the table is what you page through in the browser.
    Failures here are swallowed on purpose -- a broken log must never take down a rip.
    """

    def emit(self, record):
        try:
            db.conn().execute(
                "INSERT INTO events(at, level, component, message) VALUES(?,?,?,?)",
                (int(record.created), record.levelname.lower(),
                 record.name.replace("riparr.", "") or "riparr",
                 self.format(record)))
            db.conn().commit()
        except Exception:
            pass


def init():
    """Create the tables and attach the handlers. Safe to call more than once."""
    c = db.conn()
    c.executescript(SCHEMA)
    c.commit()

    if getattr(log, "_riparr_configured", False):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)

    dbh = DbHandler()
    dbh.setLevel(logging.INFO)
    dbh.setFormatter(logging.Formatter("%(message)s"))

    log.setLevel(logging.DEBUG)
    log.addHandler(dbh)
    apply_log_setting()
    log._riparr_configured = True
    component("Riparr").info("Starting up")


# ─────────────────────────────── log files ───────────────────────────────

def log_mode():
    """The `log_files` setting, with anything unrecognised read as the default."""
    mode = db.get("log_files")
    return mode if mode in LOG_MODES else "card"


def log_dir():
    """Where the two log files are being written right now, or None when they are off."""
    mode = log_mode()
    if mode == "off":
        return None
    if mode == "memory":
        return _memory_dir()
    return LOG_DIR


def _memory_dir():
    # On the box /run/riparr always exists (RuntimeDirectory=). On a developer's machine
    # it does not, and the system temp directory is the honest stand-in.
    if os.path.isdir(RUNDIR) and os.access(RUNDIR, os.W_OK):
        return os.path.join(RUNDIR, "logs")
    return os.path.join(tempfile.gettempdir(), "riparr-logs")


# The handlers currently writing the files, so a change of setting can close them.
_file_handlers = []


def apply_log_setting():
    """Point the file handlers at wherever `log_files` says, replacing any that are open.

    Called at startup and again whenever the setting is saved, so the change takes
    effect without a restart. The Events handler is untouched: it is the operational
    record and lives in the database regardless.
    """
    for h in _file_handlers:
        log.removeHandler(h)
        h.close()
    _file_handlers.clear()

    where = log_dir()
    if where is None:
        return
    fmt = logging.Formatter("%(asctime)s|%(levelname)s|%(name)s|%(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    # Two files, matching the *arrs: riparr.txt is the ordinary record, riparr.debug.txt
    # keeps everything. Whoever is helping you asks for the debug one.
    try:
        os.makedirs(where, exist_ok=True)
        for name, level in (("riparr.txt", logging.INFO),
                            ("riparr.debug.txt", logging.DEBUG)):
            h = logging.handlers.RotatingFileHandler(
                os.path.join(where, name), maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUPS, encoding="utf-8")
            h.setLevel(level)
            h.setFormatter(fmt)
            log.addHandler(h)
            _file_handlers.append(h)
    except OSError as e:
        # A log directory that cannot be written is not a reason to refuse to start.
        # The Events page still records everything that matters.
        component("Logs").warning("Cannot write log files to %s (%s); none are being "
                                  "kept", where, e)


def events(limit=50, offset=0, levels=None):
    """Newest first, which is the only order this is ever read in."""
    sql = "SELECT * FROM events"
    args = []
    if levels:
        sql += " WHERE level IN (%s)" % ",".join("?" * len(levels))
        args += list(levels)
    total = db.conn().execute(
        sql.replace("SELECT *", "SELECT COUNT(*) c"), args).fetchone()["c"]
    sql += " ORDER BY at DESC, id DESC LIMIT ? OFFSET ?"
    rows = db.conn().execute(sql, args + [limit, offset]).fetchall()
    return {"total": total, "events": [dict(r) for r in rows]}


def clear_events():
    c = db.conn()
    c.execute("DELETE FROM events")
    c.commit()
    component("Events").info("Event log cleared")


def log_files():
    """Every rotated file, newest write first, as the Log Files page lists them."""
    where = log_dir()
    # mount.txt is written by root whatever this setting says; see platform.MOUNT_LOG.
    paths = [P.MOUNT_LOG] + (glob.glob(os.path.join(where, "*.txt*")) if where else [])
    out = []
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({"name": os.path.basename(path),
                    "size": st.st_size,
                    "modified": int(st.st_mtime)})
    out.sort(key=lambda f: f["modified"], reverse=True)
    return out


def log_path(name):
    """Resolve a log filename, refusing anything that escapes the log directory."""
    if name == os.path.basename(P.MOUNT_LOG):
        return P.MOUNT_LOG if os.path.isfile(P.MOUNT_LOG) else None
    where = log_dir()
    if where is None or "/" in name or "\\" in name or name.startswith("."):
        return None
    path = os.path.join(where, name)
    if os.path.realpath(os.path.dirname(path)) != os.path.realpath(where):
        return None
    return path if os.path.isfile(path) else None


def delete_log_files():
    """Clears the rotated backups, leaving the two files currently being written to.

    Deleting the live files out from under an open RotatingFileHandler leaves it writing
    to an unlinked inode, and the log silently stops appearing on disk.
    """
    # mount.txt is root's, in a directory this account cannot delete from.
    live = {"riparr.txt", "riparr.debug.txt", os.path.basename(P.MOUNT_LOG)}
    where = log_dir()
    n = 0
    for f in log_files():
        if f["name"] in live:
            continue
        try:
            os.unlink(os.path.join(where, f["name"]))
            n += 1
        except OSError:
            pass
    component("Logs").info("Deleted %d rotated log file(s)", n)
    return n


# ─────────────────────────────── backups ───────────────────────────────

def backups():
    out = []
    for path in glob.glob(os.path.join(BACKUP_DIR, "riparr_backup_*.zip")):
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({"name": os.path.basename(path),
                    "size": st.st_size,
                    "modified": int(st.st_mtime),
                    "kind": "scheduled" if "_scheduled_" in path else "manual"})
    out.sort(key=lambda b: b["modified"], reverse=True)
    return out


def backup_path(name):
    if "/" in name or "\\" in name or not name.endswith(".zip"):
        return None
    path = os.path.join(BACKUP_DIR, name)
    if os.path.realpath(os.path.dirname(path)) != os.path.realpath(BACKUP_DIR):
        return None
    return path if os.path.isfile(path) else None


def create_backup(kind="manual"):
    """A zip of the settings and the disc history -- everything that is not re-derivable.

    Deliberately *not* a copy of the database file: a live SQLite file plus its WAL is
    not safe to copy, and restoring a binary DB across a schema change is exactly the
    kind of thing that bricks an appliance. JSON restores into any later schema.
    """
    from . import __version__
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = time.strftime("%Y.%m.%d_%H.%M.%S")
    name = "riparr_backup_v%s_%s_%s.zip" % (__version__, kind, stamp)
    path = os.path.join(BACKUP_DIR, name)

    settings, omitted = db.without_secrets(db.all_settings())
    payload = {
        "version": __version__,
        "created_at": int(time.time()),
        "settings": settings,
        # Names only, so a restore can say what has to be typed in again.
        "omitted": omitted,
        "shares": [dict(s) for s in db.list_shares()],
        "discs": [dict(d) for d in db.list_discs(limit=100000)],
    }
    # Credentials are in the share rows. A backup is a file the user downloads and mails
    # to themselves, so the password never goes in it -- the restore re-prompts.
    for s in payload["shares"]:
        s.pop("password", None)

    # Under a name backups() does not list until it is whole and on the card. A power cut
    # used to leave half a zip as the newest backup, counted among the ones to keep.
    part = path + ".part"
    try:
        with open(part, "wb") as f:
            with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("riparr.json", json.dumps(payload, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, path)
    finally:
        for old in glob.glob(os.path.join(BACKUP_DIR, "*.zip.part")):
            try:
                if old == part or os.path.getmtime(old) < time.time() - 3600:
                    os.unlink(old)
            except OSError:
                pass
    _prune_backups()
    component("Backup").debug("Wrote %s (%d bytes)", name, os.path.getsize(path))
    return {"name": name, "size": os.path.getsize(path), "kind": kind}


def _prune_backups():
    extra = backups()[BACKUP_KEEP:]
    for b in extra:
        try:
            os.unlink(os.path.join(BACKUP_DIR, b["name"]))
        except OSError:
            pass


def delete_backup(name):
    path = backup_path(name)
    if not path:
        return False
    os.unlink(path)
    component("Backup").info("Deleted %s", name)
    return True


def import_backup(filename, data):
    """Accept an uploaded backup and restore from it.

    Takes the bytes rather than a path so the caller never has to write an untrusted
    file into the backup directory before deciding whether it is one of ours. Both the
    zip this module writes and the bare riparr.json from Settings > Export are accepted,
    because a user who exported before backups existed still has the JSON.
    """
    try:
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                payload = json.loads(z.read("riparr.json"))
        else:
            payload = json.loads(data.decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": "Not a Riparr backup (%s)" % e}
    if not isinstance(payload, dict) or not isinstance(payload.get("settings"), dict):
        return {"ok": False, "error": "Not a Riparr backup: no settings in it"}
    return _apply(payload, filename)


def restore_backup(name):
    path = backup_path(name)
    if not path:
        return {"ok": False, "missing": True, "error": "No such backup"}
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        return {"ok": False, "error": "This backup can't be read (%s)." % e}
    r = import_backup(name, data)
    if not r.get("ok"):
        component("Backup").error("%s is damaged: %s", name, r.get("error"))
        r["error"] = "This backup is damaged, so nothing was restored. Try an older one."
    return r


def _apply(payload, name):
    """Put back everything the backup carried: settings, shares and the disc history.

    It used to restore the settings alone and throw the other two away -- while
    answering with a share count and a note about passwords, so the toast read as if
    the shares were back. On a fresh card that meant "No library share", and a disc
    table so empty that every film ever ripped was ripped again instead of refused.
    Settings > Export/Import had the share-restoring loop all along; both doors now
    go through the same three functions.
    """
    n, rejected = restore_settings(payload.get("settings") or {})
    restored, need_password = restore_shares(payload.get("shares") or [])
    discs = restore_discs(payload.get("discs") or [])
    component("Backup").warning(
        "Restored %d setting(s), %d share(s) and %d disc(s) from %s",
        n, len(restored), discs, name)
    out = {"ok": True, "settings": n, "rejected": rejected,
           "shares_restored": restored, "shares_need_password": need_password,
           "discs": discs}
    notes = []
    if need_password:
        notes.append("Share passwords are not stored in a backup: re-enter the "
                     "password for %s before it can be used." % ", ".join(need_password))
    secrets = db.still_needed(payload.get("omitted"))
    if secrets:
        notes.append("Also left out, and to be entered again: %s." % ", ".join(secrets))
    if notes:
        out["note"] = " ".join(notes)
    return out


def restore_settings(settings):
    """Store every setting that is a setting. Returns (stored, {key: why rejected}).

    State that belongs to this box alone is never restored (db.NOT_RESTORED): the
    cookie key, and what Home Assistant has been told.
    Anything that fails db.check_setting is skipped rather than stored, because a
    hand-edited file is exactly the input this door sees, and one bad value used to
    take the dashboard down on its next poll.
    """
    n, rejected = 0, {}
    for k, v in settings.items():
        if k in db.NOT_RESTORED or k == "tracks_live":
            continue
        # A backup from before the track settings did anything carries the defaults
        # nobody chose. See db.migrate_settings, which drops them from the box itself.
        if "tracks_live" not in settings and v == db.OLD_TRACK_DEFAULTS.get(k, db):
            continue
        why = db.check_setting(k, v)
        if why:
            rejected[k] = why
            continue
        db.set(k, v)
        n += 1
    db.migrate_settings()
    # Registering the key is not a db.set -- see main.put_settings.
    if "makemkv_key" in settings and "makemkv_key" not in rejected:
        from . import makemkv as MK
        MK.apply_key(settings["makemkv_key"])
        MK.record_expiry_for(settings["makemkv_key"])
    db.reconcile(settings)
    # The settings that drive a running thread follow the value the moment it lands,
    # whichever door it came through -- a restore used to leave the profiler uploading
    # with the old credentials, and the logs in the old place, until the next restart.
    # main.put_settings does the same for its door.
    if "log_files" in settings and "log_files" not in rejected:
        apply_log_setting()
    if any(k.startswith("profiling_") and k not in rejected for k in settings):
        from . import profiling as PROF  # imports system; so not at module level
        PROF.apply()
    if any(k.startswith("mqtt_") and k not in rejected for k in settings):
        from . import mqtt as MQ         # imports system too
        MQ.poke()
    return n, rejected


def restore_shares(shares):
    """Add every share not already present. Returns (restored, needing a password).

    Passwords are deliberately not in a backup, so a restored share arrives without
    one and is reported as needing it rather than silently created broken. A share
    already on the box (same host and path) is left exactly as it is, password and
    all.
    """
    existing = {(s["host"], s["path"]) for s in db.list_shares()}
    restored, need_password = [], []
    for sh in shares:
        host, path = sh.get("host"), sh.get("path")
        if not host or not path or (host, path) in existing:
            continue
        db.add_share(sh.get("name") or "%s/%s" % (host, path), host, path,
                     sh.get("username") or "", "",
                     make_default=bool(sh.get("is_default")))
        existing.add((host, path))
        restored.append("%s/%s" % (host, path))
        need_password.append("%s/%s" % (host, path))
    return restored, need_password


def restore_discs(discs):
    """Remember every disc the backup knew that this box does not. Returns how many.

    A disc the box already has is left alone: its record may be newer than the
    backup's. Only columns this schema has are written, so a backup from a later
    release restores into an earlier one without a crash.
    """
    columns = {r["name"] for r in db.conn().execute("PRAGMA table_info(discs)")}
    n = 0
    for d in discs:
        fp = d.get("fingerprint")
        if not fp or db.get_disc(fp):
            continue
        fields = {k: v for k, v in d.items() if k != "fingerprint" and k in columns}
        db.record_disc(fp, **fields)
        n += 1
    return n


# ─────────────────────────────── health ───────────────────────────────

def health(clock, mk, drives, share, wifi, storage, mode, optical=None):
    """What is wrong with the box, as the Health table on System → Status lists it.

    Derived here, once. It used to be derived in the browser, and then a second time in
    mqtt.py for a broker that cannot run the browser's JavaScript -- two copies in two
    languages, held together by a comment asking whoever changed one to change the
    other. The page and `system/health` now read the same list.

    Each entry is a level (`bad` or `warn`), a message in plain text, and the route of
    the screen that fixes it with a name for the link. Everything is passed in: the
    callers have these to hand already, and looking them up again is not free here.
    """
    out = []

    def say(level, message, href, action):
        out.append({"level": level, "message": message, "href": href, "action": action})

    # The clock goes first, because it invalidates several of the messages below it.
    # This board has no RTC and the power gets pulled, so an unsynchronised boot is
    # routine rather than exotic -- and every "N days left" is a subtraction against it.
    plausible = bool(clock.get("plausible"))
    if not plausible:
        say("bad", "The system clock reads %s, which can't be right. Dates and key "
            "expiry are meaningless until it syncs — check this box can reach the "
            "internet." % time.strftime("%d %b %Y %H:%M",
                                        time.localtime(clock.get("now") or 0)),
            "#/settings/network", "Network settings")
    elif clock.get("synced") is False:
        say("warn", "The clock hasn't synchronised with a time server yet, so dates "
            "may be slightly out.", "#/system/status", "Details")

    days = mk.get("days_left")
    if not mk.get("installed"):
        say("bad", "MakeMKV is not installed, so no disc can be read.",
            "#/settings/general", "Install MakeMKV")
    elif days is not None and not plausible:
        say("warn", "Riparr can't tell whether the MakeMKV key is still valid, because "
            "the clock is wrong.", "#/settings/general", "Update the key")
    elif days is not None and days <= 0:
        say("bad", "The MakeMKV key has expired. Rips will fail until it is replaced.",
            "#/settings/general", "Update the key")
    elif mk.get("key_stale"):
        say("warn", "A newer MakeMKV key has been published — the one on this box is "
            "older and may already have lapsed.", "#/settings/general", "Update the key")
    elif days is not None and days <= int(db.get("warn_key_days") or 7):
        say("warn", "The MakeMKV key expires in %d day(s)." % days,
            "#/settings/general", "Update the key")

    if not drives:
        if optical is None:
            optical = P.optical_diagnosis()
        say("bad", "No optical drive detected — %s."
            % ((optical or {}).get("summary") or "nothing is on the USB bus"),
            "#/system/status", "Details")
    elif P.IS_CONTAINER:
        # A drive can be half here: its tray works through sr and MakeMKV needs sg.
        problem = (optical if optical is not None else P.optical_diagnosis()).get("summary")
        if problem:
            say("bad", "No disc can be read — %s." % problem, "#/system/status", "Details")
    if P.local_share(share):
        library = P.library_status(share)
        if not library["mounted"]:
            say("bad", library["reason"], "#/settings/library", "Library settings")
    if not share:
        say("warn", "No network share configured, so finished rips have nowhere to go.",
            "#/settings/library", "Add a share")
    if not wifi.get("connected"):
        say("bad", "Wi-Fi is not connected.", "#/settings/network", "Network settings")
    if storage.get("dedicated") is False:
        say("warn", "Rips are staged on the system filesystem, not a dedicated partition.",
            "#/system/status", "Details")
    if mode == "degraded":
        say("warn", "Not enough free space to rip safely.", "#/system/status", "Details")
    return out


# ─────────────────────────────── scheduled tasks ───────────────────────────────

def _task_check_health():
    P.system_status()
    P.optical_diagnosis()
    c = P.clock_status()
    if not c["plausible"]:
        component("Clock").error(
            "The system clock reads %s, which cannot be right. Anything Riparr says "
            "about dates -- key expiry, when a rip finished, when a task is due -- is "
            "wrong until the time syncs.",
            time.strftime("%d %b %Y %H:%M", time.localtime(c["now"])))
    elif c["synced"] is False:
        component("Clock").warning("The clock has not synchronised with a time server yet.")
    return "Health checked"


def _task_update_check():
    """Look for a new release and, if there is one, say so once.

    Two things this deliberately does not do.

    **It does not install anything.** Replacing the software while somebody is halfway
    through ripping a disc, because a machine decided the moment was right, is not a
    courtesy. The notification is a nudge; System -> Updates is where a person says yes.

    **It does not nag.** The check runs every six hours, and a box left alone for a
    fortnight would otherwise send the same notification fifty-six times. The version
    last announced is remembered, so each release is mentioned exactly once -- and a
    *newer* release than the one already announced is mentioned again, which is the
    behaviour that matters.

    `auto_check_updates` is honoured here, which it previously was not: the switch was
    on the settings page, defaulted to True, and was read by nothing at all. A setting
    that does nothing in either position is worse than no setting, because it answers
    the question wrongly instead of not answering it.
    """
    from . import updater
    if not db.get("auto_check_updates", True):
        return "Update check: skipped (turned off in settings)"

    r = updater.check()
    status = r.get("status", "unknown")
    if status != "update":
        return "Update check: %s" % status

    latest = r.get("latest") or ""
    component("Update").info("Version %s is available", latest)
    if db.get("last_update_announced", "") != latest:
        from . import notify
        notify.send(
            "update_available",
            title="Riparr %s is available" % latest,
            body=("You're on %s. %s" % (
                r.get("current", "?"),
                "Update the container image to get it." if P.IS_CONTAINER else
                "System → Updates installs it and restarts, and nothing is changed "
                "until you say so.")))
        db.set("last_update_announced", latest)
    return "Update check: %s available" % latest


def _task_key_check():
    """The MakeMKV beta key expires roughly monthly and a lapsed key stops every rip.

    This is the single most likely way for a working box to quietly stop working, so it
    gets its own task rather than being folded into the health check. A beta key is
    renewed by the lookup itself (makemkv._maybe_renew_inner); what is left here is
    saying so when that could not happen.
    """
    # Ask the sources first, so the countdown does not depend on somebody having opened
    # the Settings page recently. A scheduled task can afford the wait, and forces a
    # fresh lookup -- the cache lives as long as the interval, so it would otherwise
    # answer with the lookup from last time. The backup service covers the forum when
    # it is unusable, which it frequently is.
    from . import makemkv as MK
    renewal_before = db.get("makemkv_key_renewal")
    try:
        MK.beta_key(force=True)
    except Exception:
        pass                              # a stale date still counts down correctly

    st = P.makemkv_status()
    days = st.get("days_left")
    if db.get("makemkv_key_renewal") != renewal_before:
        return "Renewed the beta key%s" % (
            ", good until %s" % st["key_expires"] if st.get("key_expires") else "")
    if st.get("key_stale"):
        component("MakeMKV").warning("A newer beta key has been published")
        from . import notify
        notify.send(
            "key_expiring",
            title="A newer MakeMKV key has been published",
            body=("The key on this box is an older one and may already have lapsed. "
                  "Settings \u2192 General fetches the current one in a click."))
        return "A newer key has been published"
    if days is None:
        return "No MakeMKV key registered"
    if days <= db.get("warn_key_days", 7):
        component("MakeMKV").warning("Key expires in %s day(s)", days)
        # Notified rather than only logged: a lapsed key is the classic "came home
        # after a month, ripped five discs, all five failed" -- and every warning
        # Riparr had for it lived on a page nobody had open.
        from . import notify
        notify.send(
            "key_expiring",
            title="MakeMKV key expires in %d day%s" % (days, "" if days == 1 else "s"),
            body=(("Riparr renews the beta key itself once the next one is published."
                   if db.get("auto_renew_beta_key", True) and st.get("key_type") == "beta"
                   else "Every rip fails the day it lapses. Settings \u2192 General "
                        "fetches the current beta key in one click."))
                 if days > 0 else
                 "The key has expired. Rips will fail until it's replaced.")
    return "MakeMKV key: %s day(s) left" % days


def _task_share_check():
    """Every share something is configured to write to, not just the default one.

    Films and television can be on different machines. Checking only the default share
    means the health check passes while the machine half the rips are bound for has
    been asleep for a week.
    """
    ids = db.shares_in_use()
    if not ids:
        return "No share configured"
    # Actually asked, with the same `smbclient` the sender uses. This used to list the
    # hostnames and call them reachable, and said so every hour of a night the sender
    # spent waiting on a name that no longer resolved.
    up, down = [], []
    for sid in ids:
        share = db.share_by_id(sid)
        if share:
            (up if SH.Transport(share).reachable() else down).append(share["host"])
    if down:
        raise RuntimeError("Share%s %s not answering" % (
            "s" if len(down) > 1 else "", ", ".join(down)))
    return "Share%s %s reachable" % ("s" if len(up) > 1 else "", ", ".join(up))


def _task_backup():
    b = create_backup(kind="scheduled")
    return "Wrote %s" % b["name"]


def _task_cleanup():
    c = db.conn()
    row = c.execute("SELECT COUNT(*) n FROM events").fetchone()
    excess = row["n"] - EVENT_CAP
    if excess > 0:
        c.execute("DELETE FROM events WHERE id IN "
                  "(SELECT id FROM events ORDER BY at ASC, id ASC LIMIT ?)", (excess,))
    c.execute("DELETE FROM task_history WHERE queued_at < ?",
              (int(time.time()) - 7 * 86400,))
    c.commit()
    return "Trimmed %d event(s)" % max(excess, 0)


# name, label, interval in seconds, function
TASKS = [
    ("health",  "Check Health",             6 * 3600,  _task_check_health, "Health"),
    ("update",  "Application Update Check", 6 * 3600,  _task_update_check, "Update"),
    # Six-hourly, not daily: the old key lapses at month-end and the new one appears
    # some hours later, and every hour between the two is an hour no disc can be read.
    ("key",     "MakeMKV Key Check",        6 * 3600,  _task_key_check,    "MakeMKV"),
    ("share",   "Share Check",              3600,      _task_share_check,  "Share"),
    ("backup",  "Backup",                   7 * 86400, _task_backup,       "Backup"),
    ("cleanup", "Clean Up Events",          24 * 3600, _task_cleanup,      "Housekeeping"),
]
_BY_NAME = {t[0]: t for t in TASKS}


def task_list():
    """The Scheduled table: interval, last execution, last duration, next execution."""
    now = int(time.time())
    rows = {r["name"]: r for r in db.conn().execute("SELECT * FROM task_runs")}
    out = []
    for name, label, interval, _fn, _comp in TASKS:
        r = rows.get(name)
        last_end = r["last_end"] if r else None
        duration = (last_end - r["last_start"]) if (r and last_end and r["last_start"]) else None
        out.append({
            "name": name,
            "label": label,
            "interval": interval,
            "last_execution": last_end,
            "last_duration": duration,
            "next_execution": (last_end + interval) if last_end else now,
            "last_error": r["last_error"] if r else None,
        })
    return out


def task_history(limit=20):
    rows = db.conn().execute(
        "SELECT * FROM task_history ORDER BY queued_at DESC, id DESC LIMIT ?",
        (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["label"] = _BY_NAME[d["name"]][1] if d["name"] in _BY_NAME else d["name"]
        out.append(d)
    return out


def run_task(name, trigger="manual"):
    """Runs one task inline and records it. Returns the history row."""
    t = _BY_NAME.get(name)
    if not t:
        return None
    _, label, _interval, fn, comp = t
    c = db.conn()
    now = int(time.time())
    cur = c.execute("INSERT INTO task_history(name, queued_at, started_at, trigger) "
                    "VALUES(?,?,?,?)", (name, now, now, trigger))
    hid = cur.lastrowid
    c.commit()

    err = None
    try:
        msg = fn()
        component(comp).info(msg)
    except Exception as e:                      # a failing task must not stop the rest
        err = str(e)
        component(comp).error("%s failed: %s", label, e)

    end = int(time.time())
    c.execute("UPDATE task_history SET ended_at=?, error=? WHERE id=?", (end, err, hid))
    c.execute("INSERT INTO task_runs(name,last_start,last_end,last_error) VALUES(?,?,?,?) "
              "ON CONFLICT(name) DO UPDATE SET last_start=excluded.last_start, "
              "last_end=excluded.last_end, last_error=excluded.last_error",
              (name, now, end, err))
    c.commit()
    return {"name": name, "label": label, "started_at": now, "ended_at": end, "error": err}


# ─────────────────────────────── the scheduler ───────────────────────────────

_stop = threading.Event()


def _loop():
    """One thread, waking once a minute. Not a cron library and not asyncio.

    A minute of granularity is plenty when the shortest interval is an hour, and a plain
    daemon thread costs nothing on a 512 MB box. Due-ness is computed from `last_end` in
    SQLite, so pulling the power does not lose the schedule or cause every task to fire
    at once on the next boot.
    """
    while not _stop.wait(60):
        try:
            now = int(time.time())
            for t in task_list():
                if t["next_execution"] and t["next_execution"] <= now:
                    run_task(t["name"], trigger="scheduled")
        except Exception as e:
            component("Scheduler").error("Tick failed: %s", e)


def start_scheduler():
    threading.Thread(target=_loop, name="riparr-scheduler", daemon=True).start()


def stop_scheduler():
    _stop.set()
