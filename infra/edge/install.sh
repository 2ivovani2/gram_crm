#!/usr/bin/env bash
# Run from the uploaded infra/edge directory on the replacement Ubuntu host.
set -euo pipefail
[[ "${EUID}" == 0 ]] || { echo 'Run with sudo.' >&2; exit 1; }
edge_user="${1:?Usage: sudo bash install.sh SSH_USER PUBLIC_KEY_FILE}"
edge_key="${2:?Public SSH key file required}"
[[ "${edge_user}" =~ ^[a-z][a-z0-9_-]{0,31}$ && "${edge_user}" != root ]] || exit 1
ssh-keygen -l -f "${edge_key}" >/dev/null
edge_source="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y nginx libnginx-mod-stream openssh-server ufw curl
id "${edge_user}" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "${edge_user}"
edge_home="$(getent passwd "${edge_user}" | cut -d: -f6)"
install -d -m 0700 -o "${edge_user}" -g "${edge_user}" "${edge_home}/.ssh"
touch "${edge_home}/.ssh/authorized_keys"
while IFS= read -r edge_line; do
  [[ -z "${edge_line}" ]] || grep -qxF -- "${edge_line}" "${edge_home}/.ssh/authorized_keys" || printf '%s\n' "${edge_line}" >> "${edge_home}/.ssh/authorized_keys"
done < "${edge_key}"
chown "${edge_user}:${edge_user}" "${edge_home}/.ssh/authorized_keys"
chmod 0600 "${edge_home}/.ssh/authorized_keys"
printf '%s ALL=(root) NOPASSWD: /usr/sbin/nginx -t, /usr/sbin/sshd -T, /usr/bin/systemctl reload nginx, /usr/bin/systemctl restart nginx, /usr/local/sbin/gramly-edge-healthcheck, /usr/local/sbin/gramly-edge-harden-ssh\n' "${edge_user}" > /etc/sudoers.d/gramly-edge
chmod 0440 /etc/sudoers.d/gramly-edge
visudo -cf /etc/sudoers.d/gramly-edge
install -m 0644 "${edge_source}/nginx.conf" /etc/nginx/nginx.conf
install -m 0644 "${edge_source}/99-gramly-edge.conf" /etc/sysctl.d/99-gramly-edge.conf
install -m 0755 "${edge_source}/gramly-edge-healthcheck" /usr/local/sbin/gramly-edge-healthcheck
install -m 0755 "${edge_source}/harden-ssh.sh" /usr/local/sbin/gramly-edge-harden-ssh
install -m 0644 "${edge_source}/99-gramly-edge-ssh.conf" /usr/local/sbin/99-gramly-edge-ssh.conf
install -m 0644 "${edge_source}/gramly-edge-health.service" /etc/systemd/system/
install -m 0644 "${edge_source}/gramly-edge-health.timer" /etc/systemd/system/
nginx -t
sysctl -p /etc/sysctl.d/99-gramly-edge.conf
systemctl daemon-reload
systemctl enable --now nginx gramly-edge-health.timer
systemctl reload nginx
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
/usr/local/sbin/gramly-edge-healthcheck
echo "Open a second SSH session as ${edge_user} and verify sudo -n nginx -t."
echo 'Only after that succeeds: sudo -n /usr/local/sbin/gramly-edge-harden-ssh'
