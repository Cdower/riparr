"""
The boards Riparr runs on -- every SBC in the Orange Pi Zero 2W footprint that clears
Riparr's real requirements (a CPU MakeMKV ships a binary for -- arm64, or 32-bit armhf
-- a USB host for the drive, enough RAM, and a maintained OS image). This is the single source of truth the Preparer's hardware
dropdown reads: it is what turns "which board is this?" into "which OS image to fetch,
and what to tell the user about it."

The survey behind the list -- which boards qualify, which are excluded and why -- is in
docs/design/board-support.md. Two things it settles are baked in here:

  * **Support tier is honest.** `verified` is the one board Riparr has actually booted on
    (the Orange Pi Zero 2W). Every other board is `beta`: the image and the layout-driven
    provisioning are the same mechanism, but nobody has confirmed the whole path on that
    hardware yet. Beta boards get a plain badge in the UI and are confirmed by users after
    release -- said plainly rather than hidden.

  * **Order is cost-first.** Cheapest viable board at the top, which is also the default
    selection, because catering to cost is the point of supporting more than one board.

Each entry is a `Board`. Two of its fields carry behaviour rather than prose:

  * `bands` is what the board's radio can reach, and is what the Wi-Fi step uses to decide
    which networks the box could join (core.scan_networks). Dual-band is the default;
    only a 2.4 GHz-only board says otherwise.

  * `conf` is extra `KEY=value` lines for /boot/riparr.conf. riparr.service loads that file
    as its environment, so this is how a board tells the server something it needs at
    runtime -- which SPI device the status LED hangs off, say -- without the user editing
    anything over SSH. The Preparer writes them on every card-writing path (core.build_conf
    for a FAT boot partition, armbian.provision for an ext4 root), so adding a setting for
    a new board is one line here and nothing anywhere else.
"""
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

# Armbian serves a durable per-board handle that always resolves to the *current* image,
# so the registry stores a slug + release rather than a versioned URL that would rot:
#
#   https://dl.armbian.com/<slug>/<release>        -> the .img.xz          (a redirect)
#   https://dl.armbian.com/<slug>/<release>.sha    -> "<sha256>  <filename>"
#
# Verified live 2026-08-22: every slug below resolves with this release token
# (bananapipro checked 2026-10-10).
ARMBIAN_DL = "https://dl.armbian.com/%s/%s"
# Debian trixie, minimal (no desktop), current kernel -- the build Riparr targets (D17).
ARMBIAN_RELEASE = "Trixie_current_minimal"

# The current image is a rolling build, and a rolling build can stop booting on a board
# nobody at Armbian has. Autumn 2026's did for at least two people on the Zero 2W: red
# light, no video, no network. This is Armbian's last *release* for that board, on their
# archive server, which redirects to a mirror. The mirror doesn't have to be trusted:
# the checksum is pinned here, and it was checked against Armbian's signature (key
# DF00FAF1C577104B50BF1D0093D6889F9F0E78D5) on 2026-12-21.
OPI_ZERO2W_2025 = {
    "name": "Armbian_25.5.1_Orangepizero2w_bookworm_current_6.12.23_minimal.img.xz",
    "url": "https://archive.armbian.com/orangepizero2w/archive/"
           "Armbian_25.5.1_Orangepizero2w_bookworm_current_6.12.23_minimal.img.xz",
    "sha256": "452bba7e5c11cf1e273bf5f0d4883aa0d6919f3d6be3d02a41807f6d93a83daf",
}

# Raspberry Pi publishes its own durable "latest" handle with a .sha256 companion.
#
# One image for every Raspberry Pi here. Raspberry Pi OS Lite (64-bit) carries the
# device trees and kernels for the Zero 2 W, 3, 4, 400 and 5 on one card -- their own OS
# list files it under pi3-64bit, pi4-64bit and pi5-64bit at the same URL -- so the
# Preparer downloads it once and any Pi board reuses it. Checked 2026-10-03 against the
# 2026-09-15 Trixie image's boot partition. Its first-boot setup is cloud-init, not
# custom.toml: see rpi_cloudinit.py.
RASPIOS_URL = "https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
RASPIOS_SHA = RASPIOS_URL + ".sha256"


@dataclass(frozen=True)
class Board:
    id: str
    name: str
    soc: str
    ram: str
    tier: str                       # "verified" | "beta"
    os: str                         # "armbian" | "raspios"
    cost: str
    note: str
    armbian_slug: Optional[str] = None
    # One exact image (name, url, sha256) instead of whatever the slug points at today.
    image: Optional[Dict[str, str]] = None
    ram_warn: Optional[str] = None
    # What the radio can reach. Only a board that cannot do 5 GHz overrides this.
    bands: Tuple[str, ...] = ("2.4", "5")
    # Extra lines for /boot/riparr.conf -- see the module docstring. Keys carry their own
    # RIPARR_ prefix; values must be one line.
    conf: Dict[str, str] = field(default_factory=dict)

    def as_ui(self):
        """What the hardware dropdown displays -- no URL fields, and JSON-safe."""
        d = {"id": self.id, "name": self.name, "soc": self.soc, "ram": self.ram,
             "tier": self.tier, "os": self.os, "cost": self.cost, "note": self.note,
             "bands": list(self.bands)}
        if self.ram_warn:
            d["ram_warn"] = self.ram_warn
        return d


BOARDS = [
    Board(
        id="orangepizero2w",
        name="Orange Pi Zero 2W",
        soc="Allwinner H618",
        ram="1 – 4 GB",
        tier="verified",
        os="armbian",
        armbian_slug="orangepizero2w",
        cost="cheapest",
        note="The reference board. This is the one Riparr is developed and tested on. "
             "Its two USB-C sockets look identical but only one can host the drive "
             "\u2014 if the drive is not found, swap the power and data cables over. "
             "Riparr can also reconfigure the second socket so either one works. "
             "If the card gives you a red light and nothing more, try the entry "
             "below this one.",
    ),
    Board(
        id="orangepizero2w-2025",
        name="Orange Pi Zero 2W, with the 2025 system",
        soc="Allwinner H618",
        ram="1 – 4 GB",
        tier="beta",
        os="armbian",
        armbian_slug="orangepizero2w",
        image=OPI_ZERO2W_2025,
        cost="cheapest",
        note="The same board. Pick this if a card for the entry above gives you a red "
             "light and nothing else: it writes Armbian's May 2025 release instead of "
             "their newest build. One owner got their board to start with a 2025 "
             "image. Riparr hasn't been tested on it.",
    ),
    Board(
        id="bananapim4zero",
        name="Banana Pi BPI-M4 Zero",
        soc="Allwinner H618",
        ram="2 / 4 GB",
        tier="beta",
        os="armbian",
        armbian_slug="bananapim4zero",
        cost="budget",
        note="Same H618 SoC as the Orange Pi, so the image and provisioning are the "
             "same. Its USB-C and mini-HDMI sit in different places, so check the "
             "enclosure's port cutouts.",
    ),
    Board(
        id="radxa-zero3",
        name="Radxa Zero 3W / 3E",
        soc="Rockchip RK3566",
        ram="1 – 8 GB",
        tier="beta",
        os="armbian",
        armbian_slug="radxa-zero3",
        cost="mid",
        note="One Armbian image covers both: the 3W has Wi-Fi 6, the 3E has Gigabit "
             "Ethernet + PoE. Both add USB 3.0 -- a faster link to the drive.",
    ),
    Board(
        id="radxa-zero",
        name="Radxa Zero",
        soc="Amlogic S905Y2",
        ram="1 – 4 GB",
        tier="beta",
        os="armbian",
        armbian_slug="radxa-zero",
        cost="mid",
        note="Take a 2 GB or 4 GB model -- Wi-Fi is omitted on the 512 MB version.",
    ),
    Board(
        id="raspberrypizero2w",
        name="Raspberry Pi Zero 2 W",
        soc="Broadcom BCM2710A1",
        ram="512 MB",
        tier="beta",
        os="raspios",
        ram_warn="512 MB is the tight case for MakeMKV -- the build leans on zram and "
                 "a real rip's peak memory is still unmeasured. It will work; it has "
                 "the least headroom of any supported board.",
        cost="budget",
        bands=("2.4",),
        note="The namesake, and a guaranteed mechanical fit. Boots Raspberry Pi OS "
             "rather than Armbian. Its Wi-Fi is 2.4 GHz only.",
    ),

    # ── full-size Raspberry Pis ──
    #
    # Not the Zero footprint, so none of these fit the printed enclosure -- they are here
    # because people already own them, and the software side costs nothing: the same
    # Raspberry Pi OS image and the same cloud-init provisioning as the Zero 2 W. All are
    # arm64 with a USB host, which is the whole of Riparr's hardware requirement. The
    # Pi 1 and Zero / Zero W are absent because MakeMKV has no build for their ARMv6
    # core; the Pi 2 is ARMv7 but its 1 GB on a slower core isn't worth a beta tag
    # nobody will test.
    #
    # Power is the user's to sort out (micro-USB on the 3s, USB-C on the 4 and 5) and is
    # mentioned only where it can quietly stop a drive working.
    Board(
        id="raspberrypi3aplus",
        name="Raspberry Pi 3 Model A+",
        soc="Broadcom BCM2837B0",
        ram="512 MB",
        tier="beta",
        os="raspios",
        cost="budget",
        ram_warn="512 MB is the tight case for MakeMKV, the same as the Zero 2 W. It "
                 "will work; it has the least headroom of any supported board.",
        note="Full-size A+ board, so it won't fit the Zero-sized enclosure. One USB-A "
             "port for the drive and dual-band Wi-Fi.",
    ),
    Board(
        id="raspberrypi3b",
        name="Raspberry Pi 3 Model B",
        soc="Broadcom BCM2837",
        ram="1 GB",
        tier="beta",
        os="raspios",
        cost="budget",
        bands=("2.4",),
        note="Full-size board, so it won't fit the Zero-sized enclosure. Its Wi-Fi is "
             "2.4 GHz only — or plug in Ethernet.",
    ),
    Board(
        id="raspberrypi3bplus",
        name="Raspberry Pi 3 Model B+",
        soc="Broadcom BCM2837B0",
        ram="1 GB",
        tier="beta",
        os="raspios",
        cost="budget",
        note="Full-size board, so it won't fit the Zero-sized enclosure. Dual-band "
             "Wi-Fi, and Ethernet if you'd rather plug it in.",
    ),
    Board(
        id="raspberrypi4",
        name="Raspberry Pi 4 Model B / 400",
        soc="Broadcom BCM2711",
        ram="1 – 8 GB",
        tier="beta",
        os="raspios",
        cost="mid",
        note="Full-size board, so it won't fit the Zero-sized enclosure. Plug the drive "
             "into a blue USB 3.0 port, and Gigabit Ethernet will beat Wi-Fi to your "
             "library.",
    ),
    Board(
        id="raspberrypi5",
        name="Raspberry Pi 5",
        soc="Broadcom BCM2712",
        ram="1 – 16 GB",
        tier="beta",
        os="raspios",
        cost="mid",
        note="Full-size board, so it won't fit the Zero-sized enclosure. On a power "
             "supply under 5 A the Pi 5 limits its USB ports to 600 mA, which a "
             "bus-powered drive can exceed — use the official 27 W supply or a "
             "drive with its own power.",
    ),

    # ── older full-size Armbian boards ──
    #
    # Here for the same reason as the full-size Pis: people have one in a drawer. The
    # Banana Pro is 32-bit (Allwinner A20, two Cortex-A7 cores), which is fine because
    # makemkv-bin ships an armhf makemkvcon beside the arm64 one and its Makefile picks
    # by `uname -m`, so makemkv-install.sh needs no special case. Armbian builds its
    # image as a community (CSC) board -- nobody at Armbian tests it either.
    Board(
        id="bananapro",
        name="LeMaker Banana Pro",
        soc="Allwinner A20",
        ram="1 GB",
        tier="beta",
        os="armbian",
        armbian_slug="bananapipro",
        cost="mid",
        bands=("2.4",),
        # SPI0 is the bus on its header (MOSI on pin 19); the server's default is the
        # Orange Pi's SPI1. Needs `overlays=spi-spidev` and `param_spidev_spi_bus=0` in
        # armbianEnv.txt as well -- see the troubleshooting guide.
        conf={"RIPARR_LED_SPI": "/dev/spidev0.0"},
        note="A full-size board from 2014, so it won't fit the Zero-sized enclosure. "
             "It is 32-bit; MakeMKV ships a 32-bit build, but its first-time compile "
             "on two slow cores will take a good while. Two USB 2.0 ports for the "
             "drive, and Gigabit Ethernet beats its 2.4 GHz-only Wi-Fi. Armbian "
             "builds its image as a community board, so it is untested there too.",
    ),
]


def all_boards():
    """The list as the UI wants it -- plain dicts, because they cross into JavaScript."""
    return [b.as_ui() for b in BOARDS]


def get(board_id):
    for b in BOARDS:
        if b.id == board_id:
            return b
    return None


def default_id():
    """Cheapest viable board, which is the first in the list."""
    return BOARDS[0].id


def conf_lines(board_id):
    """This board's extra riparr.conf lines, `KEY=value`, in a stable order.

    Empty for no board or an unknown one: a card prepared without a board choice is
    still a valid card, it just gets no board-specific settings.
    """
    b = get(board_id)
    if not b:
        return []
    return ["%s=%s" % (k, v) for k, v in sorted(b.conf.items())]


def image_source(board_id):
    """Where to fetch this board's OS image, and where its checksum lives.

    Returns {"url", "sha_url", "sha_kind"} or None for an unknown board. A board tied to
    one image has {"url", "name", "sha256"} instead. `sha_kind` says
    how to read the checksum file: Armbian's `.sha` and Raspberry Pi's `.sha256` are both
    "<hex>  <filename>", so they parse the same way -- the field is there for the day one
    of them is not.
    """
    b = get(board_id)
    if not b:
        return None
    if b.image:
        return dict(b.image)
    if b.os == "raspios":
        return {"url": RASPIOS_URL, "sha_url": RASPIOS_SHA, "sha_kind": "sha256sum"}
    slug = b.armbian_slug
    base = ARMBIAN_DL % (slug, ARMBIAN_RELEASE)
    return {"url": base, "sha_url": base + ".sha", "sha_kind": "sha256sum"}
