#!/bin/bash
# RSC-47: this hook receives no customer seed.
set -euo pipefail
umask 022
export DEBIAN_FRONTEND=noninteractive
if ! command -v cloud-init >/dev/null; then
    apt-get -q update
    apt-get -q -y --no-install-recommends install cloud-init
fi
install -d -m 755 /etc/cloud/cloud.cfg.d /etc/ssh/sshd_config.d /run/sshd
cat > /etc/cloud/cloud.cfg.d/99-provider.cfg <<'CFG'
datasource_list: [NoCloud]
network: {config: disabled}
disable_root: false
users: []
CFG
cat > /etc/ssh/sshd_config.d/00-provisiond.conf <<'CFG'
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
AuthorizedKeysFile .ssh/authorized_keys
AuthorizedKeysCommand none
TrustedUserCAKeys none
CFG
passwd -l root
# The installer renews only the types of host key that its image brings.
ssh-keygen -A
cloud-init clean --logs
