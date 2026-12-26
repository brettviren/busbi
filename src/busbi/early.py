"""Boot ISOs whose own initrd can only find them on a disk: NixOS and Guix.

Linux unpacks all the initrds it is given on top of each other.  For such an ISO
busbi adds one that runs first.  It mounts the partition with the ISOs, makes a
loop device of the ISO and starts what the ISO's initrd has for init.  That then
finds the loop device as it would find a stick with nothing but this ISO.

The initrd has busybox from this host, and from the ISO the kernel modules for
USB disks and for the file system that the ISO is on.
"""

import gzip
import lzma
import re
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path

from . import Error, disk
from .iso import Iso

INIT_PATH = "/busbi/init"
ARGUMENTS = f"rdinit={INIT_PATH} busbi.uuid=${{busbi_uuid}}"

# Whichever of these are modules get loaded, after those they depend on.
MODULES = ("xhci_pci", "ehci_pci", "ohci_pci", "uhci_hcd", "usb_storage", "uas", "sd_mod",
           "sdhci_pci", "mmc_block", "loop")
FS_MODULES = {
    "vfat": ("vfat", "nls_cp437", "nls_iso8859_1"),
    # It finds its checksums by the name of the algorithm, so does not depend on a module.
    "btrfs": ("crc32c_cryptoapi", "crc32c_generic", "btrfs"),
}

INIT = """\
#!/busbi/busybox sh
# Made by busbi: give an ISO file on a stick to an initrd that wants a disk.
set -f
b=/busbi/busybox
fail() {
    echo "busbi: $1"
    exec $b sh
}
$b mkdir -p /proc /sys /dev /busbi/stick
$b mount -t proc proc /proc
$b mount -t sysfs sys /sys
$b mount -t devtmpfs dev /dev
for word in $($b cat /proc/cmdline); do
    case $word in busbi.uuid=*) uuid=${word#*=} ;; esac
done
modules=/busbi/modules/$($b uname -r)
[ -d $modules ] || fail "no modules for this kernel, run busbi update"
for module in $($b cat $modules/order); do
    $b insmod $modules/$module
done
tries=0
until device=$($b findfs UUID=$uuid 2>/dev/null) && [ "$device" ]; do
    tries=$((tries + 1))
    [ $tries -lt 60 ] || fail "found no partition with UUID $uuid"
    $b sleep 1
done
$b mount -t FSTYPE -o ro $device /busbi/stick || fail "can not mount $device"
loop=$($b losetup -f)
$b losetup -r $loop /busbi/stickISO || fail "can not use ISO"
# The loop device keeps hold of the file.
$b umount -l /busbi/stick
$b umount -l /dev
$b umount -l /sys
$b umount -l /proc
exec /init "$@"
"""


class _Kernel:
    """The modules of one kernel on an ISO."""

    def __init__(self, release: str, files: list[str]):
        self.release = release
        self.builtin = next((f for f in files if f.endswith("/modules.builtin")), None)
        self.paths = {re.sub(r"\.ko(\.\w+)?$", "", file.rsplit("/", 1)[-1]).replace("-", "_"): file
                      for file in files if re.search(r"\.ko(\.\w+)?$", file)}


def _kernels(files: Iterator[str]) -> list[_Kernel]:
    found: dict[str, list[str]] = {}
    for file in files:
        if match := re.search(r"/lib/modules/([^/]+)/", file):
            found.setdefault(match[1], []).append(file)
    return [_Kernel(release, names) for release, names in found.items()]


class _Plain:
    """A store right on the ISO, as Guix has."""

    def __init__(self, iso: Iso, path: Path):
        self._iso = iso

    def files(self) -> Iterator[str]:
        for top in self._iso.glob("/gnu/store/*-linux-libre-*/lib/modules/*"):
            yield from self._iso.walk(top)

    def extract(self, files: list[str], folder: Path) -> None:
        for file in files:
            target = folder / file.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self._iso.read(file) or b"")


class _Squashed:
    """A store in a squashfs on the ISO, as NixOS has."""

    IMAGE = "/nix-store.squashfs"

    def __init__(self, iso: Iso, path: Path):
        self._source = ["-o", str(iso.offset(self.IMAGE))]
        self._path = str(path)

    def files(self) -> Iterator[str]:
        out = disk.call(["unsquashfs", *self._source, "-ll", "-d", "", self._path,
                         "*-linux-*-modules/lib/modules/*"], capture=True)
        # Leave out the links, for there also are trees of links to the modules.
        return (line.split(maxsplit=5)[5] for line in out.splitlines() if line.startswith("-"))

    def extract(self, files: list[str], folder: Path) -> None:
        disk.call(["unsquashfs", *self._source, "-f", "-n", "-no-xattrs", "-d", str(folder),
                   self._path, *(file.lstrip("/") for file in files)], capture=True)


def _unpacked(path: Path) -> bytes:
    if path.suffix == ".zst":
        plain = path.with_suffix("")
        disk.call(["zstd", "-d", "-q", "-f", str(path), "-o", str(plain)], capture=True)
        return plain.read_bytes()
    data = path.read_bytes()
    return {".xz": lzma.decompress, ".gz": gzip.decompress}.get(path.suffix, bytes)(data)


def _depends(module: bytes) -> list[str]:
    match = re.search(rb"\0depends=([\w,-]*)\0", module)
    return match[1].decode().replace("-", "_").split(",") if match and match[1] else []


def _modules(kernel: _Kernel, store: _Plain | _Squashed, fstype: str,
             folder: Path) -> dict[str, bytes]:
    """Get modules by name, each after those it depends on."""
    filesystem = FS_MODULES.get(fstype, (fstype,))
    if fstype not in kernel.paths:
        builtin = ""
        if kernel.builtin:
            store.extract([kernel.builtin], folder)
            builtin = (folder / kernel.builtin.lstrip("/")).read_text()
        if f"/{fstype}.ko" not in builtin:
            raise Error(f"its Linux {kernel.release} can not read {fstype}")
    have: dict[str, bytes] = {}
    want = {*MODULES, *filesystem}
    while new := [name for name in want if name in kernel.paths and name not in have]:
        store.extract([kernel.paths[name] for name in new], folder)
        for name in new:
            have[name] = _unpacked(folder / kernel.paths[name].lstrip("/"))
            want.update(_depends(have[name]))
    ordered: dict[str, bytes] = {}

    def place(name: str) -> None:
        if name in have and name not in ordered:
            for other in _depends(have[name]):
                place(other)
            ordered[name] = have[name]

    for name in (*MODULES, *filesystem):
        place(name)
    return ordered


def _busybox() -> dict[str, bytes]:
    """Get busybox of this host, and the libraries it needs if it is not static."""
    program = disk.which("busybox")
    files = {"/busbi/busybox": Path(program).read_bytes()}
    try:
        libraries = disk.call(["ldd", program], capture=True)
    except Error:
        return files
    for name, path in re.findall(r"^\s*(\S+) => (/\S+)", libraries, re.M):
        files[f"/usr/lib/x86_64-linux-gnu/{name}"] = Path(path).read_bytes()
    for path in re.findall(r"^\s*(/\S+) \(", libraries, re.M):  # what loads the libraries
        files[path] = Path(path).read_bytes()
    return files


def cpio(files: dict[str, bytes]) -> bytes:
    """Archive files, all of them executable, in the format of an initrd."""
    folders = {str(parent) for name in files for parent in Path(name).parents} - {"/"}
    entries = [(name, stat.S_IFDIR | 0o755, b"") for name in sorted(folders)]
    entries += [(name, stat.S_IFREG | 0o755, data) for name, data in files.items()]
    entries.append(("TRAILER!!!", 0, b""))
    out = bytearray()
    for number, (name, mode, data) in enumerate(entries, 1):
        raw = name.lstrip("/").encode() + b"\0"
        fields = (number, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(raw), 0)
        for piece in (b"070701" + b"".join(b"%08x" % n for n in fields) + raw, data):
            out += piece + bytes(-len(piece) % 4)
    return bytes(out)


def tools(iso: Iso) -> tuple[str, ...]:
    """Tell what programs of the host it takes to put an ISO in the menu."""
    if iso.exists(_Squashed.IMAGE):
        return ("busybox", "unsquashfs")
    return ("busybox", "zstd") if iso.exists("/gnu/store") else ()


def build(iso: Iso, path: Path, inside: str, fstype: str) -> bytes:
    """Make the initrd for an ISO that is at inside on a file system."""
    store = (_Squashed if iso.exists(_Squashed.IMAGE) else _Plain)(iso, path)
    script = INIT.replace("FSTYPE", fstype).replace("ISO", inside)
    files = {INIT_PATH: script.encode(), **_busybox()}
    kernels = _kernels(store.files())
    if not kernels:
        raise Error("found no kernel modules on it")
    with tempfile.TemporaryDirectory(prefix="busbi-") as tmp:
        for kernel in kernels:
            top = f"/busbi/modules/{kernel.release}"
            modules = _modules(kernel, store, fstype, Path(tmp))
            files |= {f"{top}/{name}.ko": data for name, data in modules.items()}
            files[f"{top}/order"] = "".join(f"{name}.ko\n" for name in modules).encode()
    return gzip.compress(cpio(files), 6, mtime=0)
