"""The supported ISOs, and how to find and download the latest of each."""

import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from . import Error

FAT_MAX = 2**32 - 1  # largest file on vfat
CHUNK = 1 << 20


class Release(NamedTuple):
    """One downloadable ISO file."""
    url: str
    sha256: str

    @property
    def filename(self) -> str:
        return urlsplit(self.url).path.rsplit("/", 1)[-1]


class Distro(NamedTuple):
    """A supported ISO.  Group 1 of pattern is the version in the file name."""
    title: str
    pattern: str
    find: Callable[[str], Release]
    casper: bool = False  # the live system of Ubuntu and its kin


NO_EXFAT = ("Ubuntu, Mint and their kin can not boot from an ISO on exFAT, "
            "it takes a stick made with --fs vfat or --fs ext4")


def _open(url: str, headers: dict[str, str] | None = None):
    # Some sites refuse the default agent name of Python.
    request = urllib.request.Request(
        url, headers={"User-Agent": "iso-downloader", **(headers or {})})
    try:
        return urllib.request.urlopen(request, timeout=60)
    except OSError as err:
        raise Error(f"{url}: {err}") from err


def _get(url: str) -> str:
    """Fetch a page that tells what to trust, so never over plain http."""
    with _open(url) as reply:
        if urlsplit(reply.url).scheme != "https":
            raise Error(f"{url}: redirected to insecure {reply.url}")
        return reply.read().decode("utf-8", "replace")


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
_LTS = r"\d[02468]\.04"


def _ubuntu(flavor: str):
    return _versioned(f"https://cdimage.ubuntu.com/{flavor}/releases/",
                      _LTS, "release/SHA256SUMS")


CATALOG: dict[str, Distro] = {
    **{f"debian-{name.lower()}": Distro(
        f"Debian Live {name}",
        rf"debian-live-([\d.]+)-amd64-{name.lower()}\.iso", _DEBIAN)
       for name in ("Standard", "Xfce", "GNOME", "KDE", "Cinnamon", "MATE",
                    "LXQt", "LXDE")},
    "ubuntu": Distro(
        "Ubuntu LTS", r"ubuntu-([\d.]+)-desktop-amd64\.iso",
        _versioned("https://releases.ubuntu.com/", _LTS, "SHA256SUMS"), casper=True),
    "ubuntu-server": Distro(
        "Ubuntu Server LTS", r"ubuntu-([\d.]+)-live-server-amd64\.iso",
        _versioned("https://releases.ubuntu.com/", _LTS, "SHA256SUMS"), casper=True),
    "xubuntu": Distro(
        "Xubuntu LTS", r"xubuntu-([\d.]+)-desktop-amd64\.iso",
        _ubuntu("xubuntu"), casper=True),
    "xubuntu-minimal": Distro(
        "Xubuntu Minimal LTS", r"xubuntu-([\d.]+)-minimal-amd64\.iso",
        _ubuntu("xubuntu"), casper=True),
    "lubuntu": Distro(
        "Lubuntu LTS", r"lubuntu-([\d.]+)-desktop-amd64\.iso",
        _ubuntu("lubuntu"), casper=True),
    **{f"mint-{name.lower()}": Distro(
        f"Linux Mint {name}",
        rf"linuxmint-([\d.]+)-{name.lower()}-64bit\.iso", _MINT, casper=True)
       for name in ("Cinnamon", "MATE", "Xfce")},
    **{f"fedora-{key}": Distro(
        f"Fedora {name}",
        rf"Fedora-{name}-Live-([\d.-]+)\.x86_64\.iso", _fedora)
       for key, name in (("workstation", "Workstation"), ("kde", "KDE-Desktop"),
                         ("xfce", "Xfce"))},
    "opensuse-xfce": Distro(
        "openSUSE Tumbleweed Xfce",
        r"openSUSE-Tumbleweed-XFCE-Live-x86_64-Snapshot(\d+)-Media\.iso",
        _sums("https://download.opensuse.org/tumbleweed/iso/"
              "openSUSE-Tumbleweed-XFCE-Live-x86_64-Current.iso.sha256")),
    "arch": Distro(
        "Arch Linux", r"archlinux-([\d.]+)-x86_64\.iso",
        _sums("https://geo.mirror.pkgbuild.com/iso/latest/sha256sums.txt")),
    "grml-small": Distro(
        "Grml small", r"grml-small-([\d.]+)-amd64\.iso",
        _linked("https://download.grml.org/")),
    "grml-full": Distro(
        "Grml full", r"grml-full-([\d.]+)-amd64\.iso",
        _linked("https://download.grml.org/")),
    "systemrescue": Distro(
        "SystemRescue", r"systemrescue-([\d.]+)-amd64\.iso",
        _linked("https://www.system-rescue.org/Download/")),
}


def title(filename: str) -> str:
    """Name an ISO file for the menu, known to the catalog or not."""
    for distro in CATALOG.values():
        if match := re.fullmatch(distro.pattern, filename):
            return f"{distro.title} {match[1]}"
    return filename.removesuffix(".iso")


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
    if digest.hexdigest() != release.sha256:
        partial.unlink()
        raise Error(f"{release.filename}: SHA-256 mismatch, download discarded")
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
