"""Shared pure-stdlib test utilities for the nn-training harness test suite (Python 3.8+)."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

KIT = Path(__file__).resolve().parents[1]
PY = sys.executable
SCRIPTS = KIT / ".claude" / "skills" / "nn-training" / "scripts"
SRC = KIT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class Suite:
    """Lightweight stdlib test collector with stable check IDs."""

    def __init__(self, name: str):
        self.name = name
        self.passed = 0
        self.failed: List[str] = []
        self.records: List[Dict[str, Any]] = []

    def check(self, cond: Any, msg: str, check_id: Optional[str] = None) -> bool:
        cid = check_id or f"{self.name}.{len(self.records) + 1:03d}"
        ok = bool(cond)
        self.records.append({"id": cid, "ok": ok, "msg": msg})
        if ok:
            self.passed += 1
            print(f"PASS [{cid}] {msg}")
        else:
            self.failed.append(f"[{cid}] {msg}")
            print(f"FAIL [{cid}] {msg}")
        return ok

    def summary(self) -> int:
        print(f"\nRESULT ({self.name}): " + ("ALL PASS" if not self.failed else f"{len(self.failed)} FAILURES")
              + f" ({self.passed} passed, {len(self.failed)} failed)")
        for f in self.failed:
            print("  -", f)
        return 1 if self.failed else 0


def sh(cmd: List[str], cwd: Path, env: Optional[Dict[str, str]] = None,
       inp: Optional[str] = None, timeout: float = 60.0) -> subprocess.CompletedProcess:
    e = os.environ.copy()
    e.pop("CLAUDE_PROJECT_DIR", None)
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=str(cwd), env=e, input=inp, capture_output=True, text=True, timeout=timeout)


def expctl(proj: Path, *args: str, env: Optional[Dict[str, str]] = None,
           timeout: float = 60.0) -> subprocess.CompletedProcess:
    return sh([PY, str(proj / ".claude/skills/nn-training/scripts/expctl.py"), *args], cwd=proj, env=env, timeout=timeout)


def jout(r: subprocess.CompletedProcess) -> Any:
    try:
        return json.loads(r.stdout)
    except ValueError:
        print("STDOUT:", r.stdout[-2000:], "\nSTDERR:", r.stderr[-2000:])
        raise


def wait_for(fn: Callable[[], Any], timeout: float = 20.0, every: float = 0.15) -> Any:
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def hard_kill(pid: int, tree: bool = False) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else []), capture_output=True)
    elif tree:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            os.kill(pid, signal.SIGKILL)
    else:
        os.kill(pid, signal.SIGKILL)


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr}")
    return r.stdout.strip()


@contextlib.contextmanager
def temp_project(prefix: str = "nnkit-", install_kit: bool = True,
                 extra_install: Optional[List[str]] = None) -> Iterator[Path]:
    """Create an isolated temporary git repository with the harness installed, always cleaned up."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    proj = tmp / "proj"
    proj.mkdir()
    try:
        git(proj, "init", "-q")
        git(proj, "config", "user.name", "test")
        git(proj, "config", "user.email", "test@localhost")
        (proj / "train.py").write_text("print('train')\n", encoding="utf-8")
        (proj / "eval").mkdir()
        (proj / "eval/evaluate.py").write_text("print(0.5)\n", encoding="utf-8")
        (proj / "data/test").mkdir(parents=True)
        (proj / "data/test/labels.csv").write_text("id,y\n1,0\n2,1\n", encoding="utf-8")
        git(proj, "add", "-A")
        git(proj, "commit", "-q", "-m", "init")
        if install_kit:
            cmd = [PY, str(KIT / "install.py"), "--target", str(proj), "--python-cmd", PY] + list(extra_install or [])
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"install.py failed: {r.stderr}\n{r.stdout}")
        yield proj
    finally:
        # Stop any live runs before removing directory
        try:
            if (proj / ".claude/skills/nn-training/scripts/expctl.py").is_file():
                r = expctl(proj, "status", "--no-gpu", timeout=20)
                if r.returncode == 0 and r.stdout.strip():
                    for a in json.loads(r.stdout).get("active") or []:
                        expctl(proj, "stop", a["run_id"], "--kill-after", "0s", "--wait", "10s", timeout=20)
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(tmp, ignore_errors=True)
