# Rehearsal of the installation on a dedicated server

The choices are in [D-221](../docs/decisions.md#d-221-the-installer-receives-the-keys-before-it-exits-and-the-seed-follows).
The rehearsal ran on 2027-01-01 between 14:01Z and 14:52Z. It sent
[install.sh](../src/engine/provider/robot/install.sh) with its hook to a rescue system over SSH, in the
form that [ssh.rs](../src/engine/provider/robot/ssh.rs) sends it, and started the installed system from
its own disks. No provider was contacted.

| Part | Version |
|---|---|
| `install.sh`, SHA-256 | `aa9072da9ae3996b80a658cdcdd1245f0bfd882b233e343982cb66faf5a2e9bf` |
| `post-install.sh`, SHA-256 | `5d72198293e1154354c1ba2b3cea5ebdf8fdd4092085213e67f758649c668b77` |
| Installer | `hetzneronline/installimage` at `65350f663b6007c6a872afc1d6a2e788bd0b97a7`, unchanged |
| Rescue system | Debian 13.8 from `debootstrap`, Linux 6.12.117, systemd 257.13, mdadm 4.4, run from memory |
| Image | Ubuntu 24.04.5: the official `noble-server-cloudimg-amd64-root.tar.xz` of 2026-12-15 without cloud-init and its settings, with `linux-image-generic` 6.8.0-163, `mdadm`, `grub-pc` and `grub-efi-amd64-bin`; archive SHA-256 `d26368d44d361af3b16055c7c8765cda83127bb7163ee6e5334c1dbb8f67b63c` |
| Machine | QEMU 11.1.2 `q35` with KVM, 4 processors, 7 GiB, `e1000e` network with a static public documentation range; SeaBIOS, or OVMF 202611 |

Steps of each case: blank disks; the rescue system; the script with a 900-second bound; a kill of the
machine in place of the provider's reset; a start from the disks; the checks; a second kill and start.

| Case | Exit | Script | Result |
|---|---|---|---|
| BIOS, two SATA disks of 14 GiB | 0 | 132 s | every check passed; each disk started the system alone |
| BIOS, SATA disks of 14 and 20 GiB, the kernel's names swapped by a new probe, a client's first-boot text | 0 | 114 s | every check passed; installed on the first port, then named `sdb` |
| UEFI, two NVMe disks of 14 GiB | 1 | 224 s | every check passed with both disks; with the second disk removed the firmware found no boot loader |

The checks: the script's exact answer and nothing left mounted; the customer's text in no log and not in
the rescue system; new host keys that stay after the second start; only the customer's key, no other
user, a locked root password, no password login; system files readable to a plain user; no failed unit;
cloud-init without errors; the customer's commands run once. The client's text makes a host certificate
and empties its seed: a client that accepts only that certificate got in after both starts, the seed
file stayed and was empty, and the text's secret was in no file.

Before the repairs, the same cases failed:

| Script | Exit | Answer | Cause |
|---|---|---|---|
| At `85260c4` | 1 | `mark` | apt's user could not read the resolver file, written under `umask 077` |
| With `umask 022` | 1 | `ready`, `sshd` | no host key, because the image brought none |
| With both, disks by name | 0 | exact | the second port was installed and the BIOS started the first |

The one-disk start with UEFI depends on the image. The installer leaves the boot loader of every EFI
partition to the package `grub-efi-amd64`, which this image lacks.

Not covered: the provider's own rescue system and image archive, real firmware and its boot order
(`pvr-6s8e`), real disks and network, and the time that a real server needs.
