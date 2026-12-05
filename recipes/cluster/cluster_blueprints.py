#!/usr/bin/env python3
"""Read-only declarative GPU cluster blueprint generator (`recipes/cluster`, pure stdlib, Python 3.8+).

Generates validated, hardened infrastructure-as-code blueprints integrating `nnremote` spend-cap
and `RunLog` provenance hooks without requiring Kubernetes, OpenTofu, or Apptainer SDKs in core:
  1. Kueue `0.21.0` `ClusterQueue` + `LocalQueue` + `TrainJob` YAML (gang scheduling,
     Topology-Aware Scheduling `TAS`, partial preemption, `NVIDIA Container Toolkit >= 1.20.2`).
  2. OpenTofu `1.13.5` (MPL-2.0) GPU cluster HCL template with native client-side state & plan
     encryption (explicitly rejecting BUSL Terraform).
  3. Apptainer `1.6.0` (BSD-3) rootless HPC `.def` container blueprint for air-gapped Slurm clusters.

Refuses fail-closed on unsafe root/privileged/host-network/secret-mount configs or BUSL Terraform.

CLI:
    python recipes/cluster/cluster_blueprints.py --self-check
    python recipes/cluster/cluster_blueprints.py kueue|opentofu|apptainer|all --name NAME [--out-dir DIR] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import posixpath
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KUEUE_VERSION = "0.21.0"
OPENTOFU_VERSION = "1.13.5"
APPTAINER_VERSION = "1.6.0"
MIN_NVIDIA_TOOLKIT_VERSION = "1.20.2"

_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_COHORT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?$")
_GPU_TYPE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_TOPOLOGY_KEY_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_RUNLOG_DIR_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,255}$")
_CONTAINER_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,255}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SENSITIVE_MOUNT_PREFIXES = frozenset({
    "/etc", "/proc", "/sys", "/dev", "/root", "/var/run", "/run",
    "/private/etc", "/private/var/run", "/private/var/db",
})
_SENSITIVE_MOUNT_SEGMENTS = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".git-credentials",
    ".netrc", ".pypirc", ".npmrc", "docker.sock", ".env",
})
_FORBIDDEN_CAPS = frozenset({"ALL", "SYS_ADMIN", "NET_ADMIN", "SYS_PTRACE", "DAC_OVERRIDE", "SYS_MODULE"})
_FORBIDDEN_IAC_ENGINES = frozenset({"terraform", "hashicorp-terraform", "tf"})


@dataclass
class ClusterMount:
    host_path: str
    container_path: str
    read_only: bool = True


@dataclass
class ClusterBlueprintSpec:
    name: str = "nn-gpu-job"
    namespace: str = "ml-training"
    queue_name: str = "gpu-cluster-queue"
    cohort: str = "ml-research-cohort"
    image: str = "nvcr.io/nvidia/pytorch:26.10-py3"
    nodes: int = 2
    gpus_per_node: int = 8
    cpus_per_node: int = 32
    memory_gi_per_node: int = 128
    gpu_type: str = "nvidia-b200"
    topology_key: str = "cloud.google.com/gce-topology-block"
    enable_tas: bool = True
    enable_partial_preemption: bool = True
    nvidia_container_toolkit_version: str = MIN_NVIDIA_TOOLKIT_VERSION
    iac_engine: str = "opentofu"
    opentofu_version: str = OPENTOFU_VERSION
    state_encryption: bool = True
    spend_cap_usd: float = 250.0
    runlog_dir: str = "/workspace/runs"
    command: List[str] = field(default_factory=lambda: ["python3", "train.py"])
    mounts: List[ClusterMount] = field(default_factory=list)
    run_as_root: bool = False
    run_as_user: int = 10001
    run_as_group: int = 10001
    privileged: bool = False
    allow_privilege_escalation: bool = False
    read_only_root: bool = True
    host_network: bool = False
    host_pid: bool = False
    add_capabilities: List[str] = field(default_factory=list)
    air_gapped: bool = True


def _has_control_chars(val: Any) -> bool:
    s = str(val or "")
    return any(ch in s for ch in ("\n", "\r", "\x00"))


def _parse_ver(raw: str) -> Tuple[int, ...]:
    s = str(raw or "").strip()
    if not _SEMVER_RE.fullmatch(s):
        return ()
    return tuple(int(x) for x in s.split("."))


def _check_sensitive_host_mount(host_path: str) -> Optional[str]:
    raw = str(host_path or "").strip()
    if not raw or raw in ("/", "\\") or re.fullmatch(r"[A-Za-z]:[/\\]?", raw):
        return f"refusing root/empty host mount {raw!r}"
    if _has_control_chars(raw):
        return f"refusing control characters in host mount {raw!r}"
    candidates = [raw]
    raw_posix = raw.replace("\\", "/")
    if raw_posix.startswith("/"):
        candidates.append(posixpath.normpath(raw_posix))
    try:
        expanded = os.path.expanduser(raw)
        candidates.append(expanded)
        exp_posix = expanded.replace("\\", "/")
        if exp_posix.startswith("/"):
            candidates.append(posixpath.normpath(exp_posix))
        candidates.append(str(Path(expanded).resolve()))
        candidates.append(os.path.realpath(expanded))
    except OSError:
        pass
    for cand in candidates:
        norm = cand.replace("\\", "/")
        if norm.startswith("/"):
            norm = re.sub(r"^/+", "/", norm)
        norm = norm.rstrip("/")
        if not norm or norm == "/" or re.fullmatch(r"[A-Za-z]:", norm):
            return f"refusing root/empty host mount {raw!r}"
        norm_lo = norm.lower()
        if norm_lo in _SENSITIVE_MOUNT_PREFIXES or any(
            norm_lo.startswith(p + "/") for p in _SENSITIVE_MOUNT_PREFIXES
        ):
            return f"refusing sensitive host mount {raw!r}"
        parts = [seg.lower() for seg in norm.split("/") if seg]
        for idx, seg in enumerate(parts):
            if (
                seg in _SENSITIVE_MOUNT_SEGMENTS
                or seg.startswith(".env.")
                or seg.endswith(".env")
                or "_ed25519" in seg
                or "signing_key" in seg
            ):
                return f"refusing sensitive host mount {raw!r} (blocked segment {seg!r})"
            if seg == ".config" and idx + 1 < len(parts) and parts[idx + 1] == "gh":
                return f"refusing sensitive host mount {raw!r} (blocked segment '.config/gh')"
    return None


def validate_cluster_spec(spec: ClusterBlueprintSpec) -> List[str]:
    """Validate a ClusterBlueprintSpec and return a list of errors (empty means safe & valid)."""
    errs: List[str] = []
    for fld in (
        "name", "namespace", "queue_name", "cohort", "image", "gpu_type",
        "topology_key", "runlog_dir", "iac_engine", "opentofu_version",
        "nvidia_container_toolkit_version",
    ):
        if _has_control_chars(getattr(spec, fld, "")):
            errs.append(f"field {fld!r} must not contain newlines or NUL bytes")

    if not _NAME_RE.fullmatch(str(spec.name or "")):
        errs.append(f"invalid DNS-label name {spec.name!r}")
    if not _NAME_RE.fullmatch(str(spec.namespace or "")):
        errs.append(f"invalid Kubernetes namespace {spec.namespace!r}")
    if not _NAME_RE.fullmatch(str(spec.queue_name or "")):
        errs.append(f"invalid Kueue queue_name {spec.queue_name!r}")
    if not _COHORT_RE.fullmatch(str(spec.cohort or "")):
        errs.append(f"invalid Kueue cohort {spec.cohort!r}")
    if not _GPU_TYPE_RE.fullmatch(str(spec.gpu_type or "")):
        errs.append(f"invalid gpu_type {spec.gpu_type!r}")
    if not _IMAGE_RE.fullmatch(str(spec.image or "")):
        errs.append(f"invalid container image {spec.image!r}")
    if not _TOPOLOGY_KEY_RE.fullmatch(str(spec.topology_key or "")):
        errs.append(f"invalid topology_key {spec.topology_key!r}")

    engine_lo = str(spec.iac_engine or "").strip().lower()
    if engine_lo in _FORBIDDEN_IAC_ENGINES:
        errs.append("refusing BUSL Terraform; use MPL-2.0 OpenTofu >= 1.13.5 (iac_engine='opentofu')")
    elif engine_lo != "opentofu":
        errs.append(f"unsupported iac_engine {spec.iac_engine!r} (expected 'opentofu')")

    tofu_ver = str(spec.opentofu_version or "")
    if not _SEMVER_RE.fullmatch(tofu_ver) or _parse_ver(tofu_ver) < _parse_ver(OPENTOFU_VERSION):
        errs.append(f"opentofu_version must be strict X.Y.Z >= {OPENTOFU_VERSION} (got {spec.opentofu_version!r})")
    if not spec.state_encryption:
        errs.append("OpenTofu native client-side state_encryption must be enabled (fail-closed)")
    nv_ver = str(spec.nvidia_container_toolkit_version or "")
    if not _SEMVER_RE.fullmatch(nv_ver) or _parse_ver(nv_ver) < _parse_ver(MIN_NVIDIA_TOOLKIT_VERSION):
        errs.append(
            f"nvidia_container_toolkit_version must be strict X.Y.Z >= {MIN_NVIDIA_TOOLKIT_VERSION} "
            f"(got {spec.nvidia_container_toolkit_version!r})"
        )

    if isinstance(spec.nodes, bool) or isinstance(spec.gpus_per_node, bool) or int(spec.nodes) < 1 or int(spec.gpus_per_node) < 1:
        errs.append("nodes and gpus_per_node must be >= 1")
    if isinstance(spec.cpus_per_node, bool) or isinstance(spec.memory_gi_per_node, bool) or int(spec.cpus_per_node) < 1 or int(spec.memory_gi_per_node) < 1:
        errs.append("cpus_per_node and memory_gi_per_node must be >= 1")
    if not (isinstance(spec.spend_cap_usd, (int, float)) and not isinstance(spec.spend_cap_usd, bool)
            and math.isfinite(float(spec.spend_cap_usd)) and float(spec.spend_cap_usd) >= 0.0):
        errs.append(f"spend_cap_usd must be a non-negative finite number, got {spec.spend_cap_usd!r}")

    # Security hardening gates (fail-closed)
    if (
        spec.run_as_root
        or isinstance(spec.run_as_user, bool)
        or isinstance(spec.run_as_group, bool)
        or int(spec.run_as_user) <= 0
        or int(spec.run_as_group) <= 0
    ):
        errs.append("refusing root or non-positive uid/gid container execution (run_as_root=True or uid/gid <= 0)")
    if spec.privileged:
        errs.append("refusing privileged=True container configuration")
    if spec.allow_privilege_escalation:
        errs.append("refusing allow_privilege_escalation=True")
    if spec.host_network:
        errs.append("refusing host_network=True (breaks air-gapped network isolation)")
    if spec.host_pid:
        errs.append("refusing host_pid=True")
    for cap in spec.add_capabilities:
        cap_u = str(cap or "").strip().upper()
        if cap_u in _FORBIDDEN_CAPS:
            errs.append(f"refusing dangerous Linux capability {cap!r}")

    if not spec.command or not all(isinstance(c, str) and c and not _has_control_chars(c) for c in spec.command):
        errs.append("command must be a non-empty list of safe single-line strings")
    runlog_s = str(spec.runlog_dir or "")
    if not _RUNLOG_DIR_RE.fullmatch(runlog_s) or ".." in runlog_s.split("/"):
        errs.append(f"runlog_dir must be a safe normalized absolute container path, got {spec.runlog_dir!r}")

    for m in spec.mounts:
        reason = _check_sensitive_host_mount(m.host_path)
        if reason:
            errs.append(reason)
        cp = str(m.container_path or "").strip()
        if not _CONTAINER_PATH_RE.fullmatch(cp) or cp == "/" or ".." in cp.split("/"):
            errs.append(f"mount container_path must be a safe normalized absolute path, got {cp!r}")
    return errs


def _assert_valid(spec: ClusterBlueprintSpec) -> None:
    errs = validate_cluster_spec(spec)
    if errs:
        raise ValueError("invalid ClusterBlueprintSpec: " + "; ".join(errs))


def render_kueue_blueprint(spec: ClusterBlueprintSpec) -> str:
    """Emit validated Kueue 0.21.0 ClusterQueue + LocalQueue + TrainJob YAML with TAS, gang scheduling & preemption."""
    _assert_valid(spec)
    total_gpus = int(spec.nodes) * int(spec.gpus_per_node)
    total_cpus = int(spec.nodes) * int(spec.cpus_per_node)
    total_mem = int(spec.nodes) * int(spec.memory_gi_per_node)
    cmd_yaml = json.dumps(list(spec.command))

    tas_ann = ""
    if spec.enable_tas:
        tas_ann = (
            f"            kueue.x-k8s.io/podset-required-topology: {json.dumps(spec.topology_key)}\n"
            f'            kueue.x-k8s.io/tas-enabled: "true"\n'
        )
    preempt_within = "LowerPriority" if spec.enable_partial_preemption else "Never"
    reclaim_cohort = "LowerPriority" if spec.enable_partial_preemption else "Never"

    vol_mounts = [
        "                  - name: nn-runlog-vol",
        f"                    mountPath: {json.dumps(spec.runlog_dir)}",
    ]
    vols = [
        "            - name: nn-runlog-vol",
        "              emptyDir: {}",
    ]
    for idx, m in enumerate(spec.mounts):
        vname = f"user-mount-{idx}"
        vol_mounts.extend([
            f"                  - name: {vname}",
            f"                    mountPath: {json.dumps(m.container_path)}",
            f"                    readOnly: {'true' if m.read_only else 'false'}",
        ])
        vols.extend([
            f"            - name: {vname}",
            "              hostPath:",
            f"                path: {json.dumps(m.host_path)}",
        ])

    return (
        f"# Generated by nn-training-harness recipes/cluster (Kueue {KUEUE_VERSION})\n"
        f"# Requires NVIDIA Container Toolkit >= {spec.nvidia_container_toolkit_version}\n"
        "apiVersion: kueue.x-k8s.io/v1beta1\n"
        "kind: ClusterQueue\n"
        "metadata:\n"
        f"  name: {json.dumps(spec.queue_name)}\n"
        "  labels:\n"
        f'    kueue.x-k8s.io/version: "{KUEUE_VERSION}"\n'
        f'    nn-training-harness.io/spend-cap-usd: "{spec.spend_cap_usd:.2f}"\n'
        "spec:\n"
        "  namespaceSelector: {}\n"
        f"  cohort: {json.dumps(spec.cohort)}\n"
        "  preemption:\n"
        f"    reclaimWithinCohort: {reclaim_cohort}\n"
        f"    withinClusterQueue: {preempt_within}\n"
        "    borrowWithinCohort:\n"
        "      policy: LowerPriority\n"
        "  resourceGroups:\n"
        "    - coveredResources: [\"cpu\", \"memory\", \"nvidia.com/gpu\"]\n"
        "      flavors:\n"
        f"        - name: {json.dumps(f'{spec.gpu_type}-tas-flavor')}\n"
        "          resources:\n"
        "            - name: \"cpu\"\n"
        f'              nominalQuota: "{total_cpus}"\n'
        "            - name: \"memory\"\n"
        f'              nominalQuota: "{total_mem}Gi"\n'
        "            - name: \"nvidia.com/gpu\"\n"
        f'              nominalQuota: "{total_gpus}"\n'
        "---\n"
        "apiVersion: kueue.x-k8s.io/v1beta1\n"
        "kind: LocalQueue\n"
        "metadata:\n"
        f"  name: {json.dumps(f'{spec.queue_name}-local')}\n"
        f"  namespace: {json.dumps(spec.namespace)}\n"
        "spec:\n"
        f"  clusterQueue: {json.dumps(spec.queue_name)}\n"
        "---\n"
        "apiVersion: trainer.kubeflow.org/v1alpha1\n"
        "kind: TrainJob\n"
        "metadata:\n"
        f"  name: {json.dumps(spec.name)}\n"
        f"  namespace: {json.dumps(spec.namespace)}\n"
        "  labels:\n"
        f"    kueue.x-k8s.io/queue-name: {json.dumps(f'{spec.queue_name}-local')}\n"
        "  annotations:\n"
        f"    nvidia.com/container-toolkit-min-version: {json.dumps(spec.nvidia_container_toolkit_version)}\n"
        f'    nn-training-harness.io/kueue-version: "{KUEUE_VERSION}"\n'
        f'    nn-training-harness.io/spend-cap-usd: "{spec.spend_cap_usd:.2f}"\n'
        "spec:\n"
        "  suspend: true\n"
        "  trainer:\n"
        f"    numNodes: {spec.nodes}\n"
        f"    image: {json.dumps(spec.image)}\n"
        f"    command: {cmd_yaml}\n"
        "    resourcesPerNode:\n"
        "      requests:\n"
        f'        cpu: "{spec.cpus_per_node}"\n'
        f'        memory: "{spec.memory_gi_per_node}Gi"\n'
        f'        nvidia.com/gpu: "{spec.gpus_per_node}"\n'
        "      limits:\n"
        f'        nvidia.com/gpu: "{spec.gpus_per_node}"\n'
        "  podTemplateOverrides:\n"
        "    - targetJobs:\n"
        "        - name: node\n"
        "      metadata:\n"
        "        annotations:\n"
        f"{tas_ann}"
        f'          kueue.x-k8s.io/gang-min-count: "{spec.nodes}"\n'
        "      spec:\n"
        "        runtimeClassName: nvidia\n"
        "        hostNetwork: false\n"
        "        hostPID: false\n"
        "        securityContext:\n"
        "          runAsNonRoot: true\n"
        f"          runAsUser: {spec.run_as_user}\n"
        f"          runAsGroup: {spec.run_as_group}\n"
        "          seccompProfile:\n"
        "            type: RuntimeDefault\n"
        "        containers:\n"
        "          - name: node\n"
        "            securityContext:\n"
        "              privileged: false\n"
        "              allowPrivilegeEscalation: false\n"
        f"              readOnlyRootFilesystem: {'true' if spec.read_only_root else 'false'}\n"
        "              capabilities:\n"
        "                drop:\n"
        "                  - ALL\n"
        "            env:\n"
        "              - name: NN_SPEND_CAP_USD\n"
        f'                value: "{spec.spend_cap_usd:.2f}"\n'
        "              - name: EXP_RUN_DIR\n"
        f"                value: {json.dumps(f'{spec.runlog_dir}/{spec.name}')}\n"
        "              - name: NN_RUNLOG_DIR\n"
        f"                value: {json.dumps(spec.runlog_dir)}\n"
        "              - name: PYTHONNOUSERSITE\n"
        '                value: "1"\n'
        "            volumeMounts:\n"
        + "\n".join(vol_mounts) + "\n"
        "        volumes:\n"
        + "\n".join(vols) + "\n"
    )


def render_opentofu_blueprint(spec: ClusterBlueprintSpec) -> str:
    """Emit validated OpenTofu 1.13.5 (MPL-2.0) HCL GPU cluster template with native client-side state encryption."""
    _assert_valid(spec)
    return (
        f"# Generated by nn-training-harness recipes/cluster (OpenTofu {spec.opentofu_version}, MPL-2.0)\n"
        "# BUSL Terraform is explicitly refused; use MPL-2.0 OpenTofu with native client-side state encryption.\n\n"
        "terraform {\n"
        f"  required_version = {json.dumps(f'>= {spec.opentofu_version}')}\n\n"
        "  encryption {\n"
        '    key_provider "pbkdf2" "state_key" {\n'
        "      passphrase = var.state_encryption_passphrase\n"
        "    }\n\n"
        '    method "aes_gcm" "state_enc" {\n'
        "      keys = key_provider.pbkdf2.state_key\n"
        "    }\n\n"
        "    state {\n"
        "      method   = method.aes_gcm.state_enc\n"
        "      enforced = true\n"
        "    }\n\n"
        "    plan {\n"
        "      method   = method.aes_gcm.state_enc\n"
        "      enforced = true\n"
        "    }\n"
        "  }\n"
        "}\n\n"
        'variable "state_encryption_passphrase" {\n'
        "  type        = string\n"
        "  sensitive   = true\n"
        '  description = "Passphrase supplied via TF_VAR_state_encryption_passphrase for OpenTofu client-side state encryption."\n'
        "}\n\n"
        'variable "cluster_name" {\n'
        "  type    = string\n"
        f"  default = {json.dumps(spec.name)}\n"
        "}\n\n"
        'variable "gpu_type" {\n'
        "  type    = string\n"
        f"  default = {json.dumps(spec.gpu_type)}\n"
        "}\n\n"
        'variable "node_count" {\n'
        "  type    = number\n"
        f"  default = {spec.nodes}\n"
        "}\n\n"
        'variable "gpus_per_node" {\n'
        "  type    = number\n"
        f"  default = {spec.gpus_per_node}\n"
        "}\n\n"
        'variable "spend_cap_usd" {\n'
        "  type    = number\n"
        f"  default = {spec.spend_cap_usd:.2f}\n"
        "}\n\n"
        "locals {\n"
        "  nnharness_cluster_contract = {\n"
        '    iac_engine                       = "opentofu"\n'
        '    iac_license                      = "MPL-2.0"\n'
        f"    opentofu_min_version             = {json.dumps(spec.opentofu_version)}\n"
        f"    kueue_version                    = {json.dumps(KUEUE_VERSION)}\n"
        f"    nvidia_container_toolkit_version = {json.dumps(spec.nvidia_container_toolkit_version)}\n"
        f"    topology_key                     = {json.dumps(spec.topology_key)}\n"
        f"    tas_enabled                      = {'true' if spec.enable_tas else 'false'}\n"
        f"    nn_runlog_dir                    = {json.dumps(spec.runlog_dir)}\n"
        "    nn_spend_cap_usd                 = var.spend_cap_usd\n"
        "    state_encryption_enforced        = true\n"
        "    run_as_non_root                  = true\n"
        "  }\n"
        "}\n\n"
        'output "nnharness_cluster_contract" {\n'
        "  value       = local.nnharness_cluster_contract\n"
        '  description = "Validated OpenTofu GPU cluster contract for nnremote spend-cap & RunLog integration."\n'
        "}\n"
    )


def render_apptainer_blueprint(spec: ClusterBlueprintSpec) -> str:
    """Emit validated Apptainer 1.6.0 (BSD-3) rootless HPC `.def` blueprint for air-gapped Slurm clusters."""
    _assert_valid(spec)
    cmd_str = " ".join(shlex.quote(c) for c in spec.command)
    q_name = shlex.quote(spec.name)
    q_runlog = shlex.quote(spec.runlog_dir)
    q_exp_default = shlex.quote(f"{spec.runlog_dir}/{spec.name}")
    offline_env = "    export HF_HUB_OFFLINE=1\n    export TRANSFORMERS_OFFLINE=1\n" if spec.air_gapped else ""
    return (
        f"# Generated by nn-training-harness recipes/cluster (Apptainer {APPTAINER_VERSION}, BSD-3-Clause)\n"
        f"# Rootless air-gapped Slurm execution:\n"
        f"#   apptainer build --fakeroot {q_name}.sif {q_name}.def\n"
        f"#   apptainer exec --containall --no-home --cleanenv --nv {q_name}.sif {cmd_str}\n"
        "Bootstrap: docker\n"
        f"From: {spec.image}\n\n"
        "%labels\n"
        f"    org.nn-training-harness.name {spec.name}\n"
        f"    org.nn-training-harness.apptainer_version {APPTAINER_VERSION}\n"
        "    org.nn-training-harness.license BSD-3-Clause\n"
        "    org.nn-training-harness.rootless true\n"
        f"    org.nn-training-harness.nvidia_container_toolkit >={spec.nvidia_container_toolkit_version}\n"
        f"    org.nn-training-harness.spend_cap_usd {spec.spend_cap_usd:.2f}\n\n"
        "%environment\n"
        "    export PYTHONUNBUFFERED=1\n"
        "    export PYTHONDONTWRITEBYTECODE=1\n"
        "    export PYTHONNOUSERSITE=1\n"
        f"    export NN_SPEND_CAP_USD={spec.spend_cap_usd:.2f}\n"
        f"    export NN_RUNLOG_DIR={q_runlog}\n"
        f"    export EXP_RUN_DIR=\"${{EXP_RUN_DIR:-{q_exp_default}}}\"\n"
        f"{offline_env}\n"
        "%post\n"
        "    set -eu\n"
        f"    mkdir -p {q_runlog} /workspace\n"
        f"    chmod 0755 {q_runlog} /workspace\n\n"
        "%runscript\n"
        "    set -eu\n"
        '    mkdir -p "${EXP_RUN_DIR}"\n'
        f"    exec {cmd_str} \"$@\"\n"
    )


def generate_all_blueprints(spec: ClusterBlueprintSpec, out_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Validate `spec` and render Kueue 0.21.0, OpenTofu 1.13.5, and Apptainer 1.6.0 blueprints."""
    errs = validate_cluster_spec(spec)
    if errs:
        return {"ok": False, "errors": errs}
    kueue_yaml = render_kueue_blueprint(spec)
    tofu_hcl = render_opentofu_blueprint(spec)
    appt_def = render_apptainer_blueprint(spec)
    written: Dict[str, str] = {}
    if out_dir is not None:
        odir = Path(out_dir).resolve()
        odir.mkdir(parents=True, exist_ok=True)
        files = {
            "kueue": (odir / f"{spec.name}.kueue.yaml", kueue_yaml),
            "opentofu": (odir / f"{spec.name}.tofu.tf", tofu_hcl),
            "apptainer": (odir / f"{spec.name}.apptainer.def", appt_def),
        }
        for k, (fp, txt) in files.items():
            with open(fp, "w", encoding="utf-8", newline="\n") as f:
                f.write(txt.replace("\r\n", "\n"))
            written[k] = str(fp)
    return {
        "ok": True,
        "versions": {
            "kueue": KUEUE_VERSION,
            "opentofu": spec.opentofu_version,
            "apptainer": APPTAINER_VERSION,
            "nvidia_container_toolkit_min": spec.nvidia_container_toolkit_version,
        },
        "blueprints": {
            "kueue_yaml": kueue_yaml,
            "opentofu_hcl": tofu_hcl,
            "apptainer_def": appt_def,
        },
        "written": written,
    }


def _spec_from_args(a: argparse.Namespace) -> ClusterBlueprintSpec:
    mounts: List[ClusterMount] = []
    for mspec in getattr(a, "mount", None) or []:
        parts = mspec.rsplit(":", 2)
        if len(parts) == 3 and parts[2].lower() in ("ro", "rw"):
            mounts.append(ClusterMount(host_path=parts[0], container_path=parts[1], read_only=(parts[2].lower() == "ro")))
        elif ":" in mspec:
            host_p, cont_p = mspec.rsplit(":", 1)
            mounts.append(ClusterMount(host_path=host_p, container_path=cont_p, read_only=True))
        else:
            raise ValueError(f"invalid --mount {mspec!r} (expected HOST:CONTAINER[:ro|rw])")
    return ClusterBlueprintSpec(
        name=getattr(a, "name", "nn-gpu-job"),
        namespace=getattr(a, "namespace", "ml-training"),
        queue_name=getattr(a, "queue_name", "gpu-cluster-queue"),
        image=getattr(a, "image", "nvcr.io/nvidia/pytorch:26.10-py3"),
        nodes=int(getattr(a, "nodes", 2)),
        gpus_per_node=int(getattr(a, "gpus_per_node", 8)),
        gpu_type=getattr(a, "gpu_type", "nvidia-b200"),
        iac_engine=getattr(a, "iac_engine", "opentofu"),
        spend_cap_usd=float(getattr(a, "spend_cap_usd", 250.0)),
        mounts=mounts,
        run_as_root=bool(getattr(a, "run_as_root", False)),
        privileged=bool(getattr(a, "privileged", False)),
    )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read-only Kueue 0.21.0 / OpenTofu 1.13.5 / Apptainer 1.6.0 declarative blueprint generator.",
    )
    ap.add_argument("--self-check", action="store_true", help="Run built-in validation self-check and exit.")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("kueue", "opentofu", "apptainer", "all", "validate"):
        p = sub.add_parser(name)
        p.add_argument("--name", default="nn-gpu-job")
        p.add_argument("--namespace", default="ml-training")
        p.add_argument("--queue-name", default="gpu-cluster-queue")
        p.add_argument("--image", default="nvcr.io/nvidia/pytorch:26.10-py3")
        p.add_argument("--nodes", type=int, default=2)
        p.add_argument("--gpus-per-node", type=int, default=8)
        p.add_argument("--gpu-type", default="nvidia-b200")
        p.add_argument("--iac-engine", default="opentofu")
        p.add_argument("--spend-cap-usd", type=float, default=250.0)
        p.add_argument("--mount", action="append", default=[])
        p.add_argument("--run-as-root", action="store_true")
        p.add_argument("--privileged", action="store_true")
        p.add_argument("--out-dir", default=None)
        p.add_argument("--json", action="store_true", dest="as_json")

    a = ap.parse_args(argv)
    if a.self_check:
        res = generate_all_blueprints(ClusterBlueprintSpec())
        bad_tf = validate_cluster_spec(ClusterBlueprintSpec(iac_engine="terraform"))
        bad_root = validate_cluster_spec(ClusterBlueprintSpec(run_as_root=True, privileged=True))
        ok = bool(res.get("ok") and bad_tf and bad_root)
        print(json.dumps({
            "ok": ok,
            "versions": res.get("versions"),
            "terraform_rejected": bool(bad_tf),
            "root_privileged_rejected": bool(bad_root),
        }, indent=2))
        return 0 if ok else 1

    if not a.cmd:
        ap.print_help()
        return 2

    try:
        spec = _spec_from_args(a)
        errs = validate_cluster_spec(spec)
        if a.cmd == "validate":
            out = {"ok": len(errs) == 0, "errors": errs}
            print(json.dumps(out, indent=2))
            return 0 if out["ok"] else 1
        if errs:
            print(json.dumps({"ok": False, "errors": errs}, indent=2))
            return 1
        if a.cmd == "kueue":
            txt = render_kueue_blueprint(spec)
            out = {"ok": True, "kind": "kueue", "content": txt}
        elif a.cmd == "opentofu":
            txt = render_opentofu_blueprint(spec)
            out = {"ok": True, "kind": "opentofu", "content": txt}
        elif a.cmd == "apptainer":
            txt = render_apptainer_blueprint(spec)
            out = {"ok": True, "kind": "apptainer", "content": txt}
        else:
            out = generate_all_blueprints(spec, out_dir=Path(a.out_dir) if a.out_dir else None)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, indent=2))
        return 1

    if getattr(a, "as_json", False) or a.cmd == "all":
        print(json.dumps(out, indent=2))
    else:
        print(out["content"])
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
