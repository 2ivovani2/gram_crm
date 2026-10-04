# Gramly edge recovery

Repository configuration makes `45.146.131.207` an L4 proxy to Kubernetes public
LoadBalancer `45.77.149.91`, forwarding TCP 80 and 443. TLS terminates in Kubernetes;
Authentik, applications, secrets and backups remain there. The replacement host was restored on 2026-10-04 using this configuration. The
old server's live configuration was unavailable before the user reinstalled it.

Before reinstalling, retain the existing IP and inspect the old server through the
provider console if possible: `nginx -T`, `ss -lntup`, `systemctl list-unit-files`,
`ufw status verbose` and SSH authorized keys. Preserve any live differences and any
custom applications or TLS files before wiping. Do not reinstall Kubernetes nodes.

On the replacement Ubuntu host, install an operator public SSH key through the
provider console. Private keys stay on the operator computer. Copy this directory
and the public key to the server, then run:

```bash
sudo bash install.sh gramly-edge /tmp/operator.pub
```

The installer restores nginx stream forwarding, sysctl, a health timer and firewall
rules for SSH/HTTP/HTTPS, and creates a key-authenticated operator with sudo access
limited to nginx maintenance, SSH validation and the root-owned hardening script. It installs
no Netbird, coturn, STUN, application databases or certificate service. It leaves SSH
authentication unchanged until the new operator login works.

Log in with the operator key in a second session and verify `sudo -n nginx -t`.
Then run `sudo -n /usr/local/sbin/gramly-edge-harden-ssh` there.
Verify `sudo -n sshd -T` disables passwords/root login; keep the first session open.
OS upgrades and other root administration require the provider console.

```bash
sudo nginx -t
systemctl is-active nginx gramly-edge-health.timer
sudo ufw status verbose
sudo ss -lntup
curl --resolve gramly.tech:443:45.146.131.207 https://gramly.tech/
curl --resolve auth.gramly.tech:443:45.146.131.207 https://auth.gramly.tech/
```

Check Hello, View, CRM and each remaining application through its usual hostname,
including allowed and denied SSO access. Confirm UDP/3478 is absent. If the edge IP
changes, update authoritative DNS only after these checks pass.

Local shell syntax checks do not prove installation or SSO availability. Run the
checks on the replacement host before reporting recovery complete.

## Verified replacement access

The replacement runs Ubuntu 24.04 at the original IP. Key login as `gramly-edge`,
nginx validation, upstream health and the health timer passed. Password login,
keyboard-interactive authentication and root SSH login are disabled. Public site
and Hello return HTTP 200; Authentik and protected application routes require login
or return 401 without credentials. An authenticated SSO session still needs checking.
`view.gramly.tech` has no listener in the repository; the View Telegram bot does not
require that hostname.

The accepted replacement host key is retained locally in `data/ops/edge-known_hosts`
(outside this directory). Use the same private key that the provider installed:

```bash
ssh -i ~/.ssh/id_ed25519 -o UserKnownHostsFile=data/ops/edge-known_hosts gramly-edge@45.146.131.207
```

Run that command from the repository root. The old entry in the user's default
known_hosts was preserved. Future OS reinstalls require a fresh host-key check.
