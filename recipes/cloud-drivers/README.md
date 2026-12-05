# Opt-in Cloud & Cluster GPU Drivers (`recipes/cloud-drivers`)

Pure-stdlib (Python 3.8+, zero required third-party imports) opt-in `nnharness.drivers` plugin pack implementing a uniform, offline-testable execution protocol across spot clouds, serverless GPU bursts, REST GPU marketplaces, and Kubernetes Kueue clusters.

## Drivers & Uniform Protocol

| Driver Name | Class | Transport / CLI | Key Capabilities |
|---|---|---|---|
| `skypilot` | `SkyPilotDriver` | `sky` CLI (injectable `runner`) | Spot-recovery YAML (`use_spot`, `recovery_strategy`, `autostop`), hardened `file_mounts`, live spend-cap reservation ledger |
| `modal` | `ModalDriver` | `modal` CLI (injectable `runner`) | GPU burst job spec + persistent Modal Volume (`volume_name`, `mount_path`), strict `spend_cap_usd` & `timeout_s` ceiling |
| `runpod` | `RunPodDriver` | `safe_http_fetch` (`api.runpod.io`) + SSH | REST pod lifecycle, SSH `logs()`/`pull()`, per-minute metering + auto-cancel on cap |
| `prime_intellect` | `PrimeIntellectDriver` | `safe_http_fetch` (`api.primeintellect.ai`) + SSH | REST pod lifecycle, SSH `logs()`/`pull()`, per-minute metering + auto-cancel on cap |
| `lambda` | `LambdaDriver` | `safe_http_fetch` (`cloud.lambdalabs.com`) + SSH | REST instance lifecycle, SSH `logs()`/`pull()`, per-minute metering + auto-cancel on cap |
| `kueue` | `KueueDriver` | `kubectl` CLI (injectable `runner`) | Hardened `ClusterBlueprintSpec` Kueue `0.21.0` `TrainJob` YAML, `Admitted`/`Evicted`/`Preempted`/`Finished`/`Failed` condition tracking, pod log streaming |

Every driver exposes:
- `DRIVER_NAME`
- `cost_estimate(job_spec, *, hours=1.0)`
- `submit(job_spec, *, dry_run=False)`
- `poll(handle)`
- `logs(handle, *, tail=200)`
- `cancel(handle)`
- `pull(handle, dest_dir)`

## Registering Allowlisted `nnharness.drivers` Plugins (SHA-256 Pinned)

`nnharness.plugins.load_plugin()` enforces a **fail-closed security boundary**:
1. It **refuses workspace-resident files** (anything inside your project repository).
2. It verifies an exact **64-hex SHA-256 digest** of the resolved `.py` module file BEFORE importing any code.

### 1. Install into a non-workspace virtualenv package

Package `recipes/cloud-drivers/` as `nnharness_cloud_drivers` in your active virtualenv with entry points:

```toml
[project.entry-points."nnharness.drivers"]
skypilot = "nnharness_cloud_drivers.skypilot_driver:SkyPilotDriver"
modal = "nnharness_cloud_drivers.modal_driver:ModalDriver"
runpod = "nnharness_cloud_drivers.runpod_driver:RunPodDriver"
prime_intellect = "nnharness_cloud_drivers.runpod_driver:PrimeIntellectDriver"
lambda = "nnharness_cloud_drivers.runpod_driver:LambdaDriver"
kueue = "nnharness_cloud_drivers.kueue_driver:KueueDriver"
```

### 2. Compute exact SHA-256 pins with `plugin_allowlist_snippet`

```python
import importlib.util, json
from pathlib import Path

spec = importlib.util.spec_from_file_location("cloud_drivers", "recipes/cloud-drivers/__init__.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Pass the installed site-packages directory of `nnharness_cloud_drivers`
snippet = mod.plugin_allowlist_snippet(Path("/path/to/venv/site-packages/nnharness_cloud_drivers"))
print(json.dumps(snippet, indent=2))
```

### 3. Pin into protected `.claude/nn-training.json`

```json
{
  "allowed_plugins": [
    {
      "group": "nnharness.drivers",
      "name": "skypilot",
      "module": "nnharness_cloud_drivers.skypilot_driver",
      "attr": "SkyPilotDriver",
      "sha256": "<64-hex-sha256-from-plugin_allowlist_snippet>"
    }
  ]
}
```

Verify without executing any plugin code:

```python
from pathlib import Path
from nnharness.plugins import audit_plugins, load_plugin

print(audit_plugins(Path(".")))
SkyPilotDriver = load_plugin(Path("."), "nnharness.drivers", "skypilot")
```

## Dry-Run Usage (100% Offline)

```python
from pathlib import Path
import importlib.util

spec = importlib.util.spec_from_file_location("cloud_drivers", "recipes/cloud-drivers/__init__.py")
drivers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drivers)

sky = drivers.get_cloud_driver("skypilot", spend_cap_usd=25.0)
plan = sky.submit(
    {
        "name": "qwen-lora-spot",
        "accelerators": "H100:1",
        "use_spot": True,
        "recovery_strategy": "FAILOVER",
        "autostop": {"idle_minutes": 15, "down": True},
        "hours": 2.0,
        "command": ["python3", "train.py", "--steps", "500"],
    },
    dry_run=True,
)
print(plan["yaml"])
```

## Spend-Cap & Security Invariants (Fail-Closed)

- **Mandatory finite spend cap:** `submit()` refuses missing, negative, `NaN`, `Inf`, or boolean `spend_cap_usd`, and aborts before launching whenever `estimated_cost_usd > spend_cap_usd`.
- **SkyPilot live reservation ledger:** Tracks committed reservations + settled actuals so concurrent launches cannot exceed `spend_cap_usd`.
- **Modal timeout ceiling:** Both requested `hours` and worst-case `timeout_s / 3600` GPU exposure must fit inside `spend_cap_usd`.
- **Per-minute REST metering:** `accrued_cost_usd(elapsed_s, rate_per_hr)` rounds partial minutes up fail-safely, and `poll()` auto-cancels active pods once accrued spend reaches `spend_cap_usd`.
- **SSRF & HTTPS allowlist:** REST drivers validate every URL with `nnharness._net.validate_remote_uri_ssrf(..., allow_http=False, allow_loopback=False)` plus exact host matching (`api.runpod.io`, `api.primeintellect.ai`, `cloud.lambdalabs.com`) before calling `safe_http_fetch` or any mock transport.
- **Hardened mounts & shell quoting:** Rejects control characters (`\r\n\x00`), shell metacharacters, `..` traversal, system paths (`/etc`, `/proc`, `/root`, `/var/run`), and sensitive secrets (`.env`, `.ssh`, `.aws`, `.kube`, signing/private keys); all remote shell arguments are wrapped with `shlex.quote()`.
