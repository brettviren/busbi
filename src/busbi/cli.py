"""Command line interface."""

import contextlib
import fnmatch
import os
import re
import shlex
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

import click

from . import Error, catalog, disk, early, host, menu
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


def stop(problem: str) -> None:
    raise Error(problem)


# What to do about a problem: stop, or for a dry run take note and go on.
Report = Callable[[str], None]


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


def need_packages(run: disk.Runner, formats: list[str], report: Report = stop) -> None:
    if missing := host.missing_packages(run.mode, formats):
        report(f"first install: {' '.join(missing)}")


def need_access(device: str, run: disk.Runner, report: Report = stop) -> None:
    if run.rootless and not host.writable(device):
        report(f"you may not write to {device}, {HELP}")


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


def examine(path: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Tell the file systems an ISO can not work from, and the programs it takes to add it."""
    try:
        with path.open("rb") as fobj:
            iso = Iso(fobj)
            return catalog.not_on(iso, path.name), early.tools(iso)
    except IsoError as err:
        raise Error(f"{path}: {err}") from err


def choose(names: tuple[str, ...], iso_format: str,
           report: Report = stop) -> list[tuple[Source, int]]:
    """Turn catalog names and local files into sources and their sizes.

    Report those that can not work from a file system.
    """
    chosen: list[tuple[Source, int]] = []
    for name in names:
        source: Source
        if name in catalog.CATALOG:
            distro, source = catalog.CATALOG[name], None
            not_on, tools = distro.not_on, distro.tools
        elif name.lower().endswith(".iso") and Path(name).is_file():
            source = Path(name)
            not_on, tools = examine(source)
        else:
            raise Error(f"{name!r} is not in 'busbi list' nor an ISO file")
        if why := catalog.refusal(not_on, iso_format):
            report(f"{name}: {why}")
        if missing := host.missing_tools(tools):
            report(f"{name}: first install: {' '.join(missing)}")
        if source is None:
            source = catalog.resolve(name)
            size = catalog.size(source.url)
        else:
            size = source.stat().st_size
        if size > catalog.FAT_MAX and iso_format == "vfat":
            report(f"{name} has {gib(size)}, more than the 4 GiB vfat can hold")
        chosen.append((source, size))
    return chosen


def describe(node: dict, parts: list[disk.Part], chosen: list[tuple[Source, int]]) -> None:
    """Say what init does to a disk."""
    click.echo(f"{node['path']}: {(node['model'] or 'unknown model').strip()}, {gib(node['size'])}")
    for old in node.get("children", []):
        mounts = " ".join(filter(None, old["mountpoints"]))
        click.echo(f"  now has  {old['path']}: {gib(old['size'])} {old['fstype'] or 'unknown'} "
                   f"{old['label'] or ''}{f', mounted at {mounts}' if mounts else ''}".rstrip())
    isos, boot = disk.numbers(parts)
    for number, new in enumerate(parts, 1):
        uses = [*(["ISOs"] if number == isos else []), *(["GRUB"] if number == boot else [])]
        click.echo(f"  will get {disk.partition(node['path'], number)}: "
                   f"{gib(new.sectors * disk.SECTOR)} {new.fstype} {new.label}"
                   f"{f', for {" and ".join(uses)}' if uses else ''}")
    downloads = [(source, size) for source, size in chosen if not isinstance(source, Path)]
    for source, size in chosen:
        if isinstance(source, Path):
            click.echo(f"  copy     {gib(size)} {source}")
    for source, size in downloads:
        click.echo(f"  download {gib(size)} {source.url}")
    if downloads:
        click.echo(f"  {gib(sum(size for _, size in downloads))} to download in all")
    if chosen:
        left = parts[isos - 1].sectors * disk.SECTOR - SPARE - sum(size for _, size in chosen)
        click.echo(f"  about {gib(max(left, 0))} stays free on {parts[isos - 1].label}")


def file_name(source: Source) -> str:
    return source.name if isinstance(source, Path) else source.filename


def fetch(source: Source, size: int, top: Path) -> None:
    """Put an ISO on the stick."""
    folder, name = top / menu.ISO_DIR, file_name(source)
    folder.mkdir(exist_ok=True)
    target, partial = folder / name, folder / (name + ".part")
    if target.exists() and target.stat().st_size == size:
        click.echo(f"{name} is already there")
        return
    have = partial.stat().st_size if partial.exists() else 0
    free = shutil.disk_usage(folder).free
    if size - have > free:
        raise Error(f"{name} needs {gib(size - have)}, only {gib(free)} is free")
    if isinstance(source, Path):
        catalog.copy(source, folder)
    else:
        catalog.download(source, folder)


def write_menu(top: Path) -> None:
    titles = menu.update(top, disk.fstype(top))
    click.echo("The GRUB menu has:" if titles else "The GRUB menu has no ISOs yet.")
    for title in titles:
        click.echo(f"  {title}")


def refresh(top: Path) -> None:
    write_menu(top)
    click.echo("Writing out to the stick...")
    disk.sync(top)


# The steps of init


class Step(NamedTuple):
    """A part of what init does."""
    text: str
    do: Callable[[], None]
    left: str  # the state of the stick if this fails


class Init:
    """Makes a stick.  What it is going to do is in its steps."""

    def __init__(self, node: dict, parts: list[disk.Part], names: tuple[str, ...],
                 chosen: list[tuple[Source, int]], run: disk.Runner):
        self.unfinished: list[str] = []
        self._node, self._parts, self._run = node, parts, run
        self._device = device = node["path"]
        self._isos, self._boot = disk.numbers(parts)
        self._open = contextlib.ExitStack()  # with the ISO partition mounted
        self._top = Path()
        named = [(disk.partition(device, n), part) for n, part in enumerate(parts, 1)]
        plain = [f"{name} ({part.fstype})" for name, part in named
                 if part.fstype not in ("luks", "none")]
        secret = [name for name, part in named if part.fstype == "luks"]
        isos, boot = named[self._isos - 1][0], named[self._boot - 1][0]

        again = "The former content is lost and the stick does not boot.  Run busbi init again."
        self.steps = [
            Step(f"Unmount {device}", self._unmount, "Nothing on it was changed."),
            Step(f"Erase {device}: write a partition table, and GRUB for BIOS",
                 lambda: disk.partition_disk(device, parts, run), again),
            Step(f"Make file systems on {', '.join(plain)}",
                 lambda: disk.make_filesystems(device, parts, run), again)]
        if secret:
            self.steps.append(Step(
                f"Encrypt {', '.join(secret)}: asks for a new passphrase, twice and then to open it",
                self._encrypt, again))
        if boot != isos:
            self.steps.append(Step(f"Install GRUB on {boot}", self._grub, again))
        self.steps.append(Step(
            f"Mount {isos} for the ISOs{', install GRUB' if boot == isos else ''} and make "
            "an empty menu", self._mount, again))
        for number, (source, size) in enumerate(chosen):
            missing = shlex.join(names[number:])
            self.steps.append(Step(
                f"{'Copy' if isinstance(source, Path) else 'Download'} {file_name(source)}, "
                f"{gib(size)}", lambda source=source, size=size: fetch(source, size, self._top),
                "The stick boots, but ISOs are missing.  Those that are there get in the menu, "
                f"and downloads resume, by: busbi add -d {device} {missing}"))
        self.steps += [
            Step("Write the menu of the ISOs", lambda: write_menu(self._top),
                 f"All ISOs are there, but not in the menu.  Run: busbi update -d {device}"),
            Step("Write out what is still in memory, which can take minutes, and unmount",
                 self._finish,
                 f"Some files may be damaged.  Run: busbi check --mount {device}")]

    def _unmount(self) -> None:
        disk.unmount_all(self._node, self._run)

    def _encrypt(self) -> None:
        self.unfinished = disk.encrypt(self._device, self._parts, self._run)

    def _grub(self) -> None:
        with disk.mounted(disk.partition(self._device, self._boot), self._run) as top:
            disk.install_files(top, self._isos)

    def _mount(self) -> None:
        self._top = self._open.enter_context(
            disk.mounted(disk.partition(self._device, self._isos), self._run))
        if self._boot == self._isos:
            disk.install_files(self._top)
        menu.update(self._top, disk.fstype(self._top))  # so that it boots from here on

    def _finish(self) -> None:
        disk.sync(self._top)
        self._open.close()

    def show(self) -> None:
        """Print the steps."""
        click.echo("Steps:")
        for number, step in enumerate(self.steps, 1):
            click.echo(f"{number:4}. {step.text}")

    def run(self) -> None:
        """Do the steps.  If one fails tell what state that leaves the stick in."""
        with self._open:
            for number, step in enumerate(self.steps, 1):
                place = f"step {number} of {len(self.steps)}"
                click.echo(f"\n[{number}/{len(self.steps)}] {step.text}")
                try:
                    step.do()
                except (Error, OSError) as err:
                    raise Error(f"{err}\n\nThis failed in {place}: {step.text}.\n{step.left}") from err
                except KeyboardInterrupt:
                    click.echo(f"\n\nStopped in {place}: {step.text}.\n{step.left}", err=True)
                    raise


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
              help="File system of the partition for ISOs, and for general storage without --storage.")
@click.option("--storage", metavar="FORMAT:SIZE[:LABEL]", shell_complete=complete_part,
              help="Also make a partition for general storage ahead of all others, where Windows "
              "looks for it.")
@click.option("-p", "--part", multiple=True, metavar="FORMAT:SIZE[:LABEL]",
              shell_complete=complete_part,
              help="Also make a partition.  There can be 2, but 1 with --storage or else 3 with "
              f"--fs vfat.  FORMAT is one of {', '.join(disk.FORMATS)}.")
@click.option("-n", "--dry-run", is_flag=True,
              help="Only tell the steps, the sizes, and what is in the way of it.")
@mode_option
@yes_option
def init(disk_path: str, iso: tuple[str, ...], iso_format: str, storage: str | None,
         part: tuple[str, ...], dry_run: bool, mode: str, yes: bool) -> None:
    """ERASE a USB stick and make it boot ISOs.

    DISK is the whole disk, such as /dev/sdX.  Each ISO is a name from "busbi
    list" or a local ISO file.
    """
    problems: list[str] = []
    report = problems.append if dry_run else stop
    run = make_runner(mode)
    extra = [disk.parse_part(text) for text in part]
    store = disk.parse_part(storage, "STORAGE") if storage else None
    node = disk.disk(disk_path)
    need_access(disk_path, run, report)
    if run.rootless and not host.may_mount():
        report(f"you may not mount removable disks, {HELP}")
    parts = disk.plan(node["size"] // disk.SECTOR, iso_format, extra, store)
    need_packages(run, [new.fstype for new in parts], report)
    isos, _ = disk.numbers(parts)
    chosen = choose(iso, iso_format, report)
    needed, room = sum(size for _, size in chosen) + SPARE, parts[isos - 1].sectors * disk.SECTOR
    if needed > room:
        report(f"the ISOs need {gib(needed)}, their partition has {gib(room)}")

    describe(node, parts, chosen)
    job = Init(node, parts, iso, chosen, run)
    if dry_run:
        job.show()
        for problem in problems:
            click.echo(f"Problem: {problem}")
        if problems:
            raise Error("this would not work yet, nothing was changed")
        click.echo("This was a dry run, nothing was changed.")
        return
    confirm(f"This erases everything on {disk_path}.", yes)

    job.run()
    click.echo()
    if job.unfinished:
        raise Error(f"{disk_path} is ready, but not its encrypted partition "
                    f"{', '.join(job.unfinished)}.\nTo finish that with the passphrase you chose "
                    f"run: busbi check --mount {disk_path}")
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
            for source, size in chosen:
                click.echo(f"Adding {file_name(source)}, {gib(size)}")
                fetch(source, size, top)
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
    run, together = make_runner(mode), False
    if grub:
        need_packages(run, [])
        if device and Path(device).is_dir():
            raise Error("--grub needs the disk, not its mount point")
        node = disk.find_partition(device)
        whole, isos = disk.disk_of(node), disk.number_of(node)
        need_access(whole, run)
        boot = disk.boot_number(whole)
        together = boot == isos
        disk.update_bios(whole, boot, run)
        if not together:
            with disk.mounted(disk.partition(whole, boot), run) as top:
                disk.install_files(top, isos)
    with stick(device, mode) as top:
        if together:
            disk.install_files(top)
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
    """List the supported ISOs, and what they require.

    All of them boot with UEFI and with BIOS.  Those not marked "Secure Boot off"
    work with it on too, but only from a stick made with a --fs other than exfat.
    """
    for name, distro in catalog.CATALOG.items():
        click.echo(f"{name:20}{distro.title:26}{', '.join(distro.requirements)}".rstrip())
    click.echo("\nAll boot with UEFI and with BIOS.  With --fs exfat Secure Boot has to be off "
               "for any.", err=True)  # not for a program that reads the list


def mount_part(part: dict) -> str | None:
    """Mount a partition, open or not, and tell where, or None if it has nothing to mount."""
    node, label = part["path"], part["label"] or "luks"
    if part["fstype"] == "crypto_LUKS":
        content = disk.opened(node)
        if content is None:
            click.echo(f"\n{node} {label} is encrypted.")
            content = disk.unlock(node)
        if content is None:
            raise Error("no passphrase given was right.  If it is lost then so is the content")
        if disk.is_blank(content):
            click.echo(f"{node} is open but has no file system, as when init could not finish it.")
            try:
                confirm("Making one erases anything that is there.", yes=False)
            except Error:
                disk.lock(node)
                raise
            disk.format_opened(content, label)
        node = content
    elif part["fstype"] is None:
        return None
    return disk.mount(node)


def mount_all(whole: str) -> bool:
    """Mount all partitions of a stick, and tell if that and what is on them is fine."""
    good, tops, undo = True, {}, []
    for part in disk.usb_disk(whole).get("children", []):
        node = part["path"]
        name = f"{node} {part['fstype'] or ''} {part['label'] or ''}".rstrip()
        try:
            top = mount_part(part)
        except Error as err:
            good = False
            click.echo(f"NO  {name}: {err}")
            continue
        if top is None:
            click.echo(f"--  {name} has no file system")
            continue
        click.echo(f"ok  {name} is mounted at {top}")
        tops[part["label"]] = Path(top)
        content = disk.opened(node) if part["fstype"] == "crypto_LUKS" else None
        undo.append(f"udisksctl unmount -b {content or node}")
        if content:
            undo.append(f"udisksctl lock -b {node}")
    if isos := tops.get(disk.LABEL):
        grub = tops.get(disk.BOOT_LABEL, isos)
        if (grub / "EFI/BOOT/grubx64.efi").exists() and (isos / menu.GRUB_DIR / "grub.cfg").exists():
            click.echo(f"ok  GRUB is installed, {len(menu.isos(isos))} ISOs")
        else:
            good = False
            click.echo("NO  GRUB is not installed: run 'busbi update --grub', then 'busbi add'")
    if undo:
        click.echo("\nBefore you unplug it eject it in the file manager, or run:")
        for command in undo:
            click.echo(f"  {command}")
    return good


@cli.command()
@click.argument("disk_path", metavar="[DISK]", required=False, shell_complete=complete_disk)
@click.option("--mount", is_flag=True,
              help="Also mount all partitions of DISK, or else of the one stick there is, and "
              "leave them so.  This asks for the passphrase of an encrypted one, and finishes it "
              "if init could not.")
def check(disk_path: str | None, mount: bool) -> None:
    """Check that this host is ready for rootless use, of DISK if given."""
    good = True
    if mount and not disk_path:
        disk_path = disk.disk_of(disk.find_partition(None))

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
    if tools := host.missing_tools(host.NEEDS_ISO):
        click.echo(f"--  for NixOS and Guix ISOs: apt install {' '.join(tools)}")
    report(host.may_mount(), "may mount removable disks",
           "log in at the desktop or see 'busbi setup --headless'")
    if disk_path:
        disk.usb_disk(disk_path)
        report(host.writable(disk_path), f"may write to {disk_path}", "see 'busbi setup'")
    if mount and not mount_all(disk_path):
        raise Error(f"not all is well with {disk_path}")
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
