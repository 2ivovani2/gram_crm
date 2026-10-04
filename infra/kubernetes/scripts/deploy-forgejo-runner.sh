#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
infra_dir="${root_dir}/infra/kubernetes"

# shellcheck source=/dev/null
source "${infra_dir}/bootstrap/versions.env"

if [[ -z "${KUBECONFIG:-}" ]]; then
  echo "KUBECONFIG is not set; refusing to use an implicit cluster context." >&2
  exit 1
fi

namespace=devtools
connection_secret=forgejo-runner-connection
umask 077

kubectl --namespace "${namespace}" rollout status deployment/forgejo --timeout=5m

if kubectl --namespace "${namespace}" get secret "${connection_secret}" >/dev/null 2>&1 \
    && [[ "${RUNNER_IDLE_CONFIRMED:-false}" != true ]]; then
  echo "Existing runner: wait for active jobs to finish, then set RUNNER_IDLE_CONFIRMED=true before reconciling." >&2
  exit 1
fi

if ! kubectl --namespace "${namespace}" get secret "${connection_secret}" >/dev/null 2>&1; then
  runner_secret="$(openssl rand -hex 20)"
  runner_uuid="$(printf '%s' "${runner_secret}" | \
    kubectl --namespace "${namespace}" exec --stdin deployment/forgejo -- \
      su git -c 'forgejo forgejo-cli actions register --name gramly-ci --scope gramly/gram_crm --labels ubuntu-latest --secret-stdin=-' | \
    tr -d '\r\n')"

  if [[ ! "${runner_uuid}" =~ ^[0-9a-fA-F-]{36}$ ]]; then
    echo "Forgejo did not return a valid runner UUID; refusing to create the connection secret." >&2
    exit 1
  fi

  config_file="$(mktemp)"
  trap 'rm -f "${config_file}"' EXIT
  cat >"${config_file}" <<EOF
log:
  level: info
  job_level: info
runner:
  capacity: 1
  timeout: 3h
  shutdown_timeout: 3h
  insecure: false
  fetch_timeout: 30s
  fetch_interval: 2s
  report_interval: 1s
cache:
  enabled: false
container:
  # Empty means one user-defined network per job, with service DNS aliases.
  network: ""
  privileged: false
  valid_volumes: []
  # Runner uses its own Unix socket; '-' prevents mounting it into jobs.
  docker_host: "-"
  force_pull: true
server:
  connections:
    gramly:
      url: http://forgejo.devtools.svc.cluster.local:3000/
      uuid: ${runner_uuid}
      token: ${runner_secret}
      labels:
        ubuntu-latest:
          backend: docker
          backend-options:
            image: ${FORGEJO_JOB_IMAGE}
EOF

  kubectl --namespace "${namespace}" create secret generic "${connection_secret}" \
    --from-file=config.yml="${config_file}"
fi

# Existing registrations must receive the fix too, without replacing UUID/token.
# Secret changes are not automatically reloaded by a running daemon. Restart
# only after the operator has verified that the capacity-one runner is idle.
network_patch="$(mktemp)"
trap 'rm -f "${network_patch}" "${config_file:-}"' EXIT
kubectl --namespace "${namespace}" get secret "${connection_secret}" -o json | \
  "${PYTHON:-python3}" "${root_dir}/ops/ci/reconcile_runner_network.py" >"${network_patch}"
network_changed=false
if [[ -s "${network_patch}" ]]; then
  if [[ "${RUNNER_IDLE_CONFIRMED:-false}" != true ]]; then
    echo "Runner network update is ready. Wait for active jobs to finish, then set RUNNER_IDLE_CONFIRMED=true." >&2
    exit 1
  fi
  kubectl --namespace "${namespace}" patch secret "${connection_secret}" \
    --type=merge --patch-file="${network_patch}" >/dev/null
  network_changed=true
fi

kubectl --namespace "${namespace}" create configmap forgejo-docker-build-proxy \
  --from-file=nginx.conf="${infra_dir}/apps/devtools/docker-build-proxy.conf" \
  --dry-run=client -o yaml | kubectl apply --filename -
proxy_config_sha="$("${PYTHON:-python3}" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' \
  "${infra_dir}/apps/devtools/docker-build-proxy.conf")"

sed \
  -e "s|FORGEJO_RUNNER_IMAGE_PLACEHOLDER|${FORGEJO_RUNNER_IMAGE}|" \
  -e "s|FORGEJO_DIND_IMAGE_PLACEHOLDER|${FORGEJO_DIND_IMAGE}|" \
  -e "s|BUILD_PROXY_CONFIG_SHA256_PLACEHOLDER|${proxy_config_sha}|" \
  "${infra_dir}/apps/devtools/forgejo-runner.yaml" | kubectl apply --filename -

if [[ "${network_changed}" == true ]]; then
  kubectl --namespace "${namespace}" rollout restart deployment/forgejo-runner
fi
kubectl --namespace "${namespace}" rollout status deployment/forgejo-runner --timeout=10m
kubectl --namespace "${namespace}" get pods \
  --selector app.kubernetes.io/name=forgejo-runner --output wide

echo "Repository-scoped Forgejo runner is online (capacity=1, isolated DinD)."
