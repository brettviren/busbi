"""What the shell can complete: ISOs, disks, sticks and partitions.

Each completer is the ``shell_complete`` of a parameter in busbi.cli.  They run
while a command line is being typed.  So they only look, never mount or use the
network, and say nothing of whatever goes wrong.
"""

import re
from collections.abc import Callable, Iterable
from functools import wraps
from pathlib import Path

import click
from click.shell_completion import CompletionItem

from . import Error, catalog, disk, menu

Found = Iterable[tuple[str, str | None]]


def _gb(size: int) -> str:
    return f"{size / 1e9:.0f} GB"  # as printed on the stick


def completer(find: Callable[[click.Context, str], Found]):
    """Make a ``shell_complete`` of a function that finds values and their help.

    For a word that looks like a path and is not among them, files are offered.
    """
    @wraps(find)
    def shell_complete(ctx: click.Context, param: click.Parameter,
                       incomplete: str) -> list[CompletionItem]:
        try:
            found = dict(find(ctx, incomplete))
        except Exception:  # a traceback would garble the command line being typed
            found = {}
        given = ctx.params.get(param.name) or () if param.nargs == -1 or param.multiple else ()
        items = [CompletionItem(value, help=text) for value, text in found.items()
                 if value.startswith(incomplete) and value not in given
                 and value.split() == [value]]
        if not items and re.match(r"[~./]", incomplete):
            return [CompletionItem(incomplete, type="file")]
        return items

    return shell_complete


def _catalog() -> Found:
    return [(name, distro.title) for name, distro in catalog.CATALOG.items()]


def _format(ctx: click.Context) -> str | None:
    """Tell the file system that ISOs are going to be on."""
    if "disk_path" in ctx.params:  # of busbi init
        return ctx.params.get("iso_format") or disk.ISO_FORMAT
    try:
        return disk.format_of(disk.find_partition(ctx.params.get("device")))
    except Error:
        return None


@completer
def complete_new_iso(ctx, incomplete):
    """ISOs of the catalog that can work on the stick, and ISO files here."""
    exfat = _format(ctx) == "exfat"
    known = [(name, text) for name, text in _catalog()
             if not (exfat and catalog.CATALOG[name].casper)]
    return [*known, *((path.name, "file here") for path in sorted(Path().glob("*.iso")))]


def _top(device: str | None) -> Path | None:
    """Find where a stick is mounted, if it is."""
    if device and Path(device).is_dir():
        return Path(device)
    mount = disk.mount_of(disk.find_partition(device))
    return Path(mount) if mount else None


@completer
def complete_old_iso(ctx, incomplete):
    """ISOs on the stick.  Unless it is mounted all of the catalog may be there."""
    top = _top(ctx.params.get("device"))
    if top is None:
        return _catalog()
    files = [path.name for path in menu.isos(top)]
    names = [(name, distro.title) for name, distro in catalog.CATALOG.items()
             if any(re.fullmatch(distro.pattern, file) for file in files)]
    return [*names, *((file, catalog.title(file)) for file in files)]


@completer
def complete_disk(ctx, incomplete):
    """Disks that ``busbi init`` would accept, by kind."""
    return [(node["path"], f"{(node['model'] or 'disk').strip()}, {_gb(node['size'])}")
            for node in disk.sticks()]


@completer
def complete_stick(ctx, incomplete):
    """Disks that busbi made, and where they are mounted."""
    found = {}
    for node in disk.sticks():
        for part in node.get("children", []):
            if part["label"] == disk.LABEL:
                text = f"{(node['model'] or 'disk').strip()}, {_gb(node['size'])}"
                found[node["path"]] = text
                found.update((mount, text) for mount in part["mountpoints"] if mount)
    return found.items()


@completer
def complete_part(ctx, incomplete):
    """FORMAT:, then a SIZE that the disk has room for."""
    fstype, colon, _ = incomplete.partition(":")
    if not colon:
        return [(f"{name}:", "then a size, as 20G") for name in disk.FORMATS]
    # Click has not yet assigned the arguments when it completes an option.
    given = (ctx.params.get("disk_path"), *ctx.args)
    room = next((node["size"] for node in disk.sticks() if node["path"] in given), 2**41)
    return [(f"{fstype}:{size}G", None) for size in (1, 5, 10, 20, 50, 100, 200, 500)
            if (size + 1) * 2**30 < room]
