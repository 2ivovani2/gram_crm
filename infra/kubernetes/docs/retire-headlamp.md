# Retire the cluster UI

Headlamp and its dedicated checking proxy have no PVC. At the read-only inventory
on 2026-10-07 they consumed 18Mi memory and 2m CPU together; their requests reserved
160Mi and 75m CPU. Removing them creates headroom on the existing node. It does not
transfer a disk, require replicas or prove any improvement to Hello/View latency.

Grafana and Prometheus remain. Authentik's `observability` application/provider is
shared with Grafana: retain its slug, issuer, provider, credentials, policies and
signing key and display name. Remove only the former cluster callback. The common edge and other TLS listeners are unaffected.

## Guarded execution

Use the approved production kubeconfig and a new private checkpoint directory:

```sh
export KUBECONFIG=/Users/zhopniy_vlom/Desktop/vke-79dd127e-498c-4250-a75a-eb8f85778d0b.yaml
python infra/kubernetes/scripts/retire-headlamp.py inventory --checkpoint /private/tmp/gramly-headlamp-retirement
python infra/kubernetes/scripts/retire-headlamp.py apply --checkpoint /private/tmp/gramly-headlamp-retirement
```

`inventory` exports only non-secret resource specifications, SSO metadata, pinned
rollback values from revision `65be9df1`, and Helm metadata. It checks exact charts,
route backend, dedicated role binding and absence of Headlamp-owned PVCs. `apply`
uses resource-version/field checks for shared Gateway changes and a transaction
with a metadata comparison and a credential-free audit event for SSO; it removes only the former cluster entry,
Headlamp HTTPRoute and the two dedicated Helm releases. A concurrent change stops
execution instead of overwriting shared configuration. The proxy cookie secret
and certificate stay until verification, so a pre-cleanup rollback is possible.

Verify Grafana's allowed and denied SSO access, readiness and Hello/View SLOs.
Then finish the exclusive cleanup:

```sh
python infra/kubernetes/scripts/retire-headlamp.py finish --checkpoint /private/tmp/gramly-headlamp-retirement
```

`finish` checks that workloads and Gateway references are absent, preserves shared
OIDC credentials and deletes only the dedicated policy/RBAC/certificate and the
proxy cookie/client secret plus the two former cluster TLS copies. It never reads
or exports secret contents. Removing resources from manifests does not delete live
objects by itself; both execution phases are required.

Before `finish`, rollback is:

```sh
python infra/kubernetes/scripts/retire-headlamp.py rollback --checkpoint /private/tmp/gramly-headlamp-retirement
```

It restores the precisely removed Gateway fields/SSO metadata, dedicated RBAC,
pinned Helm releases and the old route. It refuses changed shared fields. After
`finish` secrets are intentionally purged: rollback requires a separate reviewed
reconstruction from the previous revision, not a secret archive.

Remove only the `cluster` A record in authoritative REG.RU DNS. Its current value
is the shared edge `45.146.131.207`; do not remove the IP or other records. Vultr
console access does not give access to this DNS zone. Verify DNS after the TTL and
that redeploy renders no cluster listener, route, Headlamp or dedicated proxy.

## Restore before history deletion

`verify-cnpg-restore.sh` creates an isolated single-instance recovery cluster from
the existing backup and retained WAL, with no application workers and no access to
production DB/Redis ports. Its temporary `vultr-block-storage` volume is 20Gi with
Delete reclaim policy; production volumes and replica counts remain unchanged.
The former 10Gi restore size was too close to the current source's 83% utilization.
Existing resource requests stay 100m CPU/256Mi, limits 1 CPU/1Gi.

Run the restore and schema/count checks before any destructive history cleanup;
check representative records and the required cleanup invariants on the restored
copy. A completed backup alone is not evidence of successful restore. Afterward,
record the temporary PVC/PV/CSI identity, run `verify-cnpg-restore.sh cleanup`, and
verify the PV and underlying cloud volume were removed. Neither restore nor
Headlamp removal changes the production RPO, synchronous replication or retention.
