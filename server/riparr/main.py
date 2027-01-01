"""
The Riparr service. API-first: the web UI is just the first client of this API (D2),
which is what makes Homepage widgets and multi-unit setups nearly free later.
"""
import asyncio
import contextlib
import ipaddress
import json
import os
import threading
import time

from fastapi import (Body, FastAPI, File, HTTPException, Request, Response, Depends,
                     UploadFile)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from typing import Any, Dict, List

from pydantic import BaseModel
from itsdangerous import URLSafeTimedSerializer, BadSignature

from . import (__version__, artwork as ART, backup as BK, container as CT, db, drives as DRV,
               keydb as KEYDB, led as LED, music as MU,
               makemkv as MK, metrics as MET, mqtt as MQ,
               notify as NT, platform as P, power as PWR, profiling as PROF, rip as RIP, shares as SH, system as SY,
               tv as TV, updater, web as WEB)
from . import diagnostics as DIAG

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
COOKIE = "riparr_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30       # 30 days, matched to the cookie's Max-Age

# The interactive API docs and the schema they read describe every endpoint, so on the
# shipped box — which sits on an untrusted LAN behind one login — they are turned off
# rather than handed to anyone who asks before signing in. They stay on in development
# (MOCK mode) where they are useful and the box is a laptop, not an appliance.
_DOCS = None if P.IS_APPLIANCE else "/api/docs"
_OPENAPI = None if P.IS_APPLIANCE else "/api/openapi.json"

app = FastAPI(title="Riparr", version=__version__, docs_url=_DOCS,
              openapi_url=_OPENAPI)


# Cached like _SECRET, because the middleware verifies a gate cookie on every /api
# request of a gated box; _rotate_secret drops it along with the secret.
_GATE_SERIALIZER = None


def _gate_serializer():
    global _GATE_SERIALIZER
    if _GATE_SERIALIZER is None:
        _GATE_SERIALIZER = URLSafeTimedSerializer(_secret(), salt="riparr-gate")
    return _GATE_SERIALIZER


def _gate_cookie_valid(value):
    """A gate cookie is a signed, dated token minted by a login that carried
    RIPARR_AUTH_TOKEN. Its signature uses the session secret, so a password change
    (which rotates the secret) revokes gate cookies along with sessions."""
    try:
        return bool(_gate_serializer().loads(value, max_age=WEB.GATE_MAX_AGE).get("g"))
    except BadSignature:
        return False


# Everything in riparr/web.py: the body limit, the RIPARR_AUTH_TOKEN gate, the CSRF
# checks and the security headers, wrapped around the whole app so static files and
# the SPA shell get the headers too.
app.add_middleware(WEB.Edge, verify_gate=_gate_cookie_valid)


def _set_cookie(response, name, value, max_age):
    """Every cookie this service sets: HttpOnly, SameSite=Lax, and Secure when the
    box is told it sits behind TLS (RIPARR_COOKIE_SECURE=1)."""
    response.set_cookie(name, value, httponly=True, samesite="lax", max_age=max_age,
                        secure=WEB.cookie_secure())


def _grant_gate(response):
    if WEB.gate_token():
        _set_cookie(response, WEB.GATE_COOKIE,
                    _gate_serializer().dumps({"g": 1, "t": int(time.time())}),
                    WEB.GATE_MAX_AGE)


# The signing secret, read once. Every authenticated request verifies its cookie with it,
# and the only thing that ever changes it is `_rotate_secret`, which replaces this too:
# PUT /api/settings and both restore doors refuse to write `session_secret` at all.
_SECRET = None


def _secret():
    global _SECRET
    if _SECRET:
        return _SECRET
    try:
        with open(_key_file()) as f:
            key = f.read().strip()
    except FileNotFoundError:
        key = ""
    if not key:
        key = _new_key()
    # The setting is the half an older version knows. Kept in the mix so that a password
    # changed while the box was rolled back to one still signs everybody out.
    _SECRET = key + (db.get("session_secret") or db.set("session_secret",
                                                        os.urandom(32).hex()))
    return _SECRET


def _key_file():
    """Beside the database rather than in it. Backups used to carry the whole key, and
    those made by an older version, before this one or after a rollback, still carry the
    half that is a setting."""
    return db.DB_PATH + ".key"


def _new_key():
    key, path = os.urandom(32).hex(), _key_file()
    tmp = path + ".new"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(key)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return key


def _rotate_secret():
    """Mint a fresh session secret, which invalidates every cookie signed with the old
    one. This is how a password change logs out other devices: the sessions are
    stateless (nothing to delete), so revocation is done by changing the key they were
    signed under."""
    global _SECRET, _GATE_SERIALIZER
    _SECRET = _new_key() + db.set("session_secret", os.urandom(32).hex())
    _GATE_SERIALIZER = None
    return _SECRET


# ─────────────────────────────── password recovery ───────────────────────────────

RESET_FILENAMES = ("riparr-reset", "riparr-reset.txt")


# Left by packaging/password-reset.py, which runs as root before the service starts. The
# boot partition is read-only to the service, so on a box it is root that consumes the
# file there. It proves no more than the service already could: anything able to write
# here could already write the database.
RESET_HANDED_OVER = os.path.join(os.environ.get("RIPARR_RUN_DIR", "/run/riparr"),
                                 "password-reset")


def _check_password_reset():
    """Honour a reset file left on the boot partition.

    A forgotten password used to cost a re-flash of a perfectly healthy box: there is
    no console, no email, and opening the reset to the network would be a hole in the
    one thing standing between this appliance and everyone else on the Wi-Fi.

    A file on the boot partition is the right key for this lock. It requires the card
    in your hand, which is the same proof of ownership as re-flashing it and vastly
    less destructive -- settings, shares and disc history all survive. The file is
    deleted as it is honoured, so a card that is put back keeps working normally.
    """
    d = P.boot_dir()
    paths = [RESET_HANDED_OVER] + [os.path.join(d, n) for n in RESET_FILENAMES if d]
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            os.unlink(path)               # consumed first: never loop on a failure
        except OSError as e:
            SY.component("Setup").error("Found %s but couldn't remove it: %s", path, e)
            return
        db.clear_users()
        # Cookies name a user, not a password: without this, one signed before the reset
        # would be good again as soon as the new account took the old name.
        _rotate_secret()
        db.set("setup_complete", False)
        SY.component("Setup").warning(
            "Password reset requested from %s. The account has been cleared; the next "
            "person to open the web interface will be asked to create one.", path)
        return


@app.on_event("startup")
def _startup():
    db.init()
    _secret()
    SY.init()
    _check_password_reset()
    SY.start_scheduler()
    RIP.start()
    BK.start()
    MU.start()
    MQ.start(autorip_state=_autorip_state, set_autorip=_set_autorip,
             capacity=_capacity)
    LED.start()
    PWR.start()
    PROF.start()


@app.on_event("shutdown")
def _shutdown():
    # Stopping flushes the window in progress, so the last ten seconds before a restart
    # are not the ones missing from the graph.
    PROF.stop()


# ─────────────────────────────── auth ───────────────────────────────

def _serializer():
    return URLSafeTimedSerializer(_secret(), salt="riparr-session")


def current_user(request: Request):
    raw = request.cookies.get(COOKIE)
    if not raw:
        return None
    try:
        # max_age turns the timestamp the token already carried — and never checked —
        # into a real expiry: a cookie older than the window is refused as a bad
        # signature, so a leaked one does not stay valid forever. SignatureExpired is a
        # subclass of BadSignature, so both land here.
        return _serializer().loads(raw, max_age=SESSION_MAX_AGE).get("u")
    except BadSignature:
        return None


def require_user(request: Request):
    """During first run there is no account yet, so the API stays open until there is.

    Once an account exists the box is closed — it must never sit on someone's network
    unprotected after setup.
    """
    if not db.has_users():
        return "__setup__"
    u = current_user(request)
    if not u:
        raise HTTPException(status_code=401, detail="Not signed in")
    return u


class Login(BaseModel):
    username: str
    password: str
    # The access token, when the box has one (RIPARR_AUTH_TOKEN). Ignored otherwise.
    token: str = ""


# ── login throttle ──
# The box is single-user and sits on a LAN, so a wrong password is either a typo or a
# guessing run. This slows the second case without punishing the first: the delay is
# applied *before* the response and grows with the run of recent failures, so a few
# fat-fingered tries cost nothing perceptible while a script hits an escalating wall.
#
# It is a delay, not a lockout, and on purpose. A hard lockout on the only account of a
# headless appliance is a denial-of-service an attacker can trigger against the owner;
# making them wait a few seconds cannot lock anyone out of their own box.
_LOGIN_LOCK = threading.Lock()
_login_fails = 0            # consecutive failures across the box; reset on any success
_LOGIN_DELAY_CAP = 5.0      # seconds; the longest anyone ever waits
_LOGIN_ALERT_AT = 5         # failures before it becomes a logged security event
# One attempt at a time from any one address, so a guessing run cannot get round the wait
# by sending its guesses side by side. The next few wait their turn rather than being
# refused, since a household can share an address. Behind a proxy that doesn't say who is
# asking, a stranger can still keep that queue full: FORWARDED_ALLOW_IPS is the answer
# to that (docs/guide/09-docker.md), not anything that can be done here. Per address, never box-wide: a limit a stranger could fill
# for everybody would be the lockout this design refuses to have. The ceilings only bound
# memory; waiting costs no thread (see _login_attempt).
_LOGIN_WAITING_MAX = 256
_LOGIN_QUEUE_MAX = 6
_login_waiting = {}         # address -> [lock, how many hold or want it]


def _login_delay():
    with _LOGIN_LOCK:
        n = _login_fails
    if n <= 0:
        return 0.0
    # The exponent is capped, not just the result: 2 ** 1024 does not fit a float, and
    # the OverflowError made every sign-in a 500, the owner's included.
    return min(_LOGIN_DELAY_CAP, 0.5 * 2 ** min(n - 1, 8))


def _login_address(request):
    """Who is asking. A whole IPv6 /64 is one household, and one attacker."""
    host = (request.client.host if request.client else "") or "?"
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host
    if ip.version == 6 and not ip.ipv4_mapped:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


@contextlib.asynccontextmanager
async def _login_attempt(request):
    """Hold this address's one place in the queue, and pay the wait.

    Awaited on the event loop rather than slept on the threadpool: forty sleeping
    threads is every request on the box waiting for somebody else's guesses.
    """
    who = _login_address(request)
    place = _login_waiting.get(who)
    if place[1] >= _LOGIN_QUEUE_MAX if place else len(_login_waiting) >= _LOGIN_WAITING_MAX:
        raise HTTPException(status_code=429, headers={"Retry-After": "5"},
                            detail="Another sign-in is still being checked. Try again "
                                   "in a few seconds.")
    place = _login_waiting.setdefault(who, [asyncio.Lock(), 0])
    place[1] += 1
    try:
        async with place[0]:
            await asyncio.sleep(_login_delay())
            yield
    finally:
        place[1] -= 1
        if not place[1]:
            _login_waiting.pop(who, None)


def _login_failed(username):
    global _login_fails
    with _LOGIN_LOCK:
        _login_fails += 1
        n = _login_fails
    if n == _LOGIN_ALERT_AT:
        SY.component("Auth").warning(
            "%d failed sign-ins in a row (most recent for '%s'). If this wasn't you, "
            "someone on the network may be guessing the password.", n, username)


def _login_succeeded():
    global _login_fails
    with _LOGIN_LOCK:
        _login_fails = 0


@app.post("/api/auth/login")
async def login(body: Login, request: Request, response: Response):
    async with _login_attempt(request):
        return await run_in_threadpool(_sign_in, body, response)


def _sign_in(body, response):
    # The gate first, and counted like a wrong password: a guessing run against the
    # token pays the same escalating delay.
    if WEB.gate_token() and not WEB.token_matches(body.token, WEB.gate_token()):
        _login_failed(body.username)
        raise HTTPException(status_code=401, detail="Wrong access token")
    if not db.verify_user(body.username, body.password):
        _login_failed(body.username)
        raise HTTPException(status_code=401, detail="Wrong username or password")
    _login_succeeded()
    token = _serializer().dumps({"u": body.username, "t": int(time.time())})
    _set_cookie(response, COOKIE, token, SESSION_MAX_AGE)
    _grant_gate(response)
    return {"ok": True, "username": body.username}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    response.delete_cookie(WEB.GATE_COOKIE)
    return {"ok": True}


@app.get("/api/auth/me")
def me(request: Request):
    return {"username": current_user(request), "has_users": db.has_users(),
            # The page asks for the access token on the sign-in form when there is one.
            "gate": bool(WEB.gate_token()),
            # What the page should offer. Power controls are hidden, not just refused,
            # when the box has RIPARR_ALLOW_POWER=0: a Shut down link that always
            # fails is worse than none.
            "features": {"power": P.power_allowed()}}


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/password")
def change_password(body: PasswordChange, request: Request, response: Response,
                    user=Depends(require_user)):
    if not db.verify_user(user, body.current_password):
        raise HTTPException(status_code=400, detail="Current password is wrong")
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Use at least 8 characters")
    db.set_password(user, body.new_password)
    # Changing the password logs out everywhere else. Rotating the signing secret
    # invalidates every existing cookie; re-issuing this one keeps the person who just
    # changed it signed in on this device, which is the expected behaviour.
    _rotate_secret()
    token = _serializer().dumps({"u": user, "t": int(time.time())})
    _set_cookie(response, COOKIE, token, SESSION_MAX_AGE)
    _grant_gate(response)
    return {"ok": True}


# ─────────────────────────── first run ───────────────────────────

class SetupUser(BaseModel):
    username: str
    password: str
    token: str = ""


@app.get("/api/setup/state")
def setup_state(request: Request):
    """What the setup wizard needs to know before anyone has signed in.

    Unauthenticated by necessity -- it is what the page asks to find out whether an
    account exists yet. That makes everything it returns public to anything that can
    reach the port, so the share comes back as the four fields the wizard actually
    draws. It used to return `db.default_share()` whole, which includes the SMB
    **password in the clear**: an unauthenticated GET handed out the credentials to
    the user's NAS.
    """
    # Behind the access-token gate, before the token has been presented, this says
    # only what the sign-in page needs: that there is a gate, and whether an account
    # exists. The share's host, the hostname and the MakeMKV state wait. The verdict
    # is the middleware's, recorded once per request.
    if WEB.gate_token() and not WEB.gate_passed(request.scope):
        return {"has_users": db.has_users(), "complete": bool(db.get("setup_complete")),
                "gate": True, "version": __version__}
    share = db.default_share()
    return {
        "has_users": db.has_users(),
        "complete": bool(db.get("setup_complete")),
        "gate": bool(WEB.gate_token()),
        "makemkv": P.makemkv_status(),
        "share": None if not share else {
            "id": share["id"], "name": share["name"],
            "host": share["host"], "path": share["path"],
            "verified_at": share["verified_at"],
        },
        "hostname": P.hostname(),
        "version": __version__,
        "container": P.container_info(),
    }


@app.post("/api/setup/user")
async def setup_user(body: SetupUser, request: Request, response: Response):
    # The same escalating wait a wrong password pays: before an account exists this is
    # the one open path that checks the access token, and it must not be the fast one.
    async with _login_attempt(request):
        return await run_in_threadpool(_create_first_user, body, response)


def _create_first_user(body, response):
    if db.has_users():
        raise HTTPException(status_code=400, detail="An account already exists")
    if WEB.gate_token() and not WEB.token_matches(body.token, WEB.gate_token()):
        _login_failed(body.username)
        raise HTTPException(status_code=401, detail="Wrong access token")
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="Use at least 8 characters")
    db.create_user(body.username, body.password)
    token = _serializer().dumps({"u": body.username, "t": int(time.time())})
    _set_cookie(response, COOKIE, token, SESSION_MAX_AGE)
    _grant_gate(response)
    return {"ok": True}


@app.post("/api/setup/complete")
def setup_complete(user=Depends(require_user)):
    db.set("setup_complete", True)
    return {"ok": True}


# ─────────────────────────────── status ───────────────────────────────

# Typical payload of the largest disc of each kind, for expressing capacity in discs.
DISC_BYTES = {"dvd": 8 * 2**30, "bluray": 25 * 2**30, "uhd": 66 * 2**30}
WINDOW_BYTES = RIP.WINDOW_BYTES   # the streaming window (D11) — one definition, not two


DISC_NAMES = {"uhd": ("4K UHD disc", "4K UHD discs"),
              "bluray": ("Blu-ray", "Blu-rays"),
              "dvd": ("DVD", "DVDs")}
DISC_ORDER = ("uhd", "bluray", "dvd")


def _goes_direct(kind="movie"):
    """What rip.use_direct answers, through the probe that a dead NAS can't hold up."""
    return (db.get("transfer_mode") == "direct"
            and bool(P.library_probe(db.destination(kind)[0])["mounted"]))


def _capacity(free_bytes, direct=None):
    """Capacity, in the terms the engine actually operates in.

    `direct` matters because it changes what the card *is*. When rips go straight to
    the library the card holds no films at all, so counting how many Blu-rays fit on it
    answers a question nobody is asking and reads as a ceiling that does not exist.
    What still matters is the working window -- MakeMKV needs scratch room wherever it
    writes -- so "not enough room to rip safely" is still reachable and still true.

    This used to describe D11 as designed rather than as built, and the two disagree.
    D11 says a buffer too small for the next disc means stream mode, not refusal — but
    follow-copy is not built (D22), so `rip._plan_transfer()` **refuses**. This
    function was reporting `mode: "stream"` and the sentence "discs are never refused
    for space" in precisely the case where the engine would refuse the next disc put
    in the tray. A status page that contradicts the engine is worse than one that says
    something disappointing.

    So the mode is now read off the same seam `_plan_transfer` branches on, and the
    two cannot drift: when `supports_follow_copy` goes True, both switch together.

    The window is also subtracted before counting discs, which it never was. On a card
    with 16 GB free the old arithmetic promised two DVDs and the engine allowed one.

    "Room for 1 more disc" was true and useless: a disc is anywhere from 8 to 66 GB,
    so the number silently meant Blu-ray and was wrong by a factor of eight for a DVD.
    Count each kind and say which is which.
    """
    streaming = SH.Transport.supports_follow_copy
    if direct is None:
        direct = _goes_direct()
    usable = max(0, free_bytes - WINDOW_BYTES)
    by_kind = {k: int(usable // v) for k, v in DISC_BYTES.items()}
    discs = by_kind["bluray"]

    if free_bytes < WINDOW_BYTES:
        mode, phrase = "degraded", "Not enough room to rip safely"
    elif direct:
        # The films are not going here, so the card's size is not the limit. Say where
        # they are going instead -- the number somebody wants when rips go direct is
        # their library's free space, which the Library panel already shows.
        mode, phrase = "direct", ("Rips go straight to your library" if P.IS_CONTAINER else
                                  "Rips go straight to your library — the card isn't the limit")
    elif any(by_kind[k] for k in DISC_ORDER):
        mode = "burst"
        parts = []
        for k in DISC_ORDER:
            n = by_kind[k]
            if not n:
                continue
            one, many = DISC_NAMES[k]
            parts.append("%d %s" % (n, one if n == 1 else many))
        phrase = "Room for " + parts[0]
        if len(parts) > 1:
            phrase += " — or " + ", or ".join(parts[1:])
    elif streaming:
        mode, phrase = "stream", "Streaming — discs are never refused for space"
    else:
        # Room to work in, but not room for a whole disc of any kind, and no
        # follow-copy to rescue it. Say what will happen, because it is about to.
        mode, phrase = "full", "Not enough room for another disc — let the queue drain"

    return {"discs_free": discs, "by_kind": by_kind, "mode": mode, "phrase": phrase,
            "streaming": streaming, "direct": direct,
            "disc_names": {k: list(v) for k, v in DISC_NAMES.items()},
            "window_bytes": WINDOW_BYTES}


@app.get("/api/status")
def status(user=Depends(require_user)):
    # Each fact is asked for once and handed to everything that needs it. This poll
    # runs every 1.2 s during a rip, and it used to enumerate the drives three times
    # (here, in the diagnosis and in the Auto Rip checklist) and ask MakeMKV, the
    # default share and the card twice each.
    raw = P.optical_drives()
    mk, share, storage = P.makemkv_status(), db.default_share(), P.storage_status()
    cap = _capacity(storage["free_bytes"])
    clock, wifi = P.clock_status(), P.wifi_status()
    optical = P.optical_diagnosis(drives=raw)
    drives = _drive_report(drives=raw)
    # The user should never see a gigabyte: capacity is expressed in discs and mode.
    return {
        "version": __version__,
        "hostname": P.hostname(),
        "container": P.container_info(),
        "system": P.system_status(),
        "storage": dict(storage, **cap),
        "optical": optical,
        "clock": clock,
        "wifi": wifi,
        "makemkv": mk,
        "drives": drives,
        # The Health table, derived once here; MQTT's system/health reads the same list.
        "health": SY.health(clock, mk, drives, share, wifi, storage, cap.get("mode"),
                            optical=optical),
        # Four fields, not the row. The row carries the SMB password, and the browser
        # has never needed it -- same argument as /api/setup/state, which was handing
        # it out to anyone at all.
        "share": _share_out(share),
        "setup_complete": bool(db.get("setup_complete")),
        "autorip": _autorip_state(mk=mk, share=share, drives=raw, cap=cap),
        # A refused duplicate leaves no job and no file, so this is the only trace of
        # it. The page turns it into "you already ripped this, here it is".
        "duplicate": RIP.pending_duplicate(),
        "library": P.library_probe(),
        "led": {"detected": LED.available(), "state": LED.current_state(),
                "device": LED.SPI_DEV},
        "power": PWR.status(),
    }


def _share_out(share):
    if not share:
        return None
    return {"id": share["id"], "name": share["name"], "host": share["host"],
            "path": share["path"], "verified_at": share["verified_at"]}


@app.post("/api/drive/eject")
def drive_eject(user=Depends(require_user)):
    # A toggle: an open tray is pulled back in. See `tray_button`.
    return P.tray_button()


@app.post("/api/drive/close")
def drive_close(user=Depends(require_user)):
    ok, message = P.close_tray()
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


class SpeedTest(BaseModel):
    pass


@app.post("/api/storage/speedtest")
def storage_speedtest(body: SpeedTest = SpeedTest(), user=Depends(require_user)):
    """Measure the card, and recommend a transfer mode from what comes back.

    The recommendation is the point. "Direct is probably better" is an opinion; "your
    card writes at 9.4 MB/s and your library takes 18, so staging on the card makes
    every rip slower" is a reason. Somebody with a fast card and a weak link gets the
    opposite advice from the same code.
    """
    if db.active_job():
        raise HTTPException(status_code=400,
                            detail="Riparr is working on a disc — this would fight it "
                                   "for the card. Try again when it has finished.")
    card = P.card_speed()
    lib = P.library_status()
    result = {"card": card, "library": lib}
    db.set("card_speed", card)

    w = card.get("write_mbs")
    if not w:
        result["recommend"] = None
        result["why"] = "Riparr couldn't measure the card."
        return result
    if not lib.get("mounted"):
        # No recommendation rather than "switch to the card". A share that is not
        # mounted right now is not evidence about which mode suits this box -- and
        # rips already fall back to the card on their own when it is missing (see
        # rip.use_direct), so there is nothing here for the user to fix by changing a
        # setting they would then have to remember to change back.
        result["recommend"] = None
        result["why"] = ("Your card writes at about %s MB/s. Riparr can't compare that "
                         "with your library until the share is mounted — rips will use "
                         "the card while it's away, either way." % w)
        return result
    # No network measurement here: it would mean writing a test file into somebody's
    # library, and the honest comparison is against what this box has actually done.
    result["recommend"] = "direct" if w < 15 else "auto"
    result["why"] = (
        ("Your card writes at about %s MB/s, which is slower than this box's network. "
         "Writing straight to your library will be faster, and it removes the card as "
         "a size limit." % w)
        if w < 15 else
        ("Your card writes at about %s MB/s, which is quick enough that staging on it "
         "costs little — and caching means a rip survives the network dropping out "
         "mid-disc." % w))
    return result


@app.post("/api/duplicate/ack")
def duplicate_ack(user=Depends(require_user)):
    """The interface has shown the user their already-ripped disc. Stop pointing."""
    RIP.ack_duplicate()
    return {"ok": True}


class SignalTest(BaseModel):
    mode: str = "flash"


@app.post("/api/drive/signal-test")
def drive_signal_test(body: SignalTest = SignalTest(), user=Depends(require_user)):
    """Fire the "already ripped" signal on demand, with a disc in the tray.

    Nobody can see the drive's light from inside the software, so the only way to know
    whether the blink works on a given drive is for a person to watch it happen. This
    is the button that lets them, without having to find a duplicate disc first.
    """
    if body.mode not in ("flash", "tray", "both"):
        raise HTTPException(status_code=400, detail="Unknown signal.")
    if db.active_job():
        raise HTTPException(status_code=400,
                            detail="Riparr is working on a disc — this would fight it "
                                   "for the drive. Try again when it has finished.")
    if RIP.signalling():
        raise HTTPException(status_code=400, detail="It's doing that right now.")
    d = next((x for x in P.optical_drives() if x.get("present")), None)
    if body.mode in ("flash", "both") and not d:
        raise HTTPException(status_code=400,
                            detail="Put a disc in first — the light is blinked by "
                                   "reading one.")
    r = P.duplicate_signal((d or {}).get("device") or "/dev/sr0", mode=body.mode)
    return {"ok": bool(r.get("ok")), "message": r.get("message")}


@app.post("/api/system/led/test")
def led_test(user=Depends(require_user)):
    """Walk the LED through its primaries so a fresh build can be proved in ten seconds.

    Reports `detected: false` rather than a cheerful success when there is nothing
    wired up — "I ran the test and the box said OK and the LED stayed dark" is the
    least debuggable outcome this feature could offer.
    """
    return LED.self_test()


@app.get("/api/drives/guide")
def drives_guide(user=Depends(require_user)):
    """Which drive to buy — the list `docs/guide/01-what-you-need.md` has promised.

    Served from the same registry the running box identifies its own drive against,
    so the advice and the diagnosis can never disagree.
    """
    return {"drives": DRV.buying_guide(), "libredrive_list": DRV.LIBREDRIVE_LIST}


# ─────────────────────────────── auto rip ───────────────────────────────

def _reads_phrase(drive):
    """What this drive reads, in the words a person shopping for one would use.

    4K is named separately from Blu-ray on purpose. They are one checkbox on a
    retail listing and two entirely different pieces of hardware (`drives.py`), and
    collapsing them here would reproduce the exact confusion the drive registry
    exists to prevent.
    """
    parts = []
    if drive.get("reads_dvd"):
        parts.append("DVD")
    if drive.get("reads_bluray"):
        parts.append("Blu-ray")
    if not parts:
        return "capability unknown"
    if drive.get("uhd") == "yes" or drive.get("libredrive") == "enabled":
        parts.append("4K UHD")
    return ", ".join(parts)


def _drive_report(drives=None):
    """The drives, plus the two things that are too expensive for the disc watcher.

    `optical_drives()` runs every three seconds and stays cheap. LibreDrive costs a
    `makemkvcon` run and the UHD label is derived from it, so both are attached here,
    on the status request a human made. `drives` is the caller's own answer when it
    has one, so /api/status enumerates them once.
    """
    out = []
    busy = db.active_job() is not None
    for d in (P.optical_drives() if drives is None else drives):
        d = dict(d)
        # Ask MakeMKV about LibreDrive only when it cannot get in the way. The probe is
        # a two-minute `makemkvcon` run that holds the drive, and rip.py:136 already
        # states the rule -- "LibreDrive is asked only for a 4K disc" -- which this
        # ignored, probing on every status poll for any Blu-ray-capable drive. With a
        # DVD in the tray that meant a background probe owned /dev/sr0 and the rip's own
        # makemkvcon queued behind it, so POST /api/rip simply hung and the user saw a
        # button that did nothing. Idle tray, or a disc that actually raises the UHD
        # question: otherwise leave it None and let the chip stay unlit.
        ask = not busy and (not d.get("present") or RIP.disc_family(d) == "uhd")
        d["libredrive"] = P.libredrive_status(d) if ask else None
        # MakeMKV outranks the registry in both directions. The registry is what to
        # expect of a drive you have not bought; MakeMKV is what this drive does.
        verdict = {"enabled": "yes", "no": "no"}.get(d["libredrive"]) or d.get("uhd")
        d["uhd_label"] = DRV.UHD_LABEL.get(verdict)
        d["reads"] = _reads_phrase(d)
        # Family and refusal come from the engine rather than being re-derived in the
        # browser. "Is this a UHD disc" has a subtle answer (rip.disc_family) and the
        # frontend having its own copy of it is how two screens start disagreeing.
        family = RIP.disc_family(d)
        d["disc_family"] = family
        d["disc_word"] = RIP.DISC_WORD.get(family)
        if family == "cd":
            # "CD-ROM" is what the drive calls a music CD too. Say which kind it is, and
            # how much is on it -- a person holding a CD knows its track count.
            word = CD_WORD.get(d.get("cd_kind")) or "CD"
            n = d.get("cd_tracks") or 0
            d["disc_word"] = ("%s, %d track%s" % (word, n, "" if n == 1 else "s")
                              if n else word)
        d["cannot_read"] = (RIP.unreadable_reason(d, d["libredrive"])
                            if d.get("present") else None)
        if d.get("present"):
            # Asked once: both lines want it, and each asking is several database reads
            # and a statvfs of a network mount, on every poll.
            room = _library_room(d)
            d["space_warning"] = _space_warning(d, room)
            d["space_note"] = _space_note(d, room)
        else:
            d["space_warning"] = d["space_note"] = None
        out.append(d)
    return out


CD_WORD = {"audio": "Music CD", "enhanced": "Music CD with extras",
           "mixed": "Mixed-mode CD", "data": "Data CD"}


_ASK = object()                          # "not worked out yet", where None is an answer


def _space_warning(drive, room=_ASK):
    """"This disc is bigger than the room you have", said before the button is pressed.

    Preflight already refuses a title that does not fit (`rip._plan_transfer`), but it
    can only do that *after* reading the disc, which is a minute in and past the point
    the user committed. The disc's own size is known the moment it spins up, so the
    tray can say it up front.

    Hedged on purpose: this compares the whole **disc**, and what actually gets written
    is the main title, which is smaller by an unknown amount. So it is a caution and
    never a refusal — the certainty stays where the real number is.

    And it measures the place the rip will actually go. This used to compare the disc
    with the card even when rips were going straight to the library, so a box with a
    mounted NAS and terabytes free greeted every Blu-ray with "43 GB disc, 25 GB free
    on the card" -- a warning about a card that was never going to be used.
    """
    if SH.Transport.supports_follow_copy:
        return None                      # streaming, so size stopped mattering
    size = drive.get("size_bytes") or 0
    if not size:
        return None
    lib = _library_room(drive) if room is _ASK else room
    if lib is not None:
        return None if size <= lib else (
            "This is a %d GB disc and your library has %d GB free. What gets ripped is "
            "usually smaller than the whole disc, so it may still fit — Riparr will say "
            "for certain once it has read it." % (size // 2 ** 30, lib // 2 ** 30))
    free = P.storage_status().get("free_bytes") or 0
    if size + WINDOW_BYTES <= free:
        return None
    return ("This is a %d GB disc and there's %d GB free on the card. The film itself "
            "is smaller than the whole disc, so it may still fit — Riparr will say "
            "for certain once it has read it."
            % (size // 2 ** 30, free // 2 ** 30))


def _space_note(drive, room=_ASK):
    """The calm version: how much room this disc will take, where it is going.

    Shown instead of a warning when the rip goes straight to the library and fits.
    "Up to", because the whole disc is the ceiling and the rip is usually well under it.
    """
    size = drive.get("size_bytes") or 0
    lib = _library_room(drive) if room is _ASK else room
    if not size or lib is None or size > lib:
        return None
    return ("Up to %s, straight to your library (%s free there)."
            % (_human_bytes(size), _human_bytes(lib)))


def _human_bytes(n):
    return ("%.1f TB" % (n / 2.0 ** 40)) if n >= 2 ** 40 else ("%d GB" % (n // 2 ** 30))


def _library_room(drive):
    """Free bytes where this disc will be written, if that is the library. Else None.

    The tray does not know yet whether a video disc is a film or a season -- that takes
    the scan -- and the two can go to different shares, so both have to be direct for
    the card to drop out of the question, and the tighter of the two is the one quoted.
    """
    kinds = (["music"] if RIP.disc_family(drive) == "cd" else ["movie", "tv"])
    room = []
    for kind in kinds:
        if not _goes_direct(kind):
            return None
        try:
            share, _ = db.destination(kind)
            free = P.library_probe(share).get("free_bytes")
        except Exception:
            free = None
        if not free:
            return None
        room.append(free)
    return min(room) if room else None


_ASK = object()


def _autorip_state(mk=_ASK, share=_ASK, drives=_ASK, cap=_ASK):
    """Auto Rip's prerequisites, every one of them, whether or not it is met.

    This used to return only the things that were wrong. That is the right shape for
    refusing to enable the switch and the wrong shape for the question people actually
    arrive with, which is "it isn't auto ripping, why not" — asked most often when the
    switch is ON and something downstream of it has since broken. A list that is empty
    when things are fine cannot answer that; a checklist can.

    Three states, and only `fail` blocks:

      ok    met, with `detail` naming what met it
      warn  Auto Rip still runs, but a disc put in right now may not get ripped --
            the card is full, or the key dies this week
      fail  Auto Rip cannot work at all and the switch stays unavailable

    The four inputs are /api/status's own answers when it is the caller, so one poll
    does not ask each question twice; every other caller passes nothing and they are
    asked here.
    """
    # A caller that has just looked these up hands them over. MQTT does, every thirty
    # seconds for as long as the box is on, and probing the drive and MakeMKV twice
    # each time to arrive at one boolean is real work on this board.
    if mk is _ASK:
        mk = P.makemkv_status()
    if share is _ASK:
        share = db.default_share()
    if drives is _ASK:
        drives = P.optical_drives()
    if cap is _ASK:
        cap = _capacity(P.storage_status()["free_bytes"])
    warn_days = int(db.get("warn_key_days") or 7)
    checks = []

    def check(what, state, detail, why=None, where=None):
        checks.append({"what": what, "state": state, "detail": detail,
                       "why": why, "where": where})

    # 1. Something to read discs with, in software...
    if mk.get("installed"):
        check("Riparr can read discs", "ok",
              "MakeMKV %s" % (mk.get("version") or "installed"))
    else:
        check("Riparr can read discs", "fail", "MakeMKV isn't installed",
              "Riparr has no way to read a disc without it.", "#/settings/general")

    # 2. ...and a licence for it. Kept separate from the install because a key that
    #    lapsed last week is a working install and a dead appliance, and those two
    #    facts want separate lines.
    days = mk.get("days_left")
    if days is not None and not P.trust_dates():
        days = None                       # a day count computed against a wrong clock
    if not mk.get("installed"):
        check("The MakeMKV key is current", "fail", "Nothing installed to key yet",
              "Install MakeMKV first.", "#/settings/general")
    elif not db.get("makemkv_key"):
        check("The MakeMKV key is current", "fail", "No key entered",
              "Encrypted discs won't decode without one.", "#/settings/general")
    elif mk.get("installed") and not P.MOCK and not MK.key_is_registered():
        # The key is in Riparr but not in MakeMKV. This was the silent case: the row
        # above went green on a stored key while makemkvcon had never been given one.
        check("The MakeMKV key is current", "fail", "Entered but not registered",
              "Re-save the key in Settings to write it to MakeMKV.",
              "#/settings/general")
    elif days is not None and days <= 0:
        check("The MakeMKV key is current", "fail", "Expired",
              "Every rip will fail until it's replaced.", "#/settings/general")
    elif mk.get("key_stale"):
        check("The MakeMKV key is current", "warn", "A newer key has been published",
              "Yours is an older key and may already be dead. Settings offers the "
              "current one.", "#/settings/general")
    elif days is not None and days <= warn_days:
        check("The MakeMKV key is current", "warn",
              "%s key, %d day%s left" % ((mk.get("key_type") or "Beta").capitalize(),
                                         days, "" if days == 1 else "s"),
              "Rips start failing the day it lapses.", "#/settings/general")
    else:
        check("The MakeMKV key is current", "ok",
              "%s key%s" % ((mk.get("key_type") or "Licence").capitalize(),
                            ", %d days left" % days if days is not None else ""))

    # 3. Something to read discs with, in hardware. What it *reads* belongs on this
    #    row too: "a drive is attached" and "that drive can read the discs on your
    #    shelf" are the same prerequisite asked one level deeper, and the second is
    #    the one that ruins an evening.
    if drives:
        d = drives[0]
        name = " ".join(x for x in (d.get("vendor"), d.get("model")) if x)
        check("A drive to read them in", "ok",
              "%s · %s" % (name or "Optical drive", _reads_phrase(d)))
    else:
        check("A drive to read them in", "fail", "No optical drive detected",
              "A working USB bridge appears here even with no disc in the tray.",
              "#/system/status")

    # 4. Somewhere for the finished file to go. Configured and *tested* are one row:
    #    an untested share is not a second problem, it is the same problem earlier.
    if not share:
        check("Somewhere to put the files", "fail", "No library share",
              "Finished rips would have nowhere to go.", "#/settings/library")
    elif not share.get("verified_at"):
        check("Somewhere to put the files", "fail", "Share hasn't been tested",
              "Riparr writes a test file before it will trust a share with a rip.",
              "#/settings/library")
    else:
        check("Somewhere to put the files", "ok",
              SH.describe(share["host"], share["path"]))

    # 5. Room to work. Not a blocker: under D11 a small buffer means stream mode, not
    #    a refused disc. "degraded" is the one case where a disc really is turned away,
    #    which is a switch that looks on and a box that looks broken.
    if cap["mode"] == "degraded":
        check("Room to work", "warn", cap["phrase"],
              "Discs are refused before they start rather than failing at 90%.",
              "#/system/status")
    else:
        check("Room to work", "ok", cap["phrase"])

    # Kept in the shape the enable endpoint and older API callers expect: the headline
    # of a failing check is its `detail`, which is the specific thing that is wrong.
    blockers = [{"what": c["detail"], "why": c["why"], "where": c["where"]}
                for c in checks if c["state"] == "fail"]

    ready = not blockers
    enabled = bool(db.get("auto_rip")) and ready
    return {"enabled": enabled, "ready": ready, "blockers": blockers,
            "checks": checks, "requested": bool(db.get("auto_rip"))}


class AutoRip(BaseModel):
    enabled: bool


@app.get("/api/autorip")
def autorip(user=Depends(require_user)):
    return _autorip_state()


@app.post("/api/autorip")
def autorip_set(body: AutoRip, user=Depends(require_user)):
    try:
        _set_autorip(body.enabled)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    MQ.poke()
    return _autorip_state()


def _set_autorip(enabled):
    """The one way the switch moves, whether a browser or a broker asked."""
    st = _autorip_state()
    if enabled and not st["ready"]:
        raise ValueError("Auto Rip isn't ready yet — %s." % st["blockers"][0]["what"])
    db.set("auto_rip", bool(enabled))


# ─────────────────────────────── settings ───────────────────────────────

# Settings that are credentials. They go out to the browser as a placeholder and come
# back the same way when untouched, which is what makes "save" on a page you did not
# retype your SMTP password into not wipe it. `list_shares` established the precedent
# of never returning a stored password at all; these follow it.
SECRET_SETTINGS = db.SECRET_SETTINGS
SECRET_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022"


def _redact(s):
    s = dict(s)
    # Not masked but removed: unlike an SMTP password there is no field on any settings
    # page to type a Wi-Fi key back into, so a mask would only be a thing to accidentally
    # save. The Network page has its own endpoints.
    for k in db.HIDDEN_SETTINGS:
        s.pop(k, None)
    for k in SECRET_SETTINGS:
        if s.get(k):
            s[k] = SECRET_MASK
    return s


@app.get("/api/settings")
def get_settings(user=Depends(require_user)):
    return _redact(db.all_settings())


def _json_body(body):
    """The parsed body, whatever Content-Type it came with.

    `Body(...)` parses JSON only when the request says it is JSON; anything else arrives
    as the raw bytes. These handlers used to call `await request.json()`, which parsed
    regardless, so a `curl -d '{...}'` with no header worked, and an API-first service
    should not start refusing it. Bytes that are not JSON come back as None, which the
    caller's "Expected an object" check turns into the same 400 as before.
    """
    if isinstance(body, (bytes, bytearray)):
        try:
            return json.loads(body)
        except ValueError:
            # JSONDecodeError and UnicodeDecodeError are both ValueErrors.
            return None
    return body


FOLDER_SETTINGS = {folder_key for _, folder_key, _ in db.KINDS.values()}


@app.put("/api/settings")
def put_settings(body: Any = Body(...), user=Depends(require_user)):
    # A plain `def`, so FastAPI runs it on the threadpool: the validation and the SQLite
    # commits below used to block the event loop and stall every poll in flight.
    body = _json_body(body)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected an object")
    body.pop("session_secret", None)
    # Checked before anything is written, so a bad field leaves the whole save unsaved
    # rather than half of it. See db.check_setting for what one bad value used to do.
    bad = [why for k, v in body.items()
           if not (k in SECRET_SETTINGS and v == SECRET_MASK)
           for why in [db.check_setting(k, v)] if why]
    if bad:
        raise HTTPException(status_code=400, detail=" ".join(bad))
    for k, v in body.items():
        if k in SECRET_SETTINGS and v == SECRET_MASK:
            continue                      # unchanged; do not overwrite with the mask
        if k in FOLDER_SETTINGS and isinstance(v, str):
            v = db.clean_folder(v)
        db.set(k, v)
    db.migrate_settings()

    # The MakeMKV key is not an ordinary setting: storing it registers nothing. The
    # Settings page saves it through here (only the setup wizard uses the dedicated
    # endpoint), so the write into MakeMKV's own settings.conf has to happen on this
    # path too, or registering would work in the wizard and silently not afterwards.
    if "makemkv_key" in body and body["makemkv_key"] != SECRET_MASK:
        MK.apply_key(body["makemkv_key"])
        MK.record_expiry_for(body["makemkv_key"])

    # The log files move (or stop) the moment the setting is saved, not at the next
    # restart -- a user turning them off to spare the card should not have to reboot.
    if "log_files" in body:
        SY.apply_log_setting()
        SY.component("Logs").info("Log files: %s", {
            "card": "kept on the SD card", "memory": "kept in memory until the next "
            "restart", "off": "off"}[SY.log_mode()])

    # Like the log files, the profiler follows the setting the moment it is saved: a
    # wrong URL should be found by the test button, not by waiting for a restart.
    if any(k.startswith("profiling_") for k in body):
        PROF.apply()
        SY.component("Profiling").info(
            "Profiling: %s", "sending to Grafana Cloud" if PROF.status()["uploading"] else "off")

    # Some settings stop meaning anything in direct mode -- see db.DIRECT_FORBIDS. The
    # response is the whole settings object, so a client that re-renders from it picks
    # the correction up for free; `adjusted` is there for one that wants to say why.
    adjusted = db.reconcile(body)
    MQ.poke()                             # a new broker should not wait for the next tick

    out = _redact(db.all_settings())
    if adjusted:
        out["adjusted"] = adjusted
    return out


@app.get("/api/notifications")
def notifications(user=Depends(require_user)):
    return {"events": [{"key": k, "label": label, "default": on} for k, label, on in NT.EVENTS],
            "enabled": NT.enabled_events(),
            "configured": NT.configured()}


class NotifyTest(BaseModel):
    channel: str


@app.post("/api/notifications/test")
def notifications_test(body: NotifyTest, user=Depends(require_user)):
    r = NT.test(body.channel)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error"))
    return r


@app.get("/api/profiling")
def profiling_status(user=Depends(require_user)):
    return PROF.status()


@app.post("/api/profiling/test")
def profiling_test(user=Depends(require_user)):
    r = PROF.test()
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error"))
    return r


@app.get("/api/mqtt")
def mqtt_status(user=Depends(require_user)):
    return MQ.status()


@app.post("/api/mqtt/test")
def mqtt_test(user=Depends(require_user)):
    r = MQ.test()
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error"))
    return r


class DiscordCheck(BaseModel):
    url: str = ""


@app.post("/api/notifications/discord/check")
def notifications_discord_check(body: DiscordCheck = DiscordCheck(),
                                user=Depends(require_user)):
    """Confirm a Discord webhook URL points at something real, and say what.

    Deliberately not an error: a bad URL here is the normal outcome of pasting the
    wrong half of something, and the page shows the reason next to the field rather
    than as a failure.
    """
    return NT.discord_check(body.url or None)


# ─────────────────────────────── shares ───────────────────────────────

class ShareQuery(BaseModel):
    host: str
    username: str = ""
    password: str = ""


class ShareTest(BaseModel):
    host: str
    share: str
    path: str = ""
    username: str = ""
    password: str = ""


class ShareCreate(ShareTest):
    name: str = ""


@app.exception_handler(SH.SmbToolMissing)
def _smb_tool_missing(request, exc):
    """A missing smbclient is a fixable setup problem, not a server fault.

    Unhandled it becomes a 500, which tells the user "Request failed (500)" and puts
    the only useful sentence — FileNotFoundError: 'smbclient' — in a log they will
    never read.
    """
    return JSONResponse(status_code=503, content={"detail": exc.message})


@app.get("/api/shares")
def shares_list(user=Depends(require_user)):
    """Every share, and what each kind of disc is currently pointed at.

    Returned together because the Library page draws them together: a share list with
    no indication of what writes to it is a list of network paths, and the question
    people actually have is "where do my films go".
    """
    return {"shares": db.list_shares(),
            "destinations": db.destinations(),
            "library": {k: P.library_probe(db.destination(k)[0]) for k in db.KINDS}}


@app.get("/api/system/components")
def system_components(user=Depends(require_user)):
    """Which parts of Riparr that live outside /opt/riparr are installed, and current.

    Exists because the two halves can drift silently and nothing noticed for months.
    riparr-library.service was never installed by any installer, so no box mounted its
    share at boot -- and the only symptom was a good share reported as lost, which
    looks like a network problem and sends people to re-enter credentials.
    """
    return P.system_components()


@app.post("/api/system/components/repair")
def system_components_repair(user=Depends(require_user)):
    """Install or refresh the missing parts, without a terminal.

    Only possible when the provisioning door is already present -- the service is
    unprivileged with NoNewPrivileges=yes and cannot write a unit file. On a box that
    predates the door there is genuinely no route from here, and saying so honestly is
    better than a button that fails in a way the user has to interpret.
    """
    before = P.system_components()
    if before.get("ok"):
        return {"ok": True, "message": "Everything is already installed.",
                "components": before}
    if not before.get("repairable"):
        raise HTTPException(
            status_code=503,
            detail="This box is missing the part that installs the other parts, and "
                   "that one cannot install itself — Riparr runs unprivileged and "
                   "cannot write a system file. Re-run setup from the Riparr Preparer "
                   "on your computer: it finds the box, offers 'Update it in place', "
                   "and keeps your settings, shares and history.")
    # Poll rather than return "asked": the whole point is to answer "is it fixed now".
    # Two passes when one is not enough: a box whose apply-system.sh predates it
    # refreshing itself needs one provision to install the unit that refreshes it, and
    # a second to run the refreshed script.
    after = before
    for _ in range(2):
        P.request_provision()
        deadline = time.time() + 25
        while time.time() < deadline:
            time.sleep(1)
            after = P.system_components()
            if after.get("ok"):
                return {"ok": True,
                        "message": "Installed. Everything on this box is up to date.",
                        "components": after}
    return {"ok": False,
            "message": "Riparr asked, but %d part(s) are still missing. The system log "
                       "on the Events page will say why."
                       % (after.get("missing", 0) + after.get("stale", 0)),
            "components": after}


@app.post("/api/shares/remount")
def shares_remount(user=Depends(require_user)):
    """Mount the configured shares again, without touching what is configured.

    The gap this fills: a share that dropped -- NAS asleep, router rebooted, cable --
    left a configured, correct, tested share that the box reported as lost, and the
    only route the interface offered was deleting it and adding it back. That means
    retyping credentials to fix something that was never wrong with them, and it is the
    kind of dead end that makes an appliance feel broken.

    Nothing here re-tests or re-validates: the share was already proved when it was
    added. This asks the root side to run the same idempotent mount it runs at boot.

    Waits for the result rather than returning "asked". A button that says "reconnect"
    and then leaves the page looking identical is indistinguishable from one that does
    nothing, and this is exactly the moment somebody is already suspicious.
    """
    if P.IS_CONTAINER:
        # Nothing to mount from in here, but a folder that was away may be back.
        P.library_probe_forget()
        lib = {k: P.library_status(db.destination(k)[0]) for k in db.KINDS}
        why = []
        for v in lib.values():
            if v.get("reason") and v["reason"] not in why:
                why.append(v["reason"])
        return {"ok": not why, "message": " ".join(why) or "Connected.", "library": lib}
    if not P.request_remount():
        raise HTTPException(
            status_code=503,
            detail="This box can't remount from here yet. Re-run the installer once "
                   "over SSH to add it: sudo bash /opt/riparr/tools/install.sh")

    # The mount is a systemd oneshot reached through a path unit, so there is no return
    # value to wait on. The mount script writes its status file when it finishes, so wait
    # for one newer than this request; a box whose script predates that file falls back
    # to watching the mounts themselves, as it always did.
    asked = time.time()
    lib = {}

    def check():
        nonlocal lib
        P.library_probe_forget()         # the page asks again as soon as this answers
        lib = {k: P.library_status(db.destination(k)[0]) for k in db.KINDS}
        return all(v.get("mounted") for v in lib.values())

    deadline = asked + 25
    while time.time() < deadline:
        time.sleep(0.5)
        if check():
            return {"ok": True, "message": "Reconnected.", "library": lib}
        try:
            if os.path.getmtime(P.MOUNT_STATUS) >= asked - 1:
                break
        except OSError:
            pass
    check()

    # "Any one mounted" used to count as reconnected, so a box with films on one share
    # and data discs on another said "Reconnected." while half its destinations were
    # still on the card. Say which, and why, in the NAS's own terms where there are any.
    down = [k for k, v in lib.items() if not v.get("mounted")]
    reasons = []
    for k in down:
        r = lib[k].get("reason")
        if r and r not in reasons:
            reasons.append(r)
    if reasons:
        message = " ".join(reasons)
    else:
        message = ("Riparr asked, but the share still isn't mounted. The machine is "
                   "probably asleep or off the network — rips will use the card until it "
                   "answers.")
    if len(down) < len(lib):
        message = "Partly reconnected; %s still not. %s" % (
            ", ".join(db.KINDS[k][2].lower() for k in down), message)
    return {"ok": False, "message": message, "library": lib,
            "diagnostics": "/api/system/diagnostics"}


@app.post("/api/shares/discover")
def shares_discover(user=Depends(require_user)):
    return {"hosts": SH.discover()}


@app.post("/api/shares/browse")
def shares_browse(body: ShareQuery, user=Depends(require_user)):
    return SH.list_shares(body.host, body.username, body.password)


@app.exception_handler(SH.BadPath)
def _bad_share_path(request, exc):
    """A share or folder that cannot be used. The user's typing, not a server fault."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.post("/api/shares/test")
def shares_test(body: ShareTest, user=Depends(require_user)):
    return SH.test_write(body.host, body.share, body.path, body.username, body.password)


@app.post("/api/shares")
def shares_create(body: ShareCreate, user=Depends(require_user)):
    result = SH.test_write(body.host, body.share, body.path,
                           body.username, body.password)
    if not result.get("ok"):
        raise HTTPException(status_code=400,
                            detail=result.get("error", "The write test failed"))
    # Store what was proved, not what was typed. Normalisation can move a segment from
    # the share box into the folder box -- somebody pasting `Media/Movies` into "Share"
    # gets share `Media`, folder `Movies` -- and storing the typed version would save a
    # path the write test never used.
    share, path = result["share"], result["path"]
    sid = db.add_share(body.name or SH.describe(body.host, share, path).lstrip("/"),
                       body.host, "/".join(x for x in (share, path) if x),
                       body.username, body.password)
    db.mark_share_verified(sid)
    return {"ok": True, "id": sid, "test": result}


@app.post("/api/shares/{share_id}/default")
def shares_set_default(share_id: int, user=Depends(require_user)):
    """Make a share the default: where every kind of disc goes unless pointed
    elsewhere, and the one that mounts at /srv/library.

    The mount path follows the flag, so the root side is asked to mount again; a box
    without that door is left for the Reconnect button, which says what to do.
    """
    if not db.set_default_share(share_id):
        raise HTTPException(status_code=404, detail="No such share.")
    P.request_remount()
    return {"ok": True}


@app.delete("/api/shares/{share_id}")
def shares_delete(share_id: int, user=Depends(require_user)):
    """Remove a share, and stop anything pointing at it.

    A destination naming a share that no longer exists falls back to the default one
    anyway, but leaving the dead id in settings means the page shows a blank selection
    and the next share to be given that id inherits somebody else's films.
    """
    db.delete_share(share_id)
    for kind, (share_key, _, _) in db.KINDS.items():
        if db.get(share_key) == share_id:
            db.set(share_key, None)
    # The mounts follow the table. Deleting the default promotes the next share
    # (db.delete_share), which now owns /srv/library; deleting any other leaves a
    # mount at /srv/library-<id> that nothing writes to. Without this the deleted
    # default stayed mounted as the library and direct-mode rips kept landing on it.
    P.request_remount()
    return {"ok": True}


# ─────────────────────────────── wi-fi ───────────────────────────────

class WifiConnect(BaseModel):
    ssid: str
    password: str = ""


class WifiOrder(BaseModel):
    ssids: list


@app.get("/api/wifi")
def wifi(user=Depends(require_user)):
    P.wifi_adopt()          # pick up whatever the card was written with
    st = dict(P.wifi_status())
    st["saved"] = _saved_networks()
    st["can_edit"] = P.MOCK or P.wifi_bridge_available()
    st["apply"] = P.wifi_apply_state()
    return st


def _saved_networks():
    """The saved list, without the keys.

    Every entry holds a 256-bit PSK. It is not the passphrase -- it is derived on the
    way in and the passphrase is never stored -- but it is still the credential that
    joins that network, and there is no reason for it to cross the wire back to a
    browser. The interface only ever needs the name and the order.
    """
    out = []
    for n in (db.get("wifi_networks") or []):
        if not isinstance(n, dict) or not n.get("ssid"):
            continue
        out.append({"ssid": n["ssid"],
                    "secure": bool(n.get("psk")),
                    "added_at": n.get("added_at")})
    return out


@app.post("/api/wifi/scan")
def wifi_scan(user=Depends(require_user)):
    if P.IS_CONTAINER:
        raise HTTPException(status_code=400, detail=CT.WIFI)
    nets = P.wifi_scan()
    # Only claim a band limit the hardware actually has. Most supported boards are
    # dual-band (some Wi-Fi 6); the Raspberry Pi Zero 2 W is the 2.4 GHz-only exception,
    # and even then the honest signal is "nothing on 5 GHz came back", not a promise.
    dual = any(n.get("band") in ("5", "6") for n in nets)
    note = ("5 GHz is faster and the better pick when the box and router are close."
            if dual else
            "Only 2.4 GHz networks were found — either this board has no 5 GHz radio, "
            "or none are in range.")
    return {"networks": nets, "note": note, "saved": _saved_networks()}


@app.post("/api/wifi/networks")
def wifi_network_add(body: WifiConnect, user=Depends(require_user)):
    """Remember a network. Adding one is the same operation as joining one.

    On a box with no screen those really are the same thing: a connection that does not
    survive a reboot is a connection that strands the box, and a network you cannot
    reach yet -- a friend's house you have not driven to -- has to be enterable anyway.
    So this takes an SSID that may be nowhere in range, derives the PSK, puts it at the
    top of the list and applies.
    """
    ssid = (body.ssid or "").strip()
    if not ssid:
        raise HTTPException(status_code=400, detail="A network name is required.")
    if body.password and not (8 <= len(body.password) <= 63):
        raise HTTPException(
            status_code=400,
            detail="A Wi-Fi password is between 8 and 63 characters. Leave it empty "
                   "for an open network.")
    r = P.wifi_connect(ssid, body.password)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("message", "Could not save it."))
    return {"ok": True, "message": r.get("message"), "saved": _saved_networks()}


@app.put("/api/wifi/networks")
def wifi_networks_reorder(body: WifiOrder, user=Depends(require_user)):
    """Re-order the list, or drop entries from it, by naming what should remain.

    Order is the whole feature: wpa_supplicant joins the highest-priority network it
    can see, so "prefer home over the guest network at work" is expressed here and
    nowhere else.
    """
    want = [str(x) for x in (body.ssids or [])]
    have = {n["ssid"]: n for n in (db.get("wifi_networks") or [])
            if isinstance(n, dict) and n.get("ssid")}
    if not want:
        raise HTTPException(
            status_code=400,
            detail="Riparr will not save an empty list — that would take the box off "
                   "the network with no way to put it back except a card reader.")
    ordered = [have[s] for s in want if s in have]
    if not ordered:
        raise HTTPException(status_code=400, detail="None of those networks are saved.")
    db.set("wifi_networks", ordered)
    r = P.wifi_apply()
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error", "Could not apply it."))
    return {"ok": True, "saved": _saved_networks()}


@app.post("/api/wifi/import")
def wifi_import(user=Depends(require_user)):
    """Ask the root side to read the live config and tell us what is in it.

    Deliberately an explicit call rather than a side effect of loading the page: it
    rewrites /etc/wpa_supplicant and reloads the supplicant, and a GET must not do
    that. The Network page fires it once, when it has no saved networks at all — which
    is exactly the state a freshly written card is in, with one network on it that
    Riparr has never been told about.
    """
    r = P.wifi_apply()
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error", "Could not read it."))
    return {"ok": True}


@app.get("/api/wifi/apply")
def wifi_apply_state(user=Depends(require_user)):
    """What the root side is doing, or said last. Never blocks."""
    return {"apply": P.wifi_apply_state(),
            "connected": P.wifi_status().get("ssid")}


@app.post("/api/wifi/connect")
def wifi_connect(body: WifiConnect, user=Depends(require_user)):
    return P.wifi_connect(body.ssid, body.password)


# ─────────────────────────────── queue ───────────────────────────────

def _job_out(j):
    """Shape a job row for the interface: parse the JSON column, drop the noise."""
    j = dict(j)
    if j.get("titles"):
        try:
            j["titles"] = json.loads(j["titles"])
        except (ValueError, TypeError):
            j["titles"] = []
    if j.get("episode_plan"):
        j["episode_plan"] = db.episode_plan(j)
    if j.get("album"):
        j["album"] = db.album_plan(j)
    # Which stage is running and since when. The queue's counting timer is built from
    # this against the medians: the two slowest stages of a rip -- the disc scan and
    # the decrypt pass -- can report no progress at all, so "this box usually takes
    # nine minutes and you are four minutes in" is the only number available.
    try:
        raw = json.loads(j.get("stages") or "[]")
    except (ValueError, TypeError):
        raw = []
    j["stages"] = db.job_stages(j)
    open_now = next((st for st in reversed(raw) if st.get("ended") is None), None)
    j["stage_name"] = open_now.get("name") if open_now else None
    j["stage_started"] = open_now.get("started") if open_now else None
    return j


@app.get("/api/queue")
def queue(user=Depends(require_user)):
    jobs = [_job_out(j) for j in db.list_jobs(states=db.ACTIVE_STATES)]
    # What a rip usually costs on this machine, from this machine's own history. The
    # slow half of a rip cannot report progress at all -- see db.typical_job_seconds --
    # so a fuzzy "usually done by" beats an empty space, provided it is labelled as the
    # guess it is and only offered once there is something to average.
    # Estimates are per disc family. A Blu-ray and a DVD are not the same job wearing
    # different labels -- Megamind saved for 10m40s and Arthur Christmas is four times
    # the data -- so a median that mixes them describes neither. `kind` is taken from
    # whatever is in flight, falling back to the tray, so the numbers on screen are
    # about the disc on screen.
    # Jobs that have given the disc back and are still crossing the network. Split out
    # so the page can show them as a quiet strip rather than as competing rip panels --
    # the user is watching the disc that is in the drive now, not the one on its way.
    sending = [j for j in jobs if j.get("state") in db.SENDING_STATES]
    active = next((j for j in jobs if j.get("disc_family")), None)
    kind = active.get("disc_family") if active else _tray_family()
    typical, samples = db.typical_job_seconds(kind=kind)
    stages = db.typical_stage_seconds(kind=kind)
    # Per-stage medians as well as the total. The total answers "when will this be
    # done"; the stages answer "should the fact that nothing has moved for six minutes
    # worry me", which is the question that actually gets asked.
    return {"jobs": [j for j in jobs if j.get("state") not in db.SENDING_STATES],
            "sending": sending,
            "drive_busy": bool(db.drive_busy()),
            "typical_seconds": typical, "typical_samples": samples,
            "typical_stages": stages, "typical_kind": kind,
            "stage_labels": db.stage_labels(db.get("transfer_mode") == "direct"),
            "stage_order": db.STAGE_ORDER}


def _tray_family():
    """What kind of disc is loaded, so an idle queue still estimates the right thing."""
    try:
        d = next((x for x in P.optical_drives() if x.get("present")), None)
        return RIP.disc_family(d) if d else None
    except Exception:
        return None


class RipRequest(BaseModel):
    force: bool = False


@app.post("/api/rip")
def rip_now(body: RipRequest = RipRequest(), user=Depends(require_user)):
    """Rip the disc that is in the tray, right now.

    The product had no manual verb at all before this: the only way to rip anything
    was to turn Auto Rip on and re-insert the disc. A page that correctly names the
    disc it can see and offers no way to act on it is the worst kind of broken,
    because everything on it looks like it is working.
    """
    job_id, why = RIP.enqueue(force=body.force, manual=True)
    if not job_id:
        raise HTTPException(status_code=400, detail=why)
    return {"ok": True, "job_id": job_id}


@app.post("/api/queue/{job_id}/cancel")
def rip_cancel(job_id: int, user=Depends(require_user)):
    ok, message = RIP.cancel(job_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.post("/api/queue/{job_id}/retry")
def rip_retry(job_id: int, user=Depends(require_user)):
    ok, message = RIP.resume_transfer(job_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


class VerifyRequest(BaseModel):
    mode: str = "quick"


@app.post("/api/queue/{job_id}/verify")
def rip_reverify(job_id: int, body: VerifyRequest = VerifyRequest(),
                 user=Depends(require_user)):
    """Check a finished job's file against the share again, without re-ripping.

    The read-back is the one stage that can fail for reasons that have nothing to do
    with the disc -- a NAS that went to sleep, a share that filled up, a box that ran
    out of RAM writing the temporary copy. Re-running it should not cost the forty
    minutes the rip did, and until now the only retry offered was the transfer.
    """
    if body.mode not in ("quick", "deep"):
        raise HTTPException(status_code=400, detail="Unknown verification mode.")
    ok, message = RIP.reverify(job_id, mode=body.mode)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


class DiscAnswer(BaseModel):
    title_index: int = None
    name: str = ""
    skip: bool = False
    # A season disc answers with rather more. Every field is optional and whatever is
    # left out keeps the value Riparr proposed, so the common answer -- "yes, that is
    # right" -- is still an empty body.
    season: int = None
    first_episode: int = None
    series_id: int = None
    include: List[int] = None           # title indexes to keep; None means keep all
    episode_titles: Dict[str, str] = None   # title index -> a name typed by hand
    order: List[int] = None             # title indexes, in the order they should go
    extras: Dict[str, str] = None       # extras to rip: title index -> what to call it
    specials: Dict[str, int] = None     # episode rows filed as specials: index -> S00 number
    as_film: bool = False               # a held season plan, filed as a film instead


@app.post("/api/queue/{job_id}/answer")
def rip_answer(job_id: int, body: DiscAnswer, user=Depends(require_user)):
    """The other end of the "ask me" settings: `on_unknown_disc` for the name,
    `on_ambiguous_title` for which title is the film, and `on_season_disc` for the
    episode plan. One prompt answers all of them, because a disc that needs more than
    one question asked should not need answering more than once."""
    ok, message = RIP.answer(job_id, title_index=body.title_index,
                             name=(body.name or "").strip(), skip=body.skip,
                             season=body.season, first_episode=body.first_episode,
                             series_id=body.series_id, include=body.include,
                             episode_titles=body.episode_titles, order=body.order,
                             extras=body.extras, as_film=body.as_film,
                             specials=body.specials)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.get("/api/tv/search")
def tv_search(q: str = "", user=Depends(require_user)):
    """Series matching a name, for the picker on the episode-plan prompt.

    Proxied through the box rather than called from the browser so that the only thing
    talking to TVmaze is the box -- the same reasoning as the artwork proxy, minus the
    image. Returns an empty list rather than an error when TVmaze is unreachable,
    because a box with no internet must still be able to rip and file a season.
    """
    return {"results": TV.search_series(q, limit=8), "credit": "TVmaze"}


@app.get("/api/tv/episodes")
def tv_episode_list(series_id: int, season: int = None, user=Depends(require_user)):
    """Every episode of a series, so the prompt can show what a numbering will produce."""
    eps = TV.episodes(series_id)
    if season is not None:
        eps = [e for e in eps if e["season"] == season]
    return {"episodes": eps, "credit": "TVmaze"}


@app.get("/api/tv/guide")
def tv_guide(series_id: int, season: int, user=Depends(require_user)):
    """One season's names by number, from the guide the plan numbers from (TMDB when
    there is a key, else TVmaze), and its DVD order when that differs. The episode
    prompt renames its rows from this the moment a different series or season is
    picked, so what is on screen is what accepting will file."""
    listed, numbering = RIP._guide(series_id, db.get("tmdb_api_key"))
    dvd = TV.dvd_map_for(TV.dvd_order(series_id), season) if listed else {}
    return {"names": TV.guide_names(listed, season), "numbering": numbering,
            "dvd_map": {str(k): v for k, v in dvd.items()}}


@app.post("/api/discs/{fingerprint}/rerip")
def disc_rerip(fingerprint: str, user=Depends(require_user)):
    """Re-rip a disc Riparr already knows.

    The button is pressed at the exact moment the disc is sitting on an open tray,
    because that is where a refused duplicate leaves it -- so this closes the tray
    rather than telling the user to. `_start_rerip` carries the rest.
    """
    return _start_rerip(fingerprint)


@app.post("/api/queue/{job_id}/rerip")
def rip_rerip(job_id: int, user=Depends(require_user)):
    """Read the disc again from the start, for a job whose rip is gone.

    Distinct from the disc-fingerprint form only in where the fingerprint comes from.
    A job that died before identification never got one, in which case this rips
    whatever is in the tray -- which is the best available reading of "try that again"
    when nobody, including Riparr, ever found out what that disc was.
    """
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="No such job.")
    return _start_rerip(job.get("fingerprint") or None,
                        what=job.get("title") or job.get("disc_label"))


def _start_rerip(fingerprint, what=None):
    """Pull the tray in if it is open, then queue this disc past the duplicate check.

    Two things have to be true at once and they fight each other. The duplicate check
    must not refuse this disc -- and the *disc watcher* may well get to it first, three
    seconds after the tray closes, with no idea a human asked for it. So the
    authorisation is armed on the disc rather than passed to one call: whichever path
    reaches `enqueue` first consumes it, and the loser is turned away by the
    already-working-on-a-disc guard rather than by ejecting the disc.
    """
    RIP.arm_force(fingerprint)
    RIP.hold_disc()                   # it may be mid-way through refusing this very disc
    d = next((x for x in P.optical_drives() if x.get("present")), None)
    if not d:
        ok, message = P.close_tray()
        if not ok:
            raise HTTPException(
                status_code=400,
                detail="Put %s in the tray and press Re-rip again. (%s)"
                       % (what or "the disc", message))
    job_id, why = RIP.enqueue(force=True, expect=fingerprint, manual=True)
    if not job_id:
        # The watcher beat us to it. That is a success wearing an error's clothes:
        # the disc it picked up is the one that was armed, so it is already being
        # ripped and the only correct answer is to point at that job.
        active = db.active_job()
        if active and (not fingerprint or active.get("fingerprint") in (fingerprint, "")):
            return {"ok": True, "job_id": active["id"]}
        raise HTTPException(status_code=400, detail=why)
    return {"ok": True, "job_id": job_id}


@app.get("/api/history")
def history(user=Depends(require_user)):
    """Every finished job, with what each stage cost and what can still be retried.

    History is the data page: the question it answers is "what happened, how long did
    each part take, and what can I do about it". The four retry verbs are computed
    here rather than in the browser, because whether a retry is possible depends on
    something only the box can see -- whether the staged file is still on the card.
    """
    jobs = []
    for j in db.list_jobs(states=["done", "failed", "cancelled"], limit=100):
        j = _job_out(j)                       # this is what parses `stages`
        local = j.get("local_path")
        j["local_exists"] = bool(local and os.path.exists(local))
        j["retries"] = _retries_for(j)
        jobs.append(j)
    # History spans every kind of disc, so its key is per family rather than one
    # blended median that is wrong about all of them.
    return {"jobs": jobs,
            "typical_by_kind": {k: db.typical_stage_seconds(kind=k)
                                for k in ("dvd", "bluray", "uhd")},
            "typical_stages": db.typical_stage_seconds(),
            "stage_order": db.STAGE_ORDER, "stage_labels": db.STAGE_LABEL}


def _retries_for(j):
    """Which of the four retry verbs apply to this job, and why.

    Each one is offered only when it would actually do something:

    * **Retry rip** -- the rip itself is gone or was never made, so the disc has to go
      back in. Always available on a job that did not finish; it needs the disc.
    * **Retry upload** -- the file is still staged on the card, so the expensive half
      is already paid for and this is a re-copy, not a re-rip.
    * **Retry fast verification** / **Retry deep verification** -- the file reached
      the share, so it can be checked again without touching the disc. Deep needs the
      staged copy to compare against; fast only needs the size, so it needs the staged
      copy too (that is what the size is compared *to*).
    """
    out = []
    state, local = j.get("state"), j.get("local_exists")
    landed = bool(j.get("dest_path"))
    if state != "done":
        if local:
            out.append({"action": "upload", "label": "Retry upload",
                        "why": "The rip is still on the card, so this is a re-copy "
                               "rather than a re-read of the disc."})
        out.append({"action": "rip", "label": "Retry rip", "needs_disc": True,
                    "why": "Put the disc back in the tray and Riparr will read it "
                           "again from the start."})
    if landed and local:
        done_mode = j.get("verified_mode")
        out.append({"action": "verify-quick", "label": "Retry fast verification",
                    "why": "Compares the size on your library against the rip. "
                           "Seconds, and it catches a truncated transfer."})
        out.append({"action": "verify-deep", "label": "Retry deep verification",
                    "why": ("Reads the whole file back and hashes it. Slow, and it "
                            "needs as much free space again as the film."
                            + (" This one has only ever been size-checked."
                               if done_mode == "quick" else ""))})
    return out


@app.get("/api/discs")
def discs(user=Depends(require_user)):
    return {"discs": db.list_discs()}


@app.delete("/api/discs/{fingerprint}")
def disc_forget(fingerprint: str, user=Depends(require_user)):
    db.forget_disc(fingerprint)
    return {"ok": True}


# ─────────────────────────────── makemkv ───────────────────────────────

class MakeMKVKey(BaseModel):
    key: str


class MakeMKVInstall(BaseModel):
    accept_eula: bool = False


@app.get("/api/makemkv")
def makemkv(user=Depends(require_user)):
    return MK.info()


@app.get("/api/makemkv/sites")
def makemkv_sites_state(user=Depends(require_user)):
    """Whatever is known right now, without waiting for anything.

    The General settings page draws before this has an answer and polls here until it
    does, so this must never block -- that is the whole point of the split.
    """
    sites, checking = MK.site_status()
    return {"sites": sites, "checking": checking}


@app.post("/api/makemkv/sites")
def makemkv_sites(user=Depends(require_user)):
    """Re-probe now and wait for the result.

    The only path that is allowed to block on somebody else's web server, because it
    is the one the user asked for by pressing "Check again".
    """
    sites, checking = MK.site_status(force=True, wait=True)
    return {"sites": sites, "checking": checking}


@app.post("/api/makemkv/install")
def makemkv_install(body: MakeMKVInstall, user=Depends(require_user)):
    """Refuses without consent. MakeMKV's EULA is between the user and GuinpinSoft (D14)."""
    r = MK.start_install(body.accept_eula)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r["error"])
    db.set("makemkv_eula_accepted_at", int(time.time()))
    return r


@app.get("/api/makemkv/install")
def makemkv_install_status(user=Depends(require_user)):
    return MK.install_status()


# ── full-disc backup's DVD half ──
# MakeMKV backs up Blu-ray and UHD itself. DVDs need dvdbackup and libdvdcss, which the
# root side installs through its own one-way door (backup.py explains why).

@app.get("/api/backup/tools")
def backup_tools(user=Depends(require_user)):
    return BK.status()


@app.post("/api/backup/tools")
def backup_tools_install(user=Depends(require_user)):
    r = BK.request_install()
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


# ── music CDs ──
# cd-paranoia, flac, lame, cd-info and bsdtar, all from Debian, through their own door.

@app.get("/api/music/tools")
def music_tools(format: str = "", user=Depends(require_user)):
    """For the format the page is showing, which may not be saved yet."""
    return MU.status(format or db.get("music_format"))


@app.get("/api/music/formats")
def music_formats(user=Depends(require_user)):
    """Every format and its quality choices, so the page draws them from the same
    table the encoder uses."""
    return {"formats": [{"id": k, "label": v["label"], "ext": v["ext"],
                         "lossless": v["lossless"], "default": v["default"],
                         "qualities": [{"id": q, "label": l} for q, l in v["qualities"]]}
                        for k, v in MU.FORMATS.items()]}


class MusicToolsRequest(BaseModel):
    format: str = ""


@app.post("/api/music/tools")
def music_tools_install(body: MusicToolsRequest = MusicToolsRequest(),
                        user=Depends(require_user)):
    r = MU.request_install(body.format or db.get("music_format"))
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@app.get("/api/makemkv/renewal")
def makemkv_renewal(user=Depends(require_user)):
    """A key renewal the page has not mentioned yet. Asked once, when the page loads."""
    return {"renewal": MK.renewal_notice()}


@app.post("/api/makemkv/renewal/dismiss")
def makemkv_renewal_dismiss(user=Depends(require_user)):
    MK.dismiss_renewal_notice()
    return {"ok": True}


class PowerAction(BaseModel):
    action: str


@app.post("/api/system/power")
def system_power(body: PowerAction, user=Depends(require_user)):
    """Restart or shut down the box.

    The enclosure has no power button, so without this the only way to stop the box is
    to pull the cable — which is how a running Linux system loses a filesystem.
    """
    ok, message = P.power_action(body.action)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "action": body.action, "message": message}


@app.get("/api/system/power")
def system_power_status(user=Depends(require_user)):
    """What a power-button press is waiting for. Polled by the banner every few seconds,
    so it does not go through /api/status and its dozen hardware probes."""
    return PWR.status()


@app.post("/api/system/power/cancel")
def system_power_cancel(user=Depends(require_user)):
    ok, message = PWR.cancel()
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.get("/api/artwork")
def artwork_lookup(label: str = "", user=Depends(require_user)):
    """Cover art for a disc label, only when the match is beyond doubt.

    Returns `{"ok": false}` far more often than not, and that is the intended
    behaviour: a confidently wrong poster is worse than a plain background.
    """
    if not db.get("disc_artwork", True):
        return {"ok": False, "reason": "disabled"}
    hit = ART.look_up(label)
    if not hit:
        return {"ok": False}
    return {"ok": True, "title": hit["title"], "confidence": hit["confidence"],
            "image": "/api/artwork/image/%s" % hit["token"]}


@app.get("/api/artwork/image/{token}")
def artwork_image(token: str, user=Depends(require_user)):
    """Proxy the matched image.

    The caller passes a token this process issued, never a URL: an endpoint that
    fetches whatever it is handed is an open proxy sitting inside somebody's LAN.
    Cached in the browser for a day -- it is decoration, and the disc will be gone
    long before it goes stale.
    """
    blob, ctype = ART.image_bytes(token)
    if not blob:
        raise HTTPException(status_code=404, detail="No image for that token.")
    return Response(content=blob, media_type=ctype,
                    headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/system/usb-host")
def system_usb_host(user=Depends(require_user)):
    """Make both USB-C sockets able to host the drive, then restart.

    The board has two sockets that look identical and only one can host. The other
    enumerates nothing and logs nothing, so it reads as a dead drive rather than a
    wrong port. Rather than explain that, offer to fix it.
    """
    ok, message = P.usb_host_fix()
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}


@app.get("/api/makemkv/beta-key")
def makemkv_beta_key(refresh: bool = False, user=Depends(require_user)):
    """The beta key GuinpinSoft publishes, fetched so the user does not have to.

    MakeMKV is free during beta behind a key that rolls over roughly monthly. Reading
    it off a forum and noticing when it lapses is a chore the box is better placed to
    do than its owner.
    """
    return MK.beta_key(force=refresh)


@app.post("/api/makemkv/key")
def makemkv_key(body: MakeMKVKey, user=Depends(require_user)):
    """Save the key *and* register it. Those used to be the same call doing only the first.

    Registration is local -- it writes app_Key into MakeMKV's own settings.conf -- so it
    works whether or not makemkv.com is reachable. The expiry is then re-derived from
    whatever source is already cached, so the countdown starts from the key just entered
    rather than waiting for the next scheduled lookup.
    """
    key = body.key.strip()
    bad = db.check_setting("makemkv_key", key)
    if bad:
        raise HTTPException(status_code=400, detail=bad)
    db.set("makemkv_key", key)

    ok, message = MK.apply_key(key)

    # Cache-only: the user is waiting on this response, and a slow forum must not be in
    # the way of a key they have already pasted in.
    MK.record_expiry_for(key)

    return {"ok": ok, "registered": ok, "message": message,
            "expires": db.get("makemkv_key_expires") or None,
            "stale": bool(db.get("makemkv_key_stale"))}


@app.get("/api/makemkv/keydb")
def keydb_status(user=Depends(require_user)):
    """Whether there is a KEYDB.cfg and how big it is. Its contents never come back out."""
    return KEYDB.status()


@app.put("/api/makemkv/keydb")
async def keydb_upload(request: Request, user=Depends(require_user)):
    """The file itself as the request body, so it is written as it arrives rather than
    buffered: python-multipart would spool it to /tmp, which is memory on some boards."""
    length = request.headers.get("content-length") or ""
    try:
        return await KEYDB.store(request.stream(),
                                 int(length) if length.isdigit() else None)
    except KEYDB.Refused as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail="Riparr couldn't save the file (%s)." % e)


@app.delete("/api/makemkv/keydb")
def keydb_remove(user=Depends(require_user)):
    KEYDB.remove()
    return KEYDB.status()


# ─────────────────────────────── updates ───────────────────────────────

@app.get("/api/update")
def update_check(user=Depends(require_user)):
    return updater.check()


@app.post("/api/update/install")
def update_install(user=Depends(require_user)):
    """Ask the root side for the latest release and come straight back.

    The install itself -- download, checksum, provenance, unpack, pip, swap, restart
    -- runs as root in riparr-update.service and takes minutes on a Zero 2 W. Holding
    an HTTP request open for that is how a proxy or a browser turns a working update
    into "the request failed"; the page polls GET /api/update/install instead.
    """
    return updater.install()


@app.get("/api/update/install")
def update_install_state(user=Depends(require_user)):
    """What the root side says about the update it was asked for, or null."""
    return {"state": P.update_state()}


# ─────────────────────────── config backup ───────────────────────────

@app.get("/api/config/export")
def config_export(user=Depends(require_user)):
    s, omitted = db.without_secrets(db.all_settings())
    return JSONResponse(
        {"version": __version__, "exported_at": int(time.time()),
         "settings": s, "omitted": omitted, "shares": db.list_shares()},
        headers={"Content-Disposition": 'attachment; filename="riparr-config.json"'})


@app.post("/api/config/import")
def config_import(body: Any = Body(...), user=Depends(require_user)):
    """Restore settings *and* shares, and say plainly what could not be restored.

    This used to import settings, ignore the `shares` list it had itself exported, and
    answer `{"ok": true}` -- so restoring onto a fresh box looked like it had worked,
    and the share, which is the one thing without which nothing rips, was quietly not
    there.

    Share passwords are deliberately not exported, so a restored share arrives without
    one and is reported as needing it rather than being silently created broken. That
    keeps the export file from being a credential for your NAS on top of everything else
    it already carries.
    """
    body = _json_body(body)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected an object")

    # The same three steps a backup restore takes (system._apply), so the two doors
    # cannot drift apart again.
    settings = body.get("settings") or {}
    n, rejected = SY.restore_settings(settings)
    restored, need_password = SY.restore_shares(body.get("shares") or [])
    discs = SY.restore_discs(body.get("discs") or [])

    parts = ["%d setting%s restored" % (n, "" if n == 1 else "s")]
    if rejected:
        parts.append("%d skipped (%s)" % (len(rejected), " ".join(rejected.values())))
    if restored:
        parts.append("%d share%s restored" % (len(restored),
                                              "" if len(restored) == 1 else "s"))
    if need_password:
        parts.append("re-enter the password for %s before it can be used"
                     % ", ".join(need_password))
    secrets = db.still_needed(body.get("omitted"))
    if secrets:
        parts.append("these were left out of the file and have to be entered again: %s"
                     % ", ".join(secrets))
    if discs:
        parts.append("%d disc%s remembered" % (discs, "" if discs == 1 else "s"))
    return {"ok": True, "settings_imported": n, "rejected": rejected,
            "shares_restored": restored, "shares_need_password": need_password,
            "discs": discs, "message": ". ".join(parts) + "."}


# ──────────────────── system: tasks, events, logs, backups ────────────────────

@app.get("/api/system/tasks")
def system_tasks(user=Depends(require_user)):
    return {"scheduled": SY.task_list(), "queue": SY.task_history(limit=20)}


@app.post("/api/system/tasks/{name}")
def system_task_run(name: str, user=Depends(require_user)):
    r = SY.run_task(name, trigger="manual")
    if r is None:
        raise HTTPException(status_code=404, detail="No such task")
    return r


@app.get("/api/system/events")
def system_events(limit: int = 50, offset: int = 0, levels: str = "",
                  user=Depends(require_user)):
    wanted = [l for l in levels.split(",") if l] or None
    return SY.events(limit=min(limit, 200), offset=offset, levels=wanted)


@app.delete("/api/system/events")
def system_events_clear(user=Depends(require_user)):
    SY.clear_events()
    return {"ok": True}


@app.get("/api/system/logs")
def system_logs(user=Depends(require_user)):
    return {"mode": SY.log_mode(), "path": SY.log_dir(), "files": SY.log_files()}


@app.get("/api/system/logs/{name}")
def system_log_download(name: str, user=Depends(require_user)):
    path = SY.log_path(name)
    if not path:
        raise HTTPException(status_code=404, detail="No such log file")
    return FileResponse(path, media_type="text/plain", filename=name)


@app.get("/api/system/diagnostics")
def system_diagnostics(user=Depends(require_user)):
    """Everything we would ask for to diagnose a box, in one zip, secrets removed."""
    name, data = DIAG.build()
    SY.component("Logs").info("Diagnostics downloaded (%d KB)", len(data) // 1024)
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


@app.delete("/api/system/logs")
def system_logs_clear(user=Depends(require_user)):
    return {"ok": True, "deleted": SY.delete_log_files()}


@app.get("/api/system/backups")
def system_backups(user=Depends(require_user)):
    return {"path": SY.BACKUP_DIR, "keep": SY.BACKUP_KEEP, "backups": SY.backups()}


@app.post("/api/system/backups/upload")
def system_backup_upload(file: UploadFile = File(...), user=Depends(require_user)):
    # `def` for the same reason as put_settings: parsing and unpacking the zip is blocking
    # work, and the threadpool is where FastAPI puts blocking work.
    r = SY.import_backup(file.filename or "upload", file.file.read())
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("error", "Restore failed"))
    return r


@app.post("/api/system/backups")
def system_backup_create(user=Depends(require_user)):
    return SY.create_backup(kind="manual")


@app.get("/api/system/backups/{name}")
def system_backup_download(name: str, user=Depends(require_user)):
    path = SY.backup_path(name)
    if not path:
        raise HTTPException(status_code=404, detail="No such backup")
    return FileResponse(path, media_type="application/zip", filename=name)


@app.post("/api/system/backups/{name}/restore")
def system_backup_restore(name: str, user=Depends(require_user)):
    r = SY.restore_backup(name)
    if not r.get("ok"):
        raise HTTPException(status_code=404 if r.get("missing") else 400,
                            detail=r.get("error", "Restore failed"))
    return r


@app.delete("/api/system/backups/{name}")
def system_backup_delete(name: str, user=Depends(require_user)):
    if not SY.delete_backup(name):
        raise HTTPException(status_code=404, detail="No such backup")
    return {"ok": True}


# ─────────────────────────────── metrics ───────────────────────────────

@app.get("/metrics")
def metrics(request: Request):
    """For Prometheus. Outside /api because it answers to a token of its own, not to the
    login or the gate: see riparr/metrics.py."""
    want = WEB.metrics_token()
    if not want:
        raise HTTPException(status_code=404, detail="Metrics are off. Set "
                            "RIPARR_METRICS_TOKEN in riparr.conf to turn them on.")
    if not WEB.bearer_matches(request.headers.get("authorization"), want):
        raise HTTPException(status_code=401, detail="Metrics need their bearer token.",
                            headers={"WWW-Authenticate": "Bearer"})
    return Response(MET.render(), headers={"Content-Type": MET.CONTENT_TYPE})


# ─────────────────────────────── static ───────────────────────────────

class RevalidatingStatic(StaticFiles):
    """Static files the browser must revalidate rather than assume.

    With no Cache-Control at all, browsers apply a heuristic freshness lifetime and
    happily serve a stale app.js for hours -- so an upgraded box keeps showing the old
    interface and the user is told to "hard refresh", which is not an answer an
    appliance gets to give. `no-cache` does not mean "do not store": the file is still
    cached, it is just revalidated, so the normal case is a 304 with no body. On a LAN
    that is free, and a plain reload always shows the version that is installed.
    """

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", RevalidatingStatic(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/{path:path}")
def spa(path: str):
    """Client-side routing: unknown paths return the shell, not a 404.

    The file lookup is contained to STATIC. `os.path.join` on an attacker path with
    `../` in it happily walks out of the static directory, and FileResponse would then
    serve any file the service account can read — the database (session secret, password
    hashes, the share password) included, with no login. So resolve the real path and
    refuse anything that is not inside STATIC, the same guard system.py already uses for
    log and backup downloads. Falling through to the shell is the right refusal here:
    a traversal attempt is not a route, so it gets the same answer any other non-file
    path does rather than a 403 that confirms the file exists.
    """
    if path.startswith("api/"):
        raise HTTPException(status_code=404, detail="No such endpoint")
    if path:
        candidate = os.path.realpath(os.path.join(STATIC, path))
        root = os.path.realpath(STATIC)
        if (candidate == root or candidate.startswith(root + os.sep)) \
                and os.path.isfile(candidate):
            return FileResponse(candidate)
    return FileResponse(os.path.join(STATIC, "index.html"))
