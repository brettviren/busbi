"""What busbi needs of the host, and how to configure it."""

import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from . import Error, disk

# Program or file, and the Debian package that has it.
NEEDS = {
    "lsblk": "util-linux", "findmnt": "mount", "sfdisk": "fdisk", "udevadm": "udev",
    "mkfs.vfat": "dosfstools", "mkfs.ext4": "e2fsprogs",
    "grub-mkimage": "grub-common", str(disk.GRUB_FONT): "grub-common",
    str(disk.GRUB_BIOS / "boot.img"): "grub-pc-bin",
    str(disk.GRUB_EFI / "normal.mod"): "grub-efi-amd64-bin",
    **{str(path): "shim-signed" if "shim" in path.parts else "grub-efi-amd64-signed"
       for path in disk.EFI_FILES},
}
NEEDS_ROOTLESS = {"udisksctl": "udisks2", "busctl": "systemd", "pkcheck": "polkitd"}
NEEDS_FORMAT = {"luks": ("cryptsetup", "cryptsetup-bin"),
                "btrfs": ("mkfs.btrfs", "btrfs-progs"),
                "xfs": ("mkfs.xfs", "xfsprogs"),
                "exfat": ("mkfs.exfat", "exfatprogs")}

# What some ISOs need, see Distro.tools.
NEEDS_ISO = {"busybox": "busybox", "unsquashfs": "squashfs-tools", "zstd": "zstd",
             "gpgv": "gpgv"}

PACKAGES = """\
apt install fdisk dosfstools exfatprogs e2fsprogs udisks2 polkitd cryptsetup-bin \\
    grub-common grub-pc-bin grub-efi-amd64-bin grub-efi-amd64-signed shim-signed
"""

DESKTOP = """\
cat > /etc/udev/rules.d/70-busbi.rules <<'END'
# Let the user at the desktop write to USB disks.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", TAG+="uaccess"
END
udevadm control --reload
udevadm trigger --subsystem-match=block --action=change
"""

HEADLESS = """\
cat > /etc/udev/rules.d/70-busbi.rules <<'END'
# Let the user at the desktop, and group plugdev, write to USB disks.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", TAG+="uaccess", GROUP="plugdev", MODE="0660"
END
udevadm control --reload
udevadm trigger --subsystem-match=block --action=change

cat > /etc/polkit-1/rules.d/50-busbi.rules <<'END'
// Let group plugdev use removable disks from any login, such as over ssh.
polkit.addRule(function(action, subject) {
    var allowed = /^org\\.freedesktop\\.udisks2\\.(filesystem-mount|encrypted-unlock|modify-device)(-other-seat)?$|^org\\.freedesktop\\.udisks2\\.rescan$/;
    if (allowed.test(action.id) && subject.isInGroup("plugdev"))
        return polkit.Result.YES;
});
END

adduser USER plugdev    # then log in again
"""


def _have(need: str) -> bool:
    if need.startswith("/"):
        return Path(need).exists()
    return shutil.which(need, path=disk.PATH) is not None


def missing_packages(mode: str, formats: list[str]) -> list[str]:
    """List the packages to install before making a stick."""
    needs = list(NEEDS.items())
    if mode == "direct" and os.geteuid() != 0:
        needs += NEEDS_ROOTLESS.items()
    needs += [NEEDS_FORMAT[name] for name in formats if name in NEEDS_FORMAT]
    return sorted({package for need, package in needs if not _have(need)})


def missing_tools(tools: Iterable[str]) -> list[str]:
    """List the packages to install before adding ISOs that need some programs."""
    return sorted({NEEDS_ISO[tool] for tool in tools if not _have(tool)})


def writable(device: str) -> bool:
    return os.access(device, os.R_OK | os.W_OK)


def may_mount() -> bool:
    """Ask polkit if this login may mount removable disks without a password."""
    try:
        disk.call(["pkcheck", "--action-id", "org.freedesktop.udisks2.filesystem-mount",
                   "--process", str(os.getpid())], capture=True)
    except Error:
        return False
    return True
