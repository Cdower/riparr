#!/bin/bash
# What mount-library.sh does when the shares change under it.
#
# The script is idempotent, and that was the bug: "already mounted" was the answer
# whenever *anything* was at /srv/library, so moving the default share to another NAS,
# or deleting the default, left the old one mounted there and direct-mode rips kept
# landing on it. Everything that touches a mount is stubbed and recorded here; the
# script itself and the database it reads are real.
#
# Run: bash tools/mount-library.test.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
# A full template, not `-t name`: GNU mktemp refuses a -t template without X's, and an
# empty $T would put every stub below into /bin -- on the box, where this runs as root.
T=$(mktemp -d "${TMPDIR:-/tmp}/riparr-mount-test.XXXXXX") && [ -n "$T" ] || { echo "mktemp failed"; exit 1; }
trap 'rm -rf "$T"' EXIT
BIN="$T/bin"; mkdir -p "$BIN"
STATE="$T/mounts"; : > "$STATE"           # one "target<TAB>source" line per mount
CALLS="$T/calls"; : > "$CALLS"            # every mount and umount, in order
MOUNT="$T/srv/library"
FAILED=0

check() {  # name, got, want
  if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: got '$2', wanted '$3'"; FAILED=1; fi
}

# Paths are matched exactly, never as a regex: the temp path has dots in it.
cat > "$BIN/mountpoint" <<EOF
#!/bin/sh
awk -F'\t' -v t="\$2" '\$1==t {f=1} END {exit !f}' "$STATE"
EOF
cat > "$BIN/findmnt" <<EOF
#!/bin/sh
for a in "\$@"; do t="\$a"; done
awk -F'\t' -v t="\$t" '\$1==t {print \$2}' "$STATE"
EOF
cat > "$BIN/mount" <<EOF
#!/bin/sh
# mount -t cifs //host/share target -o opts
printf '%s\t%s\n' "\$4" "\$3" >> "$STATE"
echo "mount \$4" >> "$CALLS"
# Keep a copy of the credentials file the real mount would read: it is deleted the
# moment the mount returns, and what went into it is the point of one test below.
for o in \$(echo "\$6" | tr ',' ' '); do
  case "\$o" in credentials=*) cp "\${o#credentials=}" "$T/last-cred" ;; esac
done
EOF
cat > "$BIN/umount" <<EOF
#!/bin/sh
for a in "\$@"; do t="\$a"; done
echo "umount \$t" >> "$CALLS"
[ -e "$T/umount-fails" ] && exit 32
awk -F'\t' -v t="\$t" '\$1!=t' "$STATE" > "$STATE.new"; mv "$STATE.new" "$STATE"
EOF
printf '#!/bin/sh\necho 0\n' > "$BIN/id"
printf '#!/bin/sh\nexit 0\n' > "$BIN/mount.cifs"
# The script finds each share's server before mounting it (DNS, then NetBIOS). The
# test's NAS names are made up, so every one answers at a documentation address.
printf '#!/bin/sh\necho "192.0.2.10 STREAM $2"\n' > "$BIN/getent"
chmod +x "$BIN"/*
export PATH="$BIN:$PATH"

export RIPARR_DB="$T/riparr.db" RIPARR_LIBRARY_MOUNT="$MOUNT" RIPARR_RUN_DIR="$T"
export RIPARR_STATUS_DIR="$T/status"
# The server's own interpreter when there is one (a checkout), else whatever python3
# is on the path (CI, which installs the server's dependencies into it).
PY="$REPO/server/.venv/bin/python"; [ -x "$PY" ] || PY=python3
export RIPARR_PYTHON="$PY"
# A setup step that fails would otherwise surface as a misleading check further down.
dbpy() { ( cd "$REPO/server" && RIPARR_APPLIANCE=0 "$PY" -c "from riparr import db; $1" ) \
           || { echo "setup failed: $1"; exit 1; }; }

# LC_ALL=C: in en_US.UTF-8 GNU sort ignores punctuation, and /srv/library-1 sorts first.
mounted() { LC_ALL=C sort "$STATE" | sed "s|$T||g" | tr '\t' ' ' | tr '\n' ';'; }
run() { : > "$CALLS"; bash "$REPO/tools/mount-library.sh" >/dev/null; }
calls() { sed "s|$T||g" "$CALLS" | tr '\n' ';'; }

read -r A B < <(dbpy "db.init(); a = db.add_share('A', 'nas-a', 'Media', None, None, make_default=True); print(a, db.add_share('B', 'nas-b', 'Media', None, None))")
[ -n "${B:-}" ] || { echo "setup failed: no share ids"; exit 1; }

echo "the default share mounts at the library path"
run
check "only the default, at the library path" "$(mounted)" "/srv/library //nas-a/Media;"
run
check "the password file does not outlive the mount" "$(find "$T" -maxdepth 1 -name 'riparr-cred.*' | wc -l)" "0"
run
check "a second run leaves it alone" "$(mounted)" "/srv/library //nas-a/Media;"
check "a second run neither unmounts nor mounts" "$(calls)" ""

check "and it is reported as connected" "$(cut -f1,2 "$T/status/mount-status.tsv" | tr '\t' ' ')" "$A 1"

echo "a link the service planted beside its database is not written through"
# The log and the status used to live in the service's own directory, and this runs as root.
mkdir -p "$T/logs"; echo precious > "$T/victim"
ln -s "$T/victim" "$T/logs/mount.txt"; ln -s "$T/victim" "$T/mount-status.tsv"
ln -s "$T/victim" "$T/mount-status.tsv.tmp"; ln -s "$T/victim" "$T/logs/mount.txt.tmp"
run
check "the file it pointed at is untouched" "$(cat "$T/victim")" "precious"
rm -rf "$T/logs" "$T/mount-status.tsv" "$T/mount-status.tsv.tmp"

echo "the source is compared case-insensitively"
: > "$STATE"; printf '%s\t%s\n' "$MOUNT" "//NAS-A/media" >> "$STATE"
run
check "the same share in other case is kept" "$(calls)" ""

echo "moving the default moves the mount"
dbpy "db.set_default_share($B)"
run
check "the new default is at the library path, the old one is gone" "$(mounted)" "/srv/library //nas-b/Media;"

echo "a share something points at mounts beside it"
dbpy "db.set('movie_share_id', $A)"
run
check "both, each at its own path" "$(mounted)" "/srv/library //nas-b/Media;/srv/library-$A //nas-a/Media;"

echo "a share nothing points at any more is unmounted"
dbpy "db.set('movie_share_id', None)"
run
check "only the default is left" "$(mounted)" "/srv/library //nas-b/Media;"

echo "television and music point at shares too"
dbpy "db.set('tv_share_id', $A)"
run
check "the tv share mounts beside the default" "$(mounted)" "/srv/library //nas-b/Media;/srv/library-$A //nas-a/Media;"
dbpy "db.set('tv_share_id', None); db.set('music_share_id', $A)"
run
check "so does the music share" "$(mounted)" "/srv/library //nas-b/Media;/srv/library-$A //nas-a/Media;"
dbpy "db.set('music_share_id', None)"
run
check "and both go when nothing points there" "$(mounted)" "/srv/library //nas-b/Media;"

echo "deleting the default promotes the other and the mount follows"
dbpy "db.delete_share($B)"
run
check "the promoted share is at the library path" "$(mounted)" "/srv/library //nas-a/Media;"

echo "a mount that was there before the database changed is replaced, not kept"
: > "$STATE"; printf '%s\t%s\n' "$MOUNT" "//stale/Old" >> "$STATE"
run
check "the stale mount is gone" "$(mounted)" "/srv/library //nas-a/Media;"

echo "a row that could change what the mount command means is skipped, not cleaned up"
# The rows are the service's to write and this script runs as root. A host with a
# comma would become a mount option; a password with a newline would add a line to
# the credentials file. Each is refused by name and the good share still mounts.
: > "$STATE"; run; BEFORE=$(mounted)
read -r H1 H2 H3 < <(dbpy "print(db.add_share('H1', 'nas-c,uid=0', 'Media', None, None), db.add_share('H2', 'nas-d', 'Media', 'u', 'pw\\nextra=line'), db.add_share('H3', 'nas-e', 'Med,ia', None, None))")
dbpy "db.set('movie_share_id', $H1); db.set('tv_share_id', $H2); db.set('music_share_id', $H3)"
run
check "the hostile rows are not mounted, the default still is" "$(mounted)" "$BEFORE"
check "each refusal is named" "$(bash "$REPO/tools/mount-library.sh" 2>&1 >/dev/null | grep -c 'skipped')" "3"
dbpy "db.set('movie_share_id', None); db.set('tv_share_id', None); db.set('music_share_id', None); [db.delete_share(i) for i in ($H1, $H2, $H3)]"
run
check "and nothing else was affected" "$(mounted)" "$BEFORE"

echo "an id that is not a number never reaches a path"
# The attack this stops: a second share whose id climbs out of the library's folder, so
# that root mounts a stranger's server over its own helpers.
cp "$RIPARR_DB" "$T/evil.db"
for f in -wal -shm; do [ -e "$RIPARR_DB$f" ] && cp "$RIPARR_DB$f" "$T/evil.db$f"; done
( cd "$REPO/server" && RIPARR_DB="$T/evil.db" RIPARR_APPLIANCE=0 "$PY" - ) <<'PYEOF'
from riparr import db
c = db.conn()
rows = [dict(r) for r in c.execute("SELECT * FROM shares")]
c.execute("DROP TABLE shares")
c.execute("CREATE TABLE shares (%s)" % ",".join(rows[0]))
rows.append(dict(rows[0], id="x/../../evil", host="203.0.113.5", is_default=0))
for r in rows:
    c.execute("INSERT INTO shares VALUES (%s)" % ",".join("?" * len(r)), list(r.values()))
c.execute("REPLACE INTO settings (key, value) VALUES ('movie_share_id', '\"x/../../evil\"')")
c.commit()
PYEOF
: > "$STATE"
WHY=$(RIPARR_DB="$T/evil.db" bash "$REPO/tools/mount-library.sh" 2>&1 >/dev/null)
check "it is refused by name" "$(grep -c 'its id is not a number' <<< "$WHY")" "1"
check "only the real share is mounted" "$(mounted)" "$BEFORE"
check "and no folder was made for it" "$([ -e "$T/evil" ] || [ -e "$T/srv/evil" ] || echo none)" "none"

echo "a credential handed to the unit replaces the database's password for the default"
: > "$STATE"; rm -f "$T/last-cred"
run
check "without one, the database's user is used" "$(grep -c '^username=$' "$T/last-cred")" "1"
mkdir -p "$T/creds"; printf 'username=vault\npassword=from-the-credential\n' > "$T/creds/library.cred"
: > "$STATE"; rm -f "$T/last-cred"
CREDENTIALS_DIRECTORY="$T/creds" run
check "with one, the credential's user and password are used" "$(tr '\n' ';' < "$T/last-cred")" "username=vault;password=from-the-credential;"
check "the credentials file is still 0600 and gone afterwards" "$(find "$T" -maxdepth 1 -name 'riparr-cred.*' | wc -l)" "0"
rm -rf "$T/creds"

echo "a wrong share that will not unmount is not mounted over"
: > "$STATE"; printf '%s\t%s\n' "$MOUNT" "//stale/Old" >> "$STATE"
touch "$T/umount-fails"
run
rm -f "$T/umount-fails"
check "the stuck mount is left, nothing is stacked on it" "$(mounted)" "/srv/library //stale/Old;"
check "and the page is told that share is not connected" "$(cut -f2 "$T/status/mount-status.tsv")" "0"
echo
if [ "$FAILED" = 1 ]; then echo "FAILED"; exit 1; fi
echo "all good"
