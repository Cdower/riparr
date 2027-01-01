#!/usr/bin/env python3
"""Consume a password-reset file from the boot partition, as root, before the service starts.

An owner who has forgotten the password puts an empty `riparr-reset` on the card. The
service cannot act on it alone: the boot partition is read-only to it, on purpose, because
every root unit reads its configuration from there. So root takes the file away and leaves
a note in /run/riparr, and the service clears the account when it sees the note.

The boot file goes first, so a card that is put back never resets twice. Its contents are
never read. /run/riparr belongs to the unprivileged service, so nothing already there is
trusted: whatever has the note's name is unlinked and the note is created with
O_EXCL | O_NOFOLLOW, which cannot be made to write through a planted link.

Run by riparr.service (ExecStartPre=-+). A failure here never stops the service.
"""
import os
import stat
import sys

BOOT_DIRS = ("/boot/firmware", "/boot")
NAMES = ("riparr-reset", "riparr-reset.txt")
NOTE = "/run/riparr/password-reset"


def consume(boot_dirs=BOOT_DIRS):
    """Remove the reset files. True if there was one and it is gone."""
    found = False
    for d in boot_dirs:
        for name in NAMES:
            path = os.path.join(d, name)
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    continue
                os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as e:
                print("could not remove %s, so it is not acted on: %s" % (path, e),
                      file=sys.stderr)
                continue
            found = True
    return found


def leave_note(note=NOTE):
    try:
        os.unlink(note)
    except FileNotFoundError:
        pass
    os.close(os.open(note, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644))


def main():
    if consume():
        leave_note()
        print("password reset file found and removed; the service will clear the account")


if __name__ == "__main__":
    main()
