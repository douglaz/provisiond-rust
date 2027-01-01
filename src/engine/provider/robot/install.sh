# RSC-12/13/15/16/47: the rescue interpreter receives the inputs on stdin.
set -euo pipefail
umask 077
export LC_ALL=C
exec 2>/dev/null

phase=disks
work=
mounted=
dev_mounted=
cleanup() {
    if [[ -n $dev_mounted ]]; then
        umount "$target/dev" || umount -l "$target/dev" || return
    fi
    if [[ -n $mounted ]]; then
        umount "$target" || umount -l "$target" || return
    fi
    if [[ -n $work ]]; then rm -rf -- "$work"; fi
}
trap 'status=$?; if ((status)); then printf "%s\n" "$phase"; fi; cleanup' EXIT
work=$(mktemp -d)
target=$work/target
mkdir "$target"

phase=keys
IFS= read -r line
host=$(printf '%s' "$line" | base64 -d)
[[ $host =~ ^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$ ]]
IFS= read -r line
printf '%s' "$line" | base64 -d > "$work/keys"
unset line
test -s "$work/keys"

# Select the first pair, NVMe drives first and then in the order of the ports. The kernel gives
# names in the order of its probes, which changes between starts, and a BIOS starts the first
# port: a lone boot drive chosen by name may not start. A single drive has no RAID.
phase=disks
inventory=$(lsblk -dnpo NAME,SIZE,TYPE -b)
ordered=$(printf '%s\n' "$inventory" | awk '$3=="disk" && $2>0 && $1 ~ /^\/dev\/[a-z0-9]+$/ && $1 !~ /zram/ {print $1 " " $2}' |
    while read -r name size; do
        kind=1
        if [[ $name == /dev/nvme* ]]; then kind=0; fi
        port=$(readlink -f "/sys/block/${name##*/}") || exit 1
        printf '%s %s %s %s\n' "$kind" "$port" "$name" "$size"
    done | sort -V | cut -d' ' -f3-)
test -n "$ordered"
mapfile -t disks <<< "$ordered"
selected=()
for ((i=0; i<${#disks[@]}; i++)); do
    read -r first size <<< "${disks[i]}"
    for ((j=i+1; j<${#disks[@]}; j++)); do
        read -r second other <<< "${disks[j]}"
        if (( (size >= other && size - other <= other / 10)
           || (other >= size && other - size <= size / 10) )); then
            selected=("$first" "$second")
            break 2
        fi
    done
done
if (( ${#selected[@]} == 0 )); then selected=("${disks[0]%% *}"); fi
raid=$((${#selected[@]} - 1))

phase=image
installer=$(command -v installimage || printf '%s' /root/.oldroot/nfs/install/installimage)
installer=$(readlink -f "$installer")
test -x "$installer"
images=$(dirname "$installer")/../images
image=$(find "$images/" -maxdepth 1 \( -type f -o -type l \) -printf '%f\n' |
    awk 'tolower($0) ~ /^ubuntu-(24\.04(\.[0-9]+)?|2404)(-noble)?-(amd64|64)-base\.tar\.(gz|zst|xz)$/' |
    sort -V | tail -n 1)
test -n "$image"
{
    printf 'DRIVE1 %s\n' "${selected[0]}"
    if ((raid)); then printf 'DRIVE2 %s\nSWRAIDLEVEL 1\n' "${selected[1]}"; fi
    printf 'SWRAID %s\nBOOTLOADER grub\nHOSTNAME %s\n' "$raid" "$host"
    if test -d /sys/firmware/efi; then echo 'PART /boot/efi esp 256M'; fi
    printf 'PART /boot ext3 1024M\nPART / ext4 all\nIMAGE %s/%s\n' "$images" "$image"
    printf 'SSHKEYS_URL %s/keys\nTAKE_OVER_RESCUE_SYSTEM_SSH_PUBLIC_KEYS no\n' "$work"
} > "$work/config"

phase=installer
# A mark from an earlier run cannot validate this one.
mark=${work##*/}
[[ $mark =~ ^[a-zA-Z0-9._-]+$ ]]
cat > "$work/hook" <<'HOOK'
@POST_INSTALL@
HOOK
printf 'printf "%%s\\n" "%s" > /root/post-install-finished\nsync\n' "$mark" >> "$work/hook"
chmod 700 "$work/hook"
# GNU timeout starts its own process group in non-foreground mode.
# The installer writes files with its caller's mask: with 077 apt's own user cannot read the
# resolver file that the installer gives the hook.
(umask 022; exec timeout --kill-after=5 "${1}s" "$installer" -a -c "$work/config" -x "$work/hook" </dev/null >/dev/null) || installer_failed=yes

phase=mark
# Find the installed root among the selected drives and their assembled arrays.
# A mark produced by this run identifies the filesystem even on installer failure.
devices=$(lsblk -nrpo NAME,FSTYPE "${selected[@]}")
root=
while read -r device filesystem; do
    [[ $filesystem == ext4 && $device =~ ^/dev/[a-zA-Z0-9/_-]+$ ]] || continue
    if mount -t ext4 -o ro,noload "$device" "$target"; then
        mounted=yes
        if [[ -f $target/root/post-install-finished && $(< "$target/root/post-install-finished") == "$mark" ]]; then
            root=$device
        fi
        umount "$target"
        mounted=
        [[ -z $root ]] || break
    fi
done <<< "$devices"
if [[ -z $root ]]; then
    if [[ -n ${installer_failed:-} ]]; then phase=installer; fi
    exit 1
fi
mount -t ext4 "$root" "$target"
mounted=yes
phase=sshd
install -d -m 755 "$target/dev" "$target/run/sshd"

phase=seed
# Only now may the caller send the seed. Decode it directly to the installed filesystem.
printf 'ready\n'
seed=$target/var/lib/cloud/seed/nocloud
test "$(realpath -m "$seed")" = "$(readlink -f "$target")/var/lib/cloud/seed/nocloud"
[[ ! -e $seed/meta-data && ! -L $seed/meta-data ]]
[[ ! -e $seed/user-data && ! -L $seed/user-data ]]
install -d -m 700 "$seed"
IFS= read -r line
printf '%s' "$line" | base64 -d > "$seed/meta-data"
IFS= read -r line
printf '%s' "$line" | base64 -d > "$seed/user-data"
unset line
chown 0:0 "$seed" "$seed/user-data" "$seed/meta-data"
chmod 700 "$seed"
chmod 600 "$seed/user-data" "$seed/meta-data"
sync
umount "$target"
mounted=
mount -t ext4 -o ro,noload "$root" "$target"
mounted=yes
phase=mark
test "$(< "$target/root/post-install-finished")" = "$mark"
phase=keys
cmp -s "$work/keys" "$target/root/.ssh/authorized_keys"
# OpenSSH sanitizes its descriptors against /dev/null, even in test mode.
# The installer generated the host keys, and /run/sshd already exists.
phase=sshd
mount --bind /dev "$target/dev"
dev_mounted=yes
# OpenSSH versions differ in the capitalization of option names in -T.
sshd=$(chroot "$target" /usr/sbin/sshd -T | awk '{$1=tolower($1); print}')
for required in 'authenticationmethods publickey' 'passwordauthentication no' 'kbdinteractiveauthentication no' 'authorizedkeysfile .ssh/authorized_keys' 'authorizedkeyscommand none' 'trustedusercakeys none'; do
    grep -Fxq "$required" <<< "$sshd"
done
if grep -iqE '^[[:space:]]*match[[:space:]]' "$target/etc/ssh/sshd_config" "$target"/etc/ssh/sshd_config.d/*.conf; then
    exit 1
fi
grep -Exq 'permitrootlogin (without-password|prohibit-password)' <<< "$sshd"
umount "$target/dev"
dev_mounted=
phase=seed
user_digest=$(sha256sum "$seed/user-data")
meta_digest=$(sha256sum "$seed/meta-data")
umount "$target"
mounted=
phase=clock
hwclock --systohc --utc
printf '%s\n' "${user_digest%% *}" "${meta_digest%% *}"
