"""Opt-in Cloud & Cluster GPU Driver Pack for `nn-training-harness` (Python 3.8+, pure stdlib).

Exports all 6 opt-in `nnharness.drivers` implementations under a uniform offline-testable protocol:
  - `SkyPilotDriver` (`skypilot`)
  - `ModalDriver` (`modal`)
  - `RunPodDriver` (`runpod`)
  - `PrimeIntellectDriver` (`prime_intellect`)
  - `LambdaDriver` (`lambda`)
  - `KueueDriver` (`kueue`)

Also exports:
  - `DRIVER_REGISTRY`: mapping of canonical driver name -> driver class
  - `get_cloud_driver(name, **kwargs)`: instantiate a driver by canonical name or alias
  - `plugin_allowlist_snippet(drivers_dir=None, *, module_prefix="nnharness_cloud_drivers")`:
    compute exact SHA-256 pinned entries for `.claude/nn-training.json["allowed_plugins"]`
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type, Union

_HERE = Path(__file__).resolve().parent
_DOTTED_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _load_sibling(mod_name: str) -> Any:
    """Import a sibling driver module whether loaded as a package or directly from `recipes/cloud-drivers/`."""
    if __package__:
        try:
            return importlib.import_module(f".{mod_name}", package=__package__)
        except ImportError:
            pass
    file_path = _HERE / f"{mod_name}.py"
    unique_name = f"_nnharness_cloud_drivers_{mod_name}"
    existing = sys.modules.get(unique_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(unique_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load driver module {file_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


_skypilot_mod = _load_sibling("skypilot_driver")
_modal_mod = _load_sibling("modal_driver")
_runpod_mod = _load_sibling("runpod_driver")
_kueue_mod = _load_sibling("kueue_driver")

SkyPilotDriver = _skypilot_mod.SkyPilotDriver
ModalDriver = _modal_mod.ModalDriver
RunPodDriver = _runpod_mod.RunPodDriver
PrimeIntellectDriver = _runpod_mod.PrimeIntellectDriver
LambdaDriver = _runpod_mod.LambdaDriver
KueueDriver = _kueue_mod.KueueDriver

DRIVER_REGISTRY: Dict[str, Type[Any]] = {
    "skypilot": SkyPilotDriver,
    "modal": ModalDriver,
    "runpod": RunPodDriver,
    "prime_intellect": PrimeIntellectDriver,
    "lambda": LambdaDriver,
    "kueue": KueueDriver,
}

_DRIVER_ALIASES: Dict[str, str] = {
    "sky": "skypilot",
    "skypilot": "skypilot",
    "modal": "modal",
    "runpod": "runpod",
    "prime": "prime_intellect",
    "prime_intellect": "prime_intellect",
    "primeintellect": "prime_intellect",
    "lambda": "lambda",
    "lambda_labs": "lambda",
    "lambdalabs": "lambda",
    "kueue": "kueue",
    "k8s": "kueue",
}

_DRIVER_PLUGIN_SPECS: Tuple[Tuple[str, str, str], ...] = (
    ("skypilot", "skypilot_driver.py", "SkyPilotDriver"),
    ("modal", "modal_driver.py", "ModalDriver"),
    ("runpod", "runpod_driver.py", "RunPodDriver"),
    ("prime_intellect", "runpod_driver.py", "PrimeIntellectDriver"),
    ("lambda", "runpod_driver.py", "LambdaDriver"),
    ("kueue", "kueue_driver.py", "KueueDriver"),
)

__all__ = [
    "DRIVER_REGISTRY",
    "get_cloud_driver",
    "plugin_allowlist_snippet",
    "SkyPilotDriver",
    "ModalDriver",
    "RunPodDriver",
    "PrimeIntellectDriver",
    "LambdaDriver",
    "KueueDriver",
]


def get_cloud_driver(name: str, **kwargs: Any) -> Any:
    """Return an instantiated cloud driver for `name` (canonical name or alias)."""
    raw = str(name if name is not None else "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"invalid cloud driver name {name!r}")
    norm = raw.lower().replace("-", "_")
    canonical = _DRIVER_ALIASES.get(norm)
    if canonical is None or canonical not in DRIVER_REGISTRY:
        raise ValueError(
            f"Unknown cloud driver {name!r}; available: {', '.join(sorted(DRIVER_REGISTRY))}"
        )
    return DRIVER_REGISTRY[canonical](**kwargs)


def _sha256_file_strict(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f"refusing symlink driver file {path}")
    try:
        st = os.lstat(str(path))
        if getattr(st, "st_file_attributes", 0) & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT on Windows
            raise ValueError(f"refusing reparse-point driver file {path}")
    except OSError as exc:
        raise ValueError(f"unable to stat driver file {path}: {exc}") from exc
    if not path.is_file():
        raise ValueError(f"driver file not found: {path}")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def plugin_allowlist_snippet(
    drivers_dir: Optional[Union[str, Path]] = None,
    *,
    module_prefix: str = "nnharness_cloud_drivers",
) -> Dict[str, Any]:
    """Compute exact SHA-256 pinned entries for `.claude/nn-training.json["allowed_plugins"]`.

    Note: `nnharness.plugins.load_plugin` refuses workspace-resident plugin files fail-closed.
    Install these driver files into a non-workspace Python package (e.g., `nnharness_cloud_drivers`
    in your virtualenv site-packages) and pass that installed directory to `plugin_allowlist_snippet`
    when pinning production hashes in `.claude/nn-training.json`.
    """
    prefix = str(module_prefix if module_prefix is not None else "").strip()
    if prefix and not _DOTTED_IDENT_RE.fullmatch(prefix):
        raise ValueError(f"invalid module_prefix {module_prefix!r}")

    if drivers_dir is None:
        base_dir = _HERE
    else:
        raw_dir = str(drivers_dir).strip()
        if not raw_dir or any(ch in raw_dir for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"invalid drivers_dir {drivers_dir!r}")
        base_dir = Path(raw_dir).resolve()
    if not base_dir.is_dir():
        raise ValueError(f"drivers_dir does not exist or is not a directory: {base_dir}")

    hash_cache: Dict[str, str] = {}
    entries: List[Dict[str, str]] = []
    for plugin_name, filename, attr_name in _DRIVER_PLUGIN_SPECS:
        if filename not in hash_cache:
            hash_cache[filename] = _sha256_file_strict(base_dir / filename)
        mod_stem = filename[:-3] if filename.endswith(".py") else filename
        mod_name = f"{prefix}.{mod_stem}" if prefix else mod_stem
        entries.append({
            "group": "nnharness.drivers",
            "name": plugin_name,
            "module": mod_name,
            "attr": attr_name,
            "sha256": hash_cache[filename],
        })

    return {"allowed_plugins": entries}
