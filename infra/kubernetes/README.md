# Gramly Kubernetes platform

Production target: Vultr Kubernetes Engine, Kubernetes 1.36.

This directory contains the reproducible bootstrap configuration for the new
cluster. It deliberately contains no credentials, Telegram tokens, kubeconfig,
database passwords, or DNS API keys.

## Access model

Public web routes use application authentication and Authentik SSO. Internal
ClusterIP gateways remain separate. Netbird and Docs are retired; bootstrap
must not recreate their workloads, databases, SSO applications or volumes.
Application permissions still apply after SSO authentication.

## Pinned platform versions

Versions are declared in `bootstrap/versions.env`. Updates must be performed in
a separate pull request after reading upstream release notes.

## Bootstrap order

1. Export the downloaded VKE kubeconfig path as `KUBECONFIG`.
2. Run `scripts/preflight.sh` and confirm the cluster identity.
3. Install Gateway API CRDs.
4. Install metrics-server and verify `kubectl top nodes`.
5. Install cert-manager with Gateway API integration.
6. Install the public Traefik controller.
7. Install CloudNativePG and the dedicated Authentik database.
8. Record the public LoadBalancer address, but do not change production DNS yet.
9. Deploy Authentik and verify allowed and denied SSO access.
10. Deploy application staging routes and rehearse all migrations.
11. Lower DNS TTL and perform the production cutover in a maintenance window.

## Kustomize application layout

Application workloads are composed from `base/` and environment-specific
configuration in `overlays/`:

```bash
kubectl kustomize infra/kubernetes/overlays/staging
kubectl kustomize infra/kubernetes/overlays/production
kubectl kustomize infra/kubernetes/overlays/production/migrations
```

The migration Job is deliberately rendered and applied separately before a
rollout. Checked-in manifests contain an image placeholder; release automation
must replace it with one already-tested immutable image digest. Rendering does
not apply resources, change DNS, update Telegram webhooks, or switch traffic.

The first Authentik administrator is `i_vovani`. Bootstrap scripts never print
its generated password. Once public TLS is healthy, issue a one-time recovery
link, let the user choose a password, enroll MFA, disable the `akadmin`
break-glass account, and remove bootstrap credentials from the runtime Secret.

After the administrator has confirmed password and TOTP enrollment, enforce MFA
and retire bootstrap access with:

```bash
infra/kubernetes/apps/identity/harden-authentication.sh
```

This keeps MFA mandatory and injects the standard TOTP setup flow when a user
has no enrolled authenticator. Configure forced password replacement once with:

```bash
infra/kubernetes/apps/identity/configure-user-onboarding.sh
```

When an administrator creates a user and assigns an initial password, mark it
as temporary before handing it to the employee:

```bash
infra/kubernetes/apps/identity/mark-temporary-password.sh <username>
```

On first login the employee must replace that password, enroll TOTP, and verify
the generated code before Authentik creates the application session. The flag
is cleared only after the password write stage succeeds.

## Gramly Welcome staging plane

Welcome reserves Valkey logical DB1 for production and DB2 for staging. The
secret preparation script validates both contours before any write, including
URL query overrides. Existing peer secrets must also use their assigned index;
never flush DB1 to prepare staging. Use separate Telegram bot identities and
isolated file storage for staging exercises. Load and dependency-failure tests
must use a separate PostgreSQL/Valkey stand, outside the production database
and shared managed services.

S3 preparation rejects shared bucket names, access-key ids and secret keys in
both directions, even across different endpoint names. Release checks the
deployed Secrets again and requires both contours. These configuration checks
do not prove ACL isolation: verify that the stage identity can read/write/delete
its own test object and cannot list/read/write/delete production objects before
using staging. Keep production backup credentials unchanged while isolating
stage storage; CNPG backup preparation retains an existing backup Secret by
default and never accepts the stage namespace as its source. For first bootstrap,
provision a production or dedicated backup runtime Secret with access to
`gramly-backups` first. Pass its namespace and Secret explicitly when replacing
backup credentials, only after verifying that bucket access.

Welcome uses a dedicated database and login in the existing HA CloudNativePG
cluster. Both `Database` resources use the `retain` reclaim policy. Create the
role/runtime and backup secrets before applying `apps/crm/postgres.yaml`; never
store the environment file or decoded S3 credentials in Git:

```bash
infra/kubernetes/scripts/deploy-barman-cloud-plugin.sh
infra/kubernetes/scripts/prepare-welcome-secrets.sh /secure/welcome.env staging
infra/kubernetes/scripts/prepare-cnpg-backup-secret.sh
kubectl apply -f infra/kubernetes/apps/crm/postgres.yaml
kubectl wait database/gramly-welcome-staging -n gramly-crm \
  --for=jsonpath='{.status.applied}'=true --timeout=5m
```

The CRM cluster archives WAL and daily base backups to the private,
versioned `gramly-backups` bucket. Backups run at 01:30 UTC, prefer the standby
instance and are retained for 30 days. The pinned Barman Cloud CNPG-I plugin is
used instead of the deprecated in-tree backup API. Before a migration or
release that can change persistent data, create and verify an on-demand backup:

```bash
infra/kubernetes/scripts/run-cnpg-backup.sh
```

Do not treat a `Backup` object alone as proof of recoverability. A restore drill
into an isolated database must pass before the Welcome production cutover:

```bash
infra/kubernetes/scripts/verify-cnpg-restore.sh
infra/kubernetes/scripts/verify-cnpg-restore.sh cleanup
```

The drill restores the latest backup into `gramly-restore-check`, validates the
Django and Welcome schemas, and leaves that isolated namespace available for
inspection. The explicit `cleanup` command removes only this temporary
namespace and its 10 GiB restore volume, which uses a delete-reclaim class.

Install pinned KEDA before applying overlays containing `ScaledObject`:

```bash
infra/kubernetes/scripts/deploy-keda.sh
```

The default-deny policy intentionally blocks RFC1918 destinations. After
Terraform provisions Managed Valkey, allow only its resolved VPC `/32` and TLS
port; do not open the entire VPC:

```bash
infra/kubernetes/scripts/apply-welcome-valkey-egress.sh \
  staging 10.0.0.42/32 16769
```

The staging HTTPRoute exposes only `/welcome-staging/` and rewrites it to the
service's `/welcome/` API. It does not update a Telegram webhook and cannot
receive production `/welcome/*` traffic. Run the staging database/media copy,
smoke test and bounded load gate before proposing a production route change.

Deploy Forgejo 16.0.2 and its retained data volume with:

```bash
infra/kubernetes/scripts/deploy-forgejo.sh
```

Forgejo Actions uses a repository-scoped runner in `devtools`. It has capacity
`1` and a dedicated Docker-in-Docker sidecar. The sidecar is privileged by
necessity, but the pod has no host Docker socket, `hostPath`, or Kubernetes API
token. A default-deny NetworkPolicy permits only DNS, Forgejo, and public
HTTP(S) package registries.

Only the trusted runner and a build proxy can open the daemon's Unix socket.
`container.docker_host: "-"` prevents mounting it into jobs. The daemon has no
TCP listener. The image check explicitly uses port 2377, whose proxy permits
only version negotiation and classic image builds with fixed bridge networking;
container creation, exec, mounts, remote contexts and image tagging are denied.
Production publishing uses a separate operator path. This CI compatibility path
is pinned to Docker 29.8.2 with its patched runc runtime. Its deprecated classic
builder uses the explicitly selected overlay2 store; every daemon upgrade must
pass service-DNS and image-build gates. Do not restore unrestricted job Docker
access during upgrades.

Deploy or reconcile it explicitly after Forgejo is healthy:

```bash
KUBECONFIG=/absolute/path/to/kubeconfig \
  infra/kubernetes/scripts/deploy-forgejo-runner.sh
```

The script performs offline registration only for `gramly/gram_crm`. Its UUID
and generated token are stored in the `forgejo-runner-connection` Kubernetes
Secret and are never committed. Normal runs preserve the existing identity;
deleting that Secret intentionally requests fresh registration.
Configuration changes require `RUNNER_IDLE_CONFIRMED=true` after active jobs
finish, and reconcile the existing registration without changing its UUID/token.

The initial migration copied the old `/data` while its source container was
stopped and retained the old container as a rollback target.

After approving a brief Forgejo outage, rehearse a consistent data copy with:

```bash
CONFIRM_FORGEJO_DOWNTIME=true \
  infra/kubernetes/scripts/rehearse-forgejo-data-copy.sh
```

The script refuses a non-empty target, always restarts the source through an
exit trap, runs Forgejo's default doctor checks plus strict Git object checks
against the copied data, and leaves the target deployment stopped.

Vikunja provides the internal task and Kanban service because its open edition
supports Authentik OIDC and disabling local authentication. Deploy it with:

```bash
infra/kubernetes/scripts/deploy-vikunja.sh
```

Run the bootstrap script only after reviewing its rendered Helm output:

```bash
export KUBECONFIG="/absolute/path/to/downloaded-vke-kubeconfig.yaml"
infra/kubernetes/scripts/preflight.sh
infra/kubernetes/scripts/bootstrap-platform.sh
infra/kubernetes/scripts/bootstrap-identity.sh
```

The old VPS remains untouched throughout bootstrap. After cutover its CRM web,
worker, beat, and nginx containers stay stopped, while PostgreSQL and MinIO are
retained as a read-only rollback target for at least 14 days. The final source
dump is retained on the VPS as `/root/gramly-crm-final-20260812.dump`.

## Production cutover state

The CRM production cutover completed on 2026-08-12. The final PostgreSQL dump
was restored before migrations were applied, all 19 MinIO objects were mirrored
and verified, and only then were the Kubernetes web, worker, and beat workloads
started. Non-Gramly workloads from the retired edge/VPS are intentionally not
part of this repository or platform.

The standalone Welcome product uses two separate production overlays. Apply
`overlays/production/welcome` first: it creates the API, Mini App and protected
owner console with all four worker pools paused at zero. After migrations,
`overlays/production/welcome-cutover` starts event, delivery, billing and
notification workers and routes webhooks, payment callbacks and tracked ads to
FastAPI.
GramlyHello and customer bot updates are processed natively by Welcome; Django
CRM is not in the runtime or control path.

The reviewed production release is performed with immutable image digests. It
creates and verifies a CNPG backup, provisions the owner-only Authentik client,
runs additive Alembic migrations before workloads, reconciles the Telegram
webhook/menu button, updates observability, and runs end-to-end smoke checks:

```bash
export KUBECONFIG=/absolute/path/to/vke.yaml
export WELCOME_IMAGE=pipka2219/gramly-welcome@sha256:<digest>
export WELCOME_WEB_IMAGE=pipka2219/gramly-welcome-web@sha256:<digest>
ops/welcome/release_production.sh
```

Both variables reject mutable tags. `hello-admin.gramly.tech` resolves to the
Moscow edge and reaches the checking SSO proxy. Authentik grants Control access to
`gramly-owners`, `authentik Admins`, `Business`, or `Product`; oauth2-proxy and the
Welcome admin API enforce the allowed groups.

## DNS policy

Public names use the data-free L4 edge at `45.146.131.207`, which forwards TCP 80
and 443 to Kubernetes LoadBalancer `45.77.149.91`. TLS terminates in Kubernetes.
The edge runs no VPN or STUN services. Recovery instructions are in `infra/edge/`.

Verify HTTPS and allowed/denied SSO access before changing authoritative DNS.
CRM, Git, Tasks, Grafana, Cluster and Hello Control are publicly reachable through
their authenticated routes. Docs and VPN listeners and applications are retired.
The separate internal ClusterIP gateways remain reserved for internal traffic.
See `docs/dns-cutover.md` for current names and rollback guidance.

## Observability

The reproducible observability contour is deployed with:

```bash
infra/kubernetes/scripts/deploy-observability.sh
```

It installs pinned `kube-prometheus-stack`, Headlamp, and oauth2-proxy releases
in `observability`. Prometheus retains seven days of metrics on a retained
20 GiB volume; Grafana stores its state on a retained 5 GiB volume. VKE-managed
control-plane scrapers are disabled, while API server, kubelet, node, pod,
workload, and persistent-volume metrics remain enabled.

The deployment also provisions the immutable `Gramly / Platform overview`
dashboard and alerts for unavailable workloads, repeated restarts, filling
volumes, and missing/down CloudNativePG collectors. The CRM CloudNativePG
cluster and operator both expose PodMonitor resources; no database credentials
are included in metrics or dashboards.

- `https://grafana.gramly.tech` shows dashboards and uses Authentik Generic
  OAuth. Only `authentik Admins` map to a Grafana role.
- `https://cluster.gramly.tech` shows Headlamp behind oauth2-proxy and the same
  Authentik admin group. Its service account is read-only: it may inspect
  workloads, events, metrics, and pod logs, but cannot mutate resources or read
  Secrets.

Both names resolve publicly to the Moscow edge. Their public Gateway routes
preserve the application or checking-proxy authentication boundary.
