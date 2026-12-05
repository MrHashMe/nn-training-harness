# Declarative GPU Cluster Blueprint Pack (`recipes/cluster`)

Read-only, pure-stdlib infrastructure blueprint generator for multi-node GPU training clusters under `nn-training-harness` (zero Kubernetes/OpenTofu/Apptainer SDKs required in core):

- **Kueue `0.21.0` (`ClusterQueue` + `LocalQueue` + `TrainJob`):** Gang scheduling, Topology-Aware Scheduling (`TAS`), partial preemption (`reclaimWithinCohort` + `withinClusterQueue: LowerPriority`), `NVIDIA Container Toolkit >= 1.20.2`, non-root `securityContext` (`runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`), and `nnremote` spend-cap / `RunLog` env hooks.
- **OpenTofu `1.13.5` (MPL-2.0):** GPU cluster HCL template with enforced native client-side state & plan encryption (`pbkdf2` + `aes_gcm`). Explicitly **refuses** BUSL Terraform (`--iac-engine terraform`).
- **Apptainer `1.6.0` (BSD-3):** Rootless HPC `.def` container blueprint for air-gapped Slurm clusters (`--containall --no-home --cleanenv --nv`) with `NN_SPEND_CAP_USD` and `EXP_RUN_DIR` wiring.
- **Fail-closed safety guards:** Rejects root UID (`0`), `privileged=True`, `allowPrivilegeEscalation=True`, `hostNetwork=True`, dangerous capabilities, and sensitive host mounts (`/`, `/etc`, `/private/etc`, `/var/run`, `/private/var/run`, `/private/var/db`, `.ssh`, `.aws`, `docker.sock`).

## Quick Start

```bash
# Self-check all 3 blueprint renderers + safety refusals:
python recipes/cluster/cluster_blueprints.py --self-check

# Render Kueue 0.21.0, OpenTofu 1.13.5, and Apptainer 1.6.0 blueprints into ./out:
python recipes/cluster/cluster_blueprints.py all --name b200-pretrain --nodes 4 --gpus-per-node 8 --spend-cap-usd 500 --out-dir ./out
```
