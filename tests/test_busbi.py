import gzip
import io
import lzma
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from busbi import Error, catalog, disk, early, host, menu
from busbi.iso import SECTOR, ZISOFS, Iso, IsoError


def make_iso(files: dict[str, str | bytes]) -> bytes:
    """Build a minimal ISO 9660 image with Rock Ridge names."""
    tree: dict = {}
    for path, text in files.items():
        *folders, name = path.strip("/").split("/")
        here = tree
        for folder in folders:
            here = here.setdefault(folder, {})
        here[name] = text.encode() if isinstance(text, str) else text
    blocks: list[bytes] = [bytes(SECTOR)] * 17

    def record(raw: bytes, extent: int, size: int, is_dir: bool, name: str = "") -> bytes:
        use = b""
        if name:
            # Split the name over two NM entries, as long names are.
            for more, piece in ((1, name[:3]), (0, name[3:])):
                use += b"NM" + bytes([5 + len(piece), 1, more]) + piece.encode()
        body = struct.pack("<I4xI4x7xB6x", extent, size, 2 if is_dir else 0)
        body = b"\0" + body + bytes([len(raw)]) + raw + b"\0" * (1 - len(raw) % 2) + use
        body += b"\0" * ((len(body) + 1) % 2)
        return bytes([len(body) + 1]) + body

    def place(data: bytes) -> tuple[int, int]:
        size = -(-len(data) // SECTOR) * SECTOR
        extent = len(blocks)
        for at in range(0, size, SECTOR):
            blocks.append(data[at:at + SECTOR].ljust(SECTOR, b"\0"))
        return extent, len(data)

    def folder(node: dict) -> tuple[int, int]:
        data = record(b"\0", 0, 0, True) + record(b"\1", 0, 0, True)
        for number, (name, value) in enumerate(node.items()):
            is_dir = isinstance(value, dict)
            extent, size = folder(value) if is_dir else place(value)
            entry = record(b"F%d" % number, extent, size, is_dir, name)
            if len(data) % SECTOR + len(entry) > SECTOR:
                data = data.ljust(-(-len(data) // SECTOR) * SECTOR, b"\0")
            data += entry
        extent, _ = place(data)
        return extent, -(-len(data) // SECTOR) * SECTOR

    root = record(b"\0", *folder(tree), True)
    pvd = b"\x01CD001".ljust(40, b"\0") + b"TEST".ljust(32) + bytes(84) + root
    blocks[16] = pvd.ljust(SECTOR, b"\0")
    return b"".join(blocks)


def iso(files: dict[str, str]) -> Iso:
    return Iso(io.BytesIO(make_iso(files)))


def test_iso_reads_long_names_and_big_directories():
    files = {f"/boot/grub/a-long-file-name-{n}.cfg": f"text {n}" for n in range(80)}
    image = iso(files)
    assert image.label == "TEST"
    assert image.read_text("/boot/grub/a-long-file-name-79.cfg") == "text 79"
    assert image.exists("/boot/grub") and not image.exists("/boot/grub/none")
    assert image.read_text("/boot/grub") is None
    assert len(list(image.glob("/boot/*/*-7?.cfg"))) == 10


def test_iso_rejects_other_files():
    with pytest.raises(IsoError):
        Iso(io.BytesIO(b"x" * 100_000))


def test_iso_inflates_zisofs():
    data = b"some text " * 9000
    blocks = [zlib.compress(data[at:at + 2**15]) for at in range(0, len(data), 2**15)]
    ends = [16 + 4 * (len(blocks) + 1)]
    for block in blocks:
        ends.append(ends[-1] + len(block))
    packed = (ZISOFS + struct.pack("<IBBxx", len(data), 4, 15)
              + struct.pack(f"<{len(ends)}I", *ends) + b"".join(blocks))
    image = iso({"/gnu/a": packed, "/gnu/store/b": "plain"})
    assert image.read("/gnu/a") == data
    assert sorted(image.walk("/gnu")) == ["/gnu/a", "/gnu/store/b"]


FEDORA = """\
menuentry "Start" {
\tlinux ($root)/boot/x86_64/loader/linux quiet root=live:CDLABEL=F rd.live.image
\tinitrd ($root)/boot/x86_64/loader/initrd
}
"""


def test_menu_that_passes_iso_path_is_left_alone():
    text = "linux /casper/vmlinuz iso-scan/filename=${iso_path} --- quiet\n"
    assert menu.corrected(iso({"/g.cfg": text}), "/g.cfg") == (text, False)
    grml = 'linux /boot/vmlinuz boot=live "${loopback}" nomce\n'
    assert menu.corrected(iso({"/g.cfg": grml}), "/g.cfg") == (grml, False)


@pytest.mark.parametrize("line, argument", [
    ("linux /l root=live:CDLABEL=F rd.live.image", "iso-scan/filename="),
    ("linux /casper/vmlinuz quiet", "iso-scan/filename="),
    ("linux /live/vmlinuz boot=live nosplash", "findiso="),
])
def test_menu_that_does_not_is_corrected(line, argument):
    text, changed = menu.corrected(iso({"/g.cfg": line}), "/g.cfg")
    kernel, rest = line.split(" ", 2)[1:]
    assert changed and text == f"linux {kernel} {argument}${{iso_path}} {rest}\n"


def test_commands_for_efi_only_are_replaced():
    text = "\tlinuxefi /l root=live:CDLABEL=A rd.live.image\n\tinitrdefi /i\n"
    assert menu.corrected(iso({"/g.cfg": text}), "/g.cfg") == (
        "\tlinux /l iso-scan/filename=${iso_path} root=live:CDLABEL=A rd.live.image\n"
        "\tinitrd /i\n", True)


def test_other_kernels_are_left_alone():
    text = "linux /install/vmlinuz vga=788 --- quiet\nlinux /boot/memtest\n"
    assert not menu.corrected(iso({"/g.cfg": text}), "/g.cfg")[1]


def test_only_corrected_sources_are_inlined():
    image = iso({"/a.cfg": "source /b.cfg\nsource /theme.cfg\nsource /a.cfg\n",
                 "/b.cfg": FEDORA, "/theme.cfg": "set color_normal=white/black\n"})
    text, changed = menu.corrected(image, "/a.cfg")
    assert changed and "iso-scan/filename=${iso_path}" in text
    assert "source /b.cfg" not in text and "source /theme.cfg" in text


def test_update_follows_the_iso_files(tmp_path, capsys):
    folder = tmp_path / "iso"
    folder.mkdir()
    good = make_iso({"/boot/grub/loopback.cfg": "linux /casper/v iso-scan/filename=${iso_path}\n"})
    fedora = "Fedora-Xfce-Live-45-1.4.x86_64.iso"
    (folder / "lubuntu-26.04.1-desktop-amd64.iso").write_bytes(good)
    (folder / fedora).write_bytes(make_iso({"/boot/grub2/grub.cfg": FEDORA}))
    (folder / "junk.iso").write_bytes(b"junk")
    (folder / "has space.iso").write_bytes(good)
    (folder / "partial.iso.part").write_bytes(good)

    assert menu.update(tmp_path, "vfat") == ["Fedora Xfce 45-1.4", "Lubuntu LTS 26.04.1"]
    warnings = capsys.readouterr().err
    assert "junk.iso" in warnings and "has space.iso" in warnings
    text = (tmp_path / "boot/grub/grub.cfg").read_text()
    assert "set iso_path='/iso/lubuntu-26.04.1-desktop-amd64.iso'" in text
    assert "configfile /boot/grub/loopback.cfg" in text
    fixed = tmp_path / "boot/grub/busbi" / f"{fedora}.cfg"
    assert "iso-scan/filename=${iso_path}" in fixed.read_text()

    (folder / fedora).unlink()
    assert menu.update(tmp_path, "vfat") == ["Lubuntu LTS 26.04.1"]
    assert not fixed.exists()


GUIX = """\
menuentry "GNU Guix" {
  linux /gnu/store/x/bzImage root=1234 gnu.load=/gnu/store/y/boot quiet
  initrd  /gnu/store/z/initrd.cpio.gz
}
menuentry "Other" {
  linux /memtest
  initrd /other
}
"""


def module(depends: str) -> bytes:
    return b"\x7fELF\0license=GPL\0depends=" + depends.encode() + b"\0name=x\0"


def make_guix(**changes) -> bytes:
    top = "/gnu/store/x-linux-libre-6.1/lib/modules/6.1-gnu"
    return make_iso({
        "/boot/grub/grub.cfg": GUIX,
        f"{top}/modules.builtin": "kernel/fs/ext4/ext4.ko\n",
        f"{top}/kernel/usb-storage.ko": module(""), f"{top}/kernel/uas.ko": module("usb-storage"),
        f"{top}/kernel/raid6_pq.ko.gz": gzip.compress(module("")),
        f"{top}/kernel/btrfs.ko.xz": lzma.compress(module("raid6-pq,uas")),
        f"{top}/kernel/unrelated.ko": module(""), **changes})


@pytest.fixture
def busybox(monkeypatch):
    monkeypatch.setattr(early, "_busybox", lambda: {"/busbi/busybox": b"box"})


def unpack(image: bytes, folder: Path) -> dict[str, bytes]:
    """Unpack an initrd with the real program."""
    folder.mkdir()
    subprocess.run(["cpio", "-id", "--quiet"], input=gzip.decompress(image), cwd=folder, check=True)
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.skipif(not shutil.which("cpio"), reason="no cpio")
def test_disk_only_isos_get_an_initrd(tmp_path, busybox):
    (tmp_path / "iso").mkdir()
    name = "guix-system-install-1.5.0.x86_64-linux.iso"
    (tmp_path / "iso" / name).write_bytes(make_guix())
    assert menu.update(tmp_path, "btrfs") == ["Guix System 1.5.0"]
    text = (tmp_path / f"boot/grub/busbi/{name}.cfg").read_text()
    assert f"bzImage {early.ARGUMENTS} root=1234" in text
    assert "initrd.cpio.gz $busbi_early\n" in text and "initrd /other\n" in text
    assert f'busbi_early="($busbi_root)/boot/grub/busbi/{name}.img"' in text

    image = tmp_path / f"boot/grub/busbi/{name}.img"
    files = unpack(image.read_bytes(), tmp_path / "out")
    modules = "busbi/modules/6.1-gnu"
    assert files[f"{modules}/order"].decode().split() == [
        "usb_storage.ko", "uas.ko", "raid6_pq.ko", "btrfs.ko"]
    assert files[f"{modules}/btrfs.ko"] == module("raid6-pq,uas")
    assert f"/busbi/stick/iso/{name}" in files["busbi/init"].decode()
    assert "mount -t btrfs" in files["busbi/init"].decode()

    (tmp_path / "iso" / name).unlink()
    menu.update(tmp_path, "btrfs")
    assert not image.exists()


def test_disk_only_iso_needs_a_kernel_that_reads_the_stick(tmp_path, busybox, capsys):
    (tmp_path / "iso").mkdir()
    (tmp_path / "iso/guix.iso").write_bytes(make_guix())
    assert menu.update(tmp_path, "ext4") == ["guix"]  # it is built in
    assert menu.update(tmp_path, "xfs") == []
    assert "can not read xfs" in capsys.readouterr().err


def test_nixos_is_told_apart_though_it_takes_iso_path():
    line = "linux /boot//nix/store/k/bzImage ${isoboot} init=/nix/store/s/init root=fstab\n"
    text, changed = menu.corrected(iso({"/g.cfg": line}), "/g.cfg")
    assert changed and early.ARGUMENTS in text


def test_init_is_valid_shell():
    subprocess.run(["sh", "-n"], input=early.INIT, text=True, check=True)


SECTORS = 242147328


@pytest.mark.parametrize("iso_format, labels, kinds", [
    ("exfat", ["BUSBI", "BUSBI-BOOT", "work", "luks"], ["07", "ef", "83", "83"]),
    ("vfat", ["BUSBI", "work", "luks"], ["0c", "83", "83"]),
    ("ext4", ["BUSBI", "BUSBI-BOOT", "work", "luks"], ["83", "ef", "83", "83"]),
])
def test_partitions_fill_the_disk_in_order(iso_format, labels, kinds):
    extra = [disk.parse_part("ext4:20G:work"), disk.parse_part("luks:500M")]
    parts = disk.plan(SECTORS, iso_format, extra)
    table = disk.layout(parts)
    assert [part.label for part in parts] == labels
    assert [kind for *_, kind in table] == kinds
    assert table[0][0] == 2048
    for (start, size, _), (following, *_) in zip(table, table[1:]):
        assert start + size == following and following % 2048 == 0
    assert SECTORS - 2048 < sum(table[-1][:2]) <= SECTORS


@pytest.mark.parametrize("iso_format", ["btrfs", "vfat"])
def test_storage_comes_first(iso_format):
    storage = disk.parse_part("exfat:40G", "STORAGE")
    extra = [disk.parse_part("luks:5G")]
    parts = disk.plan(SECTORS, iso_format, extra, storage)
    assert [part.label for part in parts] == ["STORAGE", "BUSBI-BOOT", "BUSBI", "luks"]
    assert disk.numbers(parts) == (3, 2)
    assert disk.numbers(disk.plan(SECTORS, "exfat", extra)) == (1, 2)
    assert disk.numbers(disk.plan(SECTORS, "vfat", extra)) == (1, 1)
    with pytest.raises(Error, match="at most 1"):
        disk.plan(SECTORS, iso_format, extra * 2, storage)


def test_boot_menu_goes_to_the_iso_partition(tmp_path, monkeypatch):
    monkeypatch.setattr(disk, "EFI_FILES", {})
    monkeypatch.setattr(disk, "GRUB_FONT", Path(__file__))
    disk.install_files(tmp_path, 3)
    text = (tmp_path / "boot/grub/grub.cfg").read_text()
    assert "msdos3)/boot/grub/grub.cfg" in text and "NUMBER" not in text


def test_too_much_for_the_disk():
    extra = [disk.parse_part("ext4:1G")]
    with pytest.raises(Error, match="less than 1 GiB"):
        disk.plan(4_000_000, "exfat", extra)
    with pytest.raises(Error, match="at most 2"):
        disk.plan(SECTORS, "exfat", extra * 3)
    with pytest.raises(Error, match="at most 3"):
        disk.plan(SECTORS, "vfat", extra * 4)
    assert len(disk.plan(SECTORS, "vfat", extra * 3)) == 4


@pytest.mark.parametrize("name", [name for name in disk.FORMATS if name not in ("luks", "none")])
def test_file_systems_can_be_made(name, tmp_path):
    """Run the real programs on a file."""
    image = tmp_path / "image"
    with image.open("wb") as fobj:
        fobj.truncate(400 << 20)
    command = disk._mkfs(disk.Part(name, 0, "work"), str(image), tmp_path)
    if not shutil.which(command[0], path=disk.PATH):
        pytest.skip(f"no {command[0]}")
    disk.call(command, capture=True)
    out = disk.call(["blkid", "-p", "-o", "value", "-s", "TYPE", str(image)], capture=True)
    assert out.strip() == name


@pytest.mark.parametrize("text", ["ext4", "ext4:20", "ntfs:2G", "ext4:2G:a b",
                                  "vfat:2G:much-too-long", "exfat:2G:much-too-long", "ext4:1M",
                                  "exfat:2G:BUSBI"])
def test_bad_partitions(text):
    with pytest.raises(Error):
        disk.parse_part(text)


def test_partition_names():
    assert disk.partition("/dev/sda", 1) == "/dev/sda1"
    assert disk.partition("/dev/mmcblk0", 2) == "/dev/mmcblk0p2"


def test_casper_is_left_out_on_exfat(tmp_path, capsys):
    (tmp_path / "iso").mkdir()
    (tmp_path / "iso/ubuntu-26.04-desktop-amd64.iso").write_bytes(make_iso({
        "/casper/vmlinuz": "", "/boot/grub/loopback.cfg": "linux /casper/vmlinuz $iso_path\n"}))
    assert menu.update(tmp_path, "exfat") == []
    assert "--fs vfat" in capsys.readouterr().err
    assert menu.update(tmp_path, "ext4") == ["Ubuntu LTS 26.04"]


def test_alma9_is_left_out_on_btrfs(tmp_path, capsys):
    (tmp_path / "iso").mkdir()
    for name in ("9.9", "9-latest", "10.3"):
        (tmp_path / f"iso/AlmaLinux-{name}-x86_64-Live-GNOME.iso").write_bytes(
            make_iso({"/EFI/BOOT/grub.cfg": FEDORA}))
    assert menu.update(tmp_path, "btrfs") == ["AlmaLinux GNOME 10.3"]
    assert capsys.readouterr().err.count("--fs ext4") == 2
    assert len(menu.update(tmp_path, "xfs")) == 3


def test_lsblk_nests_partitions():
    # The checks for a disk in use depend on it.
    assert all(node["type"] != "part" for node in disk._lsblk())


def fake_lsblk(monkeypatch, **changes):
    node = {"path": "/dev/sdx", "type": "disk", "size": 2**36, "tran": "usb",
            "hotplug": True, "ro": False, "model": "Stick", "fstype": None, "label": None,
            "log-sec": 512, "mountpoints": [None], **changes}
    monkeypatch.setattr(disk, "_lsblk", lambda *_: [node])
    monkeypatch.setattr(Path, "is_block_device", lambda _: True)


def part(**changes):
    return {"path": "/dev/sdx1", "type": "part", "mountpoints": [None], **changes}


@pytest.mark.parametrize("changes", [
    {"tran": "nvme", "hotplug": False}, {"type": "part"}, {"ro": True}, {"log-sec": 4096},
    {"children": [part(mountpoints=["/"])]}, {"children": [part(mountpoints=["[SWAP]"])]},
    {"children": [part(children=[{"path": "/dev/dm-0"}])]},
])
def test_unsafe_disks_are_refused(monkeypatch, changes):
    fake_lsblk(monkeypatch, **changes)
    with pytest.raises(Error):
        disk.disk("/dev/sdx")


def test_stick_is_found_by_label(monkeypatch):
    fake_lsblk(monkeypatch, children=[part(label="other"),
                                      part(path="/dev/sdx2", label=disk.LABEL)])
    assert disk.find_partition(None) == "/dev/sdx2"
    assert disk.find_partition("/dev/sdx") == "/dev/sdx2"
    assert disk.number_of("/dev/sdx2") == 2 and disk.number_of("/dev/mmcblk0p3") == 3
    fake_lsblk(monkeypatch, tran="nvme", hotplug=False, children=[part(label=disk.LABEL)])
    with pytest.raises(Error, match="found 0"):
        disk.find_partition(None)


def test_mounted_stick_is_accepted(monkeypatch):
    fake_lsblk(monkeypatch, children=[part(mountpoints=["/media/me/BUSBI"])])
    assert disk.disk("/dev/sdx")["model"] == "Stick"


def test_sudo_and_print_modes(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(disk, "call", lambda command, stdin=None: ran.append((command, stdin)))
    disk.Runner("sudo").run(["sfdisk", "/dev/sdx"], stdin="label: dos\n")
    assert ran == [(["sudo", "sfdisk", "/dev/sdx"], "label: dos\n")]
    monkeypatch.setattr("builtins.input", lambda _: "")
    disk.Runner("print").run(["sfdisk", "/dev/sdx"], stdin="label: dos\nstart=1\n")
    assert len(ran) == 1
    assert r"printf 'label: dos\nstart=1\n' | sfdisk /dev/sdx" in capsys.readouterr().out


def test_latest_orders_by_version():
    names = ["ubuntu-26.04-live-server-amd64.iso", "ubuntu-26.04.1-live-server-amd64.iso",
             "ubuntu-26.10-beta-live-server-amd64.iso", "ubuntu-9.04-live-server-amd64.iso"]
    pattern = catalog.CATALOG["ubuntu-server"].pattern
    assert catalog._latest(names, pattern) == names[1]
    assert catalog._latest([], pattern) is None
    names = [f"AlmaLinux-{v}-x86_64-Live-KDE.iso" for v in ("10-latest", "10.3", "10.2", "9.9")]
    assert catalog._latest(names, catalog.CATALOG["alma-kde"].pattern) == names[1]
    assert catalog._latest(names, catalog.CATALOG["alma9-kde"].pattern) == names[3]


class Reply(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(data)
        self.status, self.headers = status, {"Content-Length": str(len(data))}


@pytest.mark.parametrize("honours_range", [True, False])
def test_download_resumes_and_verifies(tmp_path, monkeypatch, honours_range):
    data = bytes(range(256)) * 20_000
    digest = __import__("hashlib").sha256(data).hexdigest()

    def serve(url, headers=None):
        if headers and honours_range:
            return Reply(data[int(headers["Range"][6:-1]):], 206)
        return Reply(data)
    monkeypatch.setattr(catalog, "_open", serve)
    release = catalog.Release("https://example.org/x/a.iso", digest)
    (tmp_path / "a.iso.part").write_bytes(data[:1_500_000])
    assert catalog.download(release, tmp_path).read_bytes() == data
    assert [p.name for p in tmp_path.iterdir()] == ["a.iso"]

    with pytest.raises(Error, match="mismatch"):
        catalog.download(release._replace(sha256="0" * 64), tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["a.iso"]


@pytest.mark.parametrize("good", [True, False])
def test_download_verifies_a_signature(tmp_path, monkeypatch, good):
    asked = []
    monkeypatch.setattr(catalog, "_open", lambda url, headers=None: Reply(b"iso"))
    monkeypatch.setattr(catalog, "_get_bytes", lambda url: asked.append(url) or b"x")
    monkeypatch.setattr(disk, "which", lambda name: name)
    monkeypatch.setattr(catalog, "_signed", lambda path, *_: good and path.read_bytes() == b"iso")
    release = catalog.Release("https://example.org/a.iso", None, "https://example.org/a.iso.sig")
    if good:
        assert catalog.download(release, tmp_path).read_bytes() == b"iso"
    else:
        with pytest.raises(Error, match="bad signature"):
            catalog.download(release, tmp_path)
        assert not list(tmp_path.iterdir())
    assert asked == [release.signature, f"{catalog.GNU}gnu-keyring.gpg"]


def test_nixos_and_guix_are_found(monkeypatch):
    name = "nixos-minimal-26.11.3468.a70507a5bf7d-x86_64-linux.iso"
    channel = "https://channels.nixos.org/nixos-{}/latest-nixos-minimal-x86_64-linux.iso"
    pages = {"https://nixos.org/download/": "".join(
                 f'<a href="{channel.format(v)}"><a href="{channel.format(v)}.sha256">'
                 for v in ("26.05", "26.11")),
             f"https://releases.nixos.org/x/{name}.sha256": f"{'a' * 64}  {name}",
             "https://ftp.gnu.org/gnu/guix/": "".join(
                 f'<a href="guix-system-install-{v}">' for v in (
                     "1.4.0.x86_64-linux.iso", "1.5.0.x86_64-linux.iso", "1.5.0.x86_64-linux.iso.sig",
                     "1.6.0.aarch64-linux.iso"))}

    def follow(url):
        assert url == channel.format("26.11")
        reply = Reply(b"")
        reply.url = f"https://releases.nixos.org/x/{name}"
        return reply
    monkeypatch.setattr(catalog, "_get", pages.__getitem__)
    monkeypatch.setattr(catalog, "_open", follow)
    assert catalog.resolve("nixos-minimal") == (f"https://releases.nixos.org/x/{name}", "a" * 64, None)
    assert catalog.title(name) == "NixOS minimal 26.11.3468"
    guix = catalog.resolve("guix")
    assert guix.filename == "guix-system-install-1.5.0.x86_64-linux.iso"
    assert guix.sha256 is None and guix.signature == guix.url + ".sig"


def test_readme_has_the_host_setup():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for text in (host.PACKAGES, host.DESKTOP, host.HEADLESS):
        assert text in readme


def test_menus_with_pictures_stay_in_text_mode_on_bios():
    def fixed(files):
        with io.BytesIO(make_iso(files)) as fobj:
            return menu.corrected(Iso(fobj), "/boot/grub/grub.cfg")
    config = "set gfxmode=800x600\nsource /boot/grub/theme.cfg\nterminal_output gfxterm\n"
    text, changed = fixed({"/boot/grub/grub.cfg": "source /boot/grub/config.cfg\n",
                           "/boot/grub/config.cfg": config,
                           "/boot/grub/theme.cfg": "    set theme=/boot/theme.txt\n"})
    assert changed and text.rstrip().splitlines()[-5:] == [
        'if [ "$grub_platform" = "pc" ]; then', '    set gfxpayload="$gfxmode"',
        "else", "    terminal_output gfxterm", "fi"]
    text, changed = fixed({"/boot/grub/grub.cfg": "terminal_output gfxterm\n"
                           "if background_image /x.png; then\n  true\nfi\n"})
    assert changed and '= "pc"' in text
    # Graphics as such are fine.
    assert not fixed({"/boot/grub/grub.cfg": "terminal_output gfxterm\n"})[1]
