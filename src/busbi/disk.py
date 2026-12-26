"""Partition, format and mount the stick, and install GRUB on it.

Whatever may need privilege is done by standard programs that a Runner runs
directly, runs with sudo, or shows to the user to run as root.
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from . import Error

SECTOR = 512
ALIGN = 2048  # sectors; also leaves the gap that holds GRUB for BIOS
LABEL = "BUSBI"
BOOT_LABEL = "BUSBI-BOOT"
BOOT_SECTORS = 64 * 2048
PATH = os.environ.get("PATH", "") + ":/usr/sbin:/sbin"

GRUB_BIOS = Path("/usr/lib/grub/i386-pc")
GRUB_EFI = Path("/usr/lib/grub/x86_64-efi")
GRUB_FONT = Path("/usr/share/grub/unicode.pf2")
# Signed programs, and where UEFI firmware and shim look for them on a stick.
EFI_FILES = {
    Path("/usr/lib/shim/shimx64.efi.signed"): "EFI/BOOT/BOOTX64.EFI",
    Path("/usr/lib/shim/mmx64.efi.signed"): "EFI/BOOT/mmx64.efi",
    Path("/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed"): "EFI/BOOT/grubx64.efi",
}
# Debian's signed GRUB looks for its configuration here, on its own partition.
EFI_CONFIG = "EFI/debian/grub.cfg"

# File systems: MBR type, and the command to make one.  All but the vfat and exfat
# ones, which know no owners, have to be told to belong to the user.
FORMATS: dict[str, tuple[str, list[str]]] = {
    "exfat": ("07", ["mkfs.exfat", "-q", "-L", "{label}"]),
    "vfat": ("0c", ["mkfs.vfat", "-F", "32", "-n", "{label}"]),
    "ext4": ("83", ["mkfs.ext4", "-q", "-F", "-E", "root_owner={uid}:{gid}", "-L", "{label}"]),
    "btrfs": ("83", ["mkfs.btrfs", "-q", "-f", "--rootdir", "{tmp}/root", "-L", "{label}"]),
    "xfs": ("83", ["mkfs.xfs", "-q", "-f", "-p", "{tmp}/xfs", "-L", "{label}"]),
    "luks": ("83", []),
    "none": ("83", []),
}
LABEL_MAX = {"vfat": 11, "exfat": 11, "xfs": 12, "ext4": 16, "luks": 16}

# What can hold the ISOs.
ISO_FORMATS = ("exfat", "vfat", "ext4", "btrfs", "xfs")
ISO_FORMAT = "exfat"
OWNERLESS = ("exfat", "vfat")


class Part(NamedTuple):
    """A partition to make."""
    fstype: str
    sectors: int
    label: str


def owner() -> tuple[int, int]:
    """Return the user and group ids of the person, also when under sudo."""
    if os.geteuid() == 0:
        return int(os.environ.get("SUDO_UID", 0)), int(os.environ.get("SUDO_GID", 0))
    return os.getuid(), os.getgid()


def parse_part(text: str) -> Part:
    """Parse FORMAT:SIZE[:LABEL], as in ext4:20G:work."""
    fstype, _, rest = text.partition(":")
    size, _, label = rest.partition(":")
    match = re.fullmatch(r"(\d+)([MGT])", size.upper())
    if fstype not in FORMATS or not match:
        raise Error(f"bad partition {text!r}, want FORMAT:SIZE[:LABEL] with FORMAT "
                    f"one of {', '.join(FORMATS)} and SIZE like 500M or 20G")
    label = label or fstype
    if not re.fullmatch(r"[\w.-]+", label) or len(label) > LABEL_MAX.get(fstype, 16):
        raise Error(f"bad label {label!r} for {fstype}")
    mib = int(match[1]) * {"M": 1, "G": 1024, "T": 1024**2}[match[2]]
    if mib < 32:
        raise Error(f"partition {text!r} is too small")
    return Part(fstype, mib * 2048, label)


# Running programs


class Runner:
    """Runs programs that may need privilege.

    Modes: "direct" as the current user, "sudo", or "print" to have the user
    run them as root.
    """

    def __init__(self, mode: str):
        self.mode = mode
        self.rootless = mode == "direct" and os.geteuid() != 0

    def run(self, *commands: list[str], stdin: str | None = None) -> None:
        """Run commands in order.  Only a lone command can have stdin."""
        if self.mode == "print":
            print("\nRun as root:\n")
            for command in commands:
                line = shlex.join(command)
                print(f"  printf {shlex.quote(stdin.replace(chr(10), r'\n'))} | {line}"
                      if stdin else f"  {line}")
            try:
                input("\nPress Enter when done, or Ctrl-C to stop. ")
            except EOFError:
                raise Error("printing commands needs a terminal to wait on") from None
            return
        for command in commands:
            if self.mode == "sudo":
                command = ["sudo", *command]
            call(command, stdin)


def call(command: list[str], stdin: str | None = None, capture: bool = False) -> str:
    """Run a program to success, and return its output if captured."""
    program = shutil.which(command[0], path=PATH)
    if program is None:
        raise Error(f"{command[0]} is not installed, see 'busbi check'")
    done = subprocess.run([program, *command[1:]], input=stdin, text=True,
                          env={**os.environ, "PATH": PATH, "LC_ALL": "C.UTF-8"},
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)
    if done.returncode:
        raise Error(f"failed: {shlex.join(command)}\n{done.stderr or ''}".rstrip())
    return done.stdout or ""


# Looking at devices


def _lsblk(*devices: str) -> list[dict]:
    # Only with NAME does lsblk nest partitions in their disk.
    out = call(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,TRAN,HOTPLUG,RO,MODEL,"
                "FSTYPE,LABEL,LOG-SEC,MOUNTPOINTS", *devices], capture=True)
    return json.loads(out)["blockdevices"]


def _mounts(node: dict) -> list[str]:
    return [m for m in node["mountpoints"] if m]


def _pluggable(node: dict) -> bool:
    return node["type"] == "disk" and (node["tran"] == "usb" or node["hotplug"])


def disk(device: str) -> dict:
    """Describe a whole disk that is safe to consider overwriting."""
    if not Path(device).is_block_device():
        raise Error(f"{device} is not a block device")
    node = _lsblk(device)[0]
    if node["type"] != "disk":
        raise Error(f"{device} is a {node['type']}, not a whole disk")
    if not _pluggable(node):
        raise Error(f"{device} is not a USB or other hot-plug disk, refusing it")
    if node["ro"]:
        raise Error(f"{device} is read-only")
    if node["log-sec"] != SECTOR:
        raise Error(f"{device} has {node['log-sec']} byte sectors, need {SECTOR}")
    for part in node.get("children", []):
        if part.get("children"):
            raise Error(f"{part['path']} is in use by "
                        f"{part['children'][0]['path']}, close that first")
        for mount in _mounts(part):
            if not mount.startswith(("/media/", "/run/media/", "/mnt", "/tmp/")):
                raise Error(f"{part['path']} is in use at {mount}, refusing it")
    return node


def sticks() -> list[dict]:
    """Describe the hot-plug disks."""
    return [node for node in _lsblk() if _pluggable(node)]


def find_partition(device: str | None) -> str:
    """Find the ISO partition of a stick, given its disk, that or nothing."""
    if device is None:
        found = [part["path"] for node in sticks()
                 for part in node.get("children", []) if part["label"] == LABEL]
        if len(found) != 1:
            raise Error(f"found {len(found)} partitions labeled {LABEL} on USB disks, "
                        "name the one to use with -d")
        return found[0]
    if not Path(device).is_block_device():
        raise Error(f"{device} is not a block device or directory")
    node = _lsblk(device)[0]
    return partition(node["path"], 1) if node["type"] == "disk" else node["path"]


def disk_of(node: str) -> str:
    """Name the disk that a partition is on."""
    return call(["lsblk", "-n", "-d", "-o", "PKNAME", "-p", node], capture=True).strip()


def boot_number(device: str) -> int:
    """Tell which partition of a stick has GRUB: its own, or that of the ISOs."""
    parts = _lsblk(device)[0].get("children", [])
    return 2 if len(parts) > 1 and parts[1]["label"] == BOOT_LABEL else 1


def mount_of(node: str) -> str | None:
    """Tell where a partition is mounted, if it is."""
    return next(iter(_mounts(_lsblk(node)[0])), None)


def sync(top: Path) -> None:
    """Wait until all that was written to a mounted file system is on its disk."""
    call(["sync", "-f", str(top)])


def format_of(node: str) -> str | None:
    """Tell the file system on a partition."""
    return _lsblk(node)[0]["fstype"]


def fstype(top: Path) -> str:
    """Tell the file system that a directory is on."""
    return call(["findmnt", "-n", "-o", "FSTYPE", "-T", str(top)], capture=True).strip()


def partition(device: str, number: int) -> str:
    """Name a partition as the kernel does: sda1, mmcblk0p1."""
    return f"{device}{'p' if device[-1].isdigit() else ''}{number}"


# Making the stick


def plan(sectors: int, iso_format: str, extra: list[Part]) -> list[Part]:
    """List all partitions to make on a disk: for ISOs, to boot, and extra ones.

    UEFI firmware can only read vfat, and so can GRUB until it has its modules.
    So any other file system for the ISOs needs a vfat partition for GRUB too.
    """
    boot = [] if iso_format == "vfat" else [Part("vfat", BOOT_SECTORS, BOOT_LABEL)]
    if len(boot) + len(extra) > 3:
        raise Error(f"at most {3 - len(boot)} extra partitions are possible")
    end = min(sectors, 2**32) // ALIGN * ALIGN
    room = end - ALIGN - sum(part.sectors for part in (*boot, *extra))
    if room < 2048 * 1024:
        raise Error("this leaves less than 1 GiB for the ISO partition")
    return [Part(iso_format, room, LABEL), *boot, *extra]


def layout(parts: list[Part]) -> list[tuple[int, int, str]]:
    """Return start, size and MBR type for each partition."""
    table, start = [], ALIGN
    for part in parts:
        kind = "ef" if part.label == BOOT_LABEL else FORMATS[part.fstype][0]
        table.append((start, part.sectors, kind))
        start += part.sectors
    return table


def table_script(table: list[tuple[int, int, str]]) -> str:
    """Write a partition table for sfdisk to read."""
    lines = [f"start={start}, size={size}, type={kind}" for start, size, kind in table]
    lines[0] += ", bootable"
    return "label: dos\n" + "\n".join(lines) + "\n"


def bios_images(folder: Path, number: int) -> tuple[Path, Path]:
    """Make the boot sector code, and the GRUB core that follows it on disk.

    The number is of the vfat partition with the rest of GRUB.
    """
    boot, core = folder / "boot.img", folder / "core.img"
    code = bytearray((GRUB_BIOS / "boot.img").read_bytes()[:440])
    # As grub-install does for hard disks, trust 0x80 rather than the drive
    # number from the BIOS, for some give a wrong one.  See boot_drive_check
    # in GRUB's boot.S.
    if code[0x66:0x68] == b"\xeb\x05":
        code[0x66:0x68] = b"\x90\x90"
    boot.write_bytes(code)
    call(["grub-mkimage", "-O", "i386-pc", "-d", str(GRUB_BIOS), "-o", str(core),
          "-p", f"(,msdos{number})/boot/grub", "biosdisk", "part_msdos", "fat"])
    if core.stat().st_size > (ALIGN - 1) * SECTOR:
        raise Error("the GRUB core image does not fit before the first partition")
    return boot, core


def _bios_commands(device: str, number: int, folder: Path) -> list[list[str]]:
    boot, core = bios_images(folder, number)
    dd = ["dd", f"of={device}", "conv=notrunc,fsync", "status=none"]
    return [[*dd, f"if={boot}", "bs=440", "count=1"],
            [*dd, f"if={core}", "bs=512", "seek=1"]]


def _install_bios(device: str, number: int, runner: Runner) -> None:
    with tempfile.TemporaryDirectory(prefix="busbi-") as tmp:
        runner.run(*_bios_commands(device, number, Path(tmp)))


def update_bios(device: str, number: int, runner: Runner) -> None:
    """Write GRUB for BIOS ahead of the first partition of a finished stick."""
    first = _extent(partition(device, 1))
    if first is None or first[0] < ALIGN:
        raise Error(f"{device} was not made by busbi, there is no room for GRUB")
    extents = [_extent(partition(device, n)) for n in range(1, number + 1)]
    _install_bios(device, number, runner)
    _wait_for_partitions(device, [e for e in extents if e], runner)


# The menu of a separate boot partition.  It hands over to the one that busbi
# keeps with the ISOs, in the first partition of the same disk.
BOOT_MENU = """\
regexp --set=1:busbi_disk '^([^,]+),' "$root"
if [ -f "($busbi_disk,msdos1)/boot/grub/grub.cfg" ]; then
    set root="$busbi_disk,msdos1"
    configfile "($root)/boot/grub/grub.cfg"
else
    echo 'GRUB can not read the partition with the ISOs.'
    echo 'If it is exFAT, turn off Secure Boot in the settings of this computer.'
    echo 'They open in 30 seconds, or when you press Escape.'
    sleep --interruptible 30
    fwsetup
fi
"""


def install_files(top: Path, separate: bool) -> None:
    """Copy GRUB's files, and GRUB for UEFI, to a partition mounted at top.

    It is either separate from the one with the ISOs or the same.
    """
    copies = {source: top / target for source, target in EFI_FILES.items()}
    copies[GRUB_FONT] = top / "boot/grub/fonts" / GRUB_FONT.name
    for modules in (GRUB_BIOS, GRUB_EFI):
        for source in (*modules.glob("*.mod"), *modules.glob("*.lst")):
            copies[source] = top / "boot/grub" / modules.name / source.name
    config = top / EFI_CONFIG
    for folder in {config.parent, *(target.parent for target in copies.values())}:
        folder.mkdir(parents=True, exist_ok=True)
    config.write_text("set prefix=($root)/boot/grub\nconfigfile $prefix/grub.cfg\n")
    if separate:
        (top / "boot/grub/grub.cfg").write_text(BOOT_MENU)
    # udisks mounts vfat such that each close of a new file sleeps for 0.1 s.
    # That is a minute in all, unless the files are written side by side.
    with ThreadPoolExecutor(32) as pool:
        list(pool.map(shutil.copyfile, copies.keys(), copies.values()))


def _wait_for_partitions(device: str, table: list[tuple[int, int]],
                         runner: Runner) -> None:
    """Wait for the kernel, udev and udisks to agree on a partition table."""
    def ready() -> bool:
        for number, extent in enumerate(table, 1):
            node = partition(device, number)
            if _extent(node) != extent or not Path(node).is_block_device():
                return False
            if runner.rootless:
                try:
                    _udisks_object(node)
                except Error:
                    return False
        return True

    streak = 0
    for attempt in range(40):
        # Closing a disk after writing makes udev read its table again, and
        # its partitions vanish for a moment.  So see them there repeatedly.
        with contextlib.suppress(Error):
            call(["udevadm", "settle", "--timeout=5"], capture=True)
        streak = streak + 1 if ready() else 0
        if streak == 4:
            return
        if attempt == 15:
            with contextlib.suppress(Error):
                _udisks_call(_udisks_object(device), "Rescan", "a{sv}", "0")
        time.sleep(0.5)
    raise Error(f"the partitions of {device} did not appear. "
                "Unplug it, plug it in and try again")


def _extent(node: str) -> tuple[int, int] | None:
    """Return where the kernel has a partition: start and size in sectors."""
    folder = Path("/sys/class/block", Path(node).name)
    try:
        return int((folder / "start").read_text()), int((folder / "size").read_text())
    except OSError:
        return None


def _udisks_object(device: str) -> str:
    return call(["udisksctl", "info", "-b", device],
                capture=True).splitlines()[0].rstrip(":")


def _wait_for_udisks(node: str, interface: str) -> None:
    """Wait for udisks to see what was just made on a partition."""
    for _ in range(40):
        with contextlib.suppress(Error):
            info = call(["udisksctl", "info", "-b", node], capture=True)
            if f"org.freedesktop.UDisks2.{interface}:" in info:
                return
        time.sleep(0.25)
    raise Error(f"udisks sees nothing on {node} of kind {interface}")


def _udisks_call(path: str, method: str, *args: str) -> None:
    call(["busctl", "call", "org.freedesktop.UDisks2", path,
          "org.freedesktop.UDisks2.Block", method, *args], capture=True)


def _udisks_format(node: str, part: Part) -> None:
    """Make a file system that belongs to the user, where only udisks may."""
    _udisks_call(_udisks_object(node), "Format", "sa{sv}", part.fstype, "2",
                 "label", "s", part.label, "take-ownership", "b", "true")


def _format_luks(node: str, part: Part, runner: Runner) -> None:
    """Make an ext4 file system in a LUKS container.

    The programs run ask for the passphrase themselves.
    """
    make = ["cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode",
            "--verify-passphrase", "--label", part.label, node]
    if not runner.rootless:
        name = f"busbi-{Path(node).name}"
        ext4 = _mkfs(part._replace(fstype="ext4"), f"/dev/mapper/{name}", Path())
        print(f"\nChoose a passphrase for {node}, then repeat it to open it.")
        runner.run(make, ["cryptsetup", "open", node, name], ext4,
                   ["cryptsetup", "close", name])
        return
    # Without root the lock directory of cryptsetup is out of reach, and only
    # udisks can open the container.
    print(f"\nChoose a passphrase for {node}.")
    call([*make, "--disable-locks"])
    _wait_for_udisks(node, "Encrypted")
    print("Repeat it to open the container.")
    program = shutil.which("udisksctl", path=PATH)
    done = subprocess.run([program, "unlock", "-b", node], stdout=subprocess.PIPE, text=True)
    match = re.search(r" as (/dev/[\w-]+)", done.stdout)
    if done.returncode or not match:
        raise Error(f"could not open {node}")
    try:
        _udisks_format(match[1], part._replace(fstype="ext4"))
    finally:
        call(["udisksctl", "lock", "-b", node], capture=True)


def _mkfs(part: Part, node: str, tmp: Path) -> list[str]:
    uid, gid = owner()
    if part.fstype == "btrfs":
        (tmp / "root").mkdir(exist_ok=True)
        os.chown(tmp / "root", uid, gid)
    if part.fstype == "xfs":  # a "prototype": two ignored lines and the top directory
        (tmp / "xfs").write_text(f"none\n0 0\nd--755 {uid} {gid}\n$\n")
    values = {"label": part.label, "uid": uid, "gid": gid, "tmp": tmp}
    return [arg.format(**values) for arg in FORMATS[part.fstype][1]] + [node]


def make(device: str, parts: list[Part], runner: Runner) -> None:
    """Partition and format a disk, and make it boot GRUB on BIOS."""
    table = layout(parts)
    sfdisk = ["sfdisk", "--quiet", "--wipe", "always", "--wipe-partitions", "always"]
    if runner.rootless:  # only root may make the kernel read the table, but udev will
        sfdisk += ["--no-reread", "--no-tell-kernel"]
    runner.run([*sfdisk, device], stdin=table_script(table))
    _install_bios(device, 2 if parts[0].fstype != "vfat" else 1, runner)
    _wait_for_partitions(device, [(start, size) for start, size, _ in table], runner)
    nodes = [(partition(device, number), part) for number, part in enumerate(parts, 1)]
    # Even with write access to a device mkfs.xfs insists on being root.
    by_udisks = ("xfs",) if runner.rootless else ()
    with tempfile.TemporaryDirectory(prefix="busbi-") as tmp:
        runner.run(*(_mkfs(part, node, Path(tmp)) for node, part in nodes
                     if FORMATS[part.fstype][1] and part.fstype not in by_udisks))
    for node, part in nodes:
        if part.fstype in by_udisks:
            _udisks_format(node, part)
        if part.fstype == "luks":
            _format_luks(node, part, runner)


# Mounting


def unmount_all(node: dict, runner: Runner) -> None:
    """Unmount whatever is mounted from a disk."""
    for part in node.get("children", []):
        for mount in _mounts(part):
            _unmount(part["path"], mount, runner)


def _unmount(node: str, mount: str, runner: Runner) -> None:
    if runner.rootless:
        call(["udisksctl", "unmount", "-b", node], capture=True)
    else:
        runner.run(["umount", mount])


@contextlib.contextmanager
def mounted(node: str, runner: Runner) -> Iterator[Path]:
    """Mount a partition, unless it is already, for the current user."""
    mount, made = mount_of(node), None
    ours = mount is None
    if ours:
        if runner.rootless:
            _wait_for_udisks(node, "Filesystem")
            try:
                call(["udisksctl", "mount", "-b", node], capture=True)
            except Error:
                if mount_of(node) is None:  # else the desktop was faster
                    raise
                ours = False
        else:
            made = tempfile.mkdtemp(prefix="busbi-")
            uid, gid = owner()
            options = (["-o", f"uid={uid},gid={gid}"]
                       if format_of(node) in OWNERLESS else [])
            runner.run(["mount", *options, node, made])
        mount = mount_of(node)
        if mount is None:
            raise Error(f"{node} did not get mounted")
    try:
        if not os.access(mount, os.W_OK):
            raise Error(f"{node} is mounted at {mount}, which you can not write to")
        yield Path(mount)
    finally:
        if ours:
            _unmount(node, mount, runner)
        if made:
            os.rmdir(made)
