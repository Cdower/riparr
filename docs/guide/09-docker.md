# 9. Docker and Unraid

[← Troubleshooting](08-troubleshooting.md) · [Guide index](README.md)

Got a server that's always on and has an optical drive in it, or on its USB? You don't
need the box. Riparr runs there in a container: same web page, same Auto Rip, and the
rips go straight into a folder on that machine.

> **This is new, and you build it yourself.** This version of Riparr publishes no
> ready-made image. Building one is two commands, below, and takes a few minutes. Every
> change is built and walked through setup automatically, with a simulated drive; it has
> not been tried with a real drive on a real Unraid server, so
> [say how it goes](../../../../issues).

You need Linux underneath. Docker Desktop on a Mac or on Windows can't hand an optical
drive to a container.

---

## Find your drive

A drive has two names on Linux, and **Riparr needs both**. `/dev/sr0` works the tray.
`/dev/sg4`, or some other number, is the one MakeMKV reads through. Pass only the first
and the tray opens nicely and nothing ever rips.

In a terminal on the server (on Unraid: the **>_** icon, top right):

```sh
lsscsi -g
```

```
[0:0:0:0]    disk    ATA      WDC WD80EFAX     81.0  /dev/sda   /dev/sg0
[5:0:0:0]    cd/dvd  HL-DT-ST BD-RE WH16NS60   1.02  /dev/sr0   /dev/sg4
```

Take both names off the line that says `cd/dvd`. Here that's `/dev/sr0` and `/dev/sg4`.

**Don't guess the `sg` number.** Your hard disks have one each, and the low numbers are
nearly always theirs.

No `lsscsi`? This prints the same pair:

```sh
ls /sys/block/sr0/device/scsi_generic
```

## Build the image

On the server:

```sh
git clone https://github.com/cdower/riparr
cd riparr
docker build -f docker/Dockerfile -t riparr:latest .
```

It builds on Intel/AMD and on 64-bit ARM.

## Unraid

There's an app called Riparr in Community Applications already. **That one is a different
project by somebody else.** Until this one is listed there too, add it by hand:

1. In the Unraid terminal, in the folder you built the image from, copy the template:

   ```sh
   cp docker/unraid/riparr.xml /boot/config/plugins/dockerMan/templates-user/my-riparr.xml
   ```

2. **Docker → Add Container**, and pick **riparr** in the **Template** list.
3. Set **Library** to the share your films live in, such as `/mnt/user/media`.
4. Set **Drive** and **Drive (MakeMKV)** to the two names you found.
5. **Apply**, then click the icon and choose **WebUI**.

## Docker Compose

In the folder you cloned, edit [docker/docker-compose.yml](../../docker/docker-compose.yml):
the media folder, the drive's two names, and `PUID`/`PGID`. Then, from its `docker` folder:

```sh
docker compose up -d --build
```

Open `http://your-server:9797`.

## Setup

The same wizard as the box, with two differences:

- **MakeMKV isn't in the image.** It's somebody else's software with its own licence. You
  read that and accept it, and Riparr downloads and builds it there and then. On an
  ordinary PC that's a minute or two. It's kept in `/config`, so updating the container
  doesn't throw it away.
- **Where should rips go?** Pick **A folder on this computer**: that's whatever you mapped
  to `/library`. Films, television and music each get a folder inside it.

You can still send rips to a network share. A container isn't allowed to mount one, so
those are ripped to the staging folder first and copied over when they finish.

---

## What goes where

| In the container | What it is |
|---|---|
| `/config` | Settings, history, logs, your MakeMKV key and MakeMKV itself. **Map this**, or every update starts you from scratch |
| `/library` | Your media folder. Map one folder with Movies and TV inside it, not one each |
| `/staging` | Optional. Room for one whole disc, used only for network shares or when you choose to stage rips first. Unmapped, it goes in `/config` |

| Variable | Default | What it is |
|---|---|---|
| `PUID`, `PGID` | `1000`, `1000` | Who the files belong to. Unraid: `99` and `100`. Otherwise run `id` |
| `UMASK` | `022` | `002` lets the group change the files too |
| `TZ` | UTC | Your time zone, like `Europe/Berlin` |
| `RIPARR_PORT` | `9797` | Only worth changing if you use the host's network |

The container has to *start* as root, because installing MakeMKV needs it. The web
interface and everything that touches a disc run as `PUID`. Don't use `--user`.

## Behind a reverse proxy

Set `FORWARDED_ALLOW_IPS` to the proxy container's address. Riparr makes each address
wait after a wrong password, and without this every visitor has the proxy's address, so
somebody guessing without a pause can keep you from signing in until they stop. Browsers
that are already signed in carry on as usual.

## It doesn't need `--privileged`

The two devices are enough. Riparr works out which group owns them and joins it, disc
changes are noticed by asking the drive, and no extra capabilities are involved. If
something tells you to turn on privileged mode to make a drive work, the real problem is
almost always the missing `/dev/sg` name.

## More than one drive

Pass both names of each drive. Riparr rips from one drive for now; passing the others
does no harm and saves you editing the container later.

## What the host does instead

Restarting, shutting down, Wi-Fi and the heat guard are the server's business, so they
aren't on the page. Neither is updating: Riparr still tells you when there's a new
version, and you get it by building the image again and replacing the container.

```sh
git pull && docker compose up -d --build
```

On Unraid, `git pull`, build the image again, then **Force Update** the container.

---

## When it sulks

**"No optical drive detected".** The page names what's missing, because it can see which
drives the server has and which of them it was given. Add what it says and start the
container again.

**It worked, and after a reboot it doesn't.** Device numbers move when you add or remove
a disk. Run `lsscsi -g` again and correct the `sg` name.

**A USB drive was unplugged and put back.** It can come back under a new name, and the
container only has what it was given when it started. Check the names, then restart it.

**The container won't start, "no such file or directory" about `/dev/sr0` or `/dev/sg…`.**
Docker refuses to start when a device you listed isn't there. Plug the drive in, or fix
the name.

**"Nothing is mapped to /library".** Riparr won't write into a folder that vanishes with
the container. Map your media folder to `/library`.

**"Isn't allowed to write to /library".** The account in `PUID`/`PGID` can't write to your
media folder. The message says who owns it. Use those numbers.

**The container complains about `net.ipv4.tcp_syn_retries`.** That setting can't be
combined with the host's network. Remove it (on Unraid it's in **Extra Parameters**).
Without it, reading a disc can take two minutes longer while MakeMKV's website is down.

**Forgot your password.** Put an empty file called `riparr-reset` in the folder you mapped
to `/config` and restart the container. It asks you to make a new account and keeps
everything else.

---

[← Troubleshooting](08-troubleshooting.md) · [Guide index](README.md)
