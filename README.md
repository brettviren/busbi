# Bootable USB images

`busbi` provisions a USB stick that boots a choice of Linux live ISOs from one
GRUB menu, on both BIOS and UEFI computers.  The ISOs are plain files in an exFAT
partition that also serves as ordinary storage, or in a partition of their own
beside one for storage.  Further partitions, including encrypted ones, can be made
for use from the computer's own OS or from a booted ISO.

It runs on Debian 13 (amd64), uses only programs packaged by Debian and, once the
host is configured, no root.

## Quick start

```sh
busbi setup                 # print the commands that prepare this host; run them as root
busbi check /dev/sdX        # is everything in place for this stick?
busbi list                  # the supported ISOs

busbi init --dry-run /dev/sdX debian-xfce grml-small                # what would it do?
busbi init /dev/sdX debian-xfce grml-small                          # ERASES the stick
busbi init /dev/sdX arch --part ext4:20G:work --part luks:10G:secret
busbi init --fs ext4 /dev/sdX ubuntu mint-xfce debian-gnome         # not on exFAT, see below

busbi add fedora-xfce ~/Downloads/other.iso
busbi remove grml-small
busbi status
```

`lsblk -o PATH,SIZE,TRAN,MODEL` helps to find the stick.  `init` refuses disks
that are not USB or hot-plug, shows what it is about to erase and asks first.  With
`--dry-run` it stops there.  It then has told the partitions to make, the ISOs to
download with their sizes, the steps it would take and whatever would keep it from
working.

The real `init` announces each of those steps as it starts it.  If one fails it tells
which, what state that leaves the stick in and the command to go on with.  Only a wrong
passphrase does not stop it: all else gets done first, then this finishes the encrypted
partition:

```sh
busbi check --mount /dev/sdX
```

That mounts all partitions of a stick and leaves them mounted, asking for the passphrase
of an encrypted one, up to three times.  It also tells if GRUB is installed.  The
passphrase has to be the one given when the partition was made.  If that is lost, only
making the partition anew helps.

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

## Examples

Find the case closest to yours and adjust the sizes and ISOs.  Each command
**erases** the stick.  Leave some room for later ISOs in the partition that holds
them, as partitions can not easily be resized.

**I use Linux only.**  One big ext4 partition holds the ISOs and my files.  Any
ISO works, of any size, and Secure Boot can stay on for Debian and Grml.

```sh
busbi init --fs ext4 /dev/sdX debian-xfce ubuntu nixos-graphical
```

**I use Linux, and sometimes hand files to Windows or macOS.**  They see an exFAT
partition for files.  The ISOs are apart on btrfs, which notices when a worn
stick has damaged one.

```sh
busbi init --storage exfat:40G --fs btrfs /dev/sdX debian-gnome mint-cinnamon
```

**I use Windows or macOS as much as Linux.**  One exFAT partition for everything,
so that I can also drop ISOs into `iso/` there.  Then I run `busbi update` on
Linux.  Secure Boot has to be off, and there can be no Ubuntu or Mint.

```sh
busbi init /dev/sdX fedora-workstation debian-kde
```

**I want the same, but with Ubuntu or Mint, or with Secure Boot on for Debian.**  With
vfat all of that works, but no file can be over 4 GiB.  That rules out some of the larger
ISOs, including the main Ubuntu one.

```sh
busbi init --fs vfat /dev/sdX mint-xfce debian-xfce
```

**I manage servers of the Red Hat family.**  AlmaLinux 10 needs a processor with
AVX2, as most have since about 2015.  AlmaLinux 9 also runs on older ones.

```sh
busbi init --storage exfat:20G --fs ext4 /dev/sdX alma-gnome alma9-xfce
```

**I repair other people's computers.**  Small ISOs with many tools, and exFAT to
carry off files to whatever they use.

```sh
busbi init --storage exfat:60G --fs ext4 /dev/sdX grml-full systemrescue debian-standard
```

**I travel and carry private files.**  They are in an encrypted partition that
opens on my own Linux and from the booted ISOs.  What is on the exFAT partition
anyone can read.

```sh
busbi init --storage exfat:20G --fs ext4 /dev/sdX debian-gnome --part luks:30G:private
```

**I install NixOS or Guix.**  My configuration files go on the storage partition,
where the booted installer can mount them.

```sh
busbi init --storage ext4:4G:config --fs btrfs /dev/sdX nixos-minimal guix
```

## Choosing a file system

`busbi init --fs FORMAT` sets the file system for the ISOs.  With `--storage` your
other files are elsewhere, so then only your need to add ISOs from Windows or macOS
speaks for exFAT.

| `--fs`  | ISOs over 4 GiB | Ubuntu, Mint | Secure Boot | Windows, macOS |
|---------|-----------------|--------------|-------------|----------------|
| `exfat` (default) | yes   | **no**       | **no**      | yes            |
| `vfat`  | **no**          | yes          | yes         | yes            |
| `ext4`, `btrfs`, `xfs` | yes | yes        | yes         | no             |

- Ubuntu, its flavors and Mint can not find their ISO on exFAT, and AlmaLinux 9 can
  not on btrfs.  `busbi` refuses to put them there.
- With [Secure Boot](#secure-boot-uefi-and-bios) on, only Debian and Grml boot, and
  they do not from exFAT.

## Secure Boot, UEFI and BIOS

**UEFI and BIOS** are two ways for a computer to start.  The stick and all ISOs in
`busbi list` work with both.

- **UEFI** is what PCs made since about 2012 use.  Choose it if you can.
- **BIOS**, also called Legacy or CSM, is for older computers.  Many new ones no longer
  have it.  It has no Secure Boot.
- It matters most when you **install** a system from the stick, for that will start in
  the same way as its installer did.  Next to an existing system use what that uses.

**Secure Boot** is a part of UEFI that starts only software signed with a key that the
computer trusts.

- **On**, it stops malware from hiding in what runs before the operating system.  It
  does not protect your files from someone who has the computer.  Disk encryption does.
- **Off**, any ISO works.  That is a small risk while you use the stick.  Turn it on
  again afterwards if what is installed supports it, as Windows and most large
  distributions do.  Some games for Windows insist on it.
- `busbi` uses Debian's signed boot loader, which accepts only kernels signed by Debian.
  `busbi list` marks all others with "Secure Boot off", even those that their own
  makers signed.

### At the computer

1. **Start from the stick.**  Press the key for the boot menu right after power on.  It
   often is F12 (Dell, Lenovo), F9 (HP), F8 or Esc (Asus) or F11 (MSI).  If the stick is
   listed twice, the one with "UEFI" in its name uses UEFI and the other BIOS.
2. **See how it started.**  The menu of `busbi` has the entry "UEFI firmware settings"
   only with UEFI.  On a running Linux there is `/sys/firmware/efi` only with UEFI, and
   `mokutil --sb-state` tells about Secure Boot.
3. **Turn off Secure Boot if you need to.**  Open the firmware settings by that menu
   entry, by F2, Del, F10 (HP) or F1 (ThinkPad) at power on, or by
   `systemctl reboot --firmware-setup`.  In Windows hold Shift while you click Restart,
   then go to Troubleshoot, Advanced options.  Look for Secure Boot under Security or
   Boot, disable it and save.

Before you change it **on a computer with Windows, get the BitLocker recovery key**, as
Windows may ask for it at its next start.  The key is often in the owner's Microsoft
account.

| What you see | What to do |
|--------------|------------|
| `bad shim signature` | this ISO needs Secure Boot off |
| `GRUB can not read the partition with the ISOs` | an exFAT stick needs Secure Boot off |
| the stick is refused even for Debian | allow the "Microsoft 3rd Party UEFI CA" in the settings, or turn off Secure Boot |
| the stick is not listed | allow booting from USB, turn off Fast Boot, try another port |
| the settings are locked | the owner, such as your employer, has to change them |

Macs with an Apple processor can not boot these ISOs.  Intel Macs from 2018 on first
need "Startup Security Utility" to allow external media and turn off Secure Boot.  Hold
Option at power on to choose the stick.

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
Partitions of type btrfs or xfs also need `btrfs-progs` or `xfsprogs`.  To add
NixOS or Guix takes `busybox` and either `squashfs-tools` or `zstd` and `gpgv`.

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

With `--storage FORMAT:SIZE[:LABEL]` the order is another:

| Partition | Content |
|-----------|---------|
| 1         | label `STORAGE` unless you name it: whatever you like |
| 2         | vfat, 64 MiB, label `BUSBI-BOOT`: GRUB |
| 3         | label `BUSBI`: the ISOs in `iso/`, the menu in `boot/` |
| 4         | from `--part FORMAT:SIZE[:LABEL]` |

Storage is first because older versions of Windows show only the first partition of
a USB stick.  Newer ones may offer to format those that they can not read.  Decline
that, for it would erase them.

`FORMAT` is any of the above, `luks` (ext4 inside LUKS2) or `none`.  Sizes are like
`500M` or `20G`, and the partition with the ISOs gets what they leave.  The top directory of each
file system belongs to you.

## The GRUB menu

Each ISO has an entry that opens the ISO's own menu, with the boot variants its
makers provide: safe graphics, copy to RAM, serial console and so on.  `busbi`
corrects menus that do not tell the live system where its ISO is, as for Fedora.
To change boot arguments for once, press `e` on an entry.

NixOS and Guix do not look for an ISO file at all, only for a disk with their
content.  For them `busbi` also keeps a small initrd on the stick, which makes the
ISO file appear as such a disk.  It has kernel modules from the ISO and `busybox`
from this host.

To add entries or settings of your own put them in `boot/grub/custom.cfg` on
the partition with the ISOs.  `busbi` never touches that file.

After upgrading GRUB on the host, `busbi update --grub` brings the stick up to
the same version.  This is optional.

## Limits

- **Installer entries** in an ISO's menu may not work, as many installers expect
  to be on a real CD or a stick of their own.  Where the live system has an
  installer, start it from there.
- `add` gets the latest release of an ISO but does not remove the older one.
- Downloads are checked against the SHA-256 sums that the distributions publish
  over https, not against their GPG signatures.  Guix has only a signature, which
  is checked against the keyring of the GNU project.
- ISOs not in `busbi list` work if they have a GRUB menu and support being
  booted from a file.
- `init` always starts from scratch.  To change partitions later use a tool like
  GParted.

## License

GPL-3.0-or-later.  See [LICENSE](LICENSE).
