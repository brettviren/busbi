import contextlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner

from busbi import Error, catalog, disk, host
from busbi.cli import choose, cli
from test_busbi import make_iso

SDX = {"name": "sdx", "path": "/dev/sdx", "type": "disk", "size": 64 * 10**9, "tran": "usb",
       "hotplug": True, "ro": False, "model": "Fast Stick ", "fstype": None, "label": None,
       "log-sec": 512, "mountpoints": [None]}
NVME = {**SDX, "path": "/dev/nvme0n1", "tran": "nvme", "hotplug": False}


@pytest.fixture
def stick(tmp_path, monkeypatch):
    """A stick mounted at a directory, next to the disk of the host."""
    top = tmp_path / "media"
    (top / "iso").mkdir(parents=True)
    part = {**SDX, "path": "/dev/sdx1", "type": "part", "label": disk.LABEL,
            "fstype": "exfat", "mountpoints": [str(top)]}
    boot = {**part, "path": "/dev/sdx2", "label": disk.BOOT_LABEL, "mountpoints": [None]}
    nodes = [NVME, {**SDX, "children": [part, boot]}]
    byname = {"/dev/sdx": nodes[1], "/dev/sdx1": part, "/dev/sdx2": boot}
    monkeypatch.setattr(disk, "_lsblk", lambda *names: [byname[n] for n in names] or nodes)
    monkeypatch.setattr(Path, "is_block_device", lambda path: str(path) in byname)
    monkeypatch.setattr(disk, "call", lambda *_, **__: pytest.fail("ran something"))
    monkeypatch.setattr(catalog, "_open", lambda *_: pytest.fail("used the network"))
    monkeypatch.chdir(tmp_path)
    return part


def complete(*args, incomplete=""):
    items = ShellComplete(cli, {}, "busbi", "").get_completions(list(args), incomplete)
    return {item.value: item.help if item.type == "plain" else item.type for item in items}


def test_disks_and_sticks(stick):
    top = stick["mountpoints"][0]
    assert complete("init") == {"/dev/sdx": "Fast Stick, 64 GB"}
    assert complete("check") == {"/dev/sdx": "Fast Stick, 64 GB"}
    assert set(complete("status", "-d")) == {"/dev/sdx", top}


def test_new_isos_suit_the_file_system(stick):
    Path("mine.iso").touch()
    exfat = complete("init", "/dev/sdx")
    assert exfat["arch"] == "Arch Linux" and "mine.iso" in exfat and "ubuntu" not in exfat
    assert "ubuntu" in complete("init", "--fs", "ext4", "/dev/sdx")
    btrfs = complete("init", "--fs", "btrfs", "/dev/sdx")
    assert "alma-gnome" in btrfs and "alma9-gnome" not in btrfs
    assert "arch" not in complete("init", "/dev/sdx", "arch")
    assert "ubuntu" not in complete("add")
    stick["fstype"] = "vfat"
    assert "ubuntu" in complete("add")
    assert complete("add", incomplete="./") == {"./": "file"}


def test_old_isos_are_those_on_the_stick(stick):
    top = Path(stick["mountpoints"][0])
    for name in ("grml-small-2026.12-amd64.iso", "other.iso", "part.iso.part"):
        (top / "iso" / name).touch()
    want = {"grml-small": "Grml small", "grml-small-2026.12-amd64.iso": "Grml small 2026.12",
            "other.iso": "other"}
    assert complete("remove") == want
    assert complete("remove", "-d", str(top)) == want
    stick["mountpoints"] = [None]  # then nothing is known, and it is not mounted to see
    assert set(complete("remove")) == set(catalog.CATALOG)


def test_partitions(stick):
    assert set(complete("init", "-p", incomplete="ex")) == {"exfat:", "ext4:"}
    assert "ext4:50G" in complete("init", "/dev/sdx", "-p", incomplete="ext4:")
    assert "ext4:100G" not in complete("init", "/dev/sdx", "-p", incomplete="ext4:")
    assert set(complete("init", "--fs")) == set(disk.ISO_FORMATS)
    assert "exfat:50G" in complete("init", "/dev/sdx", "--storage", incomplete="exfat:")


def test_completers_are_silent_about_trouble(monkeypatch, capsys):
    def fail(*_):
        raise RuntimeError
    monkeypatch.setattr(disk, "_lsblk", fail)
    for args in (["init"], ["status", "-d"], ["remove"]):
        assert complete(*args) == {}
    assert "arch" in complete("init", "/dev/sdx")
    assert capsys.readouterr() == ("", "")


def shell_env(tmp_path):
    program = tmp_path / "bin" / "busbi"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\nexec {sys.executable} -m busbi \"$@\"\n")
    program.chmod(0o755)
    return {**os.environ, "PATH": f"{program.parent}:{os.environ['PATH']}", "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / "conf"), "XDG_DATA_HOME": str(tmp_path / "data")}


def test_in_bash(tmp_path):
    script = """
eval "$(busbi completions -s bash)"
try() { COMP_LINE="$*"; COMP_WORDS=("$@"); COMP_CWORD=$(($# - 1)); COMPREPLY=()
        _busbi_completion busbi; echo "${COMPREPLY[*]}"; }
try busbi init /dev/sdx grml
COMP_LINE="busbi init -p ext4:1"; COMP_WORDS=(busbi init -p ext4 : 1); COMP_CWORD=5
COMPREPLY=(); _busbi_completion busbi; echo "${COMPREPLY[*]}"
"""
    done = subprocess.run(["bash", "-c", script], env=shell_env(tmp_path), text=True,
                          capture_output=True)
    assert done.stderr == ""
    assert done.stdout.splitlines()[0].split() == ["grml-small", "grml-full"]
    assert "1G" in done.stdout.splitlines()[1].split()  # what is before the ":" stays


@pytest.mark.skipif(not shutil.which("fish"), reason="no fish")
def test_in_fish(tmp_path):
    env = shell_env(tmp_path)
    install = subprocess.run(["busbi", "completions", "-s", "fish", "-i"], env=env, text=True,
                             capture_output=True)
    assert install.stdout.strip() == str(tmp_path / "conf/fish/completions/busbi.fish")
    done = subprocess.run(["fish", "-c", "complete -C 'busbi init /dev/sdx grml'"], env=env,
                          text=True, capture_output=True)
    assert done.stdout.splitlines() == ["grml-full\tGrml full", "grml-small\tGrml small"]


def test_choose_refuses_what_can_not_work(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "resolve", lambda name: catalog.Release(f"x/{name}", ""))
    monkeypatch.setattr(catalog, "size", lambda url: 6 * 2**30)
    with pytest.raises(Error, match="--fs vfat"):
        choose(("ubuntu",), "exfat")
    with pytest.raises(Error, match="--fs ext4"):
        choose(("alma9-xfce",), "btrfs")
    with pytest.raises(Error, match="4 GiB"):
        choose(("ubuntu",), "vfat")
    assert choose(("ubuntu",), "ext4")[0][1] == 6 * 2**30
    with pytest.raises(Error, match="nor an ISO file"):
        choose(("nonesuch",), "exfat")


def test_choose_asks_for_missing_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "_have", lambda need: need != "unsquashfs")
    with pytest.raises(Error, match="nixos-minimal: first install: squashfs-tools"):
        choose(("nixos-minimal",), "ext4")
    file = tmp_path / "local.iso"
    file.write_bytes(make_iso({"/nix-store.squashfs": ""}))
    with pytest.raises(Error, match="local.iso: first install: squashfs-tools"):
        choose((str(file),), "ext4")
    assert all(tool in host.NEEDS_ISO for d in catalog.CATALOG.values() for tool in d.tools)


def test_list_tells_requirements():
    done = CliRunner().invoke(cli, ["list"])
    lines = {line.split()[0]: line for line in done.stdout.splitlines()}
    assert set(lines) == set(catalog.CATALOG)
    assert lines["debian-xfce"].endswith("Debian Live Xfce")
    assert lines["ubuntu"].endswith("  Secure Boot off, not on exfat")
    assert lines["alma-kde"].endswith("  Secure Boot off, CPU with AVX2")
    assert "BIOS" in done.stderr


def test_init_can_be_declined(stick, monkeypatch):
    monkeypatch.setattr(disk, "partition_disk", lambda *_: pytest.fail("erased"))
    for name, value in (("missing_packages", []), ("writable", True), ("may_mount", True)):
        monkeypatch.setattr(host, name, lambda *_, value=value: value)
    stick["mountpoints"] = [None]
    done = CliRunner().invoke(cli, ["init", "/dev/sdx"], input="no\n")
    assert isinstance(done.exception, Error)
    assert "now has  /dev/sdx1" in done.output and "will get /dev/sdx1" in done.output
    done = CliRunner().invoke(cli, ["init", "/dev/sdx", "--fs", "btrfs", "--storage", "exfat:40G"],
                              input="no\n")
    assert [line.split()[5] for line in done.output.splitlines() if "will get" in line] == [
        "exfat", "vfat", "btrfs"]
    done = CliRunner().invoke(cli, ["init", "/dev/nvme0n1"])
    assert isinstance(done.exception, Error)


@pytest.fixture
def ready(stick, monkeypatch):
    """A host where init could run, and would be noticed."""
    monkeypatch.setattr(disk, "partition_disk", lambda *_: pytest.fail("erased"))
    monkeypatch.setattr(disk, "unmount_all", lambda *_: pytest.fail("unmounted"))
    monkeypatch.setattr(catalog, "download", lambda *_: pytest.fail("downloaded"))
    monkeypatch.setattr(catalog, "resolve",
                        lambda name: catalog.Release(f"https://x.org/{name}-1.iso", ""))
    monkeypatch.setattr(catalog, "size", lambda url: 3 * 2**30)
    monkeypatch.setattr(host, "_have", lambda need: True)
    monkeypatch.setattr(host, "writable", lambda device: True)
    monkeypatch.setattr(host, "may_mount", lambda: True)


def test_dry_run_tells_all_and_does_nothing(ready, tmp_path):
    (tmp_path / "mine.iso").write_bytes(make_iso({"/boot/grub/grub.cfg": ""}))
    done = CliRunner().invoke(cli, ["init", "-n", "--storage", "exfat:20G", "--fs", "btrfs",
                                    "/dev/sdx", "arch", "debian-xfce", "mine.iso"])
    assert done.exit_code == 0, done.output
    for text in ("/dev/sdx: Fast Stick, 59.6 GiB", "now has  /dev/sdx1", f"mounted at {tmp_path}",
                 "will get /dev/sdx1: 20.0 GiB exfat STORAGE\n",
                 "will get /dev/sdx2: 0.1 GiB vfat BUSBI-BOOT, for GRUB\n",
                 "will get /dev/sdx3: 39.5 GiB btrfs BUSBI, for ISOs\n",
                 "download 3.0 GiB https://x.org/arch-1.iso", "copy     0.0 GiB mine.iso",
                 "6.0 GiB to download in all", "about 33.5 GiB stays free", "nothing was changed"):
        assert text in done.output, text
    done = CliRunner().invoke(cli, ["init", "--dry-run", "--fs", "vfat", "/dev/sdx"])
    assert "vfat BUSBI, for ISOs and GRUB" in done.output and "download" not in done.output


def test_dry_run_tells_every_problem(ready, monkeypatch):
    monkeypatch.setattr(host, "writable", lambda device: False)
    monkeypatch.setattr(host, "_have", lambda need: need != "unsquashfs")
    monkeypatch.setattr(catalog, "size", lambda url: 40 * 2**30)
    done = CliRunner().invoke(cli, ["init", "-n", "/dev/sdx", "ubuntu", "nixos-minimal"])
    assert isinstance(done.exception, Error) and "nothing was changed" in str(done.exception)
    problems = [line for line in done.output.splitlines() if "Problem:" in line]
    for text in ("may not write", "ubuntu: it can not boot", "squashfs-tools", "the ISOs need"):
        assert sum(text in line for line in problems) == 1, text
    assert len(problems) == 4


@pytest.fixture
def did(ready, tmp_path, monkeypatch):
    """Let init run, but only take note of what it does."""
    done = []

    def note(name, result=None):
        return lambda *_: done.append(name) or result
    for name, result in (("unmount_all", None), ("partition_disk", None), ("make_filesystems", None),
                         ("encrypt", []), ("install_files", None), ("sync", None),
                         ("fstype", "exfat")):
        monkeypatch.setattr(disk, name, note(name, result))

    @contextlib.contextmanager
    def mounted(node, run):
        done.append(f"mount {node}")
        try:
            yield tmp_path
        finally:
            done.append(f"unmount {node}")
    monkeypatch.setattr(disk, "mounted", mounted)
    monkeypatch.setattr(catalog, "resolve", lambda name: catalog.Release(
        {"arch": "https://x.org/archlinux-2026.12.01-x86_64.iso",
         "grml-small": "https://x.org/grml-small-2026.12-amd64.iso"}[name], ""))
    monkeypatch.setattr(catalog, "size", lambda url: 1)
    monkeypatch.setattr(catalog, "download", lambda release, folder: done.append(release.filename))
    return done


INIT = ["init", "-y", "/dev/sdx", "arch", "grml-small", "-p", "luks:5G"]


def test_init_does_the_steps_of_the_dry_run(did):
    dry = CliRunner().invoke(cli, [*INIT, "-n"]).output
    assert did == []
    steps = re.findall(r"^ +\d+\. (.*)$", dry, re.M)
    done = CliRunner().invoke(cli, INIT)
    assert done.exit_code == 0, done.output
    assert re.findall(r"^\[\d+/10\] (.*)$", done.output, re.M) == steps and len(steps) == 10
    assert [name for name in did if name != "fstype"] == [
        "unmount_all", "partition_disk", "make_filesystems", "encrypt",
        "mount /dev/sdx2", "install_files", "unmount /dev/sdx2", "mount /dev/sdx1",
        "archlinux-2026.12.01-x86_64.iso", "grml-small-2026.12-amd64.iso", "sync",
        "unmount /dev/sdx1"]


@pytest.mark.parametrize("module, name, number, left", [
    (disk, "unmount_all", 1, "Nothing on it was changed"),
    (disk, "make_filesystems", 3, "Run busbi init again"),
    (disk, "install_files", 5, "Run busbi init again"),
    (catalog, "download", 7, "busbi add -d /dev/sdx arch grml-small"),
    (disk, "sync", 10, "busbi check --mount /dev/sdx")])
def test_init_tells_what_a_failure_leaves(did, monkeypatch, module, name, number, left):
    def fail(*_):
        raise Error("it broke")
    monkeypatch.setattr(module, name, fail)
    error = str(CliRunner().invoke(cli, INIT).exception)
    assert error.startswith("it broke\n") and f"step {number} of 10" in error and left in error
    assert number < 6 or did[-1] == "unmount /dev/sdx1"


def test_init_goes_on_without_the_encrypted_partition(did, monkeypatch):
    monkeypatch.setattr(disk, "encrypt", lambda *_: ["/dev/sdx3"])
    done = CliRunner().invoke(cli, INIT)
    assert "sync" in did
    assert isinstance(done.exception, Error)
    assert "run: busbi check --mount /dev/sdx" in str(done.exception)


def test_a_wrong_passphrase_is_no_failure(monkeypatch, capsys):
    def fail(*_):
        raise Error("no passphrase given was right")
    monkeypatch.setattr(disk, "_format_luks", fail)
    parts = disk.plan(2**27, "ext4", [disk.parse_part("luks:1G")])
    assert disk.encrypt("/dev/sdx", parts, disk.Runner("direct")) == ["/dev/sdx3"]
    assert "no passphrase" in capsys.readouterr().out


@pytest.fixture
def luks(ready, stick, monkeypatch):
    """A stick with an encrypted partition.  Return what gets done to it."""
    done = []
    part = {**stick, "path": "/dev/sdx3", "label": "private", "fstype": "crypto_LUKS",
            "mountpoints": [None]}
    disk._lsblk("/dev/sdx")[0]["children"].append(part)
    monkeypatch.setattr(disk, "mount", lambda node: done.append(f"mount {node}") or f"/media{node}")
    monkeypatch.setattr(disk, "unlock", lambda node: "/dev/dm-5")
    monkeypatch.setattr(disk, "opened", lambda node: "/dev/dm-5" if "mount /dev/dm-5" in done else None)
    monkeypatch.setattr(disk, "is_blank", lambda node: False)
    monkeypatch.setattr(disk, "format_opened", lambda node, label: done.append(f"format {node} {label}"))
    monkeypatch.setattr(disk, "lock", lambda node: done.append(f"lock {node}"))
    return done


def test_check_mounts_all(luks):
    done = CliRunner().invoke(cli, ["check", "--mount", "/dev/sdx"])
    assert luks == ["mount /dev/sdx1", "mount /dev/sdx2", "mount /dev/dm-5"]
    assert "private is mounted at /media/dev/dm-5" in done.output
    assert "udisksctl lock -b /dev/sdx3" in done.output
    assert "NO  GRUB is not installed" in done.output and done.exit_code


@pytest.mark.parametrize("answer, does", [
    ("yes", ["format /dev/dm-5 private", "mount /dev/dm-5"]), ("no", ["lock /dev/sdx3"])])
def test_check_finishes_a_blank_container_if_told(luks, monkeypatch, answer, does):
    monkeypatch.setattr(disk, "is_blank", lambda node: True)
    CliRunner().invoke(cli, ["check", "--mount", "/dev/sdx"], input=f"{answer}\n")
    assert luks[2:] == does


def test_check_goes_on_after_a_wrong_passphrase(luks, monkeypatch):
    monkeypatch.setattr(disk, "unlock", lambda node: None)
    done = CliRunner().invoke(cli, ["check", "--mount", "/dev/sdx"])
    assert luks == ["mount /dev/sdx1", "mount /dev/sdx2"] and "NO  /dev/sdx3" in done.output
    assert isinstance(done.exception, Error)
