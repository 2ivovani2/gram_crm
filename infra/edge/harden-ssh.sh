#!/usr/bin/env bash
set -euo pipefail
[[ "${EUID}" == 0 ]] || exit 1
[[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != root ]] || {
  echo 'Run sudo from a verified non-root SSH key session.' >&2
  exit 1
}
edge_source="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# 00 prefix precedes cloud-init defaults: sshd uses the first matching value.
install -m 0644 "${edge_source}/99-gramly-edge-ssh.conf" /etc/ssh/sshd_config.d/00-gramly-edge.conf
if ! sshd -t; then
  rm /etc/ssh/sshd_config.d/00-gramly-edge.conf
  exit 1
fi
systemctl reload ssh
