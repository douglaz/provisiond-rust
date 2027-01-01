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

## Commands

The rescue system and the image came from one Ubuntu 24.04 builder machine, each in a `chroot`:

```sh
debootstrap --variant=minbase --include=systemd-sysv,udev,dbus,openssh-server,linux-image-amd64,ca-certificates,iproute2,kmod,locales trixie "$rescue" https://deb.debian.org/debian
(cd "$rescue" && find . -xdev | cpio -o -H newc --quiet | zstd -T4 -3 > rescue.img)
apt-get -y purge cloud-init snapd lxd-installer
apt-get -y install linux-image-generic mdadm grub-pc grub-efi-amd64-bin openssh-server netplan.io systemd-resolved
tar -C "$image" --numeric-owner --xattrs -cf - . | pigz > Ubuntu-2404-noble-amd64-base.tar.gz
```

Each case created its disks and started the rescue system with these commands. The later starts omit
the last line, and a one-disk start also the other disk's `-drive` and `-device`:

```sh
qemu-img create -f qcow2 d0.qcow2 14G   # d1: 14G, or 20G in the second case
qemu-system-x86_64 -machine q35 -enable-kvm -cpu host,-hypervisor -smp 4 -m 7168 -nodefaults -display none -vga std \
  -smbios type=1,manufacturer=FUJITSU,product=D3401 -smbios type=2,manufacturer=FUJITSU,product=D3401-H1 \
  -netdev "user,id=n,net=203.0.113.0/24,hostfwd=tcp:127.0.0.1:$port-203.0.113.15:22" \
  -device e1000e,netdev=n,mac=52:54:00:aa:bb:01,bus=pcie.0,addr=5 \
  -drive file=d0.qcow2,if=none,id=d0,format=qcow2,discard=unmap -device ide-hd,drive=d0,bus=ide.0,serial=disk0 \
  -drive file=d1.qcow2,if=none,id=d1,format=qcow2,discard=unmap -device ide-hd,drive=d1,bus=ide.1,serial=disk1 \
  -kernel vmlinuz -initrd rescue.img -append 'console=ttyS0 quiet' -virtfs local,path=nfs,mount_tag=nfs,security_model=none,readonly=on
```

The UEFI case replaces `ide-hd,drive=dN,bus=ide.N` by `nvme,drive=dN,bus=pcie.0,addr=8+N` and adds
`-drive if=pflash,format=raw,readonly=on,file=OVMF_CODE.fd -drive if=pflash,format=raw,file=vars.fd`.
The share `nfs` holds the installer, the image and the public key of the case. In the second case these
commands in the rescue system swapped the names:

```sh
for d in sda sdb; do echo 1 > /sys/block/$d/device/delete; done; sleep 1
for h in 1 0; do echo '- - -' > /sys/class/scsi_host/host$h/scan; sleep 3; done
```

The script ran as `ssh … root@127.0.0.1 "bash -c '<install.sh with its hook>' -- 900"`, with the host name
and the keys on its input, and the metadata and the first-boot text after its `ready`. The kill is
`SIGKILL` to QEMU. In the installed system the checks read `cloud-init status --wait`,
`systemctl --failed`, `getent shadow root`, `/root/.ssh/authorized_keys`, `cat /proc/mdstat`, `grep -rlF` for
the secret, and `ssh -o PubkeyAuthentication=no`, which must be refused. The certificate client is
`ssh -F /dev/null -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519-cert-v01@openssh.com` with
one `@cert-authority` line. The program that drives these commands and its full output are kept outside
the repository.
