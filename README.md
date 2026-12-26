# Bootable USB images

`busbi` provisions a USB stick that boots a choice of Linux live ISOs from one
GRUB menu, on both BIOS and UEFI computers.  The ISOs are plain files in a vfat
partition that also serves as ordinary storage.  Further partitions, including
encrypted ones, can be made for use from the computer's own OS or from a booted
ISO.

It runs on Debian 13 (amd64), needs only Debian packages and, once the host is
configured, no root.

## Quick start

```sh
busbi setup                 # print the commands that prepare this host; run them as root
busbi check /dev/sdX        # is everything in place for this stick?
busbi list                  # the supported ISOs

busbi init /dev/sdX debian-xfce grml-small                          # ERASES the stick
busbi init /dev/sdX arch --part ext4:20G:work --part luks:10G:secret

busbi add fedora-xfce ~/Downloads/other.iso
busbi remove grml-small
busbi status
```

`lsblk -o PATH,SIZE,TRAN,MODEL` helps to find the stick.  `init` refuses disks
that are not USB or hot-plug, shows what it is about to erase and asks first.
The other commands find the stick by its label, `BUSBI`; `-d` names one
explicitly by disk, partition or mount point.

You can also copy ISO files into and delete them from the `iso/` directory
yourself.  Then refresh the menu:

```sh
busbi update
```

Remove the stick only after `busbi` returns.  Writing out several GB can take
minutes.

## Install

From this directory, `uv tool install .` installs the `busbi` command, or
`uv run busbi` runs it in place.  It uses nothing outside the Python standard
library, so the host's own Python works too:

```sh
PYTHONPATH=src python3 -m busbi --help
```

## Rootless use

By default `busbi` does everything as you.  That needs some packages and write
access to USB disks.  Run this once as root (`busbi setup` prints it too):

```sh
apt install fdisk dosfstools e2fsprogs udisks2 polkitd cryptsetup-bin \
    grub-common grub-pc-bin grub-efi-amd64-bin grub-efi-amd64-signed shim-signed
```

```sh
cat > /etc/udev/rules.d/70-busbi.rules <<'END'
# Let the user at the desktop write to USB disks.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", TAG+="uaccess"
END
udevadm control --reload
udevadm trigger --subsystem-match=block --action=change
```

These packages do not change how the host itself boots.  Mounting needs no
configuration, as Debian lets the user at the desktop mount removable disks.
Extra partitions of type btrfs, xfs or exfat also need `btrfs-progs`,
`xfsprogs` or `exfatprogs`.

The rule lets any program you run overwrite **any** USB disk, including an
external backup disk.  To limit it to one stick, add a match on its serial
number as shown by `udevadm info /dev/sdX | grep ID_SERIAL_SHORT`:

```
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", ENV{ID_SERIAL_SHORT}=="0123456789", TAG+="uaccess"
```

Write access is needed only by `init` and `update --grub`.  The other commands
just mount the stick.

### Without a desktop login

Over ssh, access must come from a group instead.  Use this in place of the rule
above (`busbi setup --headless`), with your user name for `USER`:

```sh
cat > /etc/udev/rules.d/70-busbi.rules <<'END'
# Let the user at the desktop, and group plugdev, write to USB disks.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", TAG+="uaccess", GROUP="plugdev", MODE="0660"
END
udevadm control --reload
udevadm trigger --subsystem-match=block --action=change

cat > /etc/polkit-1/rules.d/50-busbi.rules <<'END'
// Let group plugdev use removable disks from any login, such as over ssh.
polkit.addRule(function(action, subject) {
    var allowed = /^org\.freedesktop\.udisks2\.(filesystem-mount|encrypted-unlock|modify-device)(-other-seat)?$|^org\.freedesktop\.udisks2\.rescan$/;
    if (allowed.test(action.id) && subject.isInGroup("plugdev"))
        return polkit.Result.YES;
});
END

adduser USER plugdev    # then log in again
```

## Without that configuration

The packages are needed in any case.  Then choose one of:

```sh
busbi init --as sudo  /dev/sdX arch    # run just the privileged commands with sudo
busbi init --as print /dev/sdX arch    # show them, for you to run as root elsewhere
sudo env "PATH=$PATH" busbi init /dev/sdX arch    # run all of busbi as root
```

`--as print` stops at each step until you press Enter.  Downloads and the menu
are still done as you.  `--as` works with every command that uses the stick.

## What is on the stick

| Partition | Content |
|-----------|---------|
| 1         | vfat, label `BUSBI`: `iso/`, GRUB in `boot/` and `EFI/`, and whatever you like |
| 2 to 4    | from `--part FORMAT:SIZE[:LABEL]` |

`FORMAT` is `ext4`, `luks` (ext4 inside LUKS2), `btrfs`, `xfs`, `exfat`, `vfat`
or `none`.  Sizes are like `500M` or `20G`, and partition 1 gets what they
leave.  The top directory of an ext4 or luks partition belongs to you; on btrfs
and xfs it belongs to root.

## The GRUB menu

Each ISO has an entry that opens the ISO's own menu, with the boot variants its
makers provide: safe graphics, copy to RAM, serial console and so on.  `busbi`
corrects menus that do not tell the live system where its ISO is, as for Fedora.
To change boot arguments for once, press `e` on an entry.

To add entries or settings of your own put them in `boot/grub/custom.cfg` on the
stick.  `busbi` never touches that file.

After upgrading GRUB on the host, `busbi update --grub` brings the stick up to
the same version.  This is optional.

## Limits

- **4 GiB per ISO**, as that is the largest file vfat can hold.  This rules out
  the main Ubuntu and Xubuntu desktop ISOs.
- **Secure Boot** works for ISOs with a kernel signed by Debian: Debian and
  Grml.  For others turn Secure Boot off in the firmware.
- **Installer entries** in an ISO's menu may not work, as many installers expect
  to be on a real CD or a stick of their own.  Where the live system has an
  installer, start it from there.
- `add` gets the latest release of an ISO but does not remove the older one.
- Downloads are checked against the SHA-256 sums that the distributions publish
  over https, not against their GPG signatures.
- ISOs not in `busbi list` work if they have a GRUB menu and support being
  booted from a file.
- `init` always starts from scratch.  To change partitions later use a tool like
  GParted.

## License

GPL-3.0-or-later.  See [LICENSE](LICENSE).
