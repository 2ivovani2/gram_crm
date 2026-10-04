# Public DNS and edge recovery

Public HTTPS names use the Moscow L4 edge `45.146.131.207`, forwarding TCP 80
and 443 to Kubernetes LoadBalancer `45.77.149.91`. TLS, SSO, applications and
backups remain in Kubernetes. Edge recovery is documented in `../../edge/README.md`.

Active names: `gramly.tech`, `www.gramly.tech`, `hello.gramly.tech`,
`auth.gramly.tech`, `crm.gramly.tech`, `git.gramly.tech`, `tasks.gramly.tech`,
`grafana.gramly.tech`, `cluster.gramly.tech`, `hello-admin.gramly.tech`.
The Telegram-facing `bot` record points directly to `45.77.149.91`.

Docs and VPN services have been retired. Their DNS records, if still present,
should be removed; deployment must not recreate listeners or applications for them.
Private application access is protected by the application's SSO or checking proxy.

Keep the existing edge IP across an OS reinstall. If it changes, verify HTTPS and
both permitted and denied SSO access through the new IP before updating authoritative
DNS (TTL 300). Do not change Telegram webhook URLs during an edge recovery.

If the edge fails, temporary DNS rollback can point these web names directly at
`45.77.149.91`; verify reachability from the affected client networks first.
The former VPS `192.248.148.140` is retired and is not a rollback target.
