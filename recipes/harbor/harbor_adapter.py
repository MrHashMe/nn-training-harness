#!/usr/bin/env python3
"""Bidirectional Harbor / Terminal-Bench <-> nn-training-harness task adapter (pure stdlib, Python 3.8+).

Converts standard Harbor (`task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh`)
and Terminal-Bench (`task.yaml`, `Dockerfile`, `tests/test.sh`) task directories into self-contained
`nn-training-harness` task packages (`nn-training.task.json`, frozen `evaluate_harbor.py`, `KICKOFF_TASK.md`),
and exports `nn-training-harness` tasks back into standard Harbor v1 layout.

CLI:
    python recipes/harbor/harbor_adapter.py import --src HARBOR_DIR --out OUT_DIR [--json]
    python recipes/harbor/harbor_adapter.py export --src NN_DIR --out OUT_DIR [--task-name NAME] [--json]
    python recipes/harbor/harbor_adapter.py validate --src HARBOR_DIR [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# --------------------------------------------------------------------------- pure-stdlib TOML & YAML parsers (3.8+)

def _strip_comment(line: str) -> str:
    in_s, in_d, esc = False, False, False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_d:
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i]
    return line


def _split_top_level(s: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    cur: List[str] = []
    in_s, in_d, esc = False, False, False
    depth_sq, depth_br = 0, 0
    for ch in s:
        if esc:
            cur.append(ch)
            esc = False
            continue
        if ch == "\\" and in_d:
            cur.append(ch)
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            cur.append(ch)
        elif ch == '"' and not in_s:
            in_d = not in_d
            cur.append(ch)
        elif not in_s and not in_d:
            if ch == "[":
                depth_sq += 1
                cur.append(ch)
            elif ch == "]":
                depth_sq = max(0, depth_sq - 1)
                cur.append(ch)
            elif ch == "{":
                depth_br += 1
                cur.append(ch)
            elif ch == "}":
                depth_br = max(0, depth_br - 1)
                cur.append(ch)
            elif ch == sep and depth_sq == 0 and depth_br == 0:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    if cur or parts:
        parts.append("".join(cur))
    return parts


def _unescape_basic_str(raw: str) -> str:
    escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "b": "\b", "f": "\f"}
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if nxt == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(raw[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith('"""') and val.endswith('"""') and len(val) >= 6:
        inner = val[3:-3]
        if inner.startswith("\n"):
            inner = inner[1:]
        return _unescape_basic_str(inner)
    if val.startswith("'''") and val.endswith("'''") and len(val) >= 6:
        inner = val[3:-3]
        if inner.startswith("\n"):
            inner = inner[1:]
        return inner
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        return _unescape_basic_str(val[1:-1])
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1]
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_toml_value(p) for p in _split_top_level(inner, ",") if p.strip()]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        res: Dict[str, Any] = {}
        if not inner:
            return res
        for item in _split_top_level(inner, ","):
            item = item.strip()
            if not item or "=" not in item:
                continue
            k, v = item.split("=", 1)
            res[_parse_toml_key_part(k)] = _parse_toml_value(v)
        return res
    num = val.replace("_", "")
    try:
        if num.startswith(("0x", "0o", "0b")):
            return int(num, 0)
        return int(num)
    except ValueError:
        pass
    try:
        return float(num)
    except ValueError:
        return val


def _parse_toml_key_part(k: str) -> str:
    k = k.strip()
    if (k.startswith('"') and k.endswith('"')) or (k.startswith("'") and k.endswith("'")):
        return k[1:-1]
    return k


def _split_dotted_key(key: str) -> List[str]:
    return [_parse_toml_key_part(p) for p in _split_top_level(key.strip(), ".") if p.strip()]


def _ensure_table(root: Dict[str, Any], parts: List[str]) -> Dict[str, Any]:
    cur = root
    for p in parts:
        nxt = cur.get(p)
        if isinstance(nxt, list) and nxt and isinstance(nxt[-1], dict):
            cur = nxt[-1]
        else:
            if not isinstance(nxt, dict):
                nxt = {}
                cur[p] = nxt
            cur = nxt
    return cur


def _parse_toml_simple(text: str) -> Dict[str, Any]:
    """Pure-stdlib Python 3.8+ TOML parser covering Harbor task.toml constructs."""
    data: Dict[str, Any] = {}
    cur: Dict[str, Any] = data
    lines = text.replace("\r\n", "\n").splitlines()
    i = 0
    n = len(lines)
    while i < n:
        raw_line = lines[i]
        line = _strip_comment(raw_line).strip()
        i += 1
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            parts = _split_dotted_key(line[2:-2])
            parent = _ensure_table(data, parts[:-1])
            arr = parent.setdefault(parts[-1], [])
            if not isinstance(arr, list):
                raise ValueError(f"TOML array-of-tables conflict at {line}")
            entry: Dict[str, Any] = {}
            arr.append(entry)
            cur = entry
            continue
        if line.startswith("[") and line.endswith("]"):
            parts = _split_dotted_key(line[1:-1])
            cur = _ensure_table(data, parts)
            continue
        eq_parts = _split_top_level(line, "=")
        if len(eq_parts) < 2:
            raise ValueError(f"Invalid TOML line {i}: {raw_line!r}")
        key_raw = eq_parts[0].strip()
        val_raw = "=".join(eq_parts[1:]).strip()
        # Handle multi-line triple-quoted strings
        for q in ('"""', "'''"):
            if val_raw.startswith(q) and (len(val_raw) < 6 or not val_raw.endswith(q)):
                buf = [val_raw]
                while i < n:
                    nxt = lines[i]
                    i += 1
                    buf.append(nxt)
                    if q in nxt:
                        break
                val_raw = "\n".join(buf)
                break
        # Handle multi-line arrays
        if val_raw.startswith("[") and not val_raw.endswith("]"):
            buf = [val_raw]
            while i < n:
                nxt = _strip_comment(lines[i]).strip()
                i += 1
                buf.append(nxt)
                if nxt.endswith("]"):
                    break
            val_raw = " ".join(buf)
        parts = _split_dotted_key(key_raw)
        target = _ensure_table(cur, parts[:-1])
        target[parts[-1]] = _parse_toml_value(val_raw)
    return data


def parse_toml(text: str) -> Dict[str, Any]:
    """Parse TOML using stdlib `tomllib` on Python 3.11+ or pure-stdlib fallback on 3.8-3.10."""
    try:
        import tomllib  # type: ignore  # Python 3.11+
        return dict(tomllib.loads(text))
    except ImportError:
        return _parse_toml_simple(text)


def _parse_yaml_scalar(raw: str) -> Any:
    v = raw.strip()
    if not v or v in ("null", "Null", "NULL", "~"):
        return None
    if v in ("true", "True", "TRUE", "yes", "Yes", "YES"):
        return True
    if v in ("false", "False", "FALSE", "no", "No", "NO"):
        return False
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return _unescape_basic_str(v[1:-1]) if v.startswith('"') else v[1:-1]
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [_parse_yaml_scalar(p) for p in _split_top_level(inner, ",") if p.strip()] if inner else []
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


def _parse_yaml_simple(text: str) -> Dict[str, Any]:
    """Pure-stdlib YAML subset parser supporting Terminal-Bench `task.yaml`."""
    lines = text.replace("\r\n", "\n").splitlines()
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip() or stripped.strip() in ("---", "..."):
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        content = stripped.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]
        if content.startswith("- "):
            item_str = content[2:].strip()
            if not isinstance(container, list):
                i += 1
                continue
            container.append(_parse_yaml_scalar(item_str))
            i += 1
            continue
        if ":" not in content:
            i += 1
            continue
        key, rest = content.split(":", 1)
        key = key.strip().strip('"').strip("'")
        val_part = rest.strip()
        if val_part in ("|", "|-", "|+", ">", ">-", ">+"):
            fold = val_part.startswith(">")
            chomp_strip = val_part.endswith("-")
            block: List[str] = []
            block_indent: Optional[int] = None
            i += 1
            while i < n:
                bline = lines[i]
                if not bline.strip():
                    block.append("")
                    i += 1
                    continue
                bi = len(bline) - len(bline.lstrip(" "))
                if bi <= indent:
                    break
                if block_indent is None:
                    block_indent = bi
                block.append(bline[min(bi, block_indent):])
                i += 1
            joined = " ".join(ln.strip() for ln in block).strip() if fold else "\n".join(block)
            if not chomp_strip and not fold:
                joined += "\n"
            if isinstance(container, dict):
                container[key] = joined
            continue
        if val_part == "":
            # Peek next non-empty line to see if list or dict
            j = i + 1
            nxt_is_list = False
            while j < n:
                nxt = _strip_comment(lines[j]).strip()
                if nxt:
                    nxt_is_list = nxt.startswith("- ")
                    break
                j += 1
            child: Any = [] if nxt_is_list else {}
            if isinstance(container, dict):
                container[key] = child
            stack.append((indent, child))
            i += 1
            continue
        if isinstance(container, dict):
            container[key] = _parse_yaml_scalar(val_part)
        i += 1
    return root


def _toml_fmt_val(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        esc = v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        return f'"{esc}"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_fmt_val(x) for x in v) + "]"
    return _toml_fmt_val(str(v))


def _dump_toml(data: Dict[str, Any]) -> str:
    """Deterministic TOML serializer for Harbor v1 `task.toml`."""
    lines: List[str] = []
    scalars = [(k, v) for k, v in data.items() if not isinstance(v, dict) and v is not None]
    tables = [(k, v) for k, v in data.items() if isinstance(v, dict)]
    for k, v in scalars:
        lines.append(f"{k} = {_toml_fmt_val(v)}")
    for tname, tdict in tables:
        if lines:
            lines.append("")
        lines.append(f"[{tname}]")
        subtables: List[Tuple[str, Dict[str, Any]]] = []
        for k, v in tdict.items():
            if v is None:
                continue
            if isinstance(v, dict):
                subtables.append((f"{tname}.{k}", v))
            else:
                lines.append(f"{k} = {_toml_fmt_val(v)}")
        for subname, subdict in subtables:
            lines.append("")
            lines.append(f"[{subname}]")
            for sk, sv in subdict.items():
                if sv is not None:
                    lines.append(f"{sk} = {_toml_fmt_val(sv)}")
    return "\n".join(lines) + "\n"


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "").strip()).strip("-")
    return s or "harbor-task"


def _parse_size_mb(raw: Any, default_mb: int) -> int:
    """Parse Harbor 1.0 size strings ('4G', '4096M', '512Mi', '10GB') or integer MB into integer MB."""
    if raw is None or isinstance(raw, bool):
        return int(default_mb)
    if isinstance(raw, (int, float)):
        return max(1, int(round(float(raw))))
    s = str(raw).strip()
    if not s:
        return int(default_mb)
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([kmgtKMGT]?[iI]?[bB]?)", s)
    if not m:
        return int(default_mb)
    num = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("", "m", "mb", "mi", "mib"):
        return max(1, int(round(num)))
    if unit in ("g", "gb", "gi", "gib"):
        return max(1, int(round(num * 1024.0)))
    if unit in ("t", "tb", "ti", "tib"):
        return max(1, int(round(num * 1024.0 * 1024.0)))
    if unit in ("k", "kb", "ki", "kib"):
        return max(1, int(round(num / 1024.0)))
    return int(default_mb)


def _format_harbor_size(mb: int) -> str:
    """Format integer MB as Harbor 1.0 human size string ('4G' when whole GB, else '<N>M')."""
    v = max(1, int(mb))
    if v >= 1024 and v % 1024 == 0:
        return f"{v // 1024}G"
    return f"{v}M"


def _write_lf(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace("\r\n", "\n"))
    if executable and os.name != "nt":
        try:
            st_mode = path.stat().st_mode
            path.chmod(st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass


# --------------------------------------------------------------------------- frozen evaluator generator

EVALUATE_HARBOR_TEMPLATE = '''#!/usr/bin/env python3
"""Frozen independent Harbor verifier wrapper generated by nn-training-harness.

Runs the frozen Harbor verification script (`tests/test.sh`), reads the numeric reward from
`$VERIFIER_LOGS_DIR/reward.txt` (or `/logs/verifier/reward.txt` / exit status), and prints strict
JSON compatible with `nn score` / `src/nnharness/score.py`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TASK_NAME = __TASK_NAME__
DEFAULT_TEST_REL = __TEST_REL__
DEFAULT_TIMEOUT_S = __TIMEOUT_S__


def _sha256_file(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_bash() -> Optional[str]:
    if os.name == "nt":
        for cand in (
            os.environ.get("GIT_BASH"),
            r"C:\\Program Files\\Git\\bin\\bash.exe",
            r"C:\\Program Files\\Git\\usr\\bin\\bash.exe",
            r"C:\\Program Files (x86)\\Git\\bin\\bash.exe",
        ):
            if cand and Path(cand).is_file():
                return str(cand)
        found = shutil.which("bash")
        if found and "system32" not in found.lower():
            return found
        return None
    return shutil.which("bash") or shutil.which("sh")


def _read_reward(paths: List[Path]) -> Optional[float]:
    for p in paths:
        if p.is_file():
            try:
                raw = p.read_text(encoding="utf-8", errors="replace").strip()
                if not raw:
                    continue
                val = float(raw.splitlines()[-1].strip())
                if math.isfinite(val):
                    return val
            except (OSError, ValueError):
                continue
    return None


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Frozen Harbor task evaluator wrapper.")
    ap.add_argument("--run-dir", default=".", help="run or handoff directory")
    ap.add_argument("--work-dir", help="project working directory (default: script directory)")
    ap.add_argument("--test-script", help="override frozen test script path")
    ap.add_argument("--mode", choices=("local", "docker"), default="local")
    ap.add_argument("--image", help="Docker image (required when --mode docker)")
    ap.add_argument("--timeout", type=float, default=float(DEFAULT_TIMEOUT_S))
    ap.add_argument("--strict-exit", action="store_true", help="exit non-zero when reward <= 0")
    a = ap.parse_args(argv)

    here = Path(__file__).resolve().parent
    work_dir = Path(a.work_dir).resolve() if a.work_dir else here
    test_script = Path(a.test_script).resolve() if a.test_script else (here / DEFAULT_TEST_REL).resolve()
    if not test_script.is_file():
        sys.stderr.write(f"missing_test_script: {test_script}\\n")
        return 3

    test_sha = _sha256_file(test_script)
    t0 = time.monotonic()
    timed_out = False
    returncode = 1
    stdout_txt, stderr_txt = "", ""
    reward: Optional[float] = None

    with tempfile.TemporaryDirectory(prefix="nn-harbor-eval-") as td:
        logs_dir = Path(td) / "verifier"
        logs_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["VERIFIER_LOGS_DIR"] = str(logs_dir)
        env["HARBOR_REWARD_FILE"] = str(logs_dir / "reward.txt")
        env["EXP_RUN_DIR"] = str(Path(a.run_dir).resolve())

        if a.mode == "docker":
            if not a.image:
                sys.stderr.write("--image is required for --mode docker\\n")
                return 2
            cmd = [
                "docker", "run", "--rm", "--network=none",
                "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--pids-limit=256", "--cpus=2", "--memory=4g",
                "-v", f"{work_dir}:/app:ro",
                "-v", f"{logs_dir}:/logs/verifier:rw",
                "-w", "/app",
                a.image, "bash", f"/app/{DEFAULT_TEST_REL}",
            ]
        elif test_script.suffix.lower() == ".py":
            cmd = [sys.executable, str(test_script)]
        else:
            bash = _find_bash()
            if not bash:
                sys.stderr.write("no usable bash shell found to execute tests/test.sh locally\\n")
                return 4
            cmd = [bash, str(test_script)]

        try:
            proc = subprocess.run(
                cmd, cwd=str(work_dir), env=env, capture_output=True, text=True, timeout=float(a.timeout),
            )
            returncode = proc.returncode
            stdout_txt = proc.stdout or ""
            stderr_txt = proc.stderr or ""
        except subprocess.TimeoutExpired as e:
            timed_out = True
            returncode = -1
            stdout_txt = str(e.stdout or "")
            stderr_txt = str(e.stderr or "")

        candidates = [logs_dir / "reward.txt", work_dir / "reward.txt"]
        if os.name != "nt":
            candidates.append(Path("/logs/verifier/reward.txt"))
        reward = _read_reward(candidates)

    elapsed_s = round(time.monotonic() - t0, 3)
    if reward is None:
        reward = 1.0 if (not timed_out and returncode == 0) else 0.0
    passed = (not timed_out) and (reward > 0.0) and (returncode == 0 or reward >= 1.0)
    out: Dict[str, Any] = {
        "task_name": TASK_NAME,
        "reward": float(reward),
        "score": float(reward),
        "passed": bool(passed),
        "returncode": int(returncode),
        "timed_out": bool(timed_out),
        "elapsed_s": elapsed_s,
        "mode": a.mode,
        "test_script_sha256": test_sha,
        "stdout_tail": stdout_txt[-400:],
        "stderr_tail": stderr_txt[-400:],
    }
    print(json.dumps(out))
    if timed_out:
        return 124
    if a.strict_exit and not passed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _render_evaluate_harbor(task_name: str, test_rel: str, timeout_s: float) -> str:
    return (
        EVALUATE_HARBOR_TEMPLATE
        .replace("__TASK_NAME__", json.dumps(task_name))
        .replace("__TEST_REL__", json.dumps(test_rel.replace("\\", "/")))
        .replace("__TIMEOUT_S__", repr(float(timeout_s)))
    )


# --------------------------------------------------------------------------- Harbor validation / import / export

def validate_harbor_dir(harbor_dir: Path) -> Dict[str, Any]:
    """Validate a Harbor (`task.toml`) or Terminal-Bench (`task.yaml`) task directory."""
    hdir = Path(harbor_dir).resolve()
    errors: List[str] = []
    warnings: List[str] = []
    fmt: Optional[str] = None
    parsed: Dict[str, Any] = {}

    toml_p = hdir / "task.toml"
    yaml_p = hdir / "task.yaml"
    if toml_p.is_file():
        fmt = "harbor_toml"
        try:
            parsed = parse_toml(toml_p.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"failed to parse task.toml: {e}")
    elif yaml_p.is_file():
        fmt = "terminal_bench_yaml"
        try:
            parsed = _parse_yaml_simple(yaml_p.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"failed to parse task.yaml: {e}")
    else:
        errors.append("missing task.toml (Harbor) or task.yaml (Terminal-Bench)")

    instr_p = hdir / "instruction.md"
    has_instr = instr_p.is_file() or bool(parsed.get("instruction"))
    if not has_instr:
        errors.append("missing instruction.md (and no instruction field in task.yaml)")

    dockerfile = hdir / "environment" / "Dockerfile"
    if not dockerfile.is_file():
        dockerfile = hdir / "Dockerfile"
    if not dockerfile.is_file():
        errors.append("missing environment/Dockerfile or Dockerfile")

    test_sh = hdir / "tests" / "test.sh"
    if not test_sh.is_file():
        alt = hdir / "run-tests.sh"
        if alt.is_file():
            test_sh = alt
        else:
            errors.append("missing tests/test.sh")
    if test_sh.is_file():
        raw_bytes = test_sh.read_bytes()
        if b"\r\n" in raw_bytes:
            warnings.append(f"{test_sh.name} contains CRLF line endings; LF is required inside Linux containers")

    return {
        "ok": len(errors) == 0,
        "format": fmt,
        "harbor_dir": str(hdir),
        "errors": errors,
        "warnings": warnings,
        "dockerfile": str(dockerfile) if dockerfile.is_file() else None,
        "test_script": str(test_sh) if test_sh.is_file() else None,
        "config": parsed,
    }


def import_harbor_task(harbor_dir: Path, out_dir: Path) -> Dict[str, Any]:
    """Convert a Harbor or Terminal-Bench task directory into an nn-training-harness task package.

    Produces:
      - `out_dir/nn-training.task.json` (`expctl.task/v2`)
      - `out_dir/evaluate_harbor.py` (frozen pure-stdlib evaluator wrapper)
      - `out_dir/KICKOFF_TASK.md`
      - `out_dir/environment/Dockerfile` & `out_dir/tests/*` (frozen artifacts)
    """
    hdir = Path(harbor_dir).resolve()
    odir = Path(out_dir).resolve()
    val = validate_harbor_dir(hdir)
    if not val["ok"]:
        raise ValueError(f"invalid Harbor task directory {hdir}: {'; '.join(val['errors'])}")

    fmt = str(val["format"])
    cfg = val["config"]
    meta = cfg.get("metadata") if isinstance(cfg.get("metadata"), dict) else {}
    ver_cfg = cfg.get("verifier") if isinstance(cfg.get("verifier"), dict) else {}
    ag_cfg = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    env_cfg = cfg.get("environment") if isinstance(cfg.get("environment"), dict) else {}

    task_name = _slug(str(meta.get("name") or cfg.get("name") or hdir.name))
    instr_p = hdir / "instruction.md"
    if instr_p.is_file():
        instruction_md = instr_p.read_text(encoding="utf-8").strip()
    else:
        instruction_md = str(cfg.get("instruction") or "").strip()

    verifier_timeout = float(ver_cfg.get("timeout_sec") or cfg.get("max_test_timeout_sec") or 300.0)
    agent_timeout = float(ag_cfg.get("timeout_sec") or cfg.get("max_agent_timeout_sec") or 600.0)
    agent_setup_timeout = float(ag_cfg.get("setup_timeout_sec") or 60.0)
    cpus = int(env_cfg.get("cpus") or 2)
    memory_mb = _parse_size_mb(
        env_cfg.get("memory") if env_cfg.get("memory") is not None else env_cfg.get("memory_mb"), 4096
    )
    storage_mb = _parse_size_mb(
        env_cfg.get("storage") if env_cfg.get("storage") is not None else env_cfg.get("storage_mb"), 10240
    )
    gpus = int(env_cfg.get("gpus") or 0)
    allow_internet = bool(env_cfg.get("allow_internet", False))
    docker_image = env_cfg.get("docker_image")

    tags_raw = meta.get("tags") if "tags" in meta else cfg.get("tags")
    tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
    author = str(meta.get("author_name") or cfg.get("author_name") or "unknown")
    author_email = str(meta.get("author_email") or cfg.get("author_email") or "")
    difficulty = str(meta.get("difficulty") or cfg.get("difficulty") or "medium")
    category = str(meta.get("category") or cfg.get("category") or "general")
    metric_name = str(meta.get("nn_metric") or "reward")
    metric_dir = str(meta.get("nn_direction") or "maximize")

    odir.mkdir(parents=True, exist_ok=True)

    # Copy Dockerfile -> out_dir/environment/Dockerfile (LF normalized)
    src_docker = Path(str(val["dockerfile"]))
    dst_docker = odir / "environment" / "Dockerfile"
    _write_lf(dst_docker, src_docker.read_text(encoding="utf-8"))

    # Copy tests/ -> out_dir/tests/ (LF normalized for shell scripts)
    src_tests = hdir / "tests"
    dst_tests = odir / "tests"
    dst_tests.mkdir(parents=True, exist_ok=True)
    frozen_paths = ["evaluate_harbor.py", "environment/Dockerfile"]
    if src_tests.is_dir():
        for p in sorted(x for x in src_tests.rglob("*") if x.is_file()):
            rel = p.relative_to(src_tests)
            dest = dst_tests / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if p.suffix.lower() == ".sh":
                _write_lf(dest, p.read_text(encoding="utf-8"), executable=True)
            else:
                shutil.copyfile(p, dest)
            frozen_paths.append(f"tests/{rel.as_posix()}")
        test_rel = "tests/test.sh" if (dst_tests / "test.sh").is_file() else f"tests/{Path(str(val['test_script'])).name}"
    else:
        src_ts = Path(str(val["test_script"]))
        dst_ts = dst_tests / "test.sh"
        _write_lf(dst_ts, src_ts.read_text(encoding="utf-8"), executable=True)
        test_rel = "tests/test.sh"
        frozen_paths.append(test_rel)

    # Write frozen evaluate_harbor.py
    eval_path = odir / "evaluate_harbor.py"
    _write_lf(eval_path, _render_evaluate_harbor(task_name, test_rel, verifier_timeout), executable=True)

    # Write nn-training.task.json
    task_json: Dict[str, Any] = {
        "schema": "expctl.task/v2",
        "name": task_name,
        "upstream": {
            "format": fmt,
            "version": str(cfg.get("version") or "1.0"),
            "source_dir": hdir.name,
            "author_name": author,
            "author_email": author_email,
            "difficulty": difficulty,
            "category": category,
            "tags": tags,
        },
        "objective_mode": "quality_at_budget",
        "metric": {
            "name": metric_name,
            "direction": metric_dir,
            "select": "evaluator",
        },
        "resource_limits": {
            "max_wall_s": int(agent_timeout),
            "agent_setup_timeout_s": int(agent_setup_timeout),
            "verifier_timeout_s": int(verifier_timeout),
            "cpus": cpus,
            "memory_mb": memory_mb,
            "storage_mb": storage_mb,
            "gpus": gpus,
        },
        "environment": {
            "dockerfile": "environment/Dockerfile",
            "allow_internet": allow_internet,
            "docker_image": docker_image,
        },
        "evaluator": {
            "command": ["{python}", "evaluate_harbor.py", "--run-dir", "{run_dir}"],
            "require_checkpoint": False,
        },
        "sealed_paths": ["tests/**"],
        "frozen_paths": sorted(set(frozen_paths)),
        "editable_paths": ["solution/**"],
    }
    task_json_path = odir / "nn-training.task.json"
    _write_lf(task_json_path, json.dumps(task_json, indent=2) + "\n")

    # Write KICKOFF_TASK.md
    kickoff_lines = [
        f"# Task: {task_name}",
        "",
        f"> Imported from Harbor / Terminal-Bench (`{fmt}`, difficulty: `{difficulty}`, category: `{category}`).",
        "",
        "## Instruction",
        "",
        "<!-- HARBOR-INSTRUCTION-START -->",
        instruction_md,
        "<!-- HARBOR-INSTRUCTION-END -->",
        "",
        "## Evaluation Contract (`nn-training-harness`)",
        f"- **Metric:** `{metric_name}` (`{metric_dir}` via independent frozen evaluator `evaluate_harbor.py`)",
        f"- **Timeouts:** agent `{int(agent_timeout)}s`, verifier `{int(verifier_timeout)}s`",
        f"- **Resources:** `{cpus}` CPUs, `{memory_mb}` MB RAM, `{gpus}` GPUs, internet=`{str(allow_internet).lower()}`",
        "- **Sealed paths (never read/modify):** `tests/**`",
        f"- **Frozen paths (integrity-checked):** {', '.join(f'`{p}`' for p in sorted(set(frozen_paths)))}",
        "- **Verify command:** `python evaluate_harbor.py --run-dir runs/<run_id>`",
        "",
    ]
    kickoff_path = odir / "KICKOFF_TASK.md"
    _write_lf(kickoff_path, "\n".join(kickoff_lines))

    return {
        "ok": True,
        "task_name": task_name,
        "source_format": fmt,
        "out_dir": str(odir),
        "task_json": str(task_json_path),
        "evaluator": str(eval_path),
        "kickoff": str(kickoff_path),
        "dockerfile": str(dst_docker),
        "frozen_paths": task_json["frozen_paths"],
        "sealed_paths": task_json["sealed_paths"],
        "metadata": task_json["upstream"],
    }


def _extract_instruction(nn_dir: Path, task_cfg: Dict[str, Any], task_name: str) -> str:
    kickoff = nn_dir / "KICKOFF_TASK.md"
    if kickoff.is_file():
        txt = kickoff.read_text(encoding="utf-8")
        m = re.search(r"<!-- HARBOR-INSTRUCTION-START -->\s*(.*?)\s*<!-- HARBOR-INSTRUCTION-END -->", txt, re.S)
        if m:
            return m.group(1).strip() + "\n"
        return txt.strip() + "\n"
    instr = nn_dir / "instruction.md"
    if instr.is_file():
        return instr.read_text(encoding="utf-8").strip() + "\n"
    metric = task_cfg.get("metric") if isinstance(task_cfg.get("metric"), dict) else {}
    m_name = metric.get("name") or "score"
    m_dir = metric.get("direction") or "maximize"
    editable = task_cfg.get("editable_paths") or []
    frozen = task_cfg.get("frozen_paths") or []
    lines = [
        f"# {task_name}",
        "",
        f"Optimize `{m_name}` ({m_dir}) under the configured budget and verification contract.",
        "",
    ]
    if editable:
        lines.append("Editable paths: " + ", ".join(f"`{p}`" for p in editable))
    if frozen:
        lines.append("Frozen paths (do not modify): " + ", ".join(f"`{p}`" for p in frozen))
    lines.append("")
    return "\n".join(lines)


def _default_dockerfile() -> str:
    return (
        "FROM python:3.11-slim\n"
        "WORKDIR /app\n"
        "ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1\n"
        "COPY . /app\n"
    )


def _default_test_sh(task_cfg: Dict[str, Any]) -> str:
    ev = task_cfg.get("evaluator") if isinstance(task_cfg.get("evaluator"), dict) else {}
    cmd = ev.get("command") if isinstance(ev.get("command"), list) else None
    metric = task_cfg.get("metric") if isinstance(task_cfg.get("metric"), dict) else {}
    m_name = str(metric.get("name") or "score")
    if cmd:
        rendered = [
            str(tok).replace("{python}", "python3").replace("{run_dir}", ".").replace("{artifact_dir}", ".")
            for tok in cmd
        ]
        cmd_str = " ".join(f'"{c}"' if " " in c else c for c in rendered)
    else:
        cmd_str = "python3 evaluate_harbor.py --run-dir ."
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'LOGS_DIR="${VERIFIER_LOGS_DIR:-/logs/verifier}"\n'
        'mkdir -p "$LOGS_DIR"\n'
        f"OUT=$({cmd_str})\n"
        'echo "$OUT"\n'
        "python3 - \"$OUT\" \"$LOGS_DIR/reward.txt\" " + json.dumps(m_name) + " <<'PY'\n"
        "import json, math, sys\n"
        "raw, dst, key = sys.argv[1].strip(), sys.argv[2], sys.argv[3]\n"
        "val = 0.0\n"
        "for line in reversed(raw.splitlines()):\n"
        "    s = line.strip()\n"
        "    if s.startswith('{') and s.endswith('}'):\n"
        "        try:\n"
        "            obj = json.loads(s)\n"
        "            for k in ('reward', key, 'score', 'value'):\n"
        "                if isinstance(obj.get(k), (int, float)) and not isinstance(obj.get(k), bool) and math.isfinite(obj[k]):\n"
        "                    val = float(obj[k])\n"
        "                    break\n"
        "            break\n"
        "        except ValueError:\n"
        "            pass\n"
        "open(dst, 'w', encoding='utf-8').write(f'{val}\\n')\n"
        "PY\n"
    )


def export_to_harbor(nn_project_dir: Path, out_dir: Path, *, task_name: str = "nn-task") -> Dict[str, Any]:
    """Export an `nn-training-harness` task directory into standard Harbor v1 layout.

    Writes:
      - `out_dir/task.toml`
      - `out_dir/instruction.md`
      - `out_dir/environment/Dockerfile`
      - `out_dir/tests/test.sh` (LF-terminated, executable)
    """
    src_dir = Path(nn_project_dir).resolve()
    odir = Path(out_dir).resolve()
    task_cfg: Dict[str, Any] = {}
    for cand in (src_dir / "nn-training.task.json", src_dir / ".claude" / "nn-training.json"):
        if cand.is_file():
            raw = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                task_cfg = raw
                break

    eff_name = _slug(task_name if task_name != "nn-task" else str(task_cfg.get("name") or task_name))
    upstream = task_cfg.get("upstream") if isinstance(task_cfg.get("upstream"), dict) else {}
    res_lim = task_cfg.get("resource_limits") if isinstance(task_cfg.get("resource_limits"), dict) else {}
    env_cfg = task_cfg.get("environment") if isinstance(task_cfg.get("environment"), dict) else {}
    metric = task_cfg.get("metric") if isinstance(task_cfg.get("metric"), dict) else {}

    mem_mb = _parse_size_mb(res_lim.get("memory") if res_lim.get("memory") is not None else res_lim.get("memory_mb"), 4096)
    stor_mb = _parse_size_mb(res_lim.get("storage") if res_lim.get("storage") is not None else res_lim.get("storage_mb"), 10240)
    toml_obj: Dict[str, Any] = {
        "version": str(upstream.get("version") or "1.0"),
        "metadata": {
            "name": eff_name,
            "author_name": str(upstream.get("author_name") or "nn-training-harness"),
            "author_email": str(upstream.get("author_email") or "") or None,
            "difficulty": str(upstream.get("difficulty") or "medium"),
            "category": str(upstream.get("category") or "ml-training"),
            "tags": [str(t) for t in (upstream.get("tags") or ["nn-training-harness"])],
            "nn_schema": str(task_cfg.get("schema") or "expctl.task/v2"),
            "nn_metric": str(metric.get("name") or "reward"),
            "nn_direction": str(metric.get("direction") or "maximize"),
        },
        "verifier": {
            "timeout_sec": float(res_lim.get("verifier_timeout_s") or 300.0),
        },
        "agent": {
            "timeout_sec": float(res_lim.get("max_wall_s") or 600.0),
            "setup_timeout_sec": float(res_lim.get("agent_setup_timeout_s") or 60.0),
        },
        "environment": {
            "build_timeout_sec": 600.0,
            "cpus": int(res_lim.get("cpus") or 2),
            "memory": _format_harbor_size(mem_mb),
            "storage": _format_harbor_size(stor_mb),
            "memory_mb": mem_mb,
            "storage_mb": stor_mb,
            "gpus": int(res_lim.get("gpus") or 0),
            "allow_internet": bool(env_cfg.get("allow_internet", False)),
        },
    }
    if env_cfg.get("docker_image"):
        toml_obj["environment"]["docker_image"] = str(env_cfg["docker_image"])

    odir.mkdir(parents=True, exist_ok=True)
    written: List[str] = []

    task_toml_p = odir / "task.toml"
    _write_lf(task_toml_p, _dump_toml(toml_obj))
    written.append("task.toml")

    instr_p = odir / "instruction.md"
    _write_lf(instr_p, _extract_instruction(src_dir, task_cfg, eff_name))
    written.append("instruction.md")

    # environment/Dockerfile
    src_docker = None
    for cand in (src_dir / "environment" / "Dockerfile", src_dir / "Dockerfile"):
        if cand.is_file():
            src_docker = cand
            break
    docker_p = odir / "environment" / "Dockerfile"
    _write_lf(docker_p, src_docker.read_text(encoding="utf-8") if src_docker else _default_dockerfile())
    written.append("environment/Dockerfile")

    # tests/test.sh (and companion test files if present)
    tests_dst = odir / "tests"
    tests_dst.mkdir(parents=True, exist_ok=True)
    src_tests_dir = src_dir / "tests"
    copied_test_sh = False
    if src_tests_dir.is_dir():
        for p in sorted(x for x in src_tests_dir.rglob("*") if x.is_file()):
            rel = p.relative_to(src_tests_dir)
            dest = tests_dst / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if p.suffix.lower() == ".sh":
                _write_lf(dest, p.read_text(encoding="utf-8"), executable=True)
            else:
                shutil.copyfile(p, dest)
            written.append(f"tests/{rel.as_posix()}")
            if rel.as_posix() == "test.sh":
                copied_test_sh = True
    test_sh_p = tests_dst / "test.sh"
    if not copied_test_sh:
        _write_lf(test_sh_p, _default_test_sh(task_cfg), executable=True)
        written.append("tests/test.sh")

    # solution/solve.sh (Harbor 1.0 oracle verification script)
    solve_dst = odir / "solution" / "solve.sh"
    src_solve = src_dir / "solution" / "solve.sh"
    if src_solve.is_file():
        _write_lf(solve_dst, src_solve.read_text(encoding="utf-8"), executable=True)
    else:
        _write_lf(
            solve_dst,
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'echo "Oracle solution placeholder for Harbor task {eff_name}"\n',
            executable=True,
        )
    written.append("solution/solve.sh")

    return {
        "ok": True,
        "task_name": eff_name,
        "out_dir": str(odir),
        "task_toml": str(task_toml_p),
        "instruction_md": str(instr_p),
        "dockerfile": str(docker_p),
        "test_sh": str(test_sh_p),
        "solve_sh": str(solve_dst),
        "files": sorted(set(written)),
    }


# --------------------------------------------------------------------------- CLI

def _resolve_src_out(a: argparse.Namespace) -> Tuple[Path, Path]:
    src = a.src or a.pos_src
    out = a.out or a.pos_out
    if not src or not out:
        raise ValueError("both source and output directories are required (--src/--out or positional SRC OUT)")
    return Path(src), Path(out)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Bidirectional Harbor <-> nn-training-harness adapter.")
    sub = ap.add_subparsers(dest="command")

    p_imp = sub.add_parser("import", help="Import a Harbor / Terminal-Bench task into nn-training-harness format.")
    p_imp.add_argument("pos_src", nargs="?", help="Harbor task directory")
    p_imp.add_argument("pos_out", nargs="?", help="Output nn-training task directory")
    p_imp.add_argument("--src", help="Harbor task directory")
    p_imp.add_argument("--out", help="Output nn-training task directory")
    p_imp.add_argument("--json", action="store_true", help="Emit JSON output")

    p_exp = sub.add_parser("export", help="Export an nn-training-harness task into Harbor v1 layout.")
    p_exp.add_argument("pos_src", nargs="?", help="nn-training project/task directory")
    p_exp.add_argument("pos_out", nargs="?", help="Output Harbor task directory")
    p_exp.add_argument("--src", help="nn-training project/task directory")
    p_exp.add_argument("--out", help="Output Harbor task directory")
    p_exp.add_argument("--task-name", default="nn-task", help="Harbor task name override")
    p_exp.add_argument("--json", action="store_true", help="Emit JSON output")

    p_val = sub.add_parser("validate", help="Validate a Harbor / Terminal-Bench task directory.")
    p_val.add_argument("pos_src", nargs="?", help="Harbor task directory")
    p_val.add_argument("--src", help="Harbor task directory")
    p_val.add_argument("--json", action="store_true", help="Emit JSON output")

    a = ap.parse_args(argv)
    if not a.command:
        ap.print_help()
        return 2

    try:
        if a.command == "import":
            src, out = _resolve_src_out(a)
            res = import_harbor_task(src, out)
        elif a.command == "export":
            src, out = _resolve_src_out(a)
            res = export_to_harbor(src, out, task_name=a.task_name)
        elif a.command == "validate":
            src_s = a.src or a.pos_src
            if not src_s:
                raise ValueError("source Harbor directory is required")
            res = validate_harbor_dir(Path(src_s))
        else:
            return 2
    except Exception as e:  # noqa: BLE001
        err = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        print(json.dumps(err, indent=2))
        return 1

    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
