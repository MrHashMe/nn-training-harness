# Harbor / Terminal-Bench Interoperability & Cloud Sandbox Pack

Opt-in interoperability pack bridging standard **Harbor / Terminal-Bench** task directories (`task.toml` or `task.yaml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh`) with **`nn-training-harness`** (`nn-training.task.json`, frozen `evaluate_harbor.py`, `KICKOFF_TASK.md`), plus pluggable air-gapped **Docker**, **Modal**, and **Daytona** sandbox adapters.

Both `harbor_adapter.py` and `cloud_sandboxes.py` are **pure Python 3.8+ standard library** — zero cloud SDKs are required in core.

## What this pack provides
1. **Bidirectional task conversion (`harbor_adapter.py`):**
   - `import`: Converts a Harbor (`task.toml`) or Terminal-Bench (`task.yaml`) task directory into an `nn-training.task.json` (`expctl.task/v2`), a frozen `evaluate_harbor.py` verifier wrapper, `KICKOFF_TASK.md`, and LF-normalized frozen copies of `environment/Dockerfile` and `tests/`.
   - `export`: Exports an `nn-training-harness` task directory into standard Harbor v1 layout (`task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh` with LF line endings and `/logs/verifier/reward.txt` reward capture).
   - `validate`: Verifies Harbor/Terminal-Bench directory structure, config syntax, and shell script line endings.
2. **Pluggable sandbox execution & blueprints (`cloud_sandboxes.py`):**
   - **Docker (live runner):** Builds and runs air-gapped (`--network=none` by default), CPU/memory/GPU-bounded containers locally when Docker is available.
   - **Modal & Daytona (validated blueprints):** Generates validated JSON schemas and standalone SDK runner scripts without installing `modal` or `daytona-sdk` in the harness core.

## Quick start
```bash
# Import a Harbor or Terminal-Bench task into nn-training-harness format:
python recipes/harbor/harbor_adapter.py import --src /path/to/harbor-task --out ./imported-task --json

# Export an nn-training-harness task back to standard Harbor v1 layout:
python recipes/harbor/harbor_adapter.py export --src ./imported-task --out ./harbor-out --task-name my-task --json

# Validate a Harbor task directory:
python recipes/harbor/harbor_adapter.py validate --src ./harbor-out --json

# Probe local Docker availability & generate air-gapped sandbox blueprints:
python recipes/harbor/cloud_sandboxes.py probe
python recipes/harbor/cloud_sandboxes.py blueprint --backend modal --image python:3.11-slim --gpus T4 -- python3 train.py
python recipes/harbor/cloud_sandboxes.py blueprint --backend daytona --image python:3.11-slim -- python3 train.py
python recipes/harbor/cloud_sandboxes.py run --image python:3.11-slim --dry-run -- python3 -c "print('hello')"
```
