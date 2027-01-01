#!/usr/bin/env python3
"""Things a hostile disc, broker, neighbour or file must not be able to do.

A disc names its own files and the album it is, and those names end up in smbclient
commands. A stranger on the LAN can try passwords all day. A backup is a file that gets
mailed around. Each section is one of those, with the input that used to work.

Run: server/.venv/bin/python server/hardening.test.py
"""
import asyncio
import http.server
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
_tmp = tempfile.mkdtemp(prefix="riparr-hardening-test-")
os.environ["RIPARR_DB"] = os.path.join(_tmp, "test.db")
os.environ["RIPARR_APPLIANCE"] = "0"
os.environ["RIPARR_RUN_DIR"] = os.path.join(_tmp, "run")
os.mkdir(os.environ["RIPARR_RUN_DIR"])

from fastapi import HTTPException  # noqa: E402

from riparr import (backup as BK, db, main as MAIN, makemkv as MK, mqtt as MQ,  # noqa: E402
                    music as MU, notify as NT, platform as P, profiling as PROF,
                    rip as RIP, shares as SH, system as SY)

failures = []


def check(name, got, want):
    if got == want:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s: got %r, wanted %r" % (name, got, want))
        failures.append(name)


def raises(kind, fn, *a, **k):
    try:
        fn(*a, **k)
    except kind as e:
        return str(getattr(e, "detail", None) or e) or "raised"
    return None


db.init()

print("a name cannot become an smbclient command")
check("a semicolon in a title is a space",
      RIP.sanitise("Steins;Gate"), "Steins Gate")
check("and a mask is gone", RIP.sanitise("a;recurse ON;deltree *;b"), "a recurse ON deltree b")
for bad in ('a;del b', 'a"b', "*.mp3", "what?", "a\nb"):
    check("%r is refused in a command" % bad, bool(raises(SH.BadPath, SH._q, bad)), True)
check("an ordinary name is quoted", SH._q("Films/It's Mr. & Mrs. (2005)/a.mkv"),
      '"Films/It\'s Mr. & Mrs. (2005)/a.mkv"')

calls = os.path.join(_tmp, "calls")
fake = os.path.join(_tmp, "smbclient")
with open(fake, "w") as f:
    f.write('#!/bin/sh\nfor a; do last=$a; done\nprintf "%%s\\n" "$last" >> "%s"\n'
            # Every file it is asked about is there and empty, like the one being sent.
            'case $last in ls*) n=${last##*/}; printf "  %%s  A  0  Thu Jan  1 00:00:00 2026\\n"'
            ' "${n%%\\"*}";; esac\n' % calls)
os.chmod(fake, 0o755)
was, P.MOCK, SH.SMBCLIENT = P.MOCK, False, fake
t = SH.Transport({"host": "nas", "path": "Media/Films"})
src = os.path.join(_tmp, "A;B_t00.mkv")        # MakeMKV names its output after the disc
open(src, "w").close()
for what, fn in (("put", lambda n: t.put(src, n)), ("size", t.size), ("delete", t.delete),
                 ("tree_sizes", t.tree_sizes), ("mkdirs", t.mkdirs),
                 ("fetch", lambda n: t.fetch(n, os.path.join(_tmp, "x")))):
    check("%s refuses a name with a command in it" % what,
          bool(raises(SH.BadPath, fn, "x/a;deltree Films")), True)
check("so nothing was run", os.path.exists(calls), False)
check("a write test refuses such a folder",
      bool(raises(SH.BadPath, SH.test_write, "nas", "Media", "a;b")), True)
check("a staged file with a ; in its own name still goes", t.put(src, "a.mkv")["ok"], True)
with open(calls) as f:
    said = f.read().splitlines()
sent = [line for line in said if line.startswith("put ")]
check("through a name of ours", [";" in line for line in sent], [False])
check("to a hidden name", sent[0].endswith('"Films/.a.mkv.riparr-part"'), True)
check("then given the name it was filed under",
      'rename "Films/.a.mkv.riparr-part" "Films/a.mkv" -f' in said, True)
P.MOCK, SH.SMBCLIENT = was, "smbclient"

print("a data disc leaves plain files with plain names")
disc = os.path.join(_tmp, "disc")
os.makedirs(os.path.join(disc, "Al;bum"))
secret = os.path.join(_tmp, "secret")
with open(secret, "w") as f:
    f.write("keys")
os.chmod(secret, 0o600)
for name in ("one;1.mp3", "one 1.mp3", "*.mp3"):
    open(os.path.join(disc, "Al;bum", name), "w").close()
os.symlink(secret, os.path.join(disc, "Al;bum", "evil.mp3"))
os.symlink(_tmp, os.path.join(disc, "linked"))
os.mkfifo(os.path.join(disc, "pipe.mp3"))
check("a listing of the tree never follows a link",
      [r for r, _ in BK.tree_files(disc) if "evil" in r], [])
if shutil.which("bsdtar"):
    image = os.path.join(_tmp, "disc.tar")
    subprocess.run(["tar", "-cf", image, "-C", disc, "."], check=True)
    dest = os.path.join(_tmp, "dest")
    kept = MU.copy_data_disc(image, dest, threading.Event())
    check("the links and the pipe are gone, the songs are kept", kept,
          ["Al bum/_.mp3", "Al bum/one 1 (2).mp3", "Al bum/one 1.mp3"])
    check("every one of them a plain file",
          {stat.S_ISREG(os.lstat(os.path.join(dest, k)).st_mode) for k in kept}, {True})
check("what a link pointed at is untouched", stat.S_IMODE(os.stat(secret).st_mode), 0o600)
check("a link does not count as music",
      MU._parse_listing("lrwxrwxrwx  0 0 0 0 Jan  1 2026 a.mp3 -> /etc/passwd\n"), [])


print("a sign-in can be slowed and never locked out")


def request(host):
    return types.SimpleNamespace(client=types.SimpleNamespace(host=host))


MAIN._login_fails = 5000
check("five thousand failures is the cap, not a crash", MAIN._login_delay(),
      MAIN._LOGIN_DELAY_CAP)


async def attempts():
    MAIN._login_fails, MAIN._login_waiting = 1, {}          # half a second each
    order, started = [], time.monotonic()

    async def one(who, n):
        try:
            async with MAIN._login_attempt(request(who)):
                order.append((who, n, round((time.monotonic() - started) * 2)))
        except HTTPException as e:
            order.append((who, n, e.status_code))
    await asyncio.gather(*[one("10.0.0.5", n) for n in range(MAIN._LOGIN_QUEUE_MAX + 2)],
                         one("10.0.0.9", 0))
    return order


order = asyncio.run(attempts())
mine = [x[2] for x in order if x[0] == "10.0.0.5"]
check("one at a time from an address, each paying the wait",
      [x for x in mine if x != 429], list(range(1, MAIN._LOGIN_QUEUE_MAX + 1)))
check("with a limit to the queue", mine.count(429), 2)
check("and nobody else is held up by it", [x[2] for x in order if x[0] == "10.0.0.9"], [1])
check("nothing is left behind", MAIN._login_waiting, {})
MAIN._login_fails = 0
check("an IPv6 /64 is one address", MAIN._login_address(request("2001:db8::1")),
      MAIN._login_address(request("2001:db8::ffff")))

print("one rule for a folder or a template, whichever door it came through")
for key in ("movie_folder", "backup_folder", "movie_template", "data_template"):
    check("%s refuses .." % key, bool(db.check_setting(key, "a\\..\\..\\b")), True)
    check("%s refuses a command" % key, bool(db.check_setting(key, "a;b")), True)
check("every shipped default passes its own check",
      [k for k, v in db.DEFAULTS.items() if db.check_setting(k, v)], [])
check("two dots inside a name are a name", db.check_setting("movie_folder", "Films..old"), None)
check("a line break in the MakeMKV key is refused",
      bool(db.check_setting("makemkv_key", 'T-x"\napp_DataDir = "/tmp')), True)
check("but not a trailing one from a paste", db.check_setting("makemkv_key", "T-abc\n"), None)
check("the key's own endpoint refuses it too",
      bool(raises(HTTPException, MAIN.makemkv_key,
                  types.SimpleNamespace(key='T-x"\nb'), user="u")), True)
check("and so does the file writer",
      bool(raises(ValueError, MK._write_conf, os.path.join(_tmp, "s.conf"), "app_Key", "a\nb")),
      True)

print("a backup and an export carry no secret")
SECRETS = {"smtp_password": "s3cret-a", "ntfy_token": "s3cret-b", "tmdb_api_key": "s3cret-c",
           "mqtt_password": "s3cret-d", "profiling_token": "s3cret-e",
           "discord_webhook": "https://discord.invalid/s3cret-f",
           "webhook_url": "https://hook.invalid/s3cret-g",
           "wifi_networks": [{"ssid": "Home", "psk": "s3cret-h"}],
           "session_secret": "s3cret-i"}
for k, v in SECRETS.items():
    db.set(k, v)
db.set("theme", "plex")
SY.BACKUP_DIR = os.path.join(_tmp, "backups")
made = SY.create_backup()
with zipfile.ZipFile(os.path.join(SY.BACKUP_DIR, made["name"])) as z:
    text = z.read("riparr.json").decode()
check("none in the backup", "s3cret" in text, False)
export = MAIN.config_export(user="u").body.decode()
check("none in the export", "s3cret" in export, False)
check("the ordinary settings are", json.loads(export)["settings"]["theme"], "plex")
r = SY.restore_backup(made["name"])
check("restoring onto the same box asks for nothing", "entered again" in r.get("note", ""), False)
check("and keeps what was there", db.get("smtp_password"), "s3cret-a")
for k in SECRETS:
    db.set(k, db.DEFAULTS.get(k))
note = SY.restore_backup(made["name"]).get("note", "")
check("a fresh box is told what to enter again",
      [w for w in ("email password", "Wi-Fi", "Discord", "MQTT") if w not in note], [])
said = MAIN.config_import(json.loads(export), user="u")["message"]
check("through the import door as well", "email password" in said, True)
old = {"settings": {"smtp_password": "from-before", "theme": "plex"}}
SY.import_backup("old.json", json.dumps(old).encode())
check("an old backup still restores the ones it has", db.get("smtp_password"), "from-before")
check("a damaged list of them is ignored", db.still_needed("nonsense"), [])

print("a token is not forwarded by a redirect")
seen = []


class Hop(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.1:%d/elsewhere" % self.server.server_port)
        self.end_headers()

    def do_GET(self):
        seen.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hop)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = "http://127.0.0.1:%d" % srv.server_port
check("with a token the redirect is an error",
      bool(raises(urllib.error.HTTPError, NT._post, url, {}, {"Authorization": "Bearer t"})), True)
check("and nothing was sent on", seen, [])
check("without one it is followed, as some webhooks need", NT._post(url, {}), 200)
check("the profiler uses the same opener", PROF.NT.open_no_redirect is NT.open_no_redirect, True)
srv.shutdown()

print("a flood of MQTT commands is one command")
if MQ._paho():
    handlers = types.SimpleNamespace(
        will_set=lambda *a, **k: None, reconnect_delay_set=lambda **k: None,
        connect_async=lambda *a, **k: None, loop_start=lambda: None)
    real, MQ._new_client = MQ._new_client, lambda *a, **k: handlers
    MQ._connect({"base": "riparr", "host": "h", "port": 1})

    def message(topic, payload):
        handlers.on_message(None, None, types.SimpleNamespace(
            topic="riparr/" + topic, payload=payload, retain=False))

    for _ in range(500):
        message("drive/eject", b"PRESS")
    message("autorip/set", b"ON")
    message("autorip/set", b"OFF")
    message("autorip/set", b"x" * 100000)
    check("the last word on each topic", MQ._take_commands(),
          {"drive/eject": "PRESS", "autorip/set": "OFF"})
    check("and then nothing is waiting", MQ._take_commands(), {})
    MQ._new_client, MQ._S.client = real, None

print("the password-reset file is consumed by root and honoured by the service")
spec = importlib.util.spec_from_file_location(
    "password_reset", os.path.join(HERE, "..", "packaging", "password-reset.py"))
PR = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PR)
boot, note = os.path.join(_tmp, "boot"), MAIN.RESET_HANDED_OVER
os.mkdir(boot)
check("no file, nothing to do", PR.consume((boot, _tmp + "/nowhere")), False)
open(os.path.join(boot, "riparr-reset.txt"), "w").close()
check("the file is found", PR.consume((boot,)), True)
check("and gone", os.listdir(boot), [])
victim = os.path.join(_tmp, "victim")
os.symlink(victim, note)
PR.leave_note(note)
check("a planted link is replaced, not followed",
      (os.path.exists(victim), os.path.islink(note), os.path.exists(note)), (False, False, True))
db.create_user("owner", "forgotten1")
db.set("setup_complete", True)
before = MAIN._secret()
check("a backup's half of the cookie key signs nothing",
      (db.get("session_secret") in before, db.get("session_secret") == before), (True, False))
check("the other half is for the service's eyes only",
      stat.S_IMODE(os.stat(MAIN._key_file()).st_mode), 0o600)
P.boot_dir = lambda: None
MAIN._check_password_reset()
check("the account is cleared", db.has_users(), False)
check("setup runs again", db.get("setup_complete"), False)
check("the note is used up", os.path.lexists(note), False)
check("and old cookies are worthless", MAIN._secret() == before, False)

shutil.rmtree(_tmp, ignore_errors=True)
print("")
if failures:
    print("%d FAILED: %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("all good")
