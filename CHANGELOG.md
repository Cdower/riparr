# Changelog

What changed, in the order it changed, in terms of what you'd actually notice.

The section for each version is pulled straight into that version's release notes, so
this file is the release notes. Write it for somebody who wants to know whether to
bother updating.

---

## Unreleased

**A forgotten password can be reset from the card again.** The guide has always said to
put an empty `riparr-reset` file on the boot partition, and on a real box it did nothing:
the service is not allowed to write there, so it could not take the file away and would
not act on one it could not remove. Root now does that half just before the service
starts. A reset also signs out every browser that was signed in before it.

**Wrong passwords can no longer lock you out.** After 1,025 of them in a row, which a
script gets through in under two hours, every sign-in failed until the box was restarted,
yours included. (Behind a reverse proxy on another address, set `FORWARDED_ALLOW_IPS` too:
see the Docker page of the guide.) Each address now also has its attempts taken one at a time, so sending guesses
side by side no longer gets round the wait.

**Backups and exported settings carry no secrets.** The file used to hold your Wi-Fi
keys, email password, tokens, webhook addresses and the key that signs the login cookie.
None of them go in any more. Restoring onto the same box changes nothing; on a new card
the restore tells you which ones to type in again. Older backups still restore everything
they contain. **Delete any old ones you have mailed or uploaded anywhere.** They still hold
your Wi-Fi keys and passwords; the sign-in key in them stops working with this update,
which is why **you will be asked to sign in again, once**.

**A disc can't give your NAS orders.** A title or a file name with a `;` in it was read by
the program that copies to network shares as the end of one command and the start of
another. Names are cleaned on the way in and refused at the last step if anything was
missed, and links on a data CD are thrown away instead of followed.

**Updates come from this repository**, `cdower/riparr`, and not from the project it was
forked from, whose releases this version's installer refuses. `RIPARR_REPO` still points
a box somewhere else, and the update check now honours it as well.

**A film appears in your library only when all of it is there.** An upload now goes up
under a hidden name, its size is checked, and only then is it given its real one, so a
media server can't index half a film and a power cut can't leave one behind. A NAS that
won't take such a name is written to directly, as before.

**A NAS that goes away is waited for.** If it drops in the middle of a film the rip stays
on the card and is sent again when the NAS is back, instead of failing and needing Retry;
after five drops on one film it does fail, and says the share keeps going away. A rip
written straight to the library is no longer failed, or later deleted, because the box
started up before the NAS did. And a restart in the middle of a transfer no longer files
the same film a second time as "- DVD" with a warning about a different disc.

**A bad disc can't stop the box ripping.** MakeMKV going silent, a drive that stops
answering or a tray that never opens used to hold up every disc after it until a restart.
Each is now given a limit: thirty minutes without a word or a byte for a read, thirty
seconds for the tray. Cancel works during all of it, including while a disc is still being
identified. A moment's database error no longer ends ripping or sending until a restart.

**An update that doesn't start is taken back out.** After an update from the web page the
box checks that the new version answers. If it never does, and the old one did, the old
one is put back and the Updates page says so.

**Quieter when it has nothing to do.** The temperature watcher started about 13,000
small programs an hour for as long as the box was on; now it is about 1,000. It and the
Wi-Fi watchdog read their settings when something has changed rather than every minute.
Page requests are no longer written to the card's log, a browser tab you aren't looking
at asks for nothing, a steady status light is set once a second instead of twenty times,
and the service starts faster after an update.

**A NAS that has stopped answering no longer stalls the page.** The queue, the library
settings, Home Assistant and `/metrics` share one question to it with a five-second limit.

Also: a failed backup, ISO or music rip no longer leaves its tens of gigabytes on the
card; a film is kept if the power goes while its extras are being read; episodes carried
over to a second attempt at a season are not tidied away while it still needs them; one
press of the power button waits for the backup that goes with a film as well; pressing Rip as Auto Rip starts no longer starts two jobs; settings backups are
written whole or not at all, and a damaged one says so; and a scratched data CD can't jam
the tool that copies it.

**A share's id can't steer root.** The script that mounts your library runs as root and
used the id in the database as part of a path without checking it was a number.

**A first install works again.** On a box that had never had Riparr the installer stopped
at "Riparr could not be installed", because one of the files it needs wasn't put in place.

Smaller ones: a token is no longer passed on when a notification or profiling server
redirects; a folder or naming template with `..` or a command character is refused
wherever it comes from; a looping automation can't queue up hundreds of tray presses; and
the jobs that build releases can no longer publish or sign them.

**Root never runs code the web service could have written.** Until now the in-app
updater replaced `/opt/riparr` itself, as the unprivileged service account, and then
asked a root unit to install the systemd units and helper scripts from the tree it had
just written. The one-way doors were sound; what they opened onto was not: anything that
got control of the service could edit a unit file, touch `provision.request`, and run as
root. Now `/opt/riparr` belongs to root. Each release is fetched, checked against its
published checksum and its build attestation, unpacked and pip-installed (every package
against its pinned hash) by a root-side helper into `/opt/riparr/releases/<version>`,
and `/opt/riparr/current` is pointed at it; the service's whole say in an update is one
release tag in one request file. `apply-system.sh` refuses to install any unit or
helper that is not a root-owned, unwritable regular file, by name and with a non-zero
exit. Root-side helpers publish their progress into a root-owned `/run/riparr-status`
instead of the service's own runtime directory, so none of them can be made to write
through a planted symlink. A box that updated from the web page before this version is
adopted onto the new layout once, on its first provision, and says so in the log; the
previous release is kept so `sudo riparr-update.sh --rollback` is a symlink swap.
`server/requirements.txt` now carries hashes and is installed with `--require-hashes`.
See `docs/security.md` for the threat model and the list of doors.

**Restart, shut down and the Wi-Fi watchdog's reboot are now things a box can be told
not to do.** `RIPARR_ALLOW_POWER=0` in `riparr.conf` (or `/etc/default/riparr`) turns
the web page's Restart and Shut down off at the root side as well as hiding them, and
hands the physical power button back to the system. The Wi-Fi watchdog now watches the
interface that carries the default route instead of assuming `wlan0`, does nothing at
all when that interface is wired (a Raspberry Pi on Ethernet used to reboot itself every
twelve minutes because `wlan0` existed and carried nothing), and only reboots when
`RIPARR_NETWATCH_REBOOT=1` as well as the page's "restart as a last resort" switch. The
appliance keeps all three on; a shared host gets them off from the installer. The
watchdog's decisions are plain functions with their own test.

**Root-side helpers no longer trust what the service wrote.** The Wi-Fi helper refuses an
SSID that is not a valid SSID (a newline inside one would have ended the `ssid=` line and
started a directive of the attacker's choosing) and a key that is not a 64-digit PSK; the
library mount refuses a host, share, domain, user or password that could change what the
mount command or the credentials file means; the watchdog reads its thresholds as
numbers instead of `eval`-ing them; and every root helper runs the system `python3`,
never the service's virtualenv. The Wi-Fi helper also had a mismatched heredoc since the
last edit to it, so it had not been writing any config at all -- found by the test
written for the above.

**Every release now proves where it came from, and every install path checks.** The
release workflow signs a build attestation for the appliance archive and the Preparer
builds (GitHub's `attest-build-provenance`, through Sigstore), and attaches the
appliance bundle to the release. The root-side updater verifies it with `gh` or
sigstore-python when either is on the box, otherwise binds the bundle to the exact
archive it downloaded and records which level it reached; `RIPARR_UPDATE_REQUIRE_PROVENANCE=1`
refuses anything short of a full verification. `server/requirements.txt` carries a hash
for every package and every install path uses `pip install --require-hashes`. The
README's install-by-hand instructions download the archive and its checksums, verify,
unpack, then run the installer from inside -- never a script piped from the network.
MakeMKV and libdvdcss are now compiled by an unprivileged `riparr-build` account into a
staging directory, and root installs only the files it expects out of it; the MakeMKV
manifest records where each pinned hash came from and that GuinpinSoft publishes none.
CI runs shellcheck over every script, `pip-audit` against the lock, the root-helper
tests as root, and `systemd-analyze security` on every shipped unit against a ceiling
per unit; every action is pinned to a commit and Dependabot keeps the pins, the lock
files and the actions current.

**The service runs in a much smaller box.** `riparr.service` now has a read-only view
of the whole system except its state, staging and library directories; sees no device
except the optical drive, SCSI generic, the SPI LED and the Pi's firmware channel; cannot
load modules, change the clock or hostname, see other users' processes, use realtime
scheduling, namespaces or setuid; holds no capability; and is limited to the
`@system-service` system calls and the Unix, IP and netlink socket families.
`systemd-analyze security` scores it 1.7 (it was 8.4), and CI holds every unit to its
recorded ceiling. `RIPARR_HOST` (default `0.0.0.0`) lets a box listen on loopback behind
a reverse proxy or `tailscale serve`. Every Riparr unit now runs in `riparr.slice`, so one
drop-in can throttle all rip work at once; `packaging/examples/` has that drop-in, a
credential drop-in that keeps the default share's password out of the database
(`LoadCredential=`), and the one-file way back out of the sandbox if a board turns up
something it missed. The sandbox was checked by scoring, by a system-call trace of the
service and its children through the whole test suite, and against the code's device and
path needs -- not yet on a board with a real drive; `docs/security.md` says how to.

**The installer says what kind of machine it is on, says what it changes, and can take it
all back.** On a board (a `riparr.conf` on the boot partition, or any device-tree model)
it is an appliance and the machine is set up around Riparr as before: the TCP fast-fail
sysctl, avahi owning the `.local` name and advertising the service, power controls on,
the watchdog allowed to reboot. Anywhere else it is a host: none of that is touched and
the web page cannot power the machine. `--appliance` and `--host` override the guess;
`--no-sysctl`, `--no-mdns`, `--no-power` and `--no-netwatch-reboot` turn one thing off
whatever the mode, through `/etc/default/riparr`, which every unit reads after the boot
partition's `riparr.conf`. Every change outside Riparr's own directories is printed as it
is made and listed at the end. `tools/uninstall.sh` (or `install.sh --undo`) removes the
units, the helpers, the sysctl, the mDNS handoff and advert, the operator file and the
watchdog and Bluetooth drop-ins, leaves your own drop-ins, and with `--purge` also removes
the code, the data and the two accounts. Both are idempotent and tested.

**The web interface can be locked down for a network you do not fully trust.**
`RIPARR_AUTH_TOKEN` adds an access token every request must carry as well as the login
(the sign-in form asks for it; API clients send a bearer token), off unless set.
State-changing requests are refused unless they come from the page itself -- an origin
check plus a header the page sends and a form on another site cannot -- or carry the
bearer token; every response carries a Content-Security-Policy that allows scripts and
connections from this origin only and forbids framing, plus the usual nosniff, referrer
and permissions headers; request bodies are capped (`RIPARR_MAX_BODY_BYTES`, 64 MiB);
`RIPARR_COOKIE_SECURE=1` marks the cookies `Secure` behind TLS. The stock appliance
notices none of it. `docs/hardened-deployment.md` is the recipe: loopback bind, auth on,
`tailscale serve` or a reverse proxy in front, power controls off, watchdog reboot off.

**A box can now stream a CPU profile to Grafana Cloud.** Settings → General has a new
Performance profiling section: paste in the Profiles URL, stack ID and a token, press
"Save and send a test profile", and the box sends which of its own functions are using
the processor every ten seconds. It is off by default, sends no disc names or settings,
installs nothing, and writes nothing to the card. It is for when somebody is helping you
work out why a box feels slow.

**Prometheus can scrape the box.** Set `RIPARR_METRICS_TOKEN` in `riparr.conf` and
`/metrics` reports jobs by state, typical rip times, free space, whether the library and
the drive are there, and how each scheduled task last went. Off unless set, and the token
opens nothing else. It never touches the drive and does its work at most once every ten
seconds. The settings reference in the guide has the list and the scrape config.

**The dashboard does less work every time it refreshes.** The page asks the box for its
status about once a second during a rip, and each answer used to cost 19 database queries, three scans of the
drives, two `iw` calls for the WiFi and up to two `timedatectl` calls for the clock. It
now costs 8 queries and one scan, and the WiFi answer is remembered for 3 seconds and the
clock's for 30, so during a rip a refresh starts a program only when one of those windows
has lapsed. The two WiFi queries a refresh used to run cost about ten milliseconds each
on the box and are now asked once every three seconds; the clock query is about 80
milliseconds (700 the first time after boot), and is skipped altogether where systemd's
sync marker exists. The status light shares the WiFi answer instead of asking for it
again every second. Signed-in requests no longer
count the users and re-read the session secret each time, and the queue stops recalculating
its typical rip times on every refresh. During a rip, MakeMKV's progress was written to
the database on every line it printed, many times a second; it is now written at most
twice a second. Saving settings, importing a config and uploading a backup no longer
freeze every open page while they work. On a desktop the saving is small, because nothing
there starts a program, so the saving shows on the box.

**Changing or removing the default share now actually moves the library mount.** The
mount script treated "something is mounted at /srv/library" as "the right thing is
mounted there", so after the default moved to another NAS every direct-mode rip kept
landing on the old one until the next reboot. It now checks *which* share is there,
replaces a wrong one, and unmounts shares nothing points at any more. Deleting a share
asks for the same remount as changing the default.

**Restoring a backup puts the shares and the disc history back.** It restored the
settings alone and threw the rest away while saying the shares only needed a password.
On a fresh card that meant "No library share" and every disc ever ripped being ripped
again. The toast now says exactly what came back; Settings → Import does the same.

**Cancel works while a disc is being read, and during a real upload.** A cancel pressed
during the minutes-long identify scan was overwritten when the scan finished and the
disc was ripped anyway. A cancel during a send to the NAS was noticed only once the
whole file had arrived; smbclient is now stopped at once and the partial file removed.

**The status LED no longer costs anything on a box with nothing attached.** Its thread
was computing the box's state twenty times a second — a Wi-Fi subprocess and three
database reads each time — whether or not there was an LED to show it on.

**A settings value of the wrong shape is refused rather than stored.** A hand-edited
import or a stray API call could put text where a number belongs, and the dashboard was
a 500 on every poll until somebody found the row.

**The Preparer provisions an open Wi-Fi network on Orange Pi and Banana Pro cards.** The
ext4 path demanded a password after the image was already written and reported the card
as "written, but could not be configured".

**riparr.conf on the boot partition no longer carries the Wi-Fi key or the SSH key.**
Nothing on the board read them from there — the Pi is provisioned by cloud-init and the
Armbian boards by the Preparer directly — and the first-boot step meant to strip them
out again had never been installed, so they sat on a FAT partition anyone could read.

**"Install MakeMKV", "Update the key" and "Add a share" links go to the right pages.**
They pointed at settings tabs that do not exist and landed on Library.

**The default share can be changed.** Each share on Settings → Library now has a *Make
default* button. Removing the default share makes the oldest remaining one the default
instead of leaving none — a box whose only share wasn't its default is how one NAS came to
be mounted twice.

**A library share that isn't answering no longer holds up every rip behind it.** A finished
rip waiting on a share that has gone away now steps aside once a minute so the sender can
push the others, and each time it comes back it looks the share up again — so replacing or
re-adding the share in Settings takes effect without a restart. The six-hour limit is now
six hours on the clock; it used to count half the time it slept, and ran nearer twelve.

**The hourly Share Check now actually checks.** It used to list the share hostnames and
report them reachable without asking, and said so every hour of a night the sender spent
waiting on a name that no longer resolved. It now runs the same connection the sender
uses, and a share that doesn't answer shows up as an error under System → Tasks.

**A disc whose title scan comes back empty is refused, not ripped under a made-up
identity.** The fingerprint was hashed from the label alone when the scan failed, which is
a different fingerprint for the same disc — so one DVD was ripped twice in a night and the
duplicate check never matched. The disc is now ejected with a message to try again.

**Log files can live in memory, or not at all.** Settings → General → Log files now
offers the SD card (as before), memory, or off. The two files are only ever read for bug
reports, so if you would rather not have them wearing the card, move them to memory — still
downloadable under System → Log Files until the next restart — or turn them off. The
Events page is unaffected. The change takes effect when you save, with no restart.

**On boards with a power button (the Banana Pro's SW1), it works, and it waits for your
rip.** Press it once and the box finishes what it's doing — all the way into your library
— then turns off. Press it twice and it stops after the current step instead, and anything
it stopped is finished after you turn it back on. Hold it for a second to turn it back on.
The LED blinks white while it waits, and the web page shows what it's waiting for, with a
button to cancel. A button on your enclosure can do the same: see *Adding a power button*
in Troubleshooting.

---

## 0.9.0

**Riparr runs in Docker,** on Unraid or any Linux server with an optical drive. You build
the image yourself: [the guide page](docs/guide/09-docker.md) has the two commands. A folder on the same computer can be the
library, with no network share needed. It has only been tried with a simulated drive so
far, so if you use it with a real one, please say how it goes.

**Upload a KEYDB.cfg from the web page.** Settings, General, under MakeMKV. For 4K discs,
when MakeMKV can't fetch the keys by itself.

**The finished-rip webhook says which files it made and where,** so another computer can
pick them up and encode them. The settings reference has the details.

**A disc you already have is refused at once.** The page used to hang, for minutes on some
drives, while the drive's light blinked.

**MQTT's eject button closes an open tray,** like the page's. Thanks to Maxklos.

**A guide for boards that already run Debian,** and one for an Orange Pi Zero 2W that shows
a red light and nothing else.

**Preparer:**

- **Linux: it starts on more than the newest Ubuntu.** 0.8.0 stopped with "OPENSSL_3.3.0 not
  found" on Ubuntu 24.04 and Mint 22. It is for Ubuntu 22.04, Mint 21, Debian 12 or anything
  newer. If yours doesn't open, it can't update itself: download it again.
- **Windows: Raspberry Pi cards.** Writing one could end in "contents don't match" or
  "Access is denied", because Windows opened the card halfway through. The card now stays
  hidden from Windows until it is written and checked.
- **Windows: it can update itself.** Until now it closed and nothing was replaced, so this
  one time, download the new version yourself. The part that did it was a hidden script,
  the kind of thing antivirus programs object to, and it's gone.
- **It no longer hangs** when a box stops answering during setup, when Windows is asked to
  forget an old card's key, or on a Mac or Linux PC with a network share that has gone
  away.
- **Mac: cards in a built-in SD slot are found.** Thanks to michaellunzer.
- **Orange Pi Zero 2W: a second choice of system,** Armbian's 2025 release, for boards that
  won't start the current one.

---

## 0.8.0

**Choose which languages a rip keeps.** The four Tracks settings now work: audio
languages, subtitle languages, forced subtitles and commentary. Out of the box every track
is still kept. A disc with none of the languages you asked for keeps all its audio, so
nothing comes out silent.

**The film and the whole disc, from one insert.** Set Titles to **Main title and full disc
backup** and Riparr rips the film or season, then backs up the disc, then ejects. Backups
can also be saved as **one ISO file**. Either way it's the whole disc: menus, extras and
all, with the copy protection removed.

**A Blu-ray backup that lost a file now fails instead of passing.** If the library stopped
answering partway through, MakeMKV dropped that file and said it had finished.

**The wrong title with a changed minimum length.** With **Minimum title length** set above
120 seconds, a rip could take a different title from the one chosen.

**DVD box sets are read properly.** Premieres aren't mistaken for a play-all, cut-down
copies aren't numbered as episodes, bonus discs and finale discs go where they belong, and
a film that looked like two episodes is a film. A disc MakeMKV can't read stops with the
reason instead of becoming an ISO of zeros. An optional TMDB key matches Jellyfin's and
Plex's episode numbers. Thanks to JKutac.

**On the episode plan:** changing the first episode, season or show renames the episodes
too, any disc can be **filed as a film** instead, and a row can be marked as a special.
Names you typed stay.

**MQTT and Home Assistant.** Settings, Connect, MQTT. Job, progress, drive, library,
temperature and health, plus an Auto Rip switch and an eject button. Off until you name a
broker. Thanks to Maxklos.

**Eject closes the tray too.** With the tray open the button reads **Close tray**. Thanks to
Maxklos.

**Older NASes:** a share that refuses the usual options ("Invalid argument") is tried again
with plainer ones.

**A guide for external USB drives,** and clearer advice when a drive isn't found.

**Preparer:**

- **Windows: "Access is denied" on a card that's been used before.** You don't have to wipe
  the card first any more. Settings are also written when Windows gives the card no drive
  letter.

---

## 0.7.2

**Accented names reach your library intact.** Umlauts and other accented letters came
out mangled in file names (`Ã¼` instead of `ü`), and the rip then failed its check.
Thanks to Maxklos. Restart the box once after updating so its shares reconnect this
way. Files that were already saved with a mangled name keep it.

**Several discs waiting for a name no longer get mixed up.** With more than one waiting,
the button on one disc could read another disc's boxes, so filing it failed with "Give it
a season number" or "That order doesn't list the same episodes". Each disc now uses its
own form. Thanks to Maxklos.

**Folders can be typed with backslashes.** `Riparr\Movies` in a folder box is now read as
`Riparr/Movies`. Before, the rip ran and then failed with "Invalid argument". If you
already have one saved, updating fixes it.

**A Wi-Fi name with a space no longer stops the installer.**

**The Tracks settings say they don't work yet.** Audio languages, subtitle languages,
forced subtitles and commentary are saved but don't change a rip. The page and the guide
now say so.

**Preparer:**

- **Linux and Windows: updating from inside the app.** The download was deleted as the
  window closed, before it could be installed. The old version can't fix itself, so
  download 0.7.2 by hand this once.

---

## 0.7.1

**Shares on older NASes now connect.** Riparr used to try SMB 3.1.1, 3.0 and 2.1 when
connecting a share, and nothing older. NASes running an older Samba (Buffalo
LinkStations, older WD and Zyxel units) speak SMB 2.0 at most, so the share's **Test**
passed while the share itself never connected, and the page said the NAS was "probably
asleep". Riparr now tries down to SMB 2.0, and SMB 1 as a last resort.

**Data discs get their own share connected.** If data discs went to a different share
from your films, that share was never connected, and data discs always went to the SD
card first.

**When a share won't connect, the page says why.** A wrong password, a share name the
NAS doesn't have, an SMB version mismatch, or a NAS that isn't answering each get their
own message under the share. Before, they all read "probably asleep". **Reconnect** also
no longer says "Reconnected" while some of your shares are still down.

**Download diagnostics.** One file to send when you need help, from **System → Log
Files** or from under a share that won't connect. It has the logs, every attempt to
connect a share with the NAS's own error, and whether the box can reach your NAS by name
and on which ports. Passwords, keys and tokens are taken out before it's written, and
nothing is sent anywhere unless you send it.

**Preparer:**

- **Linux: the window no longer opens blank.** On some machines (older Intel and NVIDIA
  graphics especially) the Preparer showed its title bar and nothing inside. It now
  turns off the two graphics features in the system's web view that cause that.
- **The Preparer keeps a log.** `preparer-log.txt` in your `riparr-build` folder, with
  the previous run kept beside it. If the Preparer won't start, that is the file to send.

---

## 0.7.0

**TV seasons on Blu-ray, tested on real discs.** The first fidelity tests with real
Blu-ray TV box sets are passing: every season of Samurai Jack and Avatar: The Last
Airbender's Book One and Book Two. Put a season disc in and each episode comes out as
its own file, in the order the disc plays them, named and numbered for Plex and
Jellyfin. Disc 2 carries on where disc 1 stopped. Put disc 3 in before disc 2 and it's
ripped anyway, then filed by itself as soon as disc 2 is done.

**TV on DVD gets checked by you before it's filed.** DVDs come from an older, more
archaic way of building disc menus, and they don't keep a reliable record of what order
the episodes go in. So a DVD season is ripped and ejected as usual, then waits on the
Queue page for you to confirm the order before anything lands in your library. If you'd
rather it guessed, set **When Riparr isn't sure about a season** to *Never*.

**Episode names are double-checked.** TVmaze names the episodes and Wikidata checks
them. When the two agree, the plan says so. When they disagree about the show, or count
the season differently, the filing waits for you instead of guessing.

**The details a real box set throws at you:**

- Two shows with the same name (the 2005 Avatar and the 2024 one) are told apart by
  episode length and season count.
- A disc called "Book One" or "Volume 2" is read as a season, and the disc's own full
  name is used instead of its 32-character label.
- Commentary-only copies of an episode are skipped. You get the version with the real
  soundtrack, and the commentary comes along as an extra track when the disc has one.
- Two episodes stored as one video are filed as one file, like `S02E12-E13`, carrying
  both episode names.
- Bonus episodes and featurettes are offered as extras. Tick them and they go in the
  show's Featurettes folder.
- A single episode that fails to rip costs that episode, not the season. Put the disc
  back in and only what's missing is read.

**Auto Rip by kind of disc.** Settings has a row each for films, TV seasons, music CDs
and data discs: rip it, show me first, or leave it alone. Films and TV can bring their
extras along too.

**Data discs are saved as ISO images,** in a Data folder with its own destination.

**The box looks after itself.**

- **Keep the box cool** holds the Orange Pi at a lower clock while it reads a disc. It
  costs nothing in rip speed and keeps it well clear of its temperature limit. A hot box
  pauses between episodes to cool down.
- A frozen box now reboots itself, and takes riparr.local back afterwards instead of
  turning up as riparr-2.local.
- On the Orange Pi Zero 2W, Bluetooth is switched off. It shares a chip with the Wi-Fi,
  and it was taking the Wi-Fi down with it.
- Half-written files left on your share by a crash are cleaned up.

## 0.6.1

**Pick your format and quality for music CDs.** Settings → Ripping → Music CDs now offers
FLAC, ALAC (Apple Music), WAV, MP3, AAC, Opus and Ogg Vorbis, each with its own quality
choices: MP3 at VBR V0 or V2 or a constant 128 to 320 kbps, AAC from 128 to 320 kbps,
and so on. AAC and ALAC need an extra download of about 150 MB, which the box fetches
by itself the first time you rip in one of them.

**"When a disc can't be identified" now covers CDs.** Set it to Ask me and a CD nothing
recognises asks for "Artist - Album" instead of being saved as Unknown Album. Skip
leaves it alone. The name you give is remembered if the CD comes back.

**A rip never picks up leftovers from an older one.** After restoring an older backup
of your settings, a new rip could end up with files from a previous rip mixed into it.

**Garbled names on burned CDs are ignored** instead of becoming an artist called "?".

## 0.6.0

**Music CDs.** Put a CD in and it comes out as an album in your library: one FLAC per
track, named and tagged from MusicBrainz, with the album cover beside the tracks and
inside each file. Store-bought and burned CDs both work. A burned CD MusicBrainz doesn't
know is named from the names written on the disc, if it has them, and otherwise saved as
"Unknown Album" so nothing gets turned away. A burned data CD full of MP3s is copied
over as it is.

**Music has its own place.** Settings → Library has a Music row next to Films and
Television, so albums can go to the share your music server reads. Settings → Ripping
has the rest: MP3 instead of FLAC, MusicBrainz on or off, cover art on or off.

**A two-CD album lands in one folder,** numbered 1-01, 2-01 and so on.

**A scratched track costs that track, not the album.** The job tells you which track
couldn't be read, and putting the disc back in tries again instead of being refused as a
duplicate.

The box installs its CD tools by itself a couple of minutes after this update. A CD put
in before then waits for them.

## 0.5.0

**Full disc backups.** Settings → Ripping → Titles → **Full disc backup** keeps the whole
disc instead of one MKV: the `VIDEO_TS` or `BDMV` folder with the menus, extras and every
audio track, decrypted. It lands in your Movies folder where the film would have gone.
Jellyfin and Kodi play it as a disc, and you can make an ISO from it later. Blu-rays and
4K discs go through MakeMKV. DVDs use dvdbackup, which installs itself on the box a few
minutes after this update. Until it has, DVDs rip as MKV and the job tells you so.

**Raspberry Pi 3, 4 and 5.** The Preparer's board list now has the Pi 3 Model A+, 3
Model B, 3 Model B+, 4 / 400 and 5. They won't fit the printed case, but the card setup
is the same as every other board. All marked beta.

**Raspberry Pi cards set themselves up again.** Current Raspberry Pi OS stopped reading
the settings file the Preparer wrote, so a Pi card booted with no Wi-Fi and no login.
The Preparer now writes the files Raspberry Pi OS actually reads. That fixes the Zero 2 W
too.

**The Wi-Fi list matches your board.** On a 2.4 GHz-only board (the Pi Zero 2 W and the
Pi 3 Model B) the Preparer greys out networks its radio can't see.

**Staged rips keep their year.** A film you named with a year, like "Spirited Away
(2001)", lost the year if it was ripped to the card first and sent to your library later.

One thing to know on a Raspberry Pi: adding extra Wi-Fi networks from Settings → Network
isn't supported there yet. The network you set up with keeps working.

## 0.4.5

**The Linux Preparer works.** Before this, it closed the moment you opened it. It now
writes the card, finds the box and installs Riparr, the same as on a Mac or PC. It uses
the GTK and WebKit your desktop already has.

**Linux on ARM gets its own download**, for Raspberry Pi desktops and ARM laptops.

**Cards written on newer Ubuntu boot.** Ubuntu 25.10 and later ship a `dd` that can
write a damaged card while reporting success. The Preparer writes the card itself now,
and its read-back check reads the card rather than a copy in memory.

**Setup finds the box faster on busy networks.** If your box doesn't answer to its
name, setup goes looking for it by address. On a network with lots of devices that
search could run out of time before reaching the box. It's quicker now, and it tries
the address the box was last seen at first.

**Your SD card reader shows up on Linux** even when Linux doesn't report it as
removable hardware.

---

## 0.4.4

**The Preparer works on Windows, start to finish.** It writes the Orange Pi card, finds
the box on your network and installs Riparr on it, the same as on a Mac. Windows will
warn you that the app isn't commonly downloaded and that its publisher is unknown. It's
unsigned; choose Keep, then Yes.

**No more hanging at 100%.** After checking a freshly written card, the Preparer could
sit on "Checking the card" forever even though the card was done. That happened on Macs
too. It now moves straight on to the next step.

**Fresh installs start properly.** A new box could fail its first start with a
"readonly database" error. It doesn't any more.

**The window fits the screen on Windows**, at any display scaling, and the wording talks
about your PC rather than a Mac.

---

## 0.4.3

**The Windows Preparer can put MakeMKV on the card.** With the MakeMKV download in your
build folder, writing a card on Windows failed unless you were an administrator or had
Developer Mode on. It now works for everyone.

---

## 0.4.2

**Riparr reads the key from makemkv.com itself.** While GuinpinSoft isn't selling
licences, its purchase page publishes the current beta key, and that is now the first
place Riparr looks. It is their own site and it answers in about a second. The backup
key service is asked alongside it for the expiry date and as a second opinion, and the
forum, which can take minutes, only when those two don't settle it. Riparr renews a key
by itself only when makemkv.com or its forum stands behind it.

**No Buy button when there's nothing to buy.** When makemkv.com isn't selling licences,
the renewal message says so, and that their site asks everyone to use the free key for
now. When sales reopen, the Buy button comes back.

**No more false "The install stopped unexpectedly".** Installing or upgrading MakeMKV
could show that for a moment while it was working fine, and the page stopped following
the build. It no longer does.

---

## 0.4.1

**The MakeMKV key renews itself.** The free beta key runs out at the end of every month,
and until now a box stopped reading discs until somebody pasted in the new one. Riparr
now checks every six hours and, when GuinpinSoft publishes the next key, puts it in for
you. It only ever swaps a beta key for a beta key: a bought key is never touched, and if
the forum and the backup source disagree about the new key, nothing changes. You can
turn this off in **Settings → General**.

The next time you open the web page after a renewal, Riparr tells you once, along with a
link to buy MakeMKV. Riparr reads discs because of MakeMKV, and buying a licence is how
the people who make it get paid. A bought key also never runs out. Dismiss the message
and it stays away until the next renewal.

**MakeMKV 2.0.0, and a way to upgrade to it.** New boxes install 2.0.0. A box that
already has an older MakeMKV shows **MakeMKV 2.0.0 is available** under
**System → Updates** and **Settings → General**, with one button to upgrade. The build
runs on the box and takes about half an hour. The version you have keeps working until
the new one has finished building, and a disc going in while it builds is asked to wait.

**Installing MakeMKV from the web page works on every box.** It used to work only if the
Preparer had put the MakeMKV download on the card. Without it, the box had nothing to
download and gave up.

**The Preparer only copies the MakeMKV version the box will install.** An older download
in your build folder is left off the card instead of being copied and ignored. When it
finds a box that is already running, it also says if that box's MakeMKV or key is out of
date.

---

## 0.4.0

**TV box sets work.** Put a season disc in and Riparr rips every episode on it, in
order, numbered and named — instead of ripping one file and quietly discarding the rest,
which is what it did before.

Six titles of about the same length is a season disc, not a film with five decoys.
Riparr finds the episodes, throws out the "play all" title and the duplicate playlists
most discs carry, and works out what order the episodes go in.

**The order comes from the disc.** Most Blu-ray season discs carry a hidden "play all"
playlist, and it is the disc's own record of what order its episodes go in — so when
it's there, the order is a fact, not a guess, and Riparr gets it right without asking.
When it isn't there, Riparr falls back to the disc's playlist numbering and shows you
the plan before it rips anything.

**Episode names come from [TVmaze](https://www.tvmaze.com)**, which needs no account and
no API key.

**Disc order and broadcast order don't always agree,** and Riparr always keeps the
disc's. Firefly is the famous case — the disc opens with "Serenity", which aired second.
Riparr takes the sequence from the disc and only the names from the lookup, so you see
the disagreement on the plan, before anything is written, rather than a year later.
Changing **first episode** renumbers and renames the whole disc in one move.

**Correct the first disc of a season and the rest follow.** Riparr shows you the plan
once per season, on the first disc; disc two carries on from where disc one stopped with
nothing to answer.

The episode plan is a table, one row per file that will be written. Untick a duplicate,
move an episode with the arrows, type over a name, change where the numbering starts —
the numbers update as you go, so what's on screen is what will be written.

New settings under **Settings → Ripping → Television**: whether to look for season discs
at all, when to stop and show you the plan (the default asks only when Riparr isn't
sure), whether to look up episode names, and where specials go.

**The naming templates fill `{Season:00}`, `{Episode:00}` and `{EpisodeTitle}`,** which
the settings page has listed as "not yet" since the first release. A double-length
premiere or finale becomes `S01E01-E02` on its own, which is what Plex and Jellyfin read
as one file holding two episodes.

**Two things a season disc can do that Riparr still can't.** A season welded into a
single four-hour title gets ripped as one file — Riparr says so, but splitting it needs
MKVToolNix on another machine. And nothing here reads production or DVD ordering; the
disc's own order is what you get, which is usually what you want from a disc.

---

## 0.3.9

**A 3D Blu-ray no longer rips the 3D version by mistake.** A 3D disc carries both cuts
of the film at exactly the same length, and Riparr picked the longest title — so it
picked the 3D one, which is roughly twice the size and which most players will not use.
It now takes the smaller of two titles that are the same length, which is the 2D cut.
**Settings → Ripping → On a disc with a 3D version** switches it back if you want 3D.

**Riparr stops less.** "When a disc can't be identified" was one setting doing two
jobs — what to call the film, *and* which title on the disc is the film. So a 3D disc
stopped the queue and asked, saying the studio was probably hiding the real title,
which was not what was happening.

They are two settings now:

- **Ripping → When Riparr can't tell which title is the film.** New, and it defaults to
  **use the most likely one** rather than asking. Riparr remembers what you pick for a
  disc, so a wrong guess costs one correction, not one per disc.
- **Naming → When a disc can't be identified.** Now only about the name, and it now
  defaults to **use the disc label**. Most rips land somewhere that gets tidied later
  rather than straight into a library, and a folder you rename in ten seconds beats a
  queue that stopped overnight waiting for you.

**Both defaults only apply to a box that never set them.** If you have been through
setup, your existing choices stand — change them on those two pages if you want the new
behaviour.

**And when it does ask, it says which thing is unclear** — whether it can't name the
disc, or can't tell which title is the film, and whether the two titles it is looking at
are a 2D/3D pair rather than a studio hiding something.

---

## 0.3.8

**The page now waits for the box and reloads itself after an update.** It used to hand
back "Riparr is restarting" and then sit there showing the old version number, so the
only way to see whether it had worked was to reload by hand — which looks exactly like
the bug where it genuinely hadn't.

It covers the page while the box is away and comes back on the new version by itself.
A service restart is about two seconds and a whole-box restart about a minute, and it
now waits the right amount for each rather than always assuming the slow one.

**Also fixes the "restart it yourself" button never appearing.** On a box that can't
restart itself, the update is finished and one restart away — that case had a button and
the button was wired into the wrong place on the page, so nobody ever saw it.

---

## 0.3.7

**The Wi-Fi recovery is yours to tune now.** It was fixed at three minutes, which is a
guess about your network rather than a fact about it. **Settings → Network → If the
connection drops** has a switch, a number of minutes, and a separate switch for whether
Riparr may restart the box as a last resort.

Everything follows from the one number: it reconnects at **N** minutes, reloads the
Wi-Fi driver at **2N**, and restarts the box at **4N**.

**Shorten it if your access point changes channel often.** On 5 GHz the higher channels
are shared with radar, and an access point on one has to move when it detects any —
this board's Wi-Fi driver does not reliably follow, which leaves the box sitting on a
channel nothing is using. **Lengthen it if your router reboots on a schedule**, or the
box will spend its time recovering from outages that were going to end by themselves.

Changes apply within the minute; nothing needs restarting. And a restart still never
interrupts a rip — it waits for the disc.

---

## 0.3.6

**Fixes an update that failed with "Could not install packages due to an OSError".**
Nothing was wrong with the box, the virtualenv or the download — the update was being
run from a directory that no longer existed.

Riparr runs from `/opt/riparr/server`, and installing an update *moves* that directory
aside before putting the new one in place. A running program follows the directory it is
standing in, so Riparr ended up inside the backup copy — and the next update deleted that
backup, leaving it standing nowhere. Everything it then tried to run failed instantly,
including `pip`, so the update rolled itself back.

It now steps somewhere stable before it starts, which also protects rips: `makemkvcon`
would have failed the same way in the same window.

**If you already have a box in this state**, restart Riparr once from the account menu
before updating — that puts it back on solid ground. This release then prevents it
recurring.

This only bit boxes where the previous bug (0.3.5) stopped updates restarting, because
that is what left the old program running long enough to have its floor removed twice.

---

## 0.3.5

**In-place updates from the web page actually restart now.** They have been swapping the
code correctly and then not restarting, so the box kept serving the old version and the
page kept showing the old version number. The message said *"Riparr is restarting"* and
nothing was restarting.

The cause: Riparr runs as an unprivileged account and cannot restart itself — both
`systemctl restart` and `systemd-run` come back *Access denied*. The updater tried those
two and fell back to a backgrounded shell, which **exits 0 whether or not the command
inside it works**, with the refusal sent to `/dev/null`. So it always looked like it had
succeeded. Three updates in a row failed this way with three successes in the log.

Restarting now goes through a privileged request, like every other thing Riparr needs
root for. If that isn't installed yet it restarts the whole box instead, which works on
every box. And if neither is possible it **says so** and gives you a Restart button,
rather than claiming a restart it never arranged.

Nothing was ever lost to this. The new version was always correctly on the box — it just
wasn't running yet, and the next restart would have picked it up.

---

## 0.3.4

**System → Tasks now checks itself.** Riparr is two halves: the application, which
updates itself, and a set of systemd units and root-side scripts that mount your share,
recover the Wi-Fi and let the web page ask for privileged things. Riparr cannot update
that second half on its own — it runs unprivileged and cannot write a system file — so
until now the two could drift apart with nothing anywhere saying so.

That is not hypothetical. `riparr-library.service` had never been installed by any
installer, on any box, so no share was mounted at boot — and the only symptom was a
perfectly good share reported as permanently lost, which looks like a network fault and
sends you to re-enter credentials that were never wrong.

There's a **System components** panel at the top of the Tasks page now. It lists any
part that is missing or out of date, says what each one does in plain terms, and has a
button that installs them. No terminal.

**The one case the button can't fix, and why.** If the part that installs the other
parts is itself missing, it cannot install itself — that's the security model, not an
oversight: Riparr runs as an unprivileged account with no sudo, and every privileged
action goes through a fixed, root-owned script it cannot modify. Weakening that would
mean a web service that can run anything as root. On such a box the panel says so and
points you at the fix, which is **"Update it in place" in the Riparr Preparer** on your
computer — a button in the app you already have, not an SSH session. It keeps your
settings, shares and history.

Boxes set up with 0.3.4 or later never hit that case.

---

## 0.3.3

**Your share can be reconnected from the page now.** If the NAS slept, the router
rebooted, or a cable moved, a configured share went to "not mounted" and stayed there —
and the only way back the interface offered was deleting the share and typing its
password in again, to fix something that was never wrong with it. There's a
**Reconnect** button on the Library page and next to the warning on the Queue page. It
takes about a second.

**And the underlying reason it dropped is fixed.** The unit that mounts your shares at
boot, `riparr-library.service`, existed but *nothing had ever installed it* — on the
reference box `/srv/library` did not exist at all. So shares were mounted only by
whatever had mounted them last, and never came back after a reboot. They mount at boot
now, and after every update.

**The Wi-Fi can die without telling anyone, and now the box notices.** On the reference
unit the radio stopped passing traffic and stayed that way for 17.5 hours. The box was
never down — it logged an unbroken hourly heartbeat the whole time — but nothing could
reach it. The kernel logged nothing about the radio in a seven-day boot, and
systemd-networkd logged nothing either: the driver leaves the link looking connected
when its firmware wedges, so there is no event to react to.

There's now a watchdog that pings your router once a minute. If nothing answers it
re-associates after 3 minutes, reloads the Wi-Fi driver after 5, and reboots after 10.
**It will not reboot during a rip** — it waits for the disc to finish, because the box
is already unreachable and rebooting would additionally cost you the work in progress.

Wi-Fi power saving was already off, and wasn't the cause. If this keeps happening, check
whether your router has put the 5 GHz band on a **DFS channel** (100–140): a radar event
makes the access point change channel, and this board's Wi-Fi driver does not always
follow. Channels 36–48 or 149–165 avoid it.

**Rips now go straight to your library by default.** They used to land on the SD card
first and get sent afterwards. Writing to your share directly is about twice as fast on
this hardware (18 MB/s against the card's 9.4), there's no size ceiling — a 22 GB Blu-ray
never did fit on a 32 GB card — and the card stops having tens of gigabytes pushed
through it every disc.

Nothing to set up, and nothing to switch back. **If your library isn't connected when a
disc goes in, that rip stages on the card by itself** and is sent when the share
reappears. If you'd rather always stage — a NAS that sleeps, patchy Wi-Fi — *Each rip
goes → onto the card first* on the Queue page. If you'd already chosen a mode, yours is
kept. **So an 8 GB card is genuinely enough**, and a bigger one buys nothing unless you
want deep verification.

**Deep verification is no longer offered when rips go straight to your library.** It
works by reading the file back off the share and comparing it against the original, and
going direct leaves one copy rather than two — so it was hashing a file against itself
and reporting a success it hadn't earned. It's still there for staged rips. Choosing it
alongside direct rips now switches it to the size check and says so.

**Storage says the card isn't the limit** when rips go direct, instead of counting how
many Blu-rays fit on a card the films never touch. And a disc refused for space tells
you your share is away, rather than telling you to buy a bigger card.

**Updates from the web page now install system changes.** This is the one behind several
of the above. The in-app updater replaced Riparr itself but never touched systemd units
or the root-side helper scripts — so any release that added one shipped the file and
installed nothing, on every box that updated from the web page. A freshly written card
got it; an updated box didn't. That is why the mount unit was missing. There's one
definition now, used by both the installer and the updater.

**One-time step for existing boxes.** Yours predates the piece that applies system
changes, so this update will tell you to finish it by running the installer once over
SSH: `sudo bash /opt/riparr/tools/install.sh`. It keeps your database, settings and
shares, and it's what installs the mount unit, the Reconnect bridge and the watchdog.
From the next release onward this is automatic.

**Guide corrected.** It described a "Riparr Slim" and a "Riparr Full" — two products that
were never built — and quoted 30 W and 100 W supplies, both guesses. The measured unit
peaks at **18 W**, and what matters is voltage: the trigger board needs to ask your brick
for 15 V or 20 V, which USB-C only guarantees at **45 W and above**. 12 V isn't a standard
USB-C voltage at all. The parts are all named now, including the data-only SATA bridge
and the right-angle cable.

---

## 0.3.1

**Small SD cards work now.** The Preparer was reserving 8.5 GB for the system and calling
anything under about 12 GB "too small". The system actually uses 2.3 GB — measured on a
running box, where a 32 GB card has 26 GB free. **An 8 GB card runs Riparr fine.** Card
size only decides how much room there is to stage a rip, and if you set *Each rip goes →
straight to your library* it stops mattering at all.

**Guide rewritten** around building one: what it costs, what's inside, how it's wired,
then the walkthrough. The reference pages are still there, further down, for when
something surprises you.

**The macOS install instructions were wrong.** Right-click → Open hasn't been enough for a
while. You have to let it get refused, then approve it in System Settings → Privacy &
Security.

---

## 0.3.0

**One version number.** The box and the Preparer used to have separate versions, which
was confusing and caused three update failures in a row. They're the same number now.

**The Preparer tells you what it's about to do.** Point it at a box that's already
running and it now says which version is on there, which version it's going to install,
and that your login, settings, rip history and MakeMKV build all survive. Button reads
**Update to 0.3.0** instead of a vague "set it up".

**Check for updates without restarting the app.** There's a **now** button next to the
checkbox in the Preparer's sidebar. It answers even when there's nothing to install.

**Updating the box actually works.** The old updater couldn't replace itself and, worse,
could delete the box's Python environment while reporting that nothing had changed. A box
that hit that kept running but wouldn't have survived its next reboot. Fixed, and covered
by a test that runs on every build.

**Card writing works from the packaged app.** It never had — the app couldn't reach its
own card writer, and reported it as a permissions problem, which it wasn't.

**Wi-Fi bands show up.** The button that asks macOS for Location Services was there all
along and was being hidden. Remembered networks are folded away separately from the ones
actually in range, so you're not scrolling past thirty hotel networks.

**The "your card is ready" screen makes sense now.** What's done on the left, what you
need to do on the right, and the Continue button stays locked until the box actually
appears on the network — no more clicking it before you've plugged anything in.

**macOS will say your card is unreadable after writing it.** That's normal and it's now
said up front. Click **Ignore**. Never **Initialise**.

---

## 0.2.x

Groundwork, mostly invisible: self-update on both halves, the appliance payload shipped
inside the Preparer, MakeMKV fetched and verified at setup instead of by hand, and a
first pass at the Wi-Fi and update plumbing that 0.3.0 finished.

---

## 0.1.x

First public releases. Card writing, unattended setup over SSH, the web interface, Auto
Rip, library shares, notifications, and the LED.
