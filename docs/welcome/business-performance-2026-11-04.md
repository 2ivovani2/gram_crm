# Hello and Partners: performance and capacity, 4 November 2026

Hello and Partners have equal priority for owner interactions, webhook admission,
required delivery and database access. View scans, bulk work, reporting, cleanup
and CI are background work. Priority is non-preempting: changing this policy does
not authorize evicting running work, raising concurrency or adding paid resources.

## Current evidence

The read-only inventory collected during this change found all seven nodes Ready,
three with the approved Partners capacity label. Node names, provider IDs, addresses,
credentials and customer data are excluded. Values below are individual snapshots,
not maxima or a throughput test. Requests include running/pending pods, restartable
init sidecars and pod overhead; completed pods are excluded.

| Node role | Allocatable CPU / GiB RAM | CPU requests | RAM requests GiB | CPU use | RAM use GiB |
|---|---:|---:|---:|---:|---:|
| Existing 1 | 3.5 / 6.499 | 1.950 | 2.643 | 1.363 | 4.834 |
| Existing 2 | 3.5 / 6.499 | 2.700 | 4.963 | 0.872 | 4.744 |
| Existing 3 | 3.5 / 6.499 | 2.600 | 4.051 | 0.659 | 5.393 |
| Existing 4 | 3.5 / 6.498 | 1.900 | 2.674 | 0.283 | 4.097 |
| Approved 1 | 3.8 / 7.554 | 1.625 | 2.830 | 1.806 | 2.151 |
| Approved 2 | 3.8 / 7.554 | 2.100 | 3.143 | 0.779 | 2.524 |
| Approved 3 | 3.8 / 7.554 | 1.825 | 2.299 | 0.699 | 2.389 |

All-node requests total 14.700 CPU / 22.602 GiB. Approved-node requests total
5.550 CPU / 8.272 GiB, including Hello, CI and system pods, not only Partners.
Partners itself requests 1.800 CPU / 3.250 GiB, including CNPG backup sidecars and
the two S3 broker replicas. Its API uses 82–83 MiB, workers 79–82 MiB,
PostgreSQL main 108–127 MiB and S3 JVMs 242–253 MiB in this snapshot.

Hello PostgreSQL main uses 800 MiB primary / 639 MiB replica against a 1 GiB
limit; its backup sidecars use 63/98 MiB separately. An earlier bounded audit
recorded a main-container peak of 1019.8 MiB without OOM; high pod throttling
mostly belonged to the backup sidecar. No unmeasured memory or CPU increase is
included here. A two-second read-only DB sample found 82 sessions, five active,
three lock waits and one transaction older than five seconds. One sample does
not establish the cause of owner latency.

Each node reports 168.23 GiB allocatable ephemeral storage. CI requests 4 GiB and
limits Docker data to 24 GiB. A filtered kubelet summary found 111.1–150.7 GiB
available on the node filesystems, image-filesystem use 3.8–30.4 GiB, and summed
pod ephemeral usage 0.2–0.4 GiB on most nodes / 5.645 GiB on the CI node.
Filesystem and image totals overlap and must not be added together. No disk
pressure cleanup is justified by this sample. Docker child containers must be
included in host-level resource accounting.

## Bounded reserve and N+1

After losing one approved node, the remaining approved allocatable capacity is
7.600 CPU / 15.108 GiB. Conservatively retaining *all* existing approved-node
requests, including the lost node's DaemonSet requests, leaves 2.050 CPU /
6.836 GiB. Matching the Partners worker CPU request to Hello owner workers
(100m → 200m, two replicas, same 500m limit) consumes another 0.200 CPU: remaining
request headroom is **1.850 CPU / 6.836 GiB**. This supports bounded critical work
without an asymmetric Hello-only pause. Pools, replicas and resource limits stay
bounded; it does not authorize increasing them.

Across the cluster, losing the largest node leaves about 21.600 CPU / 41.1 GiB
against 14.900 CPU / 22.602 GiB requests after this change. This aggregate does
not prove placement: check required CNPG anti-affinity, topology spread, taints,
volume attachment and requests of every pending pod before rollout. CNPG remains
two instances on different nodes and Partners keeps its required synchronous
standby. Simultaneous CPU limits exceed the two-node approved CPU budget; peak
capacity, node-failure recovery and SLO are unproven. No drain or failure test was
performed, and no new resources are ordered.

The old `docs/gramlypartners-infrastructure.md` and `ops/partners/README.md`
contain preparation-era purchase blockers. Production is now active; the current
release record is `docs/gramlypartners-progress.md` and its referenced immutable
release proofs. Never rerun provisioning from an obsolete status paragraph.

## Changes and measurement contract

`platform/scheduling/priorities.yaml` defines one business-critical class for
both products and one lower background class, both `preemptionPolicy: Never`.
Staging and recovery retain their separate lower priority. Critical requests
are bounded; priority alone is not a CPU reservation or permission to preempt.

The shared Grafana dashboard and recording rules retain `product` and `role`:

| Role | Measurement | Common p95 / p99 target |
|---|---|---:|
| Webhook | Request handling through durable admission and acknowledgement | 100 / 250 ms |
| Owner | Committed owner command through first meaningful confirmed Telegram screen/response | 2 / 5 s |
| Urgent | Due time through confirmed required Telegram delivery | 5 / 15 s |

Hello urgent observations are deadline-bound greetings; Partners urgent
observations are required buyer media, excluding optional notifications. Do not
merge the populations or claim their business deadlines are identical. Owner
fallback timing anchored at outbox creation must remain documented by the producer.
Successful latency histograms do not replace failure/unknown counters. Estimated
five-minute observation counts and diagnostic age accompany quantiles. Missing,
NaN, zero samples, idle queues and a quiet recovered point never prove success.
Prometheus evaluates the same thresholds and severity for both products.

Heartbeat alerts retain each replica and role: one healthy worker cannot mask
another stalled worker. Missing owner-loop metrics on an otherwise scraped pod
are also failures. New metrics must be present before enabling their alerts;
the no-data period is unknown, not healthy.

Hello storage now rejects an open S3 circuit before creating a tempfile. Cancelled
downloads/deletes retain their bulkhead slot until the underlying thread exits;
tempfiles are removed afterwards. This fixes an orphan/running-thread mechanism;
it is not a media cache and does not claim to fix every Telegram latency tail.

## Rollout and acceptance

1. Reconcile actual images with canonical source proofs. The authorized Partners
   integration changed Hello API from its owner-repair base to the registry
   overlay, and changed web assets. Update the observer only after digest/source
   and complete HTTP/asset checks; retain older failures and coverage gaps.
2. Apply only the shared PriorityClasses first, then reviewed workload changes.
   Do not apply a historical full production overlay: it contains bootstrap
   pauses and database settings that may differ from live state. A CNPG priority
   change can cause an operator rollout; schedule it separately with healthy
   replication/backup evidence. Change CI only between active jobs.
3. Promote bounded owner/reply/required media work with the same product priority;
   keep optional work behind both products' pressure guards. Check queue age,
   per-loop progress, DB waits, pool waits, main/sidecar memory and throttling.
4. Require finite, fresh, supported product/role observations and unchanged zero
   committed-event loss, duplicate financial effects and new deadline expiries.
   Keep financial ledger, ambiguous outcomes, leases and actor order intact.
   Real payment/payout and native user messages remain separate explicit actions.
5. Observe normal real traffic for at least the existing 24-hour release window.
   No synthetic/load run was authorized for this change; 43/86-flow capacity
   gates remain false. Roll back compatible immutable images on regression;
   never downgrade financial history or replay unknown external sends.

## Cleanup inventory and allowlist

Read-only local counts: Python caches 6,889 files / 78,586,727 bytes; pytest cache
23 files / 137,381 bytes; audit `output/` 31,182 files / 6,294,839,114 bytes.
These are logical file sizes, not guaranteed reclaimed physical space.
Docker reported 40.68 GB images (38.43 GB reclaimable), 506.2 MB containers,
10.68 GB local volumes (8.759 GB reclaimable), 416.2 MB build cache.
Docker's "reclaimable" flag is not evidence that an artifact is disposable.

No cleanup was executed. Safe candidates for a separate reviewed cleanup are:

- Regenerable `__pycache__` and `.pytest_cache` in inactive task-owned checkouts.
- Explicit stopped test containers and build-cache entries identified by ownership,
  age and absence from active builds; preserve current and rollback image digests.
- Exact abandoned build directories whose source, receipts and final proof have
  been retained, after confirming no running process references them.

Do not blanket-delete `output/`, `/private/tmp`, Docker images/volumes, Kubernetes
Jobs or namespaces. Financial rows, deduplication receipts, dead/unknown work,
backups/WAL/PVC/PV, media references, incident proofs, retention evidence and stopped
controller state are excluded. Existing technical retention policy is unchanged.

## Verification

Offline regressions cover cancellation while a real background thread is still
writing, open-circuit tempfile rejection, equal critical scheduling after
Kustomize rendering, staging isolation and missing-data preservation. Existing
media/circuit tests also run. Prometheus 3.13.2 validates the new rule syntax;
`ops/welcome/tests/product-slo.test.yaml` checks per-replica stall/missing-loop
expressions and independent product quantiles using its offline rule-test engine.
These tests create no app traffic and prove no production capacity target.
