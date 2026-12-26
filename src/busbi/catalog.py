"""The supported ISOs, and how to find and download the latest of each."""

import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from . import Error, disk
from .iso import Iso

FAT_MAX = 2**32 - 1  # largest file on vfat
CHUNK = 1 << 20


class Release(NamedTuple):
    """One downloadable ISO file."""
    url: str
    sha256: str | None
    signature: str | None = None  # URL of one by a GNU maintainer, in place of a sum

    @property
    def filename(self) -> str:
        return urlsplit(self.url).path.rsplit("/", 1)[-1]


class Distro(NamedTuple):
    """A supported ISO.  Group 1 of pattern is the version in the file name."""
    title: str
    pattern: str
    find: Callable[[str], Release]
    not_on: tuple[str, ...] = ()  # file systems that it can not find its ISO on
    tools: tuple[str, ...] = ()  # programs of the host it takes to add this ISO
    # Debian's boot loaders start only kernels signed by Debian if Secure Boot is on.
    secure_boot: bool = False
    cpu: str = ""  # what it needs that not every 64 bit PC has

    @property
    def requirements(self) -> list[str]:
        """Describe what is needed of the computer and the stick."""
        return [*([] if self.secure_boot else ["Secure Boot off"]),
                *([self.cpu] if self.cpu else []),
                *(f"not on {fstype}" for fstype in self.not_on)]


CASPER_NOT_ON = ("exfat",)  # casper is the live system of Ubuntu, Mint and their kin


def refusal(not_on: tuple[str, ...], fstype: str) -> str | None:
    """Say why an ISO can not work from a file system, if so."""
    if fstype not in not_on:
        return None
    return (f"it can not boot from an ISO on {fstype}, "
            "that takes a stick made with --fs vfat or --fs ext4")


def _open(url: str, headers: dict[str, str] | None = None):
    # Some sites refuse the default agent name of Python.
    request = urllib.request.Request(
        url, headers={"User-Agent": "iso-downloader", **(headers or {})})
    try:
        return urllib.request.urlopen(request, timeout=60)
    except OSError as err:
        raise Error(f"{url}: {err}") from err


def _get_bytes(url: str) -> bytes:
    """Fetch a file that tells what to trust, so never over plain http."""
    with _open(url) as reply:
        if urlsplit(reply.url).scheme != "https":
            raise Error(f"{url}: redirected to insecure {reply.url}")
        return reply.read()


def _get(url: str) -> str:
    return _get_bytes(url).decode("utf-8", "replace")


def _natural(version: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", version)]


def _latest(names: Iterable[str], pattern: str) -> str | None:
    """Return the matching file name that has the highest version, if any."""
    matches = [m for name in names if (m := re.fullmatch(pattern, name))]
    return max(matches, key=lambda m: _natural(m[1]))[0] if matches else None


def _from_sums(url: str, pattern: str) -> Release:
    """Pick the latest matching file from a sha256sum style listing."""
    found = {name: digest for digest, name in
             re.findall(r"^([0-9a-f]{64}) [ *](\S+)$", _get(url), re.M)}
    name = _latest(found, pattern)
    if name is None:
        raise Error(f"{url}: lists no file matching {pattern}")
    return Release(urljoin(url, name), found[name])


def _sums(url: str):
    return lambda pattern: _from_sums(url, pattern)


def _versioned(parent: str, version: str, sums: str):
    """Look in the latest version directory that has a matching release."""
    def find(pattern: str) -> Release:
        versions = set(re.findall(rf'href="({version})/"', _get(parent)))
        for candidate in sorted(versions, key=_natural, reverse=True)[:4]:
            try:
                return _from_sums(f"{parent}{candidate}/{sums}", pattern)
            except Error:
                continue  # listed ahead of its release
        raise Error(f"{parent}: no release matching {pattern}")
    return find


def _linked(page: str):
    """Follow the latest matching link, with its checksum in a .sha256 file."""
    def find(pattern: str) -> Release:
        links = {link.rsplit("/", 1)[-1]: link
                 for link in re.findall(r'href="([^"]+)"', _get(page))}
        name = _latest(links, pattern)
        if name is None:
            raise Error(f"{page}: links to no file matching {pattern}")
        url = urljoin(page, links[name])
        return Release(url, _from_sums(url + ".sha256", pattern).sha256)
    return find


def _nixos(pattern: str) -> Release:
    """Follow the download page to a channel, and that to its current release."""
    page = "https://nixos.org/download/"
    kind = pattern.split("-")[1]
    channels = re.findall(rf"https://channels\.nixos\.org/nixos-[\d.]+/latest-nixos-{kind}"
                          r"-x86_64-linux\.iso(?=[\s\"'<])", _get(page))
    if not channels:
        raise Error(f"{page}: links to no {kind} ISO")
    with _open(max(channels, key=_natural)) as reply:
        url = reply.url
    return Release(url, _from_sums(url + ".sha256", pattern).sha256)


GNU = "https://ftp.gnu.org/gnu/"


def _guix(pattern: str) -> Release:
    page = f"{GNU}guix/"
    name = _latest(re.findall(r'href="([^"/]+)"', _get(page)), pattern)
    if name is None:
        raise Error(f"{page}: lists no file matching {pattern}")
    return Release(page + name, None, f"{page}{name}.sig")


def _fedora(pattern: str) -> Release:
    page = "https://fedoraproject.org/releases.json"
    found = [(int(item["version"]), Release(item["link"], item["sha256"]))
             for item in json.loads(_get(page))
             if item["version"].isdigit() and item.get("sha256")
             and re.fullmatch(pattern, item["link"].rsplit("/", 1)[-1])]
    if not found:
        raise Error(f"{page}: lists no file matching {pattern}")
    return max(found, key=lambda pair: pair[0])[1]


_DEBIAN = _sums("https://cdimage.debian.org/debian-cd/current-live/amd64/"
                "iso-hybrid/SHA256SUMS")
_MINT = _versioned("https://mirrors.edge.kernel.org/linuxmint/stable/",
                   r"\d[\d.]*", "sha256sum.txt")
_ALMA = "https://repo.almalinux.org/almalinux/"
_LTS = r"\d[02468]\.04"


def _ubuntu(flavor: str):
    return _versioned(f"https://cdimage.ubuntu.com/{flavor}/releases/",
                      _LTS, "release/SHA256SUMS")


CATALOG: dict[str, Distro] = {
    **{f"debian-{name.lower()}": Distro(
        f"Debian Live {name}",
        rf"debian-live-([\d.]+)-amd64-{name.lower()}\.iso", _DEBIAN, secure_boot=True)
       for name in ("Standard", "Xfce", "GNOME", "KDE", "Cinnamon", "MATE",
                    "LXQt", "LXDE")},
    "ubuntu": Distro(
        "Ubuntu LTS", r"ubuntu-([\d.]+)-desktop-amd64\.iso",
        _versioned("https://releases.ubuntu.com/", _LTS, "SHA256SUMS"), not_on=CASPER_NOT_ON),
    "ubuntu-server": Distro(
        "Ubuntu Server LTS", r"ubuntu-([\d.]+)-live-server-amd64\.iso",
        _versioned("https://releases.ubuntu.com/", _LTS, "SHA256SUMS"), not_on=CASPER_NOT_ON),
    "xubuntu": Distro(
        "Xubuntu LTS", r"xubuntu-([\d.]+)-desktop-amd64\.iso",
        _ubuntu("xubuntu"), not_on=CASPER_NOT_ON),
    "xubuntu-minimal": Distro(
        "Xubuntu Minimal LTS", r"xubuntu-([\d.]+)-minimal-amd64\.iso",
        _ubuntu("xubuntu"), not_on=CASPER_NOT_ON),
    "lubuntu": Distro(
        "Lubuntu LTS", r"lubuntu-([\d.]+)-desktop-amd64\.iso",
        _ubuntu("lubuntu"), not_on=CASPER_NOT_ON),
    **{f"mint-{name.lower()}": Distro(
        f"Linux Mint {name}",
        rf"linuxmint-([\d.]+)-{name.lower()}-64bit\.iso", _MINT, not_on=CASPER_NOT_ON)
       for name in ("Cinnamon", "MATE", "Xfce")},
    **{f"fedora-{key}": Distro(
        f"Fedora {name}",
        rf"Fedora-{name}-Live-([\d.-]+)\.x86_64\.iso", _fedora)
       for key, name in (("workstation", "Workstation"), ("kde", "KDE-Desktop"),
                         ("xfce", "Xfce"))},
    **{f"alma-{name.lower()}": Distro(
        f"AlmaLinux {name}", rf"AlmaLinux-([1-9]\d[\d.]*)(?:-latest)?-x86_64-Live-{name}\.iso",
        _versioned(_ALMA, r"[1-9]\d", "live/x86_64/CHECKSUM"), cpu="CPU with AVX2")
       for name in ("GNOME", "KDE")},
    # Red Hat's kernel, which has no btrfs.
    **{f"alma9-{name.lower()}": Distro(
        f"AlmaLinux {name}", rf"AlmaLinux-(9[\d.]*)(?:-latest)?-x86_64-Live-{name}\.iso",
        _sums(f"{_ALMA}9/live/x86_64/CHECKSUM"), not_on=("btrfs",))
       for name in ("GNOME", "KDE", "MATE", "XFCE")},
    "opensuse-xfce": Distro(
        "openSUSE Tumbleweed Xfce",
        r"openSUSE-Tumbleweed-XFCE-Live-x86_64-Snapshot(\d+)-Media\.iso",
        _sums("https://download.opensuse.org/tumbleweed/iso/"
              "openSUSE-Tumbleweed-XFCE-Live-x86_64-Current.iso.sha256")),
    "arch": Distro(
        "Arch Linux", r"archlinux-([\d.]+)-x86_64\.iso",
        _sums("https://geo.mirror.pkgbuild.com/iso/latest/sha256sums.txt")),
    **{f"nixos-{name}": Distro(
        f"NixOS {name}", rf"nixos-{name}-([\d.]+)\.[0-9a-f]+-x86_64-linux\.iso", _nixos,
        tools=("busybox", "unsquashfs"))
       for name in ("minimal", "graphical")},
    "guix": Distro(
        "Guix System", r"guix-system-install-([\d.]+)\.x86_64-linux\.iso", _guix,
        tools=("busybox", "zstd", "gpgv")),
    "grml-small": Distro(
        "Grml small", r"grml-small-([\d.]+)-amd64\.iso",
        _linked("https://download.grml.org/"), secure_boot=True),
    "grml-full": Distro(
        "Grml full", r"grml-full-([\d.]+)-amd64\.iso",
        _linked("https://download.grml.org/"), secure_boot=True),
    "systemrescue": Distro(
        "SystemRescue", r"systemrescue-([\d.]+)-amd64\.iso",
        _linked("https://www.system-rescue.org/Download/")),
}


def _known(filename: str) -> tuple[Distro, str] | None:
    """Look up what an ISO file is, and its version, by its name."""
    for distro in CATALOG.values():
        if match := re.fullmatch(distro.pattern, filename):
            return distro, match[1]
    return None


def title(filename: str) -> str:
    """Name an ISO file for the menu, known to the catalog or not."""
    if known := _known(filename):
        return f"{known[0].title} {known[1]}"
    return filename.removesuffix(".iso")


def not_on(iso: Iso, filename: str) -> tuple[str, ...]:
    """Tell what file systems an ISO file can not work from."""
    if iso.exists("/casper"):
        return CASPER_NOT_ON
    known = _known(filename)
    return known[0].not_on if known else ()


def resolve(name: str) -> Release:
    """Find the latest release of a catalog entry."""
    distro = CATALOG[name]
    return distro.find(distro.pattern)


def size(url: str) -> int:
    """Ask the server for the size of a file."""
    with _open(url) as reply:
        return int(reply.headers["Content-Length"])


class _Progress:
    def __init__(self, label: str, total: int, start: int):
        self._label, self._total = label, total
        self._start, self._began, self._shown = start, time.monotonic(), 0.0
        self._tty = sys.stderr.isatty()

    def __call__(self, done: int) -> None:
        now = time.monotonic()
        if not self._tty or (now - self._shown < 0.5 and done < self._total):
            return
        self._shown = now
        rate = (done - self._start) / max(now - self._began, 0.001) / 1e6
        end = "\n" if done >= self._total else ""
        print(f"\r{self._label}: {done * 100 // max(self._total, 1)}% "
              f"{rate:.0f} MB/s ", end=end, file=sys.stderr, flush=True)


def _signed(path: Path, signature: bytes, keyring: bytes) -> bool:
    """Tell if a file has a good signature by a key on a keyring."""
    with tempfile.TemporaryDirectory(prefix="busbi-") as tmp:
        files = {Path(tmp, "keyring.gpg"): keyring, Path(tmp, "file.sig"): signature}
        for file, content in files.items():
            file.write_bytes(content)
        try:
            disk.call(["gpgv", "--homedir", tmp, "--keyring", *map(str, files), str(path)],
                      capture=True)
        except Error:
            return False
    return True


def download(release: Release, folder: Path) -> Path:
    """Download into a folder, resuming a partial file, and verify it."""
    target = folder / release.filename
    partial = folder / (release.filename + ".part")
    digest = hashlib.sha256()
    done = 0
    if partial.exists():
        with partial.open("rb") as have:
            while chunk := have.read(CHUNK):
                digest.update(chunk)
                done += len(chunk)
    total = size(release.url)
    if done < total:
        with _open(release.url, {"Range": f"bytes={done}-"} if done else None) as reply:
            if done and reply.status != 206:  # the server ignored the range
                digest, done = hashlib.sha256(), 0
            progress = _Progress(release.filename, total, done)
            with partial.open("ab" if done else "wb") as out:
                try:
                    while chunk := reply.read(CHUNK):
                        out.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        progress(done)
                except (OSError, http.client.HTTPException) as err:
                    raise Error(f"{release.filename}: {err} "
                                "(repeat the command to resume)") from err
                out.flush()
                os.fsync(out.fileno())
        if done < total:
            raise Error(f"{release.filename}: download was cut short "
                        "(repeat the command to resume)")
    if release.signature:
        disk.which("gpgv")
        good = _signed(partial, _get_bytes(release.signature),
                       _get_bytes(f"{GNU}gnu-keyring.gpg"))
    else:
        good = digest.hexdigest() == release.sha256
    if not good:
        partial.unlink()
        raise Error(f"{release.filename}: {'bad signature' if release.signature else 'SHA-256 mismatch'}"
                    ", download discarded")
    partial.replace(target)
    return target


def copy(source: Path, folder: Path) -> Path:
    """Copy a local ISO into a folder, with progress."""
    target, partial = folder / source.name, folder / (source.name + ".part")
    progress, done = _Progress(source.name, source.stat().st_size, 0), 0
    with source.open("rb") as src, partial.open("wb") as out:
        while chunk := src.read(CHUNK):
            out.write(chunk)
            done += len(chunk)
            progress(done)
        out.flush()
        os.fsync(out.fileno())
    partial.replace(target)
    return target
