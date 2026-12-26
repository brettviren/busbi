import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner

from busbi import Error, catalog, disk, host
from busbi.cli import choose, cli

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
    with pytest.raises(Error, match="4 GiB"):
        choose(("ubuntu",), "vfat")
    assert choose(("ubuntu",), "ext4")[0][1] == 6 * 2**30
    with pytest.raises(Error, match="nor an ISO file"):
        choose(("nonesuch",), "exfat")


def test_init_can_be_declined(stick, monkeypatch):
    monkeypatch.setattr(disk, "make", lambda *_: pytest.fail("erased"))
    for name, value in (("missing_packages", []), ("writable", True), ("may_mount", True)):
        monkeypatch.setattr(host, name, lambda *_, value=value: value)
    stick["mountpoints"] = [None]
    done = CliRunner().invoke(cli, ["init", "/dev/sdx"], input="no\n")
    assert isinstance(done.exception, Error)
    assert "now has /dev/sdx1" in done.output and "will get exfat" in done.output
    done = CliRunner().invoke(cli, ["init", "/dev/nvme0n1"])
    assert isinstance(done.exception, Error)
