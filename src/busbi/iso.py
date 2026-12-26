"""Read files out of an ISO image without mounting it or needing root.

This understands just enough ISO 9660 with Rock Ridge names to find and read
the small boot configuration files on a Linux live ISO.
"""

import fnmatch
import struct
import zlib
from typing import BinaryIO, Iterator, NamedTuple

SECTOR = 2048
ZISOFS = bytes.fromhex("37e45396c9dbd607")  # starts a compressed file


class IsoError(Exception):
    """The file is not a readable ISO 9660 image."""


class Entry(NamedTuple):
    name: str
    is_dir: bool
    extent: int
    size: int


def _inflated(data: bytes) -> bytes:
    """Undo zisofs, by which mkisofs and the like compress single files."""
    size, header, shift = struct.unpack_from("<IBB", data, 8)
    count = -(-size >> shift)
    ends = struct.unpack_from(f"<{count + 1}I", data, header * 4)
    blocks = (zlib.decompress(data[start:end]) if end > start else bytes(1 << shift)
              for start, end in zip(ends, ends[1:]))
    return b"".join(blocks)[:size]


class Iso:
    """An ISO image opened from any seekable binary file object."""

    def __init__(self, fobj: BinaryIO):
        self._f = fobj
        pvd = self._read(16 * SECTOR, SECTOR)
        if len(pvd) < SECTOR or pvd[:6] != b"\x01CD001":
            raise IsoError("not an ISO 9660 image")
        self.label = pvd[40:72].decode("ascii", "replace").strip()
        root = pvd[156:190]
        self._root = Entry("", True, *struct.unpack_from("<I4xI", root, 2))
        self._dirs: dict[int, list[Entry]] = {}

    def _read(self, offset: int, size: int) -> bytes:
        self._f.seek(offset)
        return self._f.read(size)

    def _rock_ridge_name(self, area: bytes) -> str | None:
        """Return the Rock Ridge name in a system use area, if it has one."""
        name, pos, more = b"", 0, None
        for _ in range(64):  # bounds the continuation areas followed
            while pos + 4 <= len(area) and area[pos + 2] >= 4:
                tag, size = area[pos:pos + 2], area[pos + 2]
                if tag == b"NM":
                    name += area[pos + 5:pos + size]
                elif tag == b"CE" and size >= 28:
                    more = struct.unpack_from("<I4xI4xI", area, pos + 4)
                elif tag == b"ST":
                    break
                pos += size
            if more is None:
                break
            block, offset, length = more
            area = self._read(block * SECTOR + offset, length)
            pos, more = 0, None
        return name.decode("utf-8", "replace") or None

    def _list(self, directory: Entry) -> list[Entry]:
        if directory.extent in self._dirs:
            return self._dirs[directory.extent]
        data = self._read(directory.extent * SECTOR, directory.size)
        entries, pos = [], 0
        while pos < len(data):
            size = data[pos]
            if size == 0:  # records do not cross sectors
                pos = (pos // SECTOR + 1) * SECTOR
                continue
            rec = data[pos:pos + size]
            pos += size
            if len(rec) < 34:
                raise IsoError("corrupt directory record")
            raw = rec[33:33 + rec[32]]
            if raw in (b"\0", b"\1"):  # "." and ".."
                continue
            use = 33 + rec[32] + (1 - rec[32] % 2)
            name = self._rock_ridge_name(rec[use:])
            if name is None:
                name = raw.decode("ascii", "replace").split(";")[0]
                name = name.rstrip(".").lower()
            extent, length = struct.unpack_from("<I4xI", rec, 2)
            entries.append(Entry(name, bool(rec[25] & 2), extent, length))
        self._dirs[directory.extent] = entries
        return entries

    def _find(self, path: str) -> Entry | None:
        here = self._root
        for part in filter(None, path.split("/")):
            if not here.is_dir:
                return None
            here = next((e for e in self._list(here) if e.name == part), None)
            if here is None:
                return None
        return here

    def exists(self, path: str) -> bool:
        return self._find(path) is not None

    def offset(self, path: str) -> int:
        """Tell where in the image the content of a file starts."""
        entry = self._find(path)
        if entry is None:
            raise IsoError(f"no {path}")
        return entry.extent * SECTOR

    def read(self, path: str) -> bytes | None:
        """Return the content of a file, or None if there is no such file."""
        entry = self._find(path)
        if entry is None or entry.is_dir:
            return None
        data = self._read(entry.extent * SECTOR, entry.size)
        return _inflated(data) if data.startswith(ZISOFS) else data

    def read_text(self, path: str) -> str | None:
        """Return the text of a file, or None if there is no such file."""
        data = self.read(path)
        return None if data is None else data.decode("utf-8", "replace")

    def walk(self, path: str) -> Iterator[str]:
        """Yield the absolute paths of all files below a directory."""
        top = self._find(path)
        for entry in self._list(top) if top and top.is_dir else []:
            if entry.is_dir:
                yield from self.walk(f"{path}/{entry.name}")
            else:
                yield f"{path}/{entry.name}"

    def glob(self, pattern: str) -> Iterator[str]:
        """Yield absolute paths matching a pattern, component by component."""
        def walk(here: Entry, prefix: str, parts: list[str]) -> Iterator[str]:
            if not parts:
                yield prefix
            elif here.is_dir:
                for entry in self._list(here):
                    if fnmatch.fnmatchcase(entry.name, parts[0]):
                        yield from walk(entry, f"{prefix}/{entry.name}", parts[1:])
        return walk(self._root, "", [p for p in pattern.split("/") if p])
