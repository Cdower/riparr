#!/bin/bash
# Mount every share a rip could be written to, so MakeMKV can write straight to it.
#
# Why this exists: on the reference board the SD card is the *slowest* thing in the
# pipeline. Measured, 600 MB, 2026-08-26:
#
#     write to the card         9.4 MB/s
#     write through this mount  18.0 MB/s
#     read back through it      17.8 MB/s
#
# So writing the rip straight to the NAS is not a workaround for a small card, it is
# roughly twice as fast -- and it removes the card as a size limit, which is the only
# reason a 22 GiB Blu-ray could not be ripped on a 32 GB card.
#
# Why *every* share: films and television can be sent to different machines. Mounting
# only the default one meant the second destination silently lost the fast path and
# staged every rip on the card, with nothing anywhere saying so. The default share
# keeps /srv/library -- that path is baked into installed unit files and into every box
# already running -- and each additional share is mounted at /srv/library-<id> beside
# it, matching platform.library_mount().
#
# Run by systemd as root via `ExecStartPre=+`, because mounting needs privileges the
# service account does not have and must never be given. Idempotent: an existing mount
# is left alone. Never fails the unit -- a box that will not start because a NAS is
# asleep is worse than a box that falls back to the card.
set -uo pipefail

DB="${RIPARR_DB:-/var/lib/riparr/riparr.db}"
MOUNT="${RIPARR_LIBRARY_MOUNT:-/srv/library}"
PY="${RIPARR_PYTHON:-python3}"

# Everything this script says also goes to a file the web service can read. journald
# alone was not enough: Armbian keeps it in RAM, the service account cannot read it, and
# so the one line that said *why* a share would not mount -- the mount error -- was the
# one line nobody could get to. A customer's LinkStation spent a week reported as
# "probably asleep" while that line sat in a journal no-one could open.
#
# Both files go in root's own status directory (packaging/status-lib.sh says why), never
# beside the database: that directory is the service's, this runs as root, and a log file
# replaced by a link there would have root writing wherever the link points. It is in
# memory, so what a mount said is kept until the next restart and never wears the card.
STATUS_DIR="${RIPARR_STATUS_DIR:-/run/riparr-status}"
[ -d "$STATUS_DIR" ] || install -d -m 0755 "$STATUS_DIR" 2>/dev/null
MLOG="$STATUS_DIR/mount.txt"
# One line per share this run looked at: id, ok, epoch, SMB version, address, error.
# platform.mount_status() reads it, so the page can say the reason instead of guessing.
STATUS="$STATUS_DIR/mount-status.tsv"
STATUS_NEW=""

log() {
  echo "riparr-mount: $*"
  [ -d "$STATUS_DIR" ] && echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$MLOG" 2>/dev/null
  return 0
}
status() { STATUS_NEW+="$1"$'\t'"$2"$'\t'"$(date +%s)"$'\t'"$3"$'\t'"$4"$'\t'"${5//[$'\t\n']/ }"$'\n'; }
finish() {
  # Capped: the last 400 lines is far more boots and reconnects than anyone reads, and
  # this is memory the box has little of.
  if [ -f "$MLOG" ]; then
    tail -n 400 "$MLOG" > "$MLOG.tmp" 2>/dev/null && mv -f "$MLOG.tmp" "$MLOG"
    chmod 0644 "$MLOG" 2>/dev/null
  fi
  if [ -n "$STATUS_NEW" ] && [ -d "$STATUS_DIR" ]; then
    printf '%s' "$STATUS_NEW" > "$STATUS.tmp" && chmod 0644 "$STATUS.tmp" && mv -f "$STATUS.tmp" "$STATUS"
  fi
}
trap finish EXIT

[ -x "$PY" ] || PY=python3
command -v mount.cifs >/dev/null || { log "cifs-utils is not installed; skipping"; exit 0; }

# One line per share to mount: id<TAB>is_default<TAB>host<TAB>share<TAB>user<TAB>domain.
# Only shares something is actually configured to write to -- mounting a share nothing
# points at is pointless, and every mount is a socket to a NAS we would rather let
# sleep.
# Read-only, and not at all if the database is not there yet. This runs as root, and a
# plain sqlite3.connect() *creates* a missing file: on a fresh box apply-system.sh starts
# this unit before riparr.service has ever run, so the database came into existence
# empty and owned by root, and the service -- which runs as riparr -- died on its first
# write with "attempt to write a readonly database". Every fresh install since this unit
# was started at install time, on every platform.
[ -f "$DB" ] || { echo "riparr-mount: no database yet; skipping"; exit 0; }
ROWS=$("$PY" - "$DB" <<'PYEOF'
import json, sqlite3, sys

def setting(c, key, default=None):
    try:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default
    except Exception:
        return default

try:
    c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
    c.row_factory = sqlite3.Row
    shares = {r["id"]: r for r in c.execute("SELECT * FROM shares")}
    default = c.execute(
        "SELECT id FROM shares ORDER BY is_default DESC, id LIMIT 1").fetchone()
except Exception:
    raise SystemExit(0)
if not shares or not default:
    raise SystemExit(0)
default_id = default["id"]

# What a row may say before any of it reaches a mount command or a credentials file.
# The rows come from the service's database, which the service account writes, and
# this runs as root: a host with a comma in it would become a mount option, a user or
# password with a newline would add a line to the credentials file. Anything that
# does not fit is skipped and named on stderr, never "cleaned up".
import re
HOST_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,253}$")   # DNS names, NetBIOS names (underscores), IPv4, IPv6
SHARE_OK = re.compile(r"^[^\x00-\x1f\x7f/\\,]{1,80}$")
DOMAIN_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CRED_OK = re.compile(r"^[^\x00-\x1f\x7f]{0,255}$")                # one line, any printable


def refuse(sid, why):
    print("riparr-mount: share %s skipped: %s" % (sid, why), file=sys.stderr)


wanted = []
# Every destination kind in db.KINDS. Music was added after films and television, and a
# list that names them by hand is a list that silently stops mounting the next one --
# which is exactly what happened to data discs: added to db.KINDS, never added here, so
# a data destination on its own share was never mounted at all. So ask the settings for
# every *_share_id rather than naming them; one that was never set uses the default,
# which is added below anyway.
try:
    keys = [r[0] for r in c.execute(
        "SELECT key FROM settings WHERE key LIKE '%\\_share\\_id' ESCAPE '\\'")]
except Exception:
    keys = []
for key in sorted(set(keys) | {"movie_share_id", "tv_share_id", "music_share_id",
                               "data_share_id"}):
    sid = setting(c, key)
    sid = sid if sid in shares else default_id
    if sid not in wanted:
        wanted.append(sid)
if default_id not in wanted:
    wanted.append(default_id)

for sid in wanted:
    # It ends up in the path of the mount, and SQLite keeps whatever it was given.
    if type(sid) is not int or sid <= 0:
        refuse(repr(sid)[:40], "its id is not a number"); continue
    r = shares[sid]
    share = (r["path"] or "").strip("/").split("/")[0]
    user, dom = r["username"] or "", "-"
    for sep in ("\\", "/"):
        if sep in user:
            dom, _, user = user.partition(sep); break
    else:
        if "@" in user:
            user, _, dom = user.partition("@")
    if not (r["host"] and share):
        continue
    if not HOST_OK.fullmatch(r["host"]):
        refuse(sid, "host %r is not a host name or address" % r["host"]); continue
    if not SHARE_OK.fullmatch(share):
        refuse(sid, "share name %r has a character a mount cannot take" % share); continue
    if dom != "-" and not DOMAIN_OK.fullmatch(dom):
        refuse(sid, "domain %r is not a domain name" % dom); continue
    if not CRED_OK.fullmatch(user or "") or not CRED_OK.fullmatch(r["password"] or ""):
        refuse(sid, "the user name or password spans more than one line"); continue
    print("\t".join([str(sid), "1" if sid == default_id else "0",
                     r["host"], share, user or "-", dom or "-"]))
PYEOF
) || { log "could not read the shares"; exit 0; }

# What is mounted at a path, as mount.cifs names it: //host/share. Lower-cased, because
# SMB hosts and share names are case-insensitive and the kernel reports what it was given.
source_at() { findmnt -n -o SOURCE "$1" 2>/dev/null | head -n1 | tr '[:upper:]' '[:lower:]'; }
lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# First, what should no longer be mounted. The default keeps $MOUNT and every other
# wanted share keeps $MOUNT-<id>, so a mount at any other $MOUNT-* is a share that was
# deleted, or that nothing points at any more, or that became the default and moved.
# Left behind it holds a socket open to a NAS nothing writes to -- and the same NAS
# mounted twice is how "already mounted" was first noticed to be the wrong question.
WANTED=$'\n'
while IFS=$'\t' read -r SID ISDEF _rest; do
  [[ "${SID:-}" =~ ^[0-9]+$ ]] || continue
  if [ "$ISDEF" = "1" ]; then WANTED+="$MOUNT"$'\n'; else WANTED+="$MOUNT-$SID"$'\n'; fi
done <<< "$ROWS"
for m in "$MOUNT" "$MOUNT"-*; do
  [ -d "$m" ] && mountpoint -q "$m" || continue
  case "$WANTED" in *$'\n'"$m"$'\n'*) continue;; esac
  log "unmounting $m: nothing is configured to write there any more"
  umount -l "$m" 2>/dev/null || log "could not unmount $m"
done

[ -n "$ROWS" ] || { log "no share configured; skipping"; exit 0; }

# Where a share's server actually is. mount.cifs asks DNS and nothing else, but the name
# people type is often a Windows network name -- `mothership`, `TOWER`, `DS920` -- that
# only answers a NetBIOS broadcast. smbclient asks both, so the share's Test button
# passed while this mount failed on every boot, silently, and the interface blamed a
# sleeping NAS. Found on the reference box 2026-10-12. So: DNS (which includes mDNS for
# .local), then NetBIOS, and mount by the address with the typed name kept in the UNC.
resolve() {
  local h="$1" a=""
  if [[ "$h" =~ ^[0-9.]+$ || "$h" == *:* ]]; then echo "$h"; return; fi
  a=$(getent ahostsv4 "$h" 2>/dev/null | awk 'NR==1{print $1}')
  if [ -z "$a" ]; then
    # A NetBIOS name query, asked directly. nmblookup would do it, but it lives in
    # samba-common-bin, which smbclient does not pull in and which brings Samba's whole
    # Python stack with it -- for one 50-byte broadcast.
    a=$("$PY" - "$h" 2>/dev/null <<'NBEOF'
import os, socket, struct, sys

def nbns(name, timeout=2.0):
    n = name.upper()[:15].ljust(15) + "\x00"
    enc = "".join(chr(0x41 + (ord(c) >> 4)) + chr(0x41 + (ord(c) & 15)) for c in n)
    tid = int.from_bytes(os.urandom(2), "big")
    q = (struct.pack(">HHHHHH", tid, 0x0110, 1, 0, 0, 0)
         + b"\x20" + enc.encode("latin-1") + b"\x00" + struct.pack(">HH", 0x20, 1))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(timeout)
    try:
        s.sendto(q, ("255.255.255.255", 137))
        while True:
            data, _ = s.recvfrom(1024)
            if len(data) < 62 or struct.unpack(">H", data[:2])[0] != tid:
                continue
            if not (data[2] & 0x80) or data[3] & 0x0F:     # not a response, or an error
                continue
            return socket.inet_ntoa(data[58:62])           # header 12 + name 34 + 10 + flags 2
    except OSError:
        return ""
    finally:
        s.close()

print(nbns(sys.argv[1]))
NBEOF
)
    # stderr: stdout is the answer, and the caller captures it.
    [ -n "$a" ] && log "$h is a network name, not a DNS one; found it at $a" >&2
  fi
  echo "$a"
}

while IFS=$'\t' read -r SID ISDEF HOST SHARE USER DOMAIN; do
  [[ "${SID:-}" =~ ^[0-9]+$ ]] || continue
  if [ "$ISDEF" = "1" ]; then TARGET="$MOUNT"; else TARGET="$MOUNT-$SID"; fi
  WANT="//$HOST/$SHARE"

  # Idempotent means "the right share is there", not "something is there". The default
  # can move to another NAS, and the old one used to stay at $MOUNT because this only
  # asked whether the path was a mountpoint -- so after a change of default every
  # direct-mode rip landed on the wrong machine until the next reboot.
  if mountpoint -q "$TARGET"; then
    HAVE=$(source_at "$TARGET")
    if [ "$HAVE" = "$(lower "$WANT")" ]; then
      log "already mounted at $TARGET"; status "$SID" 1 "" "" ""; continue
    fi
    log "$TARGET holds ${HAVE:-another share}; replacing it with $WANT"
    umount -l "$TARGET" 2>/dev/null || {
      log "could not unmount $TARGET"
      status "$SID" 0 "" "" "another share is still mounted there and would not unmount"
      continue; }
  fi

  # The share row holds the password, so it is read here and written only to a 0600
  # file. Never on a command line: /proc/*/cmdline is world-readable.
  #
  # An operator who would rather the default share's password were not in the
  # service's database at all can hand it to the unit as a systemd credential instead
  # (packaging/examples/library-credentials.conf): LoadCredential= puts it in
  # $CREDENTIALS_DIRECTORY, root-readable, for the life of the unit. When it is there
  # it is used for the default share, in mount.cifs's own format, as it is.
  CRED=$(mktemp "${RIPARR_RUN_DIR:-/run}/riparr-cred.XXXXXX") || continue
  chmod 600 "$CRED"
  if [ "$ISDEF" = "1" ] && [ -n "${CREDENTIALS_DIRECTORY:-}" ] \
     && [ -r "$CREDENTIALS_DIRECTORY/library.cred" ]; then
    log "using the library.cred credential for the default share"
    cat "$CREDENTIALS_DIRECTORY/library.cred" >> "$CRED"
  else
  "$PY" - "$DB" "$SID" >> "$CRED" <<'PYEOF'
import sqlite3, sys
c = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True); c.row_factory = sqlite3.Row
r = c.execute("SELECT * FROM shares WHERE id=?", (int(sys.argv[2]),)).fetchone()
user = (r["username"] or "") if r else ""
for sep in ("\\", "/"):
    if sep in user:
        _, _, user = user.partition(sep); break
else:
    if "@" in user:
        user = user.partition("@")[0]
print("username=%s" % user)
print("password=%s" % ((r["password"] if r else "") or ""))
PYEOF
  [ "$DOMAIN" != "-" ] && echo "domain=$DOMAIN" >> "$CRED"
  fi

  UID_R=$(id -u riparr 2>/dev/null || echo 0)
  GID_R=$(id -g riparr 2>/dev/null || echo 0)
  mkdir -p "$TARGET"

  # `soft` so a NAS that goes away returns an error instead of wedging the rip in
  # uninterruptible sleep -- D4 says the cable gets pulled, and a hung mount is the one
  # state this appliance cannot recover from on its own.
  #
  # `iocharset=utf8` because the kernel's default is not: Armbian builds cifs with
  # CONFIG_NLS_DEFAULT=iso8859-1, so every UTF-8 filename was read as Latin-1, one
  # character per byte. "Ein Münchner im Himmel" reached the NAS as "Ein MÃ¼nchner im
  # Himmel", and verification -- which goes through smbclient, in UTF-8 -- then could
  # not find the file it had just written and failed the rip.
  BASE="credentials=$CRED,uid=$UID_R,gid=$GID_R,file_mode=0664,dir_mode=0775,soft,noatime"
  # With a way back: a kernel that has neither utf8 built in nor nls_utf8 to load refuses
  # the whole mount over this one option, and a share that worked yesterday must not stop
  # working over a name nobody on that box has typed.
  CS=",iocharset=utf8"
  ADDR=$(resolve "$HOST")
  if [ -z "$ADDR" ]; then
    log "could not find $HOST by DNS or by network name — rips bound for it will stage on the card instead"
    status "$SID" 0 "" "" "could not find $HOST by DNS or by network name"
    rm -f "$CRED"; continue
  fi
  # The address came from getent or a NetBIOS answer, not from the database -- but it
  # is about to become a mount option, so it has to look like an address.
  case "$ADDR" in
    *[!0-9A-Fa-f.:]*) log "ignoring an address that is not one: $ADDR"; ADDR="$HOST" ;;
  esac
  [ "$ADDR" != "$HOST" ] && BASE="$BASE,ip=$ADDR"

  # Newest first, down to SMB 1. 2.1 used to be the floor, and that left out every NAS
  # whose Samba predates 4.0 -- Buffalo LinkStations, older WD and Zyxel boxes -- which
  # speak 2.0 at best. smbclient negotiates 2.0 happily, so the share's Test passed and
  # the page said "verified just now" beside "Not connected", for ever. SMB 1 is last and
  # only reached when nothing newer answers; it is logged as such so it can be fixed on
  # the NAS rather than lived with.
  DONE=0; ERR=""; ERRS=""; USED=""; FIRST=""
  for VERS in 3.1.1 3.0 2.1 2.0 1.0; do
    # Keep the error: thrown away, every failure here looked like a NAS that was off.
    if ERR=$(mount -t cifs "//$HOST/$SHARE" "$TARGET" -o "$BASE$CS,vers=$VERS" 2>&1); then
      DONE=1; USED=$VERS; break
    fi
    # error(79) is ELIBACC, which is how cifs says it could not load the character set.
    case "$ERR" in
      *"error(79)"*)
        log "this kernel has no utf8 character set; mounting //$HOST/$SHARE without it, so accented names may come out wrong"
        CS=""
        if ERR=$(mount -t cifs "//$HOST/$SHARE" "$TARGET" -o "$BASE$CS,vers=$VERS" 2>&1); then
          DONE=1; USED=$VERS; break
        fi ;;
    esac
    ERR=${ERR:-no error given}
    ERRS+="SMB $VERS: ${ERR//$'\n'/ }; "
    # The newest version's answer is the one to report: what SMB 1 says on a kernel
    # built without it ("Invalid argument") explains nothing about this NAS.
    [ -n "$FIRST" ] || FIRST=$ERR
    case "$ERR" in
      # Wrong password or no such share: the server understood this version well
      # enough to answer. Older versions will only say the same thing, and each try is
      # another failed login in the NAS's log -- some lock the account after a few.
      *"error(13)"*|*"error(2)"*) FIRST=$ERR; break ;;
      # Nothing answered at all. No version will do better, and five timeouts in a row
      # is a Reconnect button that spins for a minute.
      *"error(110)"*|*"error(113)"*|*"error(115)"*|*"error(111)"*) break ;;
    esac
  done

  # "Invalid argument" is about the options, not the NAS: some kernel and NAS pairs refuse
  # noatime, or want the owner forced and byte-range locks left alone, and every version
  # above then fails the same way. Found on a Buffalo LinkStation (#16), where mounting
  # by hand with these worked. So once more, plainly: first letting the two ends agree a
  # version between themselves, then the oldest ones by name.
  if [ "$DONE" = 0 ] && [[ "$ERRS" == *"error(22)"* ]]; then
    PLAIN="${BASE/,noatime/},forceuid,forcegid,nobrl"
    for TRY in "" ",vers=2.0" ",vers=1.0"; do
      if ERR=$(mount -t cifs "//$HOST/$SHARE" "$TARGET" -o "$PLAIN$CS$TRY" 2>&1); then
        DONE=1; USED=${TRY#,vers=}; USED=${USED:-negotiated}
        log "//$HOST/$SHARE refused the usual options; mounted without noatime, with forceuid,forcegid,nobrl"
        break
      fi
      ERRS+="plain${TRY}: ${ERR//$'\n'/ }; "
    done
  fi
  if [ "$DONE" = "1" ]; then
    log "mounted //$HOST/$SHARE at $TARGET (SMB $USED, $ADDR)"
    [ "$USED" = "1.0" ] && log "//$HOST only speaks SMB 1. It works, but SMB 1 is old and insecure; turning on SMB 2 or 3 on the NAS is worth doing"
    status "$SID" 1 "$USED" "$ADDR" ""
  else
    log "could not mount //$HOST/$SHARE at $ADDR — ${ERRS%; } — rips bound for it will stage on the card instead"
    # The kernel usually says more than mount.cifs does ("Dialect not supported", "bad
    # network name"), and only root can read it.
    dmesg 2>/dev/null | grep -iE "cifs|smb" | tail -n 6 | while IFS= read -r k; do log "  kernel: $k"; done
    status "$SID" 0 "" "$ADDR" "$FIRST"
  fi
  rm -f "$CRED"
done <<< "$ROWS"

exit 0
