"""Command line interface."""

import argparse
import contextlib
import fnmatch
import os
import re
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

from . import Error, catalog, disk, host, menu

SPARE = 64 << 20  # room for GRUB and file system overhead
HELP = "see 'busbi check', 'busbi setup' or use --as sudo or --as print"


def confirm(question: str, args: argparse.Namespace) -> None:
    if args.yes:
        return
    try:
        answer = input(f"{question} Type yes to go on: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "yes":
        raise Error("stopped, nothing was changed")


def gib(size: int) -> str:
    return f"{size / 2**30:.1f} GiB"


def runner(args: argparse.Namespace) -> disk.Runner:
    if os.geteuid() == 0 or args.mode == "rootless":
        return disk.Runner("direct")
    return disk.Runner(args.mode)


def writable(device: str, args: argparse.Namespace) -> None:
    if runner(args).rootless and not host.writable(device):
        raise Error(f"you may not write to {device}, {HELP}")


@contextlib.contextmanager
def stick(args: argparse.Namespace) -> Iterator[Path]:
    """Give the top directory of the stick's ISO partition."""
    if args.device and Path(args.device).is_dir():
        yield Path(args.device)
        return
    node = disk.find_partition(args.device)
    with disk.mounted(node, runner(args)) as top:
        yield top


# Choosing ISOs


Source = catalog.Release | Path


def choose(names: list[str]) -> list[tuple[Source, int]]:
    """Turn catalog names and local files into sources and their sizes."""
    chosen: list[tuple[Source, int]] = []
    for name in names:
        source: Source
        if name in catalog.CATALOG:
            source = catalog.resolve(name)
            size = catalog.size(source.url)
            filename = source.filename
        elif name.lower().endswith(".iso") and Path(name).is_file():
            source, size, filename = Path(name), Path(name).stat().st_size, Path(name).name
        else:
            raise Error(f"{name!r} is not in 'busbi list' nor an ISO file")
        if size > catalog.FAT_MAX:
            raise Error(f"{filename} has {gib(size)}, more than the 4 GiB vfat can hold")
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
            print(f"{name} is already there")
            continue
        have = partial.stat().st_size if partial.exists() else 0
        free = shutil.disk_usage(folder).free
        if size - have > free:
            raise Error(f"{name} needs {gib(size - have)}, only {gib(free)} is free")
        print(f"Adding {name}, {gib(size)}", flush=True)
        if isinstance(source, Path):
            catalog.copy(source, folder)
        else:
            catalog.download(source, folder)


def refresh(top: Path) -> None:
    titles = menu.update(top)
    print("The GRUB menu has:" if titles else "The GRUB menu has no ISOs yet.")
    for title in titles:
        print(f"  {title}")
    print("Writing out to the stick...", flush=True)
    os.sync()


# Commands


def cmd_init(args: argparse.Namespace) -> None:
    parts = [disk.parse_part(text) for text in args.part]
    run = runner(args)
    node = disk.disk(args.disk)
    if missing := host.missing_packages(run.mode, [part.fstype for part in parts]):
        raise Error(f"first install: {' '.join(missing)}")
    writable(args.disk, args)
    if run.rootless and not host.may_mount():
        raise Error(f"you may not mount removable disks, {HELP}")
    sectors = node["size"] // disk.SECTOR
    table = disk.layout(sectors, parts)
    chosen = choose(args.iso)
    needed, room = sum(size for _, size in chosen) + SPARE, table[0][1] * disk.SECTOR
    if needed > room:
        raise Error(f"the ISOs need {gib(needed)}, their partition has {gib(room)}")

    print(f"{args.disk}: {(node['model'] or 'unknown model').strip()}, {gib(node['size'])}")
    for part in node.get("children", []):
        print(f"  now has {part['path']}: {gib(part['size'])} "
              f"{part['fstype'] or 'unknown'} {part['label'] or ''}")
    print(f"  will get vfat {gib(room)} {disk.LABEL}")
    for part in parts:
        print(f"  will get {part.fstype} {gib(part.sectors * disk.SECTOR)} {part.label}")
    confirm(f"This erases everything on {args.disk}.", args)

    disk.unmount_all(node, run)
    disk.make(args.disk, sectors, parts, run)
    with disk.mounted(disk.partition(args.disk, 1), run) as top:
        disk.install_files(top)
        menu.update(top)  # leave it bootable even if a download fails
        fetch(chosen, top)
        refresh(top)
    print(f"{args.disk} is ready.")


def cmd_add(args: argparse.Namespace) -> None:
    chosen = choose(args.iso)
    with stick(args) as top:
        try:
            fetch(chosen, top)
        finally:
            refresh(top)


def cmd_remove(args: argparse.Namespace) -> None:
    with stick(args) as top:
        doomed = []
        for name in args.iso:
            distro = catalog.CATALOG.get(name)
            found = [path for path in menu.isos(top)
                     if (re.fullmatch(distro.pattern, path.name) if distro
                         else fnmatch.fnmatchcase(path.name, name))]
            if not found:
                raise Error(f"no ISO on the stick matches {name!r}")
            doomed += [path for path in found if path not in doomed]
        for path in doomed:
            print(path.name)
        confirm("This deletes the above from the stick.", args)
        for path in doomed:
            path.unlink()
        refresh(top)


def cmd_update(args: argparse.Namespace) -> None:
    if args.grub:
        if missing := host.missing_packages(runner(args).mode, []):
            raise Error(f"first install: {' '.join(missing)}")
        if args.device and Path(args.device).is_dir():
            raise Error("--grub needs the disk, not its mount point")
        device = disk.disk_of(disk.find_partition(args.device))
        writable(device, args)
        disk.update_bios(device, runner(args))
    with stick(args) as top:
        if args.grub:
            disk.install_files(top)
        refresh(top)


def cmd_list(args: argparse.Namespace) -> None:
    for name, distro in catalog.CATALOG.items():
        print(f"{name:20}{distro.title}")


def cmd_status(args: argparse.Namespace) -> None:
    with stick(args) as top:
        for path in menu.isos(top):
            print(f"{gib(path.stat().st_size):>9}  {catalog.title(path.name)}  ({path.name})")
        print(f"{gib(shutil.disk_usage(top).free):>9}  free")


def cmd_check(args: argparse.Namespace) -> None:
    good = True

    def report(ok: bool, text: str, advice: str) -> None:
        nonlocal good
        good = good and ok
        print(f"{'ok ' if ok else 'NO '} {text}{'' if ok else ': ' + advice}")

    missing = host.missing_packages("direct", list(host.NEEDS_FORMAT))
    optional = {package for _, package in host.NEEDS_FORMAT.values()}
    needed = [package for package in missing if package not in optional]
    report(not needed, "required packages", f"apt install {' '.join(needed)}")
    if extra := [package for package in missing if package in optional]:
        print(f"--  for some kinds of extra partitions: apt install {' '.join(extra)}")
    report(host.may_mount(), "may mount removable disks",
           "log in at the desktop or see 'busbi setup --headless'")
    if args.disk:
        disk.disk(args.disk)
        report(host.writable(args.disk), f"may write to {args.disk}", "see 'busbi setup'")
    if not good:
        raise Error("rootless use is not possible yet; "
                    "--as sudo, --as print or running as root needs only the packages")


def cmd_setup(args: argparse.Namespace) -> None:
    print("# Run as root:\n")
    print(host.PACKAGES)
    print((host.HEADLESS if args.headless else host.DESKTOP).replace(
        "USER", os.environ.get("SUDO_USER") or os.environ.get("USER", "USER")), end="")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="busbi", description=__doc__ and
                                  "Provision a USB stick that boots Linux live ISOs.")
    commands = top.add_subparsers(required=True, metavar="COMMAND")

    def command(name: str, func, text: str, mode=False, device=False, yes=False):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(func=func)
        if mode:
            sub.add_argument(
                "--as", dest="mode", choices=("rootless", "sudo", "print"),
                default="rootless", help="how to do what may need root: as you "
                "(default), with sudo, or print commands for you to run as root")
        if device:
            sub.add_argument("-d", "--device", help="the stick's disk, ISO partition "
                             f"or mount point (default: the one labeled {disk.LABEL})")
        if yes:
            sub.add_argument("-y", "--yes", action="store_true", help="do not ask")
        return sub

    sub = command("init", cmd_init, "ERASE a USB stick and make it boot ISOs",
                  mode=True, yes=True)
    sub.add_argument("disk", help="the whole disk, such as /dev/sdX")
    sub.add_argument("iso", nargs="*", help="names from 'busbi list' or local ISO files")
    sub.add_argument("-p", "--part", action="append", default=[],
                     metavar="FORMAT:SIZE[:LABEL]", help="also make a partition, up to 3; "
                     f"FORMAT is one of {', '.join(disk.FORMATS)}")
    sub = command("add", cmd_add, "add ISOs to a stick", mode=True, device=True)
    sub.add_argument("iso", nargs="+", help="names from 'busbi list' or local ISO files")
    sub = command("remove", cmd_remove, "remove ISOs from a stick",
                  mode=True, device=True, yes=True)
    sub.add_argument("iso", nargs="+", help="names from 'busbi list', file names or globs")
    sub = command("update", cmd_update, "rewrite the GRUB menu for the ISOs now on a stick",
                  mode=True, device=True)
    sub.add_argument("--grub", action="store_true", help="also update GRUB itself "
                     "to the version of this host")
    command("status", cmd_status, "show what is on a stick", mode=True, device=True)
    command("list", cmd_list, "list the supported ISOs")
    sub = command("check", cmd_check, "check that this host is ready for rootless use")
    sub.add_argument("disk", nargs="?", help="also check access to this disk")
    sub = command("setup", cmd_setup, "print root commands that make this host ready")
    sub.add_argument("--headless", action="store_true",
                     help="also allow use without a desktop login, such as over ssh")
    return top


def main() -> None:
    args = parser().parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        sys.exit("\nbusbi: interrupted")
    except (Error, OSError) as err:
        sys.exit(f"busbi: {err}")
