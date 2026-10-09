# Production resource placement

Keep the four existing 4 CPU / 8 GiB VKE nodes and all Hello/View replicas.
API CPU requests stay at 100m so the CPU HPA threshold is unchanged.
Memory requests are 512Mi for API, 384Mi for events and 768Mi for CRM
PostgreSQL; existing memory/CPU limits are preserved.

Owner, delivery and View prefer separate hosts from PostgreSQL primaries,
the CI runner and each other. These are scheduling preferences, not hard
exclusions: five latency consumers cannot occupy four distinct hosts.
The single View consumer uses Recreate and is serviced separately.

`scripts/configure-vke-reserve.py --apply` changes only systemReserved
(200m CPU / 768Mi memory) and kubeReserved (300m / 512Mi) in the provider's
existing kubelet YAML. It preserves addresses, authentication, TLS, eviction
thresholds and GC settings, saves the original and restores it if restarting
kubelet fails. Kubelet restart does not restart the running containers.

Apply the exact reviewed script through VKE Cloud-Init for future nodes and
once per current node, verifying configz, Ready and unchanged container UIDs
after each node. Do not alter node size, autoscaler bounds, PDB, PVC or images.
The initial large kubelet heap was measured, but its cause is unproven; compare
the replacement's RSS/heap over time before treating maintenance as a fix.

Roll out resource/placement changes one Deployment or CNPG Cluster at a time
after green CI and manifest/staging validation. Retain the current immutable
images. Require ready replicas, fresh dashboard sources, bounded queues,
unexpired leases, streaming replication and the Hello SLO gate after each step.
