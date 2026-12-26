"""Command line interface."""

import contextlib
import fnmatch
import os
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import click

from . import Error, catalog, disk, host, menu
from .completers import (
    complete_disk,
    complete_new_iso,
    complete_old_iso,
    complete_part,
    complete_stick,
)
from .completions import add_completions
from .iso import Iso, IsoError

SPARE = 64 << 20  # room for GRUB and file system overhead
HELP = "see 'busbi check', 'busbi setup' or use --as sudo or --as print"

mode_option = click.option(
    "--as", "mode", type=click.Choice(["rootless", "sudo", "print"]),
    default="rootless", show_default=True,
    help="Do what may need root as you, with sudo, or print commands for you to run as root.")
device_option = click.option(
    "-d", "--device", metavar="DEVICE", shell_complete=complete_stick,
    help=f"The stick's disk, ISO partition or mount point.  [default: the one labeled {disk.LABEL}]")
yes_option = click.option("-y", "--yes", is_flag=True, help="Do not ask.")


def confirm(question: str, yes: bool) -> None:
    if yes:
        return
    answer = click.prompt(f"{question} Type yes to go on", default="", show_default=False)
    if answer.strip().lower() != "yes":
        raise Error("stopped, nothing was changed")


def gib(size: int) -> str:
    return f"{size / 2**30:.1f} GiB"


def make_runner(mode: str) -> disk.Runner:
    return disk.Runner("direct" if os.geteuid() == 0 or mode == "rootless" else mode)


def need_packages(run: disk.Runner, formats: list[str]) -> None:
    if missing := host.missing_packages(run.mode, formats):
        raise Error(f"first install: {' '.join(missing)}")


def need_access(device: str, run: disk.Runner) -> None:
    if run.rootless and not host.writable(device):
        raise Error(f"you may not write to {device}, {HELP}")


@contextlib.contextmanager
def stick(device: str | None, mode: str) -> Iterator[Path]:
    """Give the top directory of the stick's ISO partition."""
    if device and Path(device).is_dir():
        yield Path(device)
        return
    node = disk.find_partition(device)
    with disk.mounted(node, make_runner(mode)) as top:
        yield top


# Choosing ISOs


Source = catalog.Release | Path


def is_casper(path: Path) -> bool:
    try:
        with path.open("rb") as fobj:
            return Iso(fobj).exists("/casper")
    except IsoError as err:
        raise Error(f"{path}: {err}") from err


def choose(names: tuple[str, ...], iso_format: str) -> list[tuple[Source, int]]:
    """Turn catalog names and local files into sources and their sizes.

    Refuse those that can not work from a file system.
    """
    chosen: list[tuple[Source, int]] = []
    for name in names:
        source: Source
        if name in catalog.CATALOG:
            casper, source = catalog.CATALOG[name].casper, None
        elif name.lower().endswith(".iso") and Path(name).is_file():
            casper, source = is_casper(Path(name)), Path(name)
        else:
            raise Error(f"{name!r} is not in 'busbi list' nor an ISO file")
        if casper and iso_format == "exfat":
            raise Error(f"{name}: {catalog.NO_EXFAT}")
        if source is None:
            source = catalog.resolve(name)
            size = catalog.size(source.url)
        else:
            size = source.stat().st_size
        if size > catalog.FAT_MAX and iso_format == "vfat":
            raise Error(f"{name} has {gib(size)}, more than the 4 GiB vfat can hold")
        chosen.append((source, size))
    return chosen


def fetch(chosen: list[tuple[Source, int]], top: Path) -> None:
    """Put ISOs on the stick."""
    folder = top / menu.ISO_DIR
    folder.mkdir(exist_ok=True)
    for source, size in chosen:
        name = source.name if isinstance(source, Path) else source.filename
        target, partial = folder / name, folder / (name + ".part")
        if target.exists() and target.stat().st_size == size:
            click.echo(f"{name} is already there")
            continue
        have = partial.stat().st_size if partial.exists() else 0
        free = shutil.disk_usage(folder).free
        if size - have > free:
            raise Error(f"{name} needs {gib(size - have)}, only {gib(free)} is free")
        click.echo(f"Adding {name}, {gib(size)}")
        if isinstance(source, Path):
            catalog.copy(source, folder)
        else:
            catalog.download(source, folder)


def refresh(top: Path) -> None:
    titles = menu.update(top, disk.fstype(top))
    click.echo("The GRUB menu has:" if titles else "The GRUB menu has no ISOs yet.")
    for title in titles:
        click.echo(f"  {title}")
    click.echo("Writing out to the stick...")
    disk.sync(top)


# Commands


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="busbi")
def cli() -> None:
    """Provision a USB stick that boots a choice of Linux live ISOs."""


@cli.command()
@click.argument("disk_path", metavar="DISK", shell_complete=complete_disk)
@click.argument("iso", nargs=-1, shell_complete=complete_new_iso)
@click.option("--fs", "iso_format", type=click.Choice(disk.ISO_FORMATS),
              default=disk.ISO_FORMAT, show_default=True,
              help="File system of the partition for ISOs and general storage.")
@click.option("-p", "--part", multiple=True, metavar="FORMAT:SIZE[:LABEL]",
              shell_complete=complete_part,
              help="Also make a partition, up to 2, or 3 with --fs vfat.  FORMAT is one of "
              f"{', '.join(disk.FORMATS)}.")
@mode_option
@yes_option
def init(disk_path: str, iso: tuple[str, ...], iso_format: str, part: tuple[str, ...],
         mode: str, yes: bool) -> None:
    """ERASE a USB stick and make it boot ISOs.

    DISK is the whole disk, such as /dev/sdX.  Each ISO is a name from "busbi
    list" or a local ISO file.
    """
    run = make_runner(mode)
    extra = [disk.parse_part(text) for text in part]
    node = disk.disk(disk_path)
    need_packages(run, [iso_format, *(p.fstype for p in extra)])
    need_access(disk_path, run)
    if run.rootless and not host.may_mount():
        raise Error(f"you may not mount removable disks, {HELP}")
    parts = disk.plan(node["size"] // disk.SECTOR, iso_format, extra)
    chosen = choose(iso, iso_format)
    needed, room = sum(size for _, size in chosen) + SPARE, parts[0].sectors * disk.SECTOR
    if needed > room:
        raise Error(f"the ISOs need {gib(needed)}, their partition has {gib(room)}")

    click.echo(f"{disk_path}: {(node['model'] or 'unknown model').strip()}, {gib(node['size'])}")
    for old in node.get("children", []):
        click.echo(f"  now has {old['path']}: {gib(old['size'])} "
                   f"{old['fstype'] or 'unknown'} {old['label'] or ''}")
    for new in parts:
        click.echo(f"  will get {new.fstype} {gib(new.sectors * disk.SECTOR)} {new.label}")
    confirm(f"This erases everything on {disk_path}.", yes)

    disk.unmount_all(node, run)
    disk.make(disk_path, parts, run)
    first = disk.partition(disk_path, 1)
    if iso_format != "vfat":
        with disk.mounted(disk.partition(disk_path, 2), run) as top:
            disk.install_files(top, separate=True)
    with disk.mounted(first, run) as top:
        if iso_format == "vfat":
            disk.install_files(top, separate=False)
        menu.update(top, iso_format)  # leave it bootable even if a download fails
        fetch(chosen, top)
        refresh(top)
    click.echo(f"{disk_path} is ready.")


@cli.command()
@click.argument("iso", nargs=-1, required=True, shell_complete=complete_new_iso)
@device_option
@mode_option
def add(iso: tuple[str, ...], device: str | None, mode: str) -> None:
    """Add ISOs to a stick.

    Each ISO is a name from "busbi list" or a local ISO file.
    """
    with stick(device, mode) as top:
        chosen = choose(iso, disk.fstype(top))
        try:
            fetch(chosen, top)
        finally:
            refresh(top)


@cli.command()
@click.argument("iso", nargs=-1, required=True, shell_complete=complete_old_iso)
@device_option
@mode_option
@yes_option
def remove(iso: tuple[str, ...], device: str | None, mode: str, yes: bool) -> None:
    """Remove ISOs from a stick.

    Each ISO is a name from "busbi list", a file name or a glob.
    """
    with stick(device, mode) as top:
        doomed: list[Path] = []
        for name in iso:
            distro = catalog.CATALOG.get(name)
            found = [path for path in menu.isos(top)
                     if (re.fullmatch(distro.pattern, path.name) if distro
                         else fnmatch.fnmatchcase(path.name, name))]
            if not found:
                raise Error(f"no ISO on the stick matches {name!r}")
            doomed += [path for path in found if path not in doomed]
        for path in doomed:
            click.echo(path.name)
        confirm("This deletes the above from the stick.", yes)
        for path in doomed:
            path.unlink()
        refresh(top)


@cli.command()
@click.option("--grub", is_flag=True, help="Also update GRUB itself to the version of this host.")
@device_option
@mode_option
def update(grub: bool, device: str | None, mode: str) -> None:
    """Rewrite the GRUB menu for the ISOs now on a stick."""
    run, separate = make_runner(mode), False
    if grub:
        need_packages(run, [])
        if device and Path(device).is_dir():
            raise Error("--grub needs the disk, not its mount point")
        whole = disk.disk_of(disk.find_partition(device))
        need_access(whole, run)
        number = disk.boot_number(whole)
        separate = number != 1
        disk.update_bios(whole, number, run)
        if separate:
            with disk.mounted(disk.partition(whole, number), run) as top:
                disk.install_files(top, separate=True)
    with stick(device, mode) as top:
        if grub and not separate:
            disk.install_files(top, separate=False)
        refresh(top)


@cli.command()
@device_option
@mode_option
def status(device: str | None, mode: str) -> None:
    """Show what is on a stick."""
    with stick(device, mode) as top:
        for path in menu.isos(top):
            click.echo(f"{gib(path.stat().st_size):>9}  "
                       f"{catalog.title(path.name)}  ({path.name})")
        click.echo(f"{gib(shutil.disk_usage(top).free):>9}  free on {disk.fstype(top)}")


@cli.command("list")
def list_() -> None:
    """List the supported ISOs."""
    for name, distro in catalog.CATALOG.items():
        click.echo(f"{name:18}{distro.title:30}{'not on exFAT' if distro.casper else ''}".rstrip())


@cli.command()
@click.argument("disk_path", metavar="[DISK]", required=False, shell_complete=complete_disk)
def check(disk_path: str | None) -> None:
    """Check that this host is ready for rootless use, of DISK if given."""
    good = True

    def report(ok: bool, text: str, advice: str) -> None:
        nonlocal good
        good = good and ok
        click.echo(f"{'ok ' if ok else 'NO '} {text}{'' if ok else ': ' + advice}")

    needed = host.missing_packages("direct", [disk.ISO_FORMAT])
    report(not needed, "required packages", f"apt install {' '.join(needed)}")
    extra = [name for name in host.missing_packages("direct", list(host.NEEDS_FORMAT))
             if name not in needed]
    if extra:
        click.echo(f"--  for other kinds of partitions: apt install {' '.join(extra)}")
    report(host.may_mount(), "may mount removable disks",
           "log in at the desktop or see 'busbi setup --headless'")
    if disk_path:
        disk.disk(disk_path)
        report(host.writable(disk_path), f"may write to {disk_path}", "see 'busbi setup'")
    if not good:
        raise Error("rootless use is not possible yet; "
                    "--as sudo, --as print or running as root needs only the packages")


@cli.command()
@click.option("--headless", is_flag=True,
              help="Also allow use without a desktop login, such as over ssh.")
def setup(headless: bool) -> None:
    """Print root commands that make this host ready."""
    click.echo(f"# Run as root:\n\n{host.PACKAGES}")
    click.echo((host.HEADLESS if headless else host.DESKTOP).replace(
        "USER", os.environ.get("SUDO_USER") or os.environ.get("USER", "USER")), nl=False)


add_completions(cli, "busbi")


def main() -> None:
    try:
        cli(prog_name="busbi")
    except (Error, OSError) as err:
        sys.exit(f"busbi: {err}")
