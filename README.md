# Bootable USB images

`busbi` provisions a USB stick that boots a choice of Linux live ISOs from one
GRUB menu, on both BIOS and UEFI computers.  The ISOs are plain files in an exFAT
partition that also serves as ordinary storage.  Further partitions, including
encrypted ones, can be made for use from the computer's own OS or from a booted
ISO.

It runs on Debian 13 (amd64), uses only programs packaged by Debian and, once the
host is configured, no root.

## Quick start

```sh
busbi setup                 # print the commands that prepare this host; run them as root
busbi check /dev/sdX        # is everything in place for this stick?
busbi list                  # the supported ISOs

busbi init /dev/sdX debian-xfce grml-small                          # ERASES the stick
busbi init /dev/sdX arch --part ext4:20G:work --part luks:10G:secret
busbi init --fs ext4 /dev/sdX ubuntu mint-xfce debian-gnome         # not on exFAT, see below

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
`uv run busbi` runs it in place.

```sh
busbi completions -i          # TAB completion for the current shell (bash or fish)
busbi completions -s zsh      # or print the code; see busbi completions -h
```

Completion knows the supported ISOs that suit your stick, the ISOs on it when it
is mounted, the USB disks plugged in and the kinds of partitions.

## Choosing a file system

`busbi init --fs FORMAT` sets the file system for the ISOs.

| `--fs`  | ISOs over 4 GiB | Ubuntu, Mint | Secure Boot | Windows, macOS |
|---------|-----------------|--------------|-------------|----------------|
| `exfat` (default) | yes   | **no**       | **no**      | yes            |
| `vfat`  | **no**          | yes          | yes         | yes            |
| `ext4`, `btrfs`, `xfs` | yes | yes        | yes         | no             |

- Ubuntu, its flavors and Mint can not find their ISO on exFAT.  `busbi` refuses
  to put them there.
- Debian's GRUB, as signed for Secure Boot, can not read exFAT.  It then says so
  and offers the firmware settings, where Secure Boot can be turned off.
- With Secure Boot on, only ISOs with a kernel signed by Debian boot: Debian and
  Grml.

## Rootless use

By default `busbi` does everything as you.  That needs some packages and write
access to USB disks.  Run this once as root (`busbi setup` prints it too):

```sh
apt install fdisk dosfstools exfatprogs e2fsprogs udisks2 polkitd cryptsetup-bin \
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
Partitions of type btrfs or xfs also need `btrfs-progs` or `xfsprogs`.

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
| 1         | label `BUSBI`: the ISOs in `iso/`, the menu in `boot/`, and whatever you like |
| 2         | vfat, 64 MiB, label `BUSBI-BOOT`: GRUB |
| 3 and 4   | from `--part FORMAT:SIZE[:LABEL]` |

UEFI firmware starts GRUB from the vfat partition, as it can not read others.
With `--fs vfat` partition 1 serves for that too, so there is no `BUSBI-BOOT` and
room for a third `--part`.

`FORMAT` is any of the above, `luks` (ext4 inside LUKS2) or `none`.  Sizes are like
`500M` or `20G`, and partition 1 gets what they leave.  The top directory of each
file system belongs to you.

## The GRUB menu

Each ISO has an entry that opens the ISO's own menu, with the boot variants its
makers provide: safe graphics, copy to RAM, serial console and so on.  `busbi`
corrects menus that do not tell the live system where its ISO is, as for Fedora.
To change boot arguments for once, press `e` on an entry.

To add entries or settings of your own put them in `boot/grub/custom.cfg` on
partition 1.  `busbi` never touches that file.

After upgrading GRUB on the host, `busbi update --grub` brings the stick up to
the same version.  This is optional.

## Limits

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
