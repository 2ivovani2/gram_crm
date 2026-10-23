#!/usr/bin/env bash
set -euo pipefail

[[ -n "${KUBECONFIG:-}" ]] || {
  echo "KUBECONFIG is required." >&2
  exit 1
}

[[ "$(kubectl config current-context)" == "admin@vke-79dd127e-498c-4250-a75a-eb8f85778d0b" ]] || {
  echo "Refusing restore against an unexpected cluster context." >&2
  exit 1
}
# Production PGDATA reached 20Gi. Replay needs free space; this is a
# temporary isolated volume, never a resize of the production cluster.
restore_size="${RESTORE_STORAGE_SIZE:-40Gi}"
[[ "${restore_size}" == 40Gi ]] || {
  echo "Reviewed isolated restore size is 40Gi; other sizes need review." >&2
  exit 1
}
namespace=gramly-restore-check
cluster=gramly-crm-restore-check
source_namespace=gramly-crm
backup_secret=gramly-cnpg-backup-s3

if [[ "${1:-}" == "cleanup" ]]; then
  restore_pvs=()
  while IFS= read -r volume; do
    [[ -n "${volume}" ]] && restore_pvs+=("${volume}")
  done < <(kubectl get pv -o json | jq -r --arg namespace "${namespace}" \
    '.items[] | select(.spec.claimRef.namespace == $namespace) | .metadata.name')
  for volume in "${restore_pvs[@]-}"; do
    [[ -n "${volume}" ]] || continue
    [[ "$(kubectl get pv "${volume}" -o jsonpath='{.spec.persistentVolumeReclaimPolicy}')" == Delete ]] || {
      echo "Refusing cleanup of a retained restore volume ${volume}." >&2
      exit 1
    }
    kubectl get pv "${volume}" -o jsonpath='restore_pv={.metadata.name} csi_id={.spec.csi.volumeHandle}{"\n"}'
  done
  if kubectl get namespace "${namespace}" >/dev/null 2>&1; then
    [[ "$(kubectl get namespace "${namespace}" -o jsonpath='{.metadata.labels.gramly\.tech/environment}')" == restore-check ]] || {
      echo "Refusing cleanup without restore-check namespace label." >&2
      exit 1
    }
    kubectl delete namespace "${namespace}" --wait=false
    kubectl wait namespace "${namespace}" --for=delete --timeout=10m
  fi
  for volume in "${restore_pvs[@]-}"; do
    [[ -n "${volume}" ]] || continue
    kubectl wait pv "${volume}" --for=delete --timeout=10m
  done
  echo "Isolated restore namespace and Delete PVs are absent; verify printed CSI IDs at the cloud provider."
  exit 0
fi

if [[ "${1:-}" == verify ]]; then
  [[ "$(kubectl get namespace "${namespace}" -o jsonpath='{.metadata.labels.gramly\.tech/environment}')" == restore-check ]] || exit 1
  kubectl -n "${namespace}" get cluster "${cluster}" >/dev/null
elif kubectl -n "${namespace}" get cluster "${cluster}" >/dev/null 2>&1; then
  echo "${namespace}/${cluster} already exists; inspect it or run '$0 cleanup'." >&2
  exit 1
fi

source_primary="$(kubectl -n "${source_namespace}" get cluster gramly-crm-postgres -o jsonpath='{.status.currentPrimary}')"
[[ -n "${source_primary}" ]] || { echo "Source primary is missing." >&2; exit 1; }
expected_schema="$(kubectl -n "${source_namespace}" exec "${source_primary}" -c postgres -- \
  env PGOPTIONS='-c statement_timeout=2000 -c default_transaction_read_only=on' \
  psql -d gramly_welcome -v ON_ERROR_STOP=1 -qAtc 'SELECT version_num FROM alembic_version;')"
[[ -n "${expected_schema}" ]] || { echo "Source Hello schema is missing." >&2; exit 1; }
if [[ "${1:-}" != verify ]]; then
[[ "$(kubectl get storageclass vultr-block-storage -o jsonpath='{.reclaimPolicy}')" == Delete ]] || {
  echo "Restore requires a Delete storage class to avoid retained cloud volumes." >&2
  exit 1
}
kubectl create namespace "${namespace}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl label namespace "${namespace}" \
  gramly.tech/environment=restore-check \
  gramly.tech/contour=isolated \
  --overwrite >/dev/null

# A recovered database contains production data. No application namespace may
# connect, and it cannot reach the production databases or Redis endpoints.
api_service="$(kubectl get service kubernetes -o jsonpath='{.spec.clusterIP}')"
api_endpoint="$(kubectl get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}')"
[[ "${api_service}" =~ ^[0-9.]+$ && "${api_endpoint}" =~ ^[0-9.]+$ ]] || exit 1
kubectl apply -f - >/dev/null <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: isolated-restore
  namespace: ${namespace}
spec:
  podSelector: {}
  policyTypes: [Ingress, Egress]
  ingress:
    - from: [{podSelector: {}}]
      ports: [{protocol: TCP, port: 5432}]
    - from:
        - namespaceSelector:
            matchLabels: {kubernetes.io/metadata.name: cnpg-system}
      ports: [{protocol: TCP, port: 8000}, {protocol: TCP, port: 8001}]
  egress:
    - to: [{podSelector: {}}]
      ports: [{protocol: TCP, port: 5432}]
    - to:
        - namespaceSelector:
            matchLabels: {kubernetes.io/metadata.name: kube-system}
      ports: [{protocol: UDP, port: 53}, {protocol: TCP, port: 53}]
    - to: [{ipBlock: {cidr: ${api_service}/32}}, {ipBlock: {cidr: ${api_endpoint}/32}}]
      ports: [{protocol: TCP, port: 443}, {protocol: TCP, port: 6443}]
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16]
      ports: [{protocol: TCP, port: 443}]
YAML

kubectl -n "${source_namespace}" get secret "${backup_secret}" -o json \
  | jq --arg namespace "${namespace}" \
      '.metadata = {name:"gramly-cnpg-backup-s3", namespace:$namespace} |
       del(.metadata.creationTimestamp, .metadata.resourceVersion, .metadata.uid, .metadata.managedFields)' \
  | kubectl apply -f - >/dev/null

kubectl apply -f - >/dev/null <<YAML
apiVersion: barmancloud.cnpg.io/v1
kind: ObjectStore
metadata:
  name: gramly-crm-backups
  namespace: ${namespace}
spec:
  configuration:
    destinationPath: s3://gramly-backups/cnpg/gramly-crm
    endpointURL: https://ewr1.vultrobjects.com
    s3Credentials:
      accessKeyId: {name: gramly-cnpg-backup-s3, key: AWS_ACCESS_KEY_ID}
      secretAccessKey: {name: gramly-cnpg-backup-s3, key: AWS_SECRET_ACCESS_KEY}
      region: {name: gramly-cnpg-backup-s3, key: AWS_REGION}
    wal:
      compression: gzip
      maxParallel: 4
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  name: ${cluster}
  namespace: ${namespace}
  labels:
    app.kubernetes.io/name: gramly-cnpg-restore-check
spec:
  instances: 1
  imageName: ghcr.io/cloudnative-pg/postgresql:17.10-standard-trixie@sha256:78c4fdf165e8ffb1b5b7a7fc6b22b3cf37890a338b4c1c8c4d913896129a86da
  bootstrap:
    recovery:
      source: gramly-crm-backup
  externalClusters:
    - name: gramly-crm-backup
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters:
          barmanObjectName: gramly-crm-backups
          serverName: gramly-crm-postgres
  storage:
    storageClass: vultr-block-storage
    size: ${restore_size}
  resources:
    requests: {cpu: 100m, memory: 256Mi}
    limits: {cpu: "1", memory: 1Gi}
  enableSuperuserAccess: true
YAML

fi

# Record the backup object and completion metadata without credentials/payload.
kubectl -n "${source_namespace}" get backup -o json | jq -c \
  '[.items[] | select(.status.phase == "completed") | {name:.metadata.name, completed_at:.status.stoppedAt, backup_id:.status.backupId}] | sort_by(.completed_at) | last'
echo "Waiting for isolated restore ${namespace}/${cluster}..."
kubectl -n "${namespace}" wait cluster "${cluster}" \
  --for=condition=Ready --timeout=30m

primary_pod="$(kubectl -n "${namespace}" get pods \
  -l "cnpg.io/cluster=${cluster},role=primary" \
  -o jsonpath='{.items[0].metadata.name}')"
[[ -n "${primary_pod}" ]] || {
  echo "Restored primary pod was not found." >&2
  exit 1
}

restored_schema="$(kubectl -n "${namespace}" exec "${primary_pod}" -c postgres -- \
  env PGOPTIONS='-c statement_timeout=2000 -c default_transaction_read_only=on' \
  psql -d gramly_welcome -v ON_ERROR_STOP=1 -qAtc 'SELECT version_num FROM alembic_version;')"
[[ "${restored_schema}" == "${expected_schema}" ]] || {
  echo "Restored Hello schema differs from the source; recovery is not proven." >&2
  exit 1
}
echo "Restored Hello schema matches source: ${restored_schema}"
kubectl -n "${namespace}" exec "${primary_pod}" -c postgres -- \
  psql -d gramly -v ON_ERROR_STOP=1 -Atc \
  "SET statement_timeout = '2s'; SET default_transaction_read_only = on;
   SELECT 'django_migrations=' || count(*) FROM django_migrations;
   SELECT 'welcome_bots=' || count(*) FROM welcome_bots_managedbot;"

kubectl -n "${namespace}" exec "${primary_pod}" -c postgres -- \
  psql -d gramly_welcome -v ON_ERROR_STOP=1 -Atc \
  "SET statement_timeout = '2s'; SET default_transaction_read_only = on;
   SELECT 'hello_schema=' || version_num FROM alembic_version;
   SELECT 'hello_bots=' || count(*) FROM managed_bot;
   SELECT relname || '_estimated=' || CASE WHEN reltuples<0 THEN 'unmeasured' ELSE reltuples::bigint::text END FROM pg_class WHERE oid IN ('inbox_event'::regclass,'contact'::regclass,'flow_delivery'::regclass,'delivery_operation'::regclass) ORDER BY relname;
   SELECT 'hello_inbox_has_rows=' || EXISTS(SELECT id FROM inbox_event ORDER BY id LIMIT 1);
   SELECT 'hello_contacts_has_rows=' || EXISTS(SELECT id FROM contact ORDER BY id LIMIT 1);
   SELECT 'hello_flows_has_rows=' || EXISTS(SELECT id FROM flow_delivery ORDER BY id LIMIT 1);
   SELECT 'hello_operations_has_rows=' || EXISTS(SELECT id FROM delivery_operation ORDER BY id LIMIT 1);
   SELECT 'hello_snapshot_blocks=' || count(*) FROM dashboard_snapshot;
   SELECT 'view_analysis_requests=' || count(*) FROM view_analysis_request;
   SELECT 'hello_reference_constraints_validated=' || coalesce(bool_and(convalidated),false) FROM pg_constraint WHERE contype='f' AND ((conrelid='contact'::regclass AND confrelid='managed_bot'::regclass) OR (conrelid='flow_delivery'::regclass AND confrelid='content_flow_version'::regclass));"

echo "Restore drill passed. Inspect the isolated cluster, then run: $0 cleanup"
