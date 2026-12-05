#!/usr/bin/env python3
"""nnremote - run an expctl run on a remote or rented GPU machine (stdlib only; optional, off until configured).

A remote run has an ordinary run directory under <runs_dir>/ on this machine, kept in step with the remote one
by a small local controller process. So `expctl status`, `watch`, `curve` and `stop` work on it unchanged, and an
interrupted run is continued from the checkpoints its local directory holds.

    nnremote.py launch --name NAME --on TARGET [--hours H] [--retries K] [--seed S] [--note TEXT] [--tag k=v] -- CMD ...
    nnremote.py resume RUN [--on TARGET] [--hours H] [--retries K]
    nnremote.py attach RUN     restart the controller of a run whose controller died (starts nothing remote)
    nnremote.py status         the spending cap, what is committed against it, and the open remote runs

Targets, the spending cap, and the names of the environment variables and git-ignored files a remote run receives
come from the "remote" section of .claude/nn-training.json, which an agent cannot edit without approval. Nothing
paid starts without a cap that covers it. Read references/remote.md before the first use.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import expctl  # noqa: E402

KIT_REL = ".claude/skills/nn-training/scripts"
HF_PRICES = "https://huggingface.co/api/jobs/hardware"
# What a launch packed for the remote side, with its SHA-256 in the manifest. It lies in the mirror until the run has
# ended: the controller sends this file and nothing else, and an automatic resume sends it again.
BUNDLE = ".nnremote-bundle.tar.gz"
# the mirror's own records: never taken from a remote machine
LOCAL_ONLY = ("manifest.json", "pid.json", "stop.json", "exit.json", "supervisor.log", BUNDLE)
# how the files of the remote run directory are named in the mirror (None: not mirrored)
RENAME = {"manifest.json": "remote-manifest.json", "exit.json": "remote-exit.json", "pid.json": None,
          "stop.json": None, "supervisor.log": None}
STATE = ".remote-state.json"
SUMS = "remote-files.json"  # in a result store: the SHA-256 of every file the job has copied there
ENDED = ("COMPLETED", "CANCELED", "CANCELLED", "ERROR", "DELETED", "FAILED", "TIMEOUT")
GONE = "the remote job ended without an exit record (preempted or cancelled from outside)"
USED_UP = "the reserved hours were used up"
# The first command sent to an ssh-type target has no file to run yet: python reads its code from the first
# line of stdin. No quote characters, so it survives the quoting of any transport.
BOOT = "import sys;exec(sys.stdin.buffer.readline())"
UNTAR = (b'import os,tarfile;d=sys.argv[1];os.makedirs(d,exist_ok=True);'
         b'tarfile.open(fileobj=sys.stdin.buffer,mode="r|gz").extractall('
         b'd,**({"filter":"data"} if hasattr(tarfile,"data_filter") else {}))\n')
NOWIN = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW
DETACH = expctl.DETACH  # for a run's controller and the run on an ssh target (until 3 December 2026 with no console)


class Refuse(Exception):
    """Why nothing was started."""


class Transport(Exception):
    """A command on or about the remote side failed."""


class Unreachable(Exception):
    """The remote side stopped answering: its state is unknown, so nothing is torn down or settled."""


PULL_ERRORS = (Transport, subprocess.TimeoutExpired, OSError, ValueError, tarfile.TarError)


def quiet(fn, *args):
    try:
        return fn(*args)
    except PULL_ERRORS:
        return None


def own_grace(req):
    """The seconds that a stop's own --kill-after names in its request (what a stop.json holds), or None."""
    v = req.get("kill_after_s") if isinstance(req, dict) else None
    return float(v) if expctl.finite(v) else None


def settings(cfg):
    r = cfg.get("remote")
    r = r if isinstance(r, dict) else {}

    def num(key, default):
        return float(r[key]) if expctl.is_num(r.get(key)) else default
    return {"cap_usd": r.get("cap_usd"), "env": [str(n) for n in r.get("env") or []],
            "files": [str(n) for n in r.get("files") or []],
            "targets": r.get("targets") if isinstance(r.get("targets"), dict) else {},
            "max_bundle_mb": num("max_bundle_mb", 500.0), "poll_s": num("poll_s", 30.0),
            "unreachable_s": num("unreachable_s", 600.0), "price_url": r.get("price_url") or HF_PRICES}


# ---------------------------------------------------------------- money: the cap and the ledger

REMOTE_SHARED = "nn-training-remote-ledger.jsonl"  # in git's common folder so linked worktrees share one cap


def legacy_ledger_path(root):
    return Path(root) / ".claude" / "state" / "remote-ledger.jsonl"


def ledger_path(root):
    """Shared spending ledger: lives in git's common dir when inside a git repo so linked worktrees enforce one cap
    (matching final-eval receipts), else in .claude/state/remote-ledger.jsonl."""
    r = Path(root)
    common = (expctl.run_git(r, "rev-parse", "--git-common-dir", text=True) or "").strip() if r.is_dir() else ""
    if common:
        return (r / common / REMOTE_SHARED).resolve()
    return legacy_ledger_path(r)


def ledger(root):
    rows = []
    try:
        data = ledger_path(root).read_bytes()
    except FileNotFoundError:
        return rows
    lines = data.splitlines()
    for i, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        # an amount that is no number, or below zero, would switch the cap off or widen it for every later launch
        if not (isinstance(row, dict) and expctl.finite(row.get("usd")) and row["usd"] >= 0 and row.get("run")):
            # which line, and what to do about it (until 3 December 2026 neither was said). A last line without its
            # end is a write that was cut off (a full disk, a machine that went down). It is not taken out here as
            # the loop's ledger does: it may be the reservation of a run that was started, and the cap counts that
            cut = i == len(lines) and not data.endswith(b"\n")
            raise Refuse(f"{expctl.rel_to(root, ledger_path(root))} has a line that is not a ledger row: line {i} of "
                         f"{len(lines)}" + (", which has no line end (a write that was cut off)" if cut else "")
                         + "; nothing paid starts until the user has repaired it. To repair it: see at the provider, "
                           "and in the run's folder where the line names a run, whether that run was started and what "
                           "it cost, then write the line whole (\"event\", \"run\", \"usd\") or take it out; the "
                           "other lines stay as they are.")
        rows.append(row)
    return rows


def committed(rows):
    """Dollars committed against the cap: what ended runs were charged (first settle row wins so settlement replay
    is idempotent), and the whole reservation of every run that has not been settled yet."""
    per, settled = {}, set()
    for r in rows:
        run_id = r["run"]
        if r.get("event") == "settle":
            if run_id not in settled:
                per[run_id] = r["usd"]
                settled.add(run_id)
        elif run_id not in settled:
            per.setdefault(run_id, r["usd"])
    return sum(per.values())


@contextlib.contextmanager
def booking(root):
    """The ledger under its fail-closed lock (expctl.locked); gives a function that appends a row. Launches and
    controllers book at the same moment across worktrees. Fails closed on lock timeout so a spending cap cannot be
    bypassed by contention."""
    p, legacy = ledger_path(root), legacy_ledger_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock_cm = expctl.locked(p, wait=15.0, fail_closed=True)
        with lock_cm as f:
            if p != legacy and legacy.is_file() and f.seek(0, 2) == 0:
                old = legacy.read_bytes()
                if old:
                    f.write(old if old.endswith(b"\n") else old + b"\n")
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass

            def put(**row):
                # A last line without its line end gets it first, so the new row stands on a line of its own (since
                # 3 December 2026). Until then it stood on that line. A whole row that only lacked its end, which ledger()
                # takes, became a line of two rows, which is no row: from then on nothing paid started. And a row that
                # settles a run, written behind a line that was cut off, was lost in that line
                end, gap = f.seek(0, 2), b""
                if end:
                    f.seek(end - 1)
                    gap = b"" if f.read(1) == b"\n" else b"\n"
                f.seek(0, 2)
                f.write(gap + (json.dumps({"ts": round(time.time(), 1), **row}) + "\n").encode("utf-8"))
                f.flush()
                try:  # on the disk before the paid start that the row reserves for (since 3 December 2026)
                    os.fsync(f.fileno())
                except OSError:  # a file system without it
                    pass
            yield put
    except (TimeoutError, OSError) as e:
        raise Refuse(f"could not lock spending ledger {expctl.rel_to(root, p)} ({type(e).__name__}: {e}); "
                     f"nothing paid starts without exclusive lock") from e


def book(root, **row):
    """Append a row to the ledger."""
    with booking(root) as put:
        put(**row)


def settle_run(root, run_id, usd, **extra):
    """Idempotent settlement: charges `run_id` once even if settlement is replayed after a retry or reconnect."""
    with booking(root) as put:
        rows = ledger(root)
        if any(r.get("event") == "settle" and r.get("run") == run_id for r in rows):
            return False
        extra.setdefault("actual_billed_usd", usd)
        extra.setdefault("included_subscription_usage", False)
        put(event="settle", run=run_id, usd=usd, **extra)
        return True


def _parse_gpu_spec_count(spec):
    """Parse GPU count from a Slurm gres or gpus_per_node spec (e.g. 'gpu:h100:8', 'gpu:2', '4', 'h100:4')."""
    if spec is None:
        return None
    if isinstance(spec, int) and not isinstance(spec, bool):
        return max(1, spec)
    s = str(spec).strip()
    if not s:
        return None
    if s.isdigit():
        return max(1, int(s))
    for item in s.split(","):
        tok = item.strip()
        parts = [p.strip() for p in tok.split(":") if p.strip()]
        if not parts:
            continue
        if parts[0].lower() == "gpu":
            if parts[-1].isdigit():
                return max(1, int(parts[-1]))
            return 1
        if len(parts) >= 2 and parts[-1].isdigit():
            return max(1, int(parts[-1]))
    return None


def _slurm_gpu_count(tgt):
    """Total GPUs allocated by a Slurm target (`nodes * gpus_per_node` or `nodes * gres` count, min 1)."""
    nodes_raw = tgt.get("nodes")
    nodes = int(nodes_raw) if (expctl.is_num(nodes_raw) and int(nodes_raw) >= 1) else 1
    per_node = _parse_gpu_spec_count(tgt.get("gpus_per_node"))
    if per_node is None:
        per_node = _parse_gpu_spec_count(tgt.get("gres"))
    if per_node is None:
        per_node = 1
    return max(1, nodes * per_node)


def hourly_rate(target, tgt, st):
    """Dollars per hour to reserve: for a rented target the higher of the configured and the listed price."""
    if tgt["type"] == "slurm":
        raw_gpu = tgt.get("usd_per_gpu_hour")
        if raw_gpu is not None:
            if not expctl.is_num(raw_gpu):
                raise Refuse(f'target "{target}" has non-numeric usd_per_gpu_hour ({raw_gpu!r})')
            val = float(raw_gpu)
            if expctl.finite(val) and val < 0:
                raise Refuse(f'target "{target}" has negative usd_per_gpu_hour ({val})')
            return round(val * _slurm_gpu_count(tgt), 6), None
        raw_hr = tgt.get("usd_per_hour")
        if raw_hr is None:
            return 0.0, None
        if not expctl.is_num(raw_hr):
            raise Refuse(f'target "{target}" has non-numeric usd_per_hour ({raw_hr!r})')
        val = float(raw_hr)
        if expctl.finite(val) and val < 0:
            raise Refuse(f'target "{target}" has negative usd_per_hour ({val})')
        return val, None
    conf = tgt.get("usd_per_hour")
    conf = float(conf) if expctl.is_num(conf) else None
    if tgt["type"] != "hfjobs":
        return conf or 0.0, None
    listed, note = None, None
    try:
        price_url = str(st["price_url"])
        parsed = urllib.parse.urlparse(price_url)
        if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
            with open(Path(urllib.request.url2pathname(parsed.path)), "rb") as f:
                rows = json.load(f)
        elif parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")):
            with urllib.request.urlopen(price_url, timeout=15) as f:  # noqa: S310
                rows = json.load(f)
        else:
            raise ValueError(f"unsupported price_url scheme: {parsed.scheme!r}")
        for h in rows:
            if isinstance(h, dict) and h.get("name") == tgt.get("flavor") and expctl.is_num(h.get("unitCostMicroUSD")):
                listed = h["unitCostMicroUSD"] * 60 / 1e6  # the list gives micro-dollars per minute
    except (OSError, ValueError) as e:
        note = f"the provider's price list could not be read ({type(e).__name__}); the configured price was used"
    rate = max(conf or 0.0, listed or 0.0)
    if rate <= 0:
        raise Refuse(f'no price is known for target "{target}" (flavor {tgt.get("flavor")}): set its usd_per_hour')
    return rate, note


def reserve(root, st, run_id, target, rate, hours):
    """Book hours x rate against the cap before anything paid starts, or refuse. Every amount has to be a finite
    number: with a NaN among them no comparison with the cap is ever true, and a NaN in the ledger would switch
    the cap off for every later launch (until 15 November 2026 `--hours nan` did that)."""
    if not expctl.finite(rate):
        raise Refuse(f'the price of target "{target}" is not a finite number ({rate}): set its usd_per_hour')
    if rate <= 0:
        return 0.0
    if not (expctl.finite(hours) and hours > 0):
        raise Refuse("a paid target needs --hours: hours x price is reserved against the cap, and the job is "
                     "ended when the hours are used up")
    cap = st["cap_usd"]
    if not (expctl.finite(cap) and cap > 0):
        raise Refuse(f'no spending cap is set: nothing paid starts until the user has put "cap_usd" into the '
                     f'"remote" section of {expctl.CONFIG_REL}')
    usd = round(hours * rate, 4)

    def room():
        before = committed(ledger(root))
        if before + usd > cap + 1e-9:
            raise Refuse(f"the cap does not cover this run: ${usd:.4g} to reserve ({hours:g} h x ${rate:.4g}/h), "
                         f"${before:.4g} already committed, cap ${cap:.4g}")

    room()  # first without the lock, which creates the file: a refusal here leaves no ledger behind
    res_id = secrets.token_hex(8)
    with booking(root) as put:  # launches at the same moment take turns from this read to the write
        room()
        put(event="reserve", reservation_id=res_id, run=run_id, target=target, usd=usd,
            estimated_gpu_usd=usd, included_subscription_usage=False, hours=hours, rate=rate)
    # Where no lock was to be had (expctl.locked) another launch may still have reserved at the same moment. Then
    # the ledger's order decides: the launch whose row came first keeps its reservation, the later one gives way.
    # (Until 14 November 2026 both gave way. Until 15 November nothing was held from the read to the write: of
    # three launches at once, one that fitted beside the first was refused, and a launch whose own row was
    # missing from the ledger went on.)
    rows = ledger(root)
    mine = max((i for i, r in enumerate(rows) if r.get("event") == "reserve" and r.get("run") == run_id), default=None)
    if mine is None or committed(rows[:mine + 1]) > cap + 1e-9:
        raced = mine is not None
        settle_run(root, run_id, 0.0,
                   why="lost the race for the rest of the cap" if raced else "the reservation did not reach the ledger")
        raise Refuse("another launch reserved the rest of the cap at the same moment" if raced else
                     f"this launch's reservation did not reach {expctl.rel_to(root, ledger_path(root))}; nothing "
                     f"paid starts without it")
    return usd


# ---------------------------------------------------------------- what travels

# File names that usually hold credentials. Such a file travels only when remote.files names it, even when git
# tracks it or has not been told to ignore it.
SECRETISH = expctl.SECRETISH
places = expctl.places  # a file's own name and that of its real place: a link must not carry sealed data or a credential along


def held_back(root, cfg):
    """Source files that bundle() leaves at home because of their name, or of the name of what they link to."""
    return sorted(f for f in expctl.source_files(root, cfg)[0] if any(SECRETISH.search(n) for n in places(root, root / f, f)))


def bundle(root, cfg, st):
    """{relative path: file or bytes} of what a launch packs for a remote run: the experiment's source as git sees
    it, the kit's scripts and config and the paths named in remote.files.
    Never: sealed paths, other git-ignored files (.env among them), the rest of .claude/, and files whose name
    says credentials (SECRETISH) unless remote.files names them."""
    sealed = cfg.get("sealed_paths") or []
    files, links = expctl.source_files(root, cfg)[0], expctl.sealed_links(root, sealed)
    out = {f: root / f for f in files if (root / f).is_file() and not any(
        expctl.path_matches(n, sealed) or SECRETISH.search(n) for n in places(root, root / f, f, links))}
    for p in sorted((root / KIT_REL).glob("*.py")):
        out[f"{KIT_REL}/{p.name}"] = p
    raw = expctl.read_json(root / expctl.CONFIG_REL)
    raw = {k: v for k, v in (raw if isinstance(raw, dict) else {}).items() if k != "remote"}
    out[expctl.CONFIG_REL] = json.dumps(raw, indent=1).encode()
    for name in st["files"]:
        out.update(below(root, cfg, name))
    return out


def below(root, cfg, name, run=False):
    """{relative path: file} of a path that remote.files names or, with run, of the earlier run's directory that a
    resume sends along."""
    sealed = cfg.get("sealed_paths") or []
    top, out, links = Path(os.path.normpath(root / name)), {}, expctl.sealed_links(root, sealed)
    try:
        rel0 = top.relative_to(root).as_posix()
    except ValueError as e:
        raise Refuse(f'"{name}" is outside the project, so it cannot be sent to a remote machine') from e
    if not top.exists():
        raise Refuse(f'remote.files names "{name}", which does not exist')
    for q in ([top] if top.is_file() else sorted(x for x in top.rglob("*") if x.is_file())):
        rel = rel0 if q == top else f"{rel0}/{q.relative_to(top).as_posix()}"
        if any(expctl.path_matches(n, sealed) for n in places(root, q, rel, links)):
            raise Refuse(f"{rel} is sealed, or a link that leads into a sealed path, and is never sent to a remote "
                         f"machine; name narrower paths in remote.files")
        if not (run and q.relative_to(top).parts[0] in ("src", "stdout.log", "pid.json", "supervisor.log", BUNDLE)):
            out[rel] = q
    return out


def fits(st, *members):
    """Refuse when what is to be sent is more than remote.max_bundle_mb."""
    size = sum(len(v) if isinstance(v, bytes) else v.stat().st_size for m in members for v in m.values())
    if size > st["max_bundle_mb"] * 1e6:
        raise Refuse(f"the files to send are {size / 1e6:.0f} MB, more than remote.max_bundle_mb "
                     f"({st['max_bundle_mb']:g}); send less, or raise the limit")


def write_tar(members, fileobj):
    with tarfile.open(fileobj=fileobj, mode="w|gz", dereference=True) as tar:
        for rel, src in sorted(members.items()):
            if isinstance(src, bytes):
                info = tarfile.TarInfo(rel)
                info.size, info.mtime, info.mode = len(src), time.time(), 0o644
                tar.addfile(info, io.BytesIO(src))
            else:
                tar.add(str(src), arcname=rel, recursive=False)


def _safe_extract_tar(arc, dest):
    """Extract a gzipped tar bundle into dest after rejecting traversal, symlinks, hardlinks, and special files."""
    dest_root = Path(dest).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(arc, "r:gz") as tar:
        safe_members = []
        for m in tar.getmembers():
            if m.issym() or m.islnk() or m.isdev() or m.isfifo() or not (m.isfile() or m.isdir()):
                raise tarfile.TarError(f"refusing unsafe tar member type: {m.name!r}")
            raw_name = m.name
            if "\x00" in raw_name or "\\" in raw_name or ":" in raw_name or raw_name.startswith("/"):
                raise tarfile.TarError(f"refusing unsafe tar member path: {raw_name!r}")
            norm = raw_name.rstrip("/")
            if norm.startswith("./"):
                norm = norm[2:]
            if not norm or norm == ".":
                if m.isdir():
                    continue
                raise tarfile.TarError(f"refusing invalid tar member name: {raw_name!r}")
            parts = norm.split("/")
            if any(p in ("", ".", "..") for p in parts):
                raise tarfile.TarError(f"refusing traversal tar member path: {raw_name!r}")
            target = (dest_root / Path(*parts)).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError as e:
                raise tarfile.TarError(f"refusing escaping tar member path: {raw_name!r}") from e
            if not hasattr(tarfile, "data_filter"):
                m.mode &= 0o777
            safe_members.append(m)
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(dest_root, members=safe_members, **kw)  # noqa: S202


def digest(src, dst=os.devnull):
    """SHA-256 of a file's content. With dst the same bytes are written there: one read for the copy and its
    checksum, so the checksum is of what was copied even if the file changes meanwhile."""
    h = hashlib.sha256()
    with open(src, "rb") as i, open(dst, "wb") as o:
        for block in iter(lambda: i.read(1 << 20), b""):
            h.update(block)
            o.write(block)
    return h.hexdigest()


def safe(name):
    """A file name from the remote side that the mirror may take: inside it, and not one of its own records."""
    parts = name.split("/")
    return "\\" not in name and ":" not in name and not any(p in ("", ".", "..") for p in parts) \
        and parts[0] not in LOCAL_ONLY


def extract(fileobj, dest):
    """Unpack what a remote machine sent into the mirror: regular files only, inside dest, and never over the
    mirror's own records. Returns the remote state the stream carried."""
    state = {}
    with tarfile.open(fileobj=fileobj, mode="r|*") as tar:
        for m in tar:
            if not m.isfile() or not safe(m.name):
                continue
            f = tar.extractfile(m)
            if m.name == STATE:
                state = json.load(f)
                continue
            target = dest.joinpath(*m.name.split("/"))
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(target.name + ".part")
                with open(part, "wb") as o:
                    shutil.copyfileobj(f, o)
                os.replace(part, target)
            except OSError:
                pass  # a name this filesystem cannot hold: complete() then keeps the remote copy from being removed
    return state if isinstance(state, dict) else {}


def complete(d, state):
    """True when every file the remote side listed is in the mirror: with the listed size, and with the listed
    content where a checksum came with it (the last pull). Sizes and dates alone would pass a checkpoint that was
    rewritten with the same size while a clock was set back."""
    for key, same in (("files", lambda p, size: p.stat().st_size == size), ("sums", lambda p, sha: digest(p) == sha)):
        for name, want in (state.get(key) or {}).items():
            p = d.joinpath(*name.split("/"))
            # a name that extract() would not take is not in the mirror, whatever lies at the place it points to
            if name.split("/")[0] not in LOCAL_ONLY and not (safe(name) and p.is_file() and same(p, want)):
                return False
    return True


def run_args(man):
    """Arguments of the remote-side `_run` for this run. The command travels hex-encoded, so no transport has to
    quote it."""
    rem = man["remote"]
    a = ["--id", man["run_id"], "--name", expctl.slug(man.get("name") or "run"),
         "--cmd", json.dumps(man["cmd"]).encode().hex()]
    if man.get("seed") is not None:
        a += ["--seed", str(man["seed"])]
    if rem.get("hours"):
        total = rem["hours"] * 3600
        a += ["--budget-s", str(max(1, int(total - min(300, total * 0.1))))]  # the run saves before the hours end
    if man.get("resume_of"):
        a += ["--resume-from", man["resume_of"]]
    sh = (man.get("snapshot") or {}).get("source_hash")
    return a + (["--source-hash", sh] if sh else [])


# ---------------------------------------------------------------- targets (one class per type)

class Ssh:
    """A machine reached through a command that runs one command line on it: `ssh HOST`, or anything of that
    shape (`wsl.exe -d Ubuntu -- bash -lc`). Also the route to a rented VM and to a Slurm login node."""

    def __init__(self, st, d, man):
        tgt = st["targets"][man["remote"]["target"]]
        self.d, self.man, self.id = d, man, man["run_id"]
        self.exec, self.py = [str(x) for x in tgt["exec"]], str(tgt.get("python") or "python3")
        self.work = f'{str(tgt.get("dir") or "nnremote").rstrip("/")}/{self.id}'
        self.tool = f"{self.work}/{KIT_REL}/"
        self.newer = 0.0
        self.where = f"{self.work} on target {man['remote']['target']}"

    def call(self, argv, stdin=None, data=None, out=None, timeout=3600):
        kw = {"input": data} if data is not None else {"stdin": stdin or subprocess.DEVNULL}
        r = subprocess.run(self.exec + [shlex.join(argv)], stdout=out or subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, **kw, **NOWIN)
        if r.returncode != 0:
            raise Transport(f"remote command failed (exit {r.returncode}): "
                            f"{r.stderr.decode('utf-8', 'replace').strip()[-300:]}")
        return r.stdout

    def start(self, arc, extra, args, env):
        def send(fill):
            with tempfile.TemporaryFile() as f:
                f.write(UNTAR)
                fill(f)
                f.seek(0)
                self.call([self.py, "-c", BOOT, self.work], stdin=f)
        with open(arc, "rb") as a:
            send(lambda f: shutil.copyfileobj(a, f))
        if extra:  # a resume: the earlier run's directory, as the mirror holds it
            send(lambda f: write_tar(extra, f))
        # the named variables go through stdin: never on a command line, never into a file
        out = self.call([self.py, self.tool + "nnremote.py", "_start", "--work", self.work, *args],
                        data=json.dumps(env).encode())
        return {"pid": json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])["pid"]}

    def pull(self, last=False):
        with tempfile.TemporaryFile() as f:
            self.call([self.py, self.tool + "nnremote.py", "_pack", "--work", self.work, "--id", self.id,
                       "--newer", f"{self.newer:.3f}"] + (["--sums"] if last else []), out=f)
            f.seek(0)
            state = extract(f, self.d)
        if expctl.is_num(state.get("now")):
            self.newer = state["now"] - 5  # overlap: a file written while the pack ran is sent again
        return state

    def again(self, state):
        self.newer = 0.0  # a file changed without a newer date (copied with its old one, clock set back): take all
        return self.pull(last=True)

    def stop(self, grace=None, kill=False):
        # grace: the stop's own --kill-after, for the run's supervisor on the target (was until 2 December 2026: not
        # passed on, and that supervisor waited its configuration's kill_after_s, whatever the stop named)
        own = "1s" if kill else None if grace is None else f"{max(0.0, grace):.3f}s"
        # Two minutes for the call: where the supervisor on the target is gone, that stop waits the seconds itself
        # before it comes back, and this controller would fetch nothing and take no later stop for as long
        self.call([self.py, self.tool + "expctl.py", "--root", self.work, "stop", self.id]
                  + (["--kill-after", own] if own else []), timeout=120)

    def kill(self):
        self.stop(kill=True)

    def teardown(self, state):
        self.call([self.py, "-c", BOOT, self.work], data=b"import shutil;shutil.rmtree(sys.argv[1])\n")
        return f"removed {self.work} on the remote machine"


class HfJobs:
    """Hugging Face Jobs through the `hf` CLI: a rented GPU job with a provider-side time limit. Code, results and
    the stop request travel through one prefix of a storage bucket the user owns."""

    def __init__(self, st, d, man):
        self.tgt = st["targets"][man["remote"]["target"]]
        self.d, self.man, self.id = d, man, man["run_id"]
        self.hf = [str(x) for x in self.tgt.get("hf") or ["hf"]]
        self.bucket = str(self.tgt["bucket"]).strip("/")
        self.prefix = f"{self.bucket}/{self.id}"
        self.where = f"hf://buckets/{self.prefix}"

    def call(self, *args, timeout=3600):
        r = subprocess.run(self.hf + list(args), stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                           errors="replace", timeout=timeout, **NOWIN)
        if r.returncode != 0:
            raise Transport(f"hf {' '.join(args[:2])} failed (exit {r.returncode}): "
                            f"{(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def start(self, arc, extra, args, env):
        stage = Path(tempfile.mkdtemp(prefix="nnremote-"))
        try:
            _safe_extract_tar(arc, stage / "code")  # the kit's own archive, checked against the manifest's hash
            for rel, src in extra.items():
                dest = stage / "code" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
            (stage / "out").mkdir()
            (stage / "out" / "remote-started.json").write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
            (stage / "out" / SUMS).write_text("{}", encoding="utf-8")  # there from the start: the last pull reads it
            self.call("buckets", "sync", str(stage), f"hf://buckets/{self.prefix}")
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        mount, py = f"/nnout/{self.id}", str(self.tgt.get("python") or "python")
        cmd = ["jobs", "run", "-d", "--flavor", str(self.tgt["flavor"]),
               "--timeout", f'{max(1, math.ceil(self.man["remote"]["hours"] * 60))}m',  # the provider ends the job
               "-l", f"kit_run={self.id}", "-v", f"hf://buckets/{self.bucket}:/nnout"]
        for name in env:  # -s NAME: the CLI reads the value from this process's environment
            cmd += ["-s", name]
        cmd += [str(self.tgt["image"]), py, f"{mount}/code/{KIT_REL}/nnremote.py", "_run", "--src", f"{mount}/code",
                "--work", "/work", "--out", f"{mount}/out", "--every", str(self.tgt.get("copy_every_s") or 30), *args]
        self.unsure = True  # from here on a job may exist even if its id never reaches us
        try:
            out = self.call(*cmd)
        except Transport:
            self.unsure = False  # the CLI reported a failure: nothing was started
            raise
        ids = re.findall(r"\b[0-9a-f]{24}\b", out) or out.split()
        if not ids:
            raise Transport(f"hf jobs run printed no job id; look for a job labelled kit_run={self.id}")
        self.unsure = False
        return {"job": ids[-1]}

    def pull(self, last=False):
        skip = sum((["--exclude", n] for n in LOCAL_ONLY + ("*.part", SUMS)), [])
        self.call("buckets", "sync", f"hf://buckets/{self.prefix}/out", str(self.d), *skip)
        m = re.search(r'"stage"\s*:\s*"(\w+)"', self.call("jobs", "inspect", self.man["remote"]["handle"]["job"]))
        stage = m.group(1).upper() if m else "UNKNOWN"
        state = {"alive": stage not in ENDED, "stage": stage}
        if last:  # the sync passes over a file of the same size that is not newer by its date: compare content
            self.call("buckets", "cp", f"hf://buckets/{self.prefix}/out/{SUMS}", str(self.d / SUMS))
            state["sums"] = json.loads((self.d / SUMS).read_text(encoding="utf-8"))
            if not isinstance(state["sums"], dict):
                raise ValueError(f"{SUMS} from the result store is not a JSON object")
        return state

    def again(self, state):
        """Fetch by itself every listed file that the mirror lacks or holds with other content. A job without an
        exit record was cut off, perhaps between a copy and its entry in the list: there the fetched copy counts."""
        cut = not (self.d / "remote-exit.json").exists()
        for name, sha in list(state["sums"].items()):
            p = self.d.joinpath(*name.split("/"))
            if safe(name) and not (p.is_file() and digest(p) == sha):
                p.parent.mkdir(parents=True, exist_ok=True)
                part = p.with_name(p.name + ".part")  # a download that breaks off leaves the older copy whole
                self.call("buckets", "cp", f"hf://buckets/{self.prefix}/out/{name}", str(part))
                os.replace(part, p)
                if cut:
                    state["sums"][name] = digest(p)
        return state

    # Two minutes for a stop's and a kill's call, as for the ssh type's (was until 2 December 2026: an hour, in which
    # this controller would fetch nothing, watch no reserved time and kill nothing while one call hung)
    def stop(self, grace=None):  # the request file that is copied holds the stop's own --kill-after
        self.call("buckets", "cp", str(self.d / "stop.json"), f"hf://buckets/{self.prefix}/ctl/stop.json", timeout=120)

    def kill(self):
        self.call("jobs", "cancel", self.man["remote"]["handle"]["job"], timeout=120)

    def teardown(self, state):
        self.call("buckets", "rm", f"{self.prefix}/", "--recursive", "-y")
        return f"removed hf://buckets/{self.prefix}/"


SLURM_ACTIVE = frozenset({
    "PENDING", "PD", "RUNNING", "R", "CONFIGURING", "CF", "COMPLETING", "CG",
    "SUSPENDED", "S", "STAGE_OUT", "SO", "RESIZING", "RS", "REQUEUED", "RQ", "SIGNALING", "SI",
})
SLURM_ENDED = frozenset({
    "COMPLETED", "CD", "FAILED", "F", "CANCELLED", "CANCELED", "CA", "TIMEOUT", "TO",
    "PREEMPTED", "PR", "NODE_FAIL", "NF", "OUT_OF_MEMORY", "OOM", "DEADLINE", "DL", "BOOT_FAIL", "BF",
})


def _slurm_exe(spec, default, use_ssh=False):
    if spec is None:
        return [default]
    if isinstance(spec, (list, tuple)) and spec:
        return [str(x) for x in spec]
    if isinstance(spec, str) and spec.strip():
        if not use_ssh and spec.lower().endswith(".py"):
            return [sys.executable, spec]
        return [spec]
    raise Refuse(f"invalid Slurm executable setting for {default}: {spec!r}")


def _format_slurm_time(hours):
    """Format hours as Slurm HH:MM:SS (minimum 00:01:00 for any positive limit; default 01:00:00)."""
    if hours is None:
        return "01:00:00"
    total_s = max(60, int(math.ceil(float(hours) * 3600.0)))
    h, rem_s = divmod(total_s, 3600)
    m, s = divmod(rem_s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _norm_slurm_state(raw):
    tok = str(raw or "").strip().upper().split()
    return tok[0].rstrip("+") if tok else "UNKNOWN"


def _check_slurm_field(field_name, value):
    if value is None:
        return None
    s = str(value)
    if "\n" in s or "\r" in s or "\x00" in s:
        raise Refuse(f'Slurm field "{field_name}" must not contain newlines or NUL bytes')
    return s


def _validate_slurm_target(target, tgt):
    for key in ("partition", "work", "gres", "gpus_per_node", "account", "qos", "mem", "time", "python", "job_name"):
        if tgt.get(key) is not None:
            _check_slurm_field(key, tgt.get(key))
    for ikey in ("chain_segments", "nodes", "ntasks_per_node", "cpus_per_task"):
        iv = tgt.get(ikey)
        if iv is not None and (not expctl.is_num(iv) or int(iv) < 1):
            raise Refuse(f'target "{target}" has invalid {ikey} ({iv!r})')
    setup_cmds = tgt.get("setup_cmds")
    if setup_cmds is not None:
        if not isinstance(setup_cmds, list) or not all(isinstance(c, str) for c in setup_cmds):
            raise Refuse(f'target "{target}" setup_cmds must be a list of shell command strings')
        for idx, cmd_ln in enumerate(setup_cmds):
            _check_slurm_field(f"setup_cmds[{idx}]", cmd_ln)


def _sbatch_dq(val):
    s = str(val).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{s}"'


def _sbatch_quote_opt(opt):
    """Safely quote an `#SBATCH --key=val` value if it contains whitespace, `#`, or shell metacharacters."""
    if "=" in opt:
        k, v = opt.split("=", 1)
        if any(c in v for c in (" ", "\t", '"', "'", "\\", "$", "`", "#")):
            return f"{k}={_sbatch_dq(v)}"
    return opt


def _is_clean_chain_exit(rex):
    return (isinstance(rex, dict) and rex.get("returncode") == 0
            and rex.get("stopped_for") not in ("deadline", "timeout"))


class Slurm:
    """No-daemon Slurm HPC driver (`sbatch`, `squeue`, `scancel`, `sacct`).

    Stages the run bundle into `<work>/<run_id>`, generates deterministic `sbatch` scripts with
    `--parsable`, `--partition`, `--time=HH:MM:SS`, optional `--gres`/`--account`/`--qos`/`--cpus-per-task`/`--mem`,
    and optional `--dependency=afterany:<job_id>` segment chaining for long checkpointed jobs.
    Supports local login-node execution or SSH-prefixed submission (`ssh` target key), and integrates with
    the shared `<git-common-dir>` spending cap ledger via `usd_per_gpu_hour` (or $0.00 when omitted/0).
    """

    def __init__(self, st, d, man):
        target_name = man["remote"]["target"]
        self.tgt = st["targets"][target_name]
        _validate_slurm_target(target_name, self.tgt)
        self.d, self.man, self.id = d, man, man["run_id"]
        self.partition = _check_slurm_field("partition", self.tgt["partition"])
        self.py = _check_slurm_field("python", self.tgt.get("python") or "python3")
        ssh_raw = self.tgt.get("ssh")
        if isinstance(ssh_raw, str) and ssh_raw.strip():
            self.ssh = shlex.split(ssh_raw)
        elif isinstance(ssh_raw, (list, tuple)) and ssh_raw:
            self.ssh = [str(x) for x in ssh_raw]
        else:
            self.ssh = None
        work_root = _check_slurm_field("work", self.tgt["work"]).rstrip("/\\")
        if self.ssh:
            self.work = f"{work_root}/{self.id}"
        else:
            self.work = str((Path(work_root) / self.id).resolve())
        self.tool = f"{self._work_posix()}/{KIT_REL}/"
        self.sbatch_cmd = _slurm_exe(self.tgt.get("sbatch_exe"), "sbatch", bool(self.ssh))
        self.squeue_cmd = _slurm_exe(self.tgt.get("squeue_exe"), "squeue", bool(self.ssh))
        self.scancel_cmd = _slurm_exe(self.tgt.get("scancel_exe"), "scancel", bool(self.ssh))
        self.sacct_cmd = _slurm_exe(self.tgt.get("sacct_exe"), "sacct", bool(self.ssh))
        chain = self.tgt.get("chain_segments")
        self.chain_segments = int(chain) if chain is not None else 1
        self.nodes = int(self.tgt["nodes"]) if self.tgt.get("nodes") is not None else None
        self.ntasks_per_node = int(self.tgt["ntasks_per_node"]) if self.tgt.get("ntasks_per_node") is not None else None
        self.gpus_per_node = self.tgt.get("gpus_per_node")
        self.setup_cmds = list(self.tgt.get("setup_cmds") or [])
        self.use_srun = bool(self.tgt.get("use_srun")) or (self.nodes is not None and self.nodes > 1)
        self.where = f"slurm:{self.partition} {self.work} (target {target_name})"
        self._seen = {}
        self._suppressed_exit = False
        self._cancelled_downstream = False
        self.newer = 0.0
        self.unsure = False

    def _work_posix(self):
        return self.work.replace("\\", "/")

    def _job_ids(self):
        h = (self.man.get("remote") or {}).get("handle") or {}
        ids = h.get("job_ids")
        if isinstance(ids, list) and ids:
            return [str(j) for j in ids if j]
        jid = h.get("job_id") or h.get("job")
        return [str(jid)] if jid else []

    def _run_cmd(self, argv, *, env=None, stdin=None, data=None, out=None, timeout=300, check=True):
        if self.ssh:
            full = self.ssh + [shlex.join([str(x) for x in argv])]
            run_env = None
        else:
            full = [str(x) for x in argv]
            run_env = dict(os.environ, **env) if env else None
        kw = {"input": data} if data is not None else {"stdin": stdin or subprocess.DEVNULL}
        r = subprocess.run(full, stdout=out or subprocess.PIPE, stderr=subprocess.PIPE,
                           env=run_env, timeout=timeout, **kw, **NOWIN)
        if check and r.returncode != 0:
            err_txt = (r.stderr or b"").decode("utf-8", "replace").strip()
            out_txt = (r.stdout or b"").decode("utf-8", "replace").strip() if out is None else ""
            tail = (err_txt or out_txt)[-300:]
            raise Transport(f"slurm command {argv[0]} failed (exit {r.returncode}): {tail}")
        return r

    def _segment_args(self, base_args, segment, total_segments):
        seg_args = list(base_args)
        rem_hours = (self.man.get("remote") or {}).get("hours")
        if total_segments > 1 and rem_hours:
            seg_total = (float(rem_hours) * 3600.0) / float(total_segments)
            seg_budget = str(max(1, int(seg_total - min(300.0, seg_total * 0.1))))
            if "--budget-s" in seg_args:
                idx = seg_args.index("--budget-s")
                if idx + 1 < len(seg_args):
                    seg_args[idx + 1] = seg_budget
            else:
                seg_args += ["--budget-s", seg_budget]
        if segment > 1:
            if "--resume-from" in seg_args:
                idx = seg_args.index("--resume-from")
                if idx + 1 < len(seg_args):
                    seg_args[idx + 1] = self.id
            else:
                seg_args += ["--resume-from", self.id]
        return seg_args

    def _sbatch_options(self, time_str, dependency=None):
        opts = [f"--partition={self.partition}", f"--time={time_str}"]
        if self.nodes is not None:
            opts.append(f"--nodes={self.nodes}")
        if self.ntasks_per_node is not None:
            opts.append(f"--ntasks-per-node={self.ntasks_per_node}")
        if self.gpus_per_node is not None:
            opts.append(f"--gpus-per-node={self.gpus_per_node}")
        if self.tgt.get("gres"):
            opts.append(f"--gres={self.tgt['gres']}")
        if self.tgt.get("account"):
            opts.append(f"--account={self.tgt['account']}")
        if self.tgt.get("qos"):
            opts.append(f"--qos={self.tgt['qos']}")
        if self.tgt.get("cpus_per_task") is not None:
            opts.append(f"--cpus-per-task={int(self.tgt['cpus_per_task'])}")
        if self.tgt.get("mem"):
            opts.append(f"--mem={self.tgt['mem']}")
        if dependency:
            opts.append(f"--dependency=afterany:{dependency}")
        return opts

    def render_sbatch_script(self, args, *, segment=1, total_segments=1, dependency=None, time_str=None):
        """Render a deterministic LF-terminated sbatch wrapper script (never embeds secret values)."""
        rem_hours = (self.man.get("remote") or {}).get("hours")
        seg_hours = (float(rem_hours) / float(total_segments)) if rem_hours else None
        t_str = time_str or (str(self.tgt["time"]) if self.tgt.get("time") and seg_hours is None
                             else _format_slurm_time(seg_hours))
        sig_s = min(60, max(5, int((seg_hours or 1.0) * 3600.0 * 0.1)))
        slug = expctl.slug(self.man.get("name") or "run")[:24]
        base_jname = _check_slurm_field("job_name", self.tgt.get("job_name")) or f"nn-{slug}-{self.id[-4:]}"
        job_name = base_jname + (f"-s{segment}" if total_segments > 1 else "")
        _check_slurm_field("job_name", job_name)
        work_p = _check_slurm_field("work", self._work_posix())
        seg_args = self._segment_args(args, segment, total_segments)
        lines = [
            "#!/usr/bin/env bash",
            f"#SBATCH {_sbatch_quote_opt(f'--job-name={job_name}')}",
        ]
        for opt in self._sbatch_options(t_str, dependency=dependency):
            lines.append(f"#SBATCH {_sbatch_quote_opt(opt)}")
        lines += [
            f"#SBATCH --output={_sbatch_dq(f'{work_p}/.slurm/slurm-%j.out')}",
            f"#SBATCH --error={_sbatch_dq(f'{work_p}/.slurm/slurm-%j.err')}",
            f"#SBATCH --signal=B:TERM@{sig_s}",
            "#SBATCH --export=ALL",
            "",
            "set -euo pipefail",
            f"export NN_SLURM_RUN_ID={shlex.quote(self.id)}",
            f"export NN_SLURM_SEGMENT={segment}",
            f"export NN_SLURM_TOTAL_SEGMENTS={total_segments}",
            f"WORK_DIR={shlex.quote(work_p)}",
            'cd "$WORK_DIR"',
        ]
        for scmd in self.setup_cmds:
            if scmd.strip():
                lines.append(scmd)
        if self.use_srun:
            nnodes_eff = self.nodes or 1
            gpn_eff = _parse_gpu_spec_count(self.gpus_per_node) or _parse_gpu_spec_count(self.tgt.get("gres")) or 1
            lines += [
                'export MASTER_ADDR="$(scontrol show hostnames "${SLURM_JOB_NODELIST:-localhost}" | head -n 1)"',
                'export MASTER_PORT="${MASTER_PORT:-$((29500 + (${SLURM_JOB_ID:-0} % 10000)))}"',
                f'export NNODES="${{SLURM_NNODES:-{nnodes_eff}}}"',
                f"export GPUS_PER_NODE={gpn_eff}",
                'export WORLD_SIZE="$((NNODES * GPUS_PER_NODE))"',
            ]
        if total_segments > 1 and segment > 1:
            lines += [
                'if [ -f "$WORK_DIR/.slurm/completed" ]; then',
                f'  echo "nnremote slurm: run already completed cleanly; skipping segment {segment}"',
                "  exit 0",
                "fi",
            ]
        base_run_cmd = " ".join(shlex.quote(str(x)) for x in [self.py, f"{work_p}/{KIT_REL}/nnremote.py",
                                                              "_run", "--work", work_p, *seg_args])
        if self.use_srun:
            raw_cmd = [str(x) for x in (self.man.get("cmd") or [])]
            if raw_cmd and Path(raw_cmd[0]).name.lower().startswith(("python", "py")):
                worker_tail = " ".join(shlex.quote(x) for x in raw_cmd[1:])
            else:
                worker_tail = " ".join(shlex.quote(x) for x in raw_cmd)
            if raw_cmd and Path(raw_cmd[0]).name.lower() == "torchrun":
                worker_cmd = worker_tail
            else:
                worker_cmd = (
                    'torchrun --nnodes="$NNODES" --nproc_per_node="$GPUS_PER_NODE" '
                    '--rdzv_id="${SLURM_JOB_ID:-0}" --rdzv_backend=c10d '
                    '--rdzv_endpoint="$MASTER_ADDR:$MASTER_PORT"'
                    + (f" {worker_tail}" if worker_tail else "")
                )
            # Supervise strictly on global rank 0; worker ranks join torchrun c10d rendezvous directly.
            rank_body = (
                f'if [ "${{SLURM_PROCID:-0}}" = "0" ]; then exec {base_run_cmd}; '
                f"else exec {worker_cmd}; fi"
            )
            run_cmd = f"srun bash -c {shlex.quote(rank_body)}"
        else:
            run_cmd = base_run_cmd
        lines += [
            "set +e",
            run_cmd,
            "RC=$?",
            "set -e",
        ]
        if total_segments > 1:
            # Mark chain completed only when the inner run exited cleanly without a timeout/deadline stop.
            check_done = (
                "import json,os,sys; from pathlib import Path; "
                "w=Path(sys.argv[1]); rid=sys.argv[2]; "
                "cfg=json.loads((w/'.claude/nn-training.json').read_text(encoding='utf-8')) "
                "if (w/'.claude/nn-training.json').is_file() else {}; "
                "rd=Path(cfg.get('runs_dir') or 'runs'); "
                "ex_p=(rd if rd.is_absolute() else w/rd)/rid/'exit.json'; "
                "ex=json.loads(ex_p.read_text(encoding='utf-8')) if ex_p.is_file() else {}; "
                "clean=(ex.get('returncode')==0 and ex.get('stopped_for') not in ('deadline','timeout')); "
                "clean and (w/'.slurm/completed').write_text('ok\\n',encoding='utf-8')"
            )
            lines.append(f'{shlex.quote(self.py)} -c {shlex.quote(check_done)} "$WORK_DIR" "$NN_SLURM_RUN_ID" || true')
        lines.append("exit $RC")
        return "\n".join(lines) + "\n", t_str

    def _stage_bundle(self, arc, extra):
        if self.ssh:
            def send(fill):
                with tempfile.TemporaryFile() as f:
                    f.write(UNTAR)
                    fill(f)
                    f.seek(0)
                    self._run_cmd([self.py, "-c", BOOT, self.work], stdin=f, timeout=3600)
            with open(arc, "rb") as a:
                send(lambda f: shutil.copyfileobj(a, f))
            if extra:
                send(lambda f: write_tar(extra, f))
            self._run_cmd([self.py, "-c", BOOT, f"{self.work}/.slurm"],
                          data=b"import os;os.makedirs(sys.argv[1],exist_ok=True)\n", timeout=120)
            return
        work_dir = Path(self.work)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / ".slurm").mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(arc, work_dir)
        for rel, src in extra.items():
            dest = work_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)

    def _write_remote_text(self, rel_path, text):
        if self.ssh:
            dest = f"{self._work_posix()}/{rel_path}"
            payload = json.dumps({"path": dest, "text": text}).encode("utf-8")
            code = (b'import json,os;d=json.loads(sys.stdin.read());'
                    b'os.makedirs(os.path.dirname(d["path"]),exist_ok=True);'
                    b'open(d["path"],"w",encoding="utf-8",newline="\\n").write(d["text"])\n')
            self._run_cmd([self.py, "-c", BOOT], data=code + payload, timeout=120)
            return dest
        dest_p = Path(self.work) / rel_path
        dest_p.parent.mkdir(parents=True, exist_ok=True)
        with open(dest_p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return str(dest_p)

    def _submit_one(self, cmd, env):
        if self.ssh and env:
            # Pass secret env vars via stdin to avoid exposing them on remote shell command lines.
            helper = (b'import json,os,subprocess;p=json.loads(sys.stdin.read());'
                      b'e=dict(os.environ);e.update({str(k):str(v) for k,v in p["env"].items()});'
                      b'r=subprocess.run(p["cmd"],env=e);sys.exit(r.returncode)\n')
            payload = json.dumps({"cmd": [str(x) for x in cmd], "env": env}).encode("utf-8")
            r = self._run_cmd([self.py, "-c", BOOT], data=helper + payload, timeout=180, check=True)
            return r.stdout.decode("utf-8", "replace")
        r = self._run_cmd(cmd, env=env, timeout=180, check=True)
        return r.stdout.decode("utf-8", "replace")

    def _cancel_quiet(self, job_ids):
        if not job_ids:
            return
        try:
            self._run_cmd(self.scancel_cmd + list(job_ids), timeout=60, check=False)
        except PULL_ERRORS:
            pass

    def start(self, arc, extra, args, env):
        self._stage_bundle(arc, extra)
        job_ids, scripts = [], []
        for seg in range(1, self.chain_segments + 1):
            dep = job_ids[-1] if job_ids else None
            script_rel = ".slurm/submit.sbatch" if seg == 1 else f".slurm/submit_seg{seg}.sbatch"
            script_text, t_str = self.render_sbatch_script(
                args, segment=seg, total_segments=self.chain_segments, dependency=dep)
            script_path = self._write_remote_text(script_rel, script_text)
            cmd = list(self.sbatch_cmd) + ["--parsable"] + self._sbatch_options(t_str, dependency=dep) + [script_path]
            self.unsure = True
            try:
                out = self._submit_one(cmd, env)
            except subprocess.TimeoutExpired:
                # Keep self.unsure = True: sbatch may have queued the job before timing out,
                # so the spending-cap reservation must stay booked until the user verifies.
                self._cancel_quiet(job_ids)
                raise
            except PULL_ERRORS:
                self._cancel_quiet(job_ids)
                self.unsure = False
                raise
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            raw_id = lines[-1].split(";")[0].strip() if lines else ""
            if not raw_id or not re.fullmatch(r"[A-Za-z0-9_.-]+", raw_id):
                # Exit code 0 with unparseable output: keep self.unsure = True in case a job started.
                self._cancel_quiet(job_ids)
                raise Transport(f"sbatch --parsable returned no valid job id ({out.strip()[:120]!r})")
            job_ids.append(raw_id)
            scripts.append(script_path)
            self.unsure = False
        return {"job_id": job_ids[0], "job_ids": job_ids, "chain_segments": self.chain_segments,
                "partition": self.partition, "work": self.work, "scripts": scripts}

    def _query_jobs(self, job_ids, force_sacct=False):
        if not job_ids:
            return {"alive": False, "stage": "UNKNOWN", "jobs": {}, "exit_codes": {}, "slurm_elapsed_s": None}
        id_csv = ",".join(job_ids)
        r_sq = self._run_cmd(self.squeue_cmd + ["-h", "-j", id_csv, "-o", "%i|%T"], timeout=60, check=False)
        sq_out = (r_sq.stdout or b"").decode("utf-8", "replace")
        sq_err = (r_sq.stderr or b"").decode("utf-8", "replace")
        sq_invalid = r_sq.returncode != 0 and "invalid job id" in sq_err.lower()
        if r_sq.returncode != 0 and not sq_invalid:
            raise Transport(f"squeue failed (exit {r_sq.returncode}): {(sq_err or sq_out).strip()[-300:]}")
        squeue_states = {}
        for line in sq_out.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("|", 1) if "|" in line else line.split(None, 1)
            if len(parts) == 2:
                squeue_states[parts[0].strip()] = _norm_slurm_state(parts[1])
            elif len(parts) == 1 and len(job_ids) == 1:
                squeue_states[job_ids[0]] = _norm_slurm_state(parts[0])

        sacct_states, exit_codes = {}, {}
        total_elapsed, saw_elapsed = 0.0, False
        missing = [j for j in job_ids if j not in squeue_states]
        if missing or force_sacct:
            r_sa = None
            try:
                r_sa = self._run_cmd(
                    self.sacct_cmd + ["-n", "-P", "-X", "-j", id_csv, "--format=JobID,State,ExitCode,ElapsedRaw"],
                    timeout=60, check=False)
            except FileNotFoundError:
                r_sa = None
            if r_sa is not None:
                sa_out = (r_sa.stdout or b"").decode("utf-8", "replace")
                sa_err = (r_sa.stderr or b"").decode("utf-8", "replace")
                sa_err_lo = sa_err.lower()
                sa_unavailable = (
                    r_sa.returncode == 127
                    or "command not found" in sa_err_lo
                    or "no such file or directory" in sa_err_lo
                    or "is not recognized" in sa_err_lo
                    or "accounting storage is disabled" in sa_err_lo
                )
                if r_sa.returncode != 0 and not sa_unavailable:
                    raise Transport(f"sacct failed (exit {r_sa.returncode}): {(sa_err or sa_out).strip()[-300:]}")
                if r_sa.returncode == 0:
                    for line in sa_out.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        cols = line.split("|")
                        jid = cols[0].strip()
                        if "." in jid or jid not in job_ids:
                            continue
                        if len(cols) >= 2:
                            sacct_states[jid] = _norm_slurm_state(cols[1])
                        if len(cols) >= 3 and cols[2].strip():
                            exit_codes[jid] = cols[2].strip()
                        if len(cols) >= 4 and cols[3].strip():
                            try:
                                ev = float(cols[3].strip())
                                if math.isfinite(ev) and ev >= 0:
                                    total_elapsed += ev
                                    saw_elapsed = True
                            except ValueError:
                                pass

        merged = {j: squeue_states.get(j) or sacct_states.get(j) or "UNKNOWN" for j in job_ids}
        alive = any(s in SLURM_ACTIVE for s in merged.values())
        vals = list(merged.values())
        if any(s in ("RUNNING", "R") for s in vals):
            stage = "RUNNING"
        elif any(s in SLURM_ACTIVE for s in vals):
            stage = next(s for s in vals if s in SLURM_ACTIVE)
        elif any(s in ("FAILED", "F", "TIMEOUT", "TO", "OUT_OF_MEMORY", "OOM", "NODE_FAIL", "NF") for s in vals):
            stage = next(s for s in vals if s in ("FAILED", "F", "TIMEOUT", "TO", "OUT_OF_MEMORY", "OOM", "NODE_FAIL", "NF"))
        elif any(s in ("CANCELLED", "CANCELED", "CA") for s in vals):
            stage = "CANCELLED"
        elif vals and all(s in ("COMPLETED", "CD") for s in vals):
            stage = "COMPLETED"
        else:
            stage = vals[-1] if vals else "UNKNOWN"
        return {"alive": alive, "stage": stage, "jobs": merged, "exit_codes": exit_codes,
                "slurm_elapsed_s": total_elapsed if saw_elapsed else None}

    def _remote_run_dir(self):
        work_p = Path(self.work)
        cfg = expctl.load_config(work_p) if (work_p / expctl.CONFIG_REL).is_file() else {"runs_dir": "runs"}
        return expctl.runs_root(work_p, cfg) / self.id

    def _mirror_local(self, last=False, alive=False):
        rdir = self._remote_run_dir()
        files, sums = {}, {}
        if not rdir.is_dir():
            return files, sums
        for p in sorted(files_in(rdir), key=lambda q: (q.name == "exit.json", q)):
            rel = p.relative_to(rdir).as_posix()
            name = RENAME.get(rel, rel)
            if name is None or not safe(name) or not p.is_file():
                continue
            if rel == "exit.json" and self.chain_segments > 1 and alive:
                if not _is_clean_chain_exit(expctl.read_json(p)):
                    continue
            try:
                s = p.stat()
                files[name] = s.st_size
                target = self.d.joinpath(*name.split("/"))
                need = last or self._seen.get(rel) != (s.st_size, s.st_mtime_ns) or not target.is_file()
                if need:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    part = target.with_name(target.name + ".part")
                    sha = digest(p, part)
                    os.replace(part, target)
                    self._seen[rel] = (s.st_size, s.st_mtime_ns)
                    if last:
                        sums[name] = sha
                elif last:
                    sums[name] = digest(p)
            except OSError:
                pass
        return files, sums

    def _extract_ssh(self, fileobj, *, alive=False):
        """Extract tar stream from `_pack`, suppressing non-clean mid-chain `remote-exit.json` while alive."""
        state = {}
        suppressed = False
        with tarfile.open(fileobj=fileobj, mode="r|*") as tar:
            for m in tar:
                if not m.isfile() or not safe(m.name):
                    continue
                f = tar.extractfile(m)
                if f is None:
                    continue
                if m.name == STATE:
                    state = json.load(f)
                    continue
                if m.name == "remote-exit.json" and self.chain_segments > 1 and alive:
                    raw = f.read()
                    try:
                        rex = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        rex = None
                    if not _is_clean_chain_exit(rex):
                        suppressed = True
                        self._suppressed_exit = True
                        continue
                    f = io.BytesIO(raw)
                target = self.d.joinpath(*m.name.split("/"))
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    part = target.with_name(target.name + ".part")
                    with open(part, "wb") as o:
                        shutil.copyfileobj(f, o)
                    os.replace(part, target)
                except OSError:
                    pass
        if not isinstance(state, dict):
            state = {}
        if suppressed:
            for key in ("files", "sums"):
                if isinstance(state.get(key), dict):
                    state[key].pop("remote-exit.json", None)
        return state

    def _cancel_redundant_downstream(self, q):
        """Cancel queued downstream chain segments once an earlier segment finishes cleanly."""
        if self.chain_segments <= 1 or self._cancelled_downstream:
            return
        rex = expctl.read_json(self.d / "remote-exit.json")
        if not _is_clean_chain_exit(rex):
            return
        pending = [jid for jid, st_name in (q.get("jobs") or {}).items() if st_name in ("PENDING", "PD")]
        if pending:
            self._cancel_quiet(pending)
            self._cancelled_downstream = True

    def pull(self, last=False):
        job_ids = self._job_ids()
        q = self._query_jobs(job_ids)
        if self.ssh:
            newer = 0.0 if (last or (not q["alive"] and self._suppressed_exit)) else self.newer
            with tempfile.TemporaryFile() as f:
                self._run_cmd([self.py, self.tool + "nnremote.py", "_pack", "--work", self.work, "--id", self.id,
                               "--newer", f"{newer:.3f}"] + (["--sums"] if last else []), out=f, timeout=3600)
                f.seek(0)
                state = self._extract_ssh(f, alive=q["alive"])
            if not q["alive"]:
                self._suppressed_exit = False
            if expctl.is_num(state.get("now")):
                self.newer = state["now"] - 5
            self._cancel_redundant_downstream(q)
            state.update(q)
            state["job_ids"] = job_ids
            return state
        files, sums = self._mirror_local(last=last, alive=q["alive"])
        self._cancel_redundant_downstream(q)
        return {**q, "job_ids": job_ids, "files": files, "sums": sums}

    def again(self, state):
        self._seen.clear()
        self.newer = 0.0
        return self.pull(last=True)

    def stop(self, grace=None):
        req = {"requested_ts": time.time()}
        if grace is not None and expctl.finite(grace):
            req["kill_after_s"] = max(0.0, float(grace))
        if self.ssh:
            code = (b'import json,os;p=json.loads(sys.stdin.read());'
                    b'cfg=json.loads(open(os.path.join(p["work"],".claude/nn-training.json")).read()) '
                    b'if os.path.isfile(os.path.join(p["work"],".claude/nn-training.json")) else {};'
                    b'rd=cfg.get("runs_dir") or "runs";'
                    b'd=os.path.join(rd if os.path.isabs(rd) else os.path.join(p["work"],rd),p["id"]);'
                    b'os.makedirs(d,exist_ok=True);'
                    b'open(os.path.join(d,"stop.json"),"w",encoding="utf-8").write(json.dumps(p["req"]))\n')
            payload = json.dumps({"work": self.work, "id": self.id, "req": req}).encode("utf-8")
            self._run_cmd([self.py, "-c", BOOT], data=code + payload, timeout=120)
        else:
            rdir = self._remote_run_dir()
            rdir.mkdir(parents=True, exist_ok=True)
            expctl.write_json_atomic(rdir / "stop.json", req)
        job_ids = self._job_ids()
        if job_ids:
            self._run_cmd(self.scancel_cmd + ["--signal=TERM"] + job_ids, timeout=120, check=True)

    def kill(self):
        job_ids = self._job_ids()
        if job_ids:
            self._run_cmd(self.scancel_cmd + job_ids, timeout=120, check=True)

    def teardown(self, state):
        if self.ssh:
            self._run_cmd([self.py, "-c", BOOT, self.work],
                          data=b"import shutil;shutil.rmtree(sys.argv[1],ignore_errors=True)\n", timeout=120)
        else:
            work_p = Path(self.work)
            if work_p.exists():
                shutil.rmtree(work_p)
        return f"removed {self.work} (slurm:{self.partition})"


DRIVERS = {"ssh": Ssh, "hfjobs": HfJobs, "slurm": Slurm}
NEEDS = {"ssh": ("exec",), "hfjobs": ("flavor", "image", "bucket"), "slurm": ("partition", "work")}


def get_driver(name, cfg=None):
    """Resolve a built-in remote driver or an allowlisted plugin driver via `nnharness.plugins`."""
    if name in DRIVERS:
        return DRIVERS[name]
    try:
        from nnharness import plugins as _nn_plugins  # type: ignore

        for attr in ("get_remote_driver", "load_remote_driver", "get_driver"):
            fn = getattr(_nn_plugins, attr, None)
            if callable(fn):
                drv = fn(name, cfg)
                if drv is not None:
                    return drv
    except ImportError:
        pass
    return None


# ---------------------------------------------------------------- the local controller of one remote run

def spawn_controller(root, d):
    log = open(d / "supervisor.log", "ab")
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--root", str(root), "_control", str(d)],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(root), close_fds=True,
                     **DETACH)


def start_run(root, cfg, st, *, name, target, cmd, hours, retries, seed=None, note=None, tags=None, resume_of=None,
              allow_code_change=False):
    """Check everything, reserve the money, create the local run directory and start its controller."""
    tgt = st["targets"].get(target)
    drv_cls = get_driver(tgt.get("type"), cfg) if isinstance(tgt, dict) else None
    if not isinstance(tgt, dict) or drv_cls is None:
        raise Refuse(f'no usable target "{target}": define it under "remote" -> "targets" in {expctl.CONFIG_REL} '
                     f'(types: {", ".join(DRIVERS)})')
    lack = [k for k in NEEDS.get(tgt["type"], ()) if not tgt.get(k)]
    if lack:
        raise Refuse(f'target "{target}" lacks {", ".join(lack)}')
    if tgt["type"] == "slurm":
        _validate_slurm_target(target, tgt)
    hook = tgt.get("on_finish")
    if hook is not None and not (isinstance(hook, list) and hook and all(isinstance(c, str) for c in hook)):
        raise Refuse(f'target "{target}": on_finish must be an argument list, such as '
                     f'["ssh", "gpu-box", "sudo", "shutdown", "-h", "+1"]')
    if hours is not None and not (expctl.finite(hours) and hours > 0):
        raise Refuse("--hours must be more than zero")  # which NaN is not, and no time limit can be infinite
    missing = [n for n in st["env"] if n not in os.environ]
    if missing:
        raise Refuse(f"remote.env names {', '.join(missing)}, which this environment does not set")
    py = str(tgt.get("python") or ("python" if tgt["type"] == "hfjobs" else "python3"))
    cmd = [py if c == "{python}" else str(c) for c in cmd]
    rate, price_note = hourly_rate(target, tgt, st)
    parent = (expctl.read_json(resume_of / "manifest.json") or {}) if resume_of else {}
    was = (parent.get("snapshot") or {}).get("source_hash")
    extra = below(root, cfg, expctl.rel_to(root, resume_of), run=True) if resume_of else {}
    kept = resume_of / BUNDLE if resume_of and not allow_code_change else None
    sha = digest(kept) if kept and was and kept.is_file() else None
    if sha and sha == (parent.get("remote") or {}).get("bundle_sha256"):
        # The earlier run's archive is there until its controller has finished: the automatic resume after a
        # preemption sends the code that run was launched with, whatever the working tree holds by now.
        members, snap = None, parent["snapshot"]
        sent = {"sent_files": parent["remote"].get("sent_files"), "not_sent": parent["remote"].get("not_sent"),
                "bundle_sha256": sha}
        fits(st, extra, {BUNDLE: kept})
    else:
        kept, snap = None, {"mode": "remote", **expctl.provenance(root, cfg)[2]}
        if was and was != snap["source_hash"] and not allow_code_change:
            raise Refuse(expctl.changed_source(resume_of.name, was, snap["source_hash"], "nnremote.py"))
        members = bundle(root, cfg, st)  # refuses before anything is reserved
        fits(st, members, extra)
        sent = {"sent_files": len(members), "not_sent": [f for f in held_back(root, cfg) if f not in members]}
    rdir = expctl.runs_root(root, cfg)
    rdir.mkdir(parents=True, exist_ok=True)
    if rate > 0 and not ledger_path(root).exists() and any(
            ((expctl.read_json(m) or {}).get("remote") or {}).get("reserved_usd") for m in rdir.glob("*/manifest.json")):
        raise Refuse(f"{expctl.rel_to(root, ledger_path(root))} is gone although earlier paid runs are recorded in "
                     f"{expctl.rel_to(root, rdir)}: without it the cap cannot count what was spent. Nothing paid "
                     f"starts until the user has restored the file, or created an empty one to start the count anew")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{expctl.slug(name)}-{secrets.token_hex(2)}"
    d = rdir / run_id
    d.mkdir()
    try:
        if members is not None:  # packed here, once: the tree may change before the controller sends it
            with open(d / BUNDLE, "wb") as f:
                write_tar(members, f)
            if expctl.provenance(root, cfg)[2]["source_hash"] != snap["source_hash"]:
                raise Refuse("the source changed while it was packed for sending, so the archive and the recorded "
                             "source hash may not agree; launch again")
            sent["bundle_sha256"] = digest(d / BUNDLE)
        usd = reserve(root, st, run_id, target, rate, hours)
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)  # nothing was reserved or started, and an earlier run's archive is not in it
        raise
    try:
        t = time.time()
        deadline = t + hours * 3600 if hours else None
        man = {"schema": expctl.SCHEMA_MANIFEST, "run_id": run_id, "name": name, "note": note, "tags": dict(tags or {}),
               "created_at": expctl.iso(t), "created_ts": t, "host": socket.gethostname(),
               "platform": platform.platform(), "cmd": cmd, "cwd": str(root), "root": str(root), "seed": seed,
               "deadline": deadline, "deadline_at": expctl.iso(deadline), "snapshot": snap,
               "launched_by": "nnremote", "via": "remote",
               "remote": {"target": target, "type": tgt["type"], "hours": hours, "usd_per_hour": rate,
                          "reserved_usd": usd, "retries": int(retries or 0), **sent, "sent_env": list(st["env"])}}
        man.update(expctl.frozen_state(root, cfg) or {})  # as expctl launch does: the frozen files this run's score is made under
        if resume_of:
            man["resume_of"], man["resume_of_source_hash"] = resume_of.name, was
        if kept:
            os.replace(kept, d / BUNDLE)
        expctl.write_json_atomic(d / "manifest.json", man)
        spawn_controller(root, d)
    except BaseException:  # whatever kept the controller from starting (until 15 November 2026: an OSError only)
        if usd:  # nothing was started: give the reservation back
            settle_run(root, run_id, 0.0, why="the run could not be created")
        raise
    return {"run_id": run_id, "dir": d, "usd": usd, "rate": rate, "note": price_note, "target": target,
            "type": tgt["type"], "hours": hours, "held": sent["not_sent"]}


def follow(drv, d, man, st, cfg, flag, t0, was=None):
    """Keep the mirror in step until the remote run has ended. Returns (why it was ended from outside, or None;
    the last remote state). `was` is what the folder's stop request read as when this controller started, or None
    where there was none."""
    rem = man["remote"]
    left = was.get("requested_ts") if isinstance(was, dict) else None
    blind = isinstance(was, dict) and "_error" in was  # the file was there and could not be read
    kill_default = float(cfg.get("kill_after_s") or 120)
    span = rem["hours"] * 3600 if rem.get("hours") else None  # the reserved time, counted as the ledger counts it
    bad_since = stop_at = killed_at = None
    why, state, gone, over, unsent = None, {}, 0, False, False
    while True:
        time.sleep(st["poll_s"])
        t, m = time.time(), time.monotonic()
        try:
            state = drv.pull()
            bad_since = None
        except PULL_ERRORS as e:
            bad_since = bad_since or t
            if t - bad_since > st["unreachable_s"]:
                raise Unreachable(f"the remote side could not be reached for {int(t - bad_since)} s ({e})"[:300]) from e
            continue
        if (d / "remote-exit.json").exists():
            return why, state
        signalled = flag["stop"]  # looked at before the request is read: `expctl stop` writes the file, then signals
        req = expctl.read_json(d / "stop.json")
        ts = req.get("requested_ts") if isinstance(req, dict) else None
        # A request from an earlier controller's time is not this stop's, and neither is what it names: after an
        # attach the folder can still hold one (`was`; op_control says when). That one is known by the time it
        # names, which op_control read at its start; a request with any other time was written since, whatever the
        # system's clock says. Where that read failed, the request's time against the start's decides, as it
        # did for every request until 2 December 2026. (Then, after a clock that was set back since the start, a
        # stop that came by the file alone, as every stop does on Windows, read as the older one and was not taken,
        # at no later round either: the run went on, on a machine that may be paid for, while the stop's answer said
        # that the request was sent. And after one that was set back before an attach, the request from before read
        # as a new one and stopped the run.) A time that is no number at all is no request's (NaN equals nothing).
        ours = expctl.is_num(ts) and (ts >= t0 if blind else ts == ts and ts != left)
        if not state.get("alive"):
            gone += 1  # twice in a row: the exit record may be written between a pull and its liveness check
            if gone > 1:
                # A stop that was asked while the job went away is a stop all the same. (Was until 2 December 2026: the
                # request was read only in a round that found the job alive. One that came by the file alone, as every
                # stop does on Windows, between the job's last sign of life and this round was not seen, the run ended
                # as one that was cut off from outside, and with retries left finish() started it anew: a new run,
                # on a machine that may be paid for, after a stop.)
                return why or ("stop requested" if signalled or ours else
                               USED_UP if span and used_s(rem, drv, t) >= span else GONE), state
            continue
        # In a row: a round that sees the job alive starts the count anew. (Was until 2 December 2026: never. A job
        # whose liveness check failed once, as where `ps` on the target gave nothing for a moment, was taken for gone
        # at the next such round, hours later too: it was killed, and with retries left started anew.)
        gone = 0
        # The stop's own --kill-after counts here and goes to the remote side with the request, as a local run's
        # supervisor takes it. It is read at every round, as there, so a later stop that names a shorter one cuts the
        # wait. (Was until 2 December 2026: the configuration's kill_after_s on both sides, whatever it named.) The seconds
        # after a stop count on the clock that is never set, as the supervisor's do (was until then: on the system's
        # clock, and one that was set forward during the wait killed a run while it saved)
        grace = own_grace(req) if ours else None
        kill_after = kill_default if grace is None else grace
        if (signalled or ours) and stop_at is None:
            # counted from here, as the supervisor counts (was until 2 December 2026: from the round's start, before the
            # pull, and a stop that came during a pull of a minute lost that minute of its wait)
            stop_at, why = time.monotonic(), "stop requested"
            if not ours:  # a stop that came by a signal alone: the request is written here, over an older one too
                quiet(expctl.write_json_atomic, d / "stop.json", {"requested_ts": t})  # a full disk does not end this
            unsent = True
        over = over or bool(span) and used_s(rem, drv, t) > span + 60  # neither its deadline nor the provider ended it
        if over and stop_at is None:
            stop_at, why = float("-inf"), USED_UP  # killed now, whatever a request that comes later names
        # past its reserved time a stop's own seconds count up to the configured ones, as they did before they counted
        due = stop_at is not None and m > stop_at + (min(kill_after, kill_default) if over else kill_after)
        # The stop goes to the target at every round until one call has got through or the kill is due. (Was until
        # 2 December 2026: one call. Where that one failed, as on a line that dropped for a moment, or on an ssh-type
        # target that did not have the run on record yet, the run was never asked: it went on for the whole wait and
        # was then killed without its last save, while the stop's answer said that the request was sent.) A call
        # that did not come back in its time was made, and is not made again: the next one would hold this
        # controller as long
        if unsent and not due:
            try:
                drv.stop(grace)
                unsent = False
            except subprocess.TimeoutExpired:
                unsent = False
            except PULL_ERRORS:
                pass
        if due:
            quiet(drv.kill)
            killed_at = killed_at or m
            if m - killed_at > max(60.0, 4 * st["poll_s"]):
                return why, state  # it would not end: finish() reports what is left


def used_s(rem, drv, now):
    """Seconds the remote run has lasted at wall-clock time `now`. Never less than this controller's own count,
    so a clock that was set back during the run does not shorten what the ledger books."""
    if not rem.get("started_ts"):
        return 0.0
    return max(0.0, now - rem["started_ts"], time.monotonic() - getattr(drv, "since", float("inf")))


def after_run(root, cfg, cmd, d, target):
    """Run the target's on_finish command: the user's own, from the config, which stops a rented machine for
    instance. Not while another run of this project on that target has no exit record: a live one needs the
    machine, and a lost one still has its files there. Returns what the exit record says about it."""
    busy = []
    for m in sorted(expctl.runs_root(root, cfg).glob("*/manifest.json")):
        other = expctl.read_json(m)
        rem = other.get("remote") if isinstance(other, dict) else None
        if m.parent.name != d.name and isinstance(rem, dict) and rem.get("target") == target \
                and not (m.parent / "exit.json").exists():
            busy.append(m.parent.name)
    if busy:
        return {"skipped": f"not ended on this target: {', '.join(busy[:5])}"}
    try:  # its output goes where the controller's goes: supervisor.log
        return {"returncode": subprocess.run(cmd, executable=expctl.in_env(cmd[0]), stdin=subprocess.DEVNULL, timeout=120,
                                             **NOWIN).returncode}
    except Exception as e:  # noqa: BLE001  whatever the command does, this run's exit record is written
        return {"error": f"{type(e).__name__}: {e}"[:300]}


def finish(root, cfg, st, drv, d, man, why, state, flag):
    """Last pull, teardown of what this run created, the ledger entry, the exit record, the automatic resume, and
    the target's on_finish command."""
    rem, t1 = man["remote"], time.time()
    note, rex, ended, done = None, None, True, False
    if rem.get("handle"):
        pulled = False
        try:
            state = drv.pull(last=True)
            done = complete(d, state)
            if not done:  # the mirror is not what the remote side lists: take those files again, then look once more
                state = drv.again(state)
                done = complete(d, state)
            pulled = True
        except PULL_ERRORS:
            pass
        rex = expctl.read_json(d / "remote-exit.json")
        rex = rex if isinstance(rex, dict) and "_error" not in rex else None
        if rex is not None and why in (GONE, USED_UP):
            why = None  # it ended by itself after all; its own exit record says how
        if state.get("alive") and (rex is None or rem.get("type") == "slurm"):
            quiet(drv.kill)  # whatever else happens, a job that may cost money is not left running
        ended = pulled and (rex is not None or not state.get("alive"))
        if done:
            try:
                note = drv.teardown(state)
            except PULL_ERRORS as e:
                note = f"teardown failed ({e}); still there: {drv.where}"[:400]
        else:
            note = f"kept, because the last pull did not complete: {drv.where}"
    elif getattr(drv, "unsure", False):
        ended, note = False, f"a job may have been started without its id reaching this machine: {drv.where}"
    elif rem.get("starting_ts"):  # the start had begun and failed: what it sent is removed
        # (Was until 2 December 2026: also where nothing was sent, as with an archive that was not the launch's. That
        # call has an hour, and a target that did not answer held this run's exit record back for as long.)
        quiet(drv.teardown, state)
    used_wall = used_s(rem, drv, t1)
    slurm_el = state.get("slurm_elapsed_s") if isinstance(state, dict) else None
    if (rem.get("type") == "slurm" and ended and not (expctl.finite(slurm_el) and slurm_el > 0)
            and hasattr(drv, "_query_jobs") and hasattr(drv, "_job_ids") and rem.get("handle")):
        q_sa = quiet(drv._query_jobs, drv._job_ids(), True)
        if isinstance(q_sa, dict) and expctl.finite(q_sa.get("slurm_elapsed_s")) and q_sa["slurm_elapsed_s"] > 0:
            slurm_el = q_sa["slurm_elapsed_s"]
    if rem.get("type") == "slurm" and expctl.finite(slurm_el) and slurm_el > 0:
        used = float(slurm_el) / 3600
    else:
        used = used_wall / 3600
    usd = round(min(rem.get("reserved_usd") or 0.0, used * (rem.get("usd_per_hour") or 0.0)), 4)
    if not ended:  # its end is not confirmed: the whole reservation stays booked (the provider's time limit bounds it)
        usd = rem.get("reserved_usd") or 0.0
    if rem.get("reserved_usd"):
        settle_run(root, man["run_id"], usd, hours=round(used, 4), confirmed_end=ended)
    ex = {"ended_ts": t1, "ended_at": expctl.iso(t1), "duration_s": round(t1 - man["created_ts"], 1),
          "stopped_for": why or (rex or {}).get("stopped_for"), "remote": {"teardown": note, "usd": usd}}
    if not rem.get("handle"):
        ex.update(returncode=None, error=why or "the remote run could not be started")
    elif rex is not None:
        ex.update(returncode=rex.get("returncode"), signal=rex.get("signal"),
                  escalated_to_sigkill=rex.get("escalated_to_sigkill"))
    else:
        ex.update(returncode=-9, signal=9)
    if why == GONE and rem.get("retries", 0) > 0 and not flag["stop"]:
        try:
            ex["remote"]["resumed_as"] = start_run(
                root, cfg, st, name=man.get("name") or "run", target=rem["target"], cmd=man["cmd"],
                hours=rem.get("hours"), retries=rem["retries"] - 1, seed=man.get("seed"),
                note=f"automatic resume of {man['run_id']}", tags=man.get("tags"), resume_of=d)["run_id"]
        except Exception as e:  # noqa: BLE001  whatever keeps the resume from starting, this run's exit record is written
            ex["remote"]["not_resumed"] = str(e) if isinstance(e, Refuse) else f"{type(e).__name__}: {e}"[:300]
    hook = done and (st["targets"].get(rem["target"]) or {}).get("on_finish")
    if hook:  # the run's files are all here, so the machine is no longer needed for this run
        ex["remote"]["on_finish"] = after_run(root, cfg, hook, d, rem["target"])
    quiet((d / BUNDLE).unlink)  # no resume took it along: a later one goes by the working tree
    expctl.write_json_atomic(d / "exit.json", ex)


def op_control(a):
    root = expctl.find_root(a.root)
    cfg = expctl.load_config(root)
    st = settings(cfg)
    d = Path(a.run_dir)
    man = expctl.read_json(d / "manifest.json")
    rem = man["remote"]
    t0, me = time.time(), os.getpid()
    # Before this process goes on record in pid.json, from which moment `expctl stop` may signal it. (Was until
    # 2 December 2026: after the record and after keep_awake, which starts a program on a Mac. A stop in between ended
    # this controller by the signal itself, and its run stood without an end until an attach.)
    flag = {"stop": False}
    for name in ("SIGTERM", "SIGINT"):  # `expctl stop` signals this process where the platform has signals
        try:
            signal.signal(getattr(signal, name), lambda *_: flag.update(stop=True))
        except (ValueError, OSError, AttributeError):
            pass
    # A request from an earlier controller's time, if there is one (see follow). Only an attach finds one: a launch's
    # folder is new, and `expctl stop` writes no request for a run before this process is on record in pid.json.
    was = expctl.read_json(d / "stop.json")
    born = expctl.proc_start_time(me)
    # supervisor_start: this process's own start time, as a launch's supervisor names its own. Where the system has no
    # key for a process (Windows, macOS), `expctl stop` proves a supervisor by its start time to within five seconds,
    # and started_at is the time that t0 took above, which comes after this program's start-up. (Was: started_at alone.
    # Where that start-up took five seconds or more, as on a machine under load, a stop took this controller for the
    # run's process and not for its supervisor, and a stop that waits for that process and then kills it ended a
    # controller that had not finished by then, with the run's files not all fetched or the machine not torn down.)
    expctl.write_json_atomic(d / "pid.json", {"pid": me, "pgid": me, "supervisor_pid": me, "started_at": t0,
                                              "proc_start": born, "proc_key": expctl.proc_key(me),
                                              "supervisor_key": expctl.proc_key(me), "supervisor_start": born})
    expctl.keep_awake(me)  # a sleeping Mac cannot watch the spending cap or tear the machine down
    drv_cls = get_driver(rem["type"], cfg)
    if drv_cls is None:
        raise Refuse(f"unknown remote driver type {rem['type']!r}")
    drv = drv_cls(st, d, man)
    why, state = None, {}
    try:
        if not rem.get("handle"):
            env = {n: os.environ[n] for n in st["env"] if n in os.environ}
            if digest(d / BUNDLE) != rem.get("bundle_sha256"):
                raise Refuse(f"{BUNDLE} is not the archive the launch packed, so nothing was sent")
            extra = below(root, cfg, expctl.rel_to(root, expctl.runs_root(root, cfg) / man["resume_of"]), run=True) \
                if man.get("resume_of") else {}
            # A stop that came before anything was sent: nothing is started. (Was until 2 December 2026: the job was
            # started all the same, on a machine that may be paid for, and stopped at follow's first round.) One that
            # comes from here on, while the start is under way, is taken at that first round as before
            if flag["stop"] or expctl.read_json(d / "stop.json") != was:
                why = "stop requested"
            else:
                rem["starting_ts"] = time.time()  # from here on something may exist remotely (see cmd_attach)
                expctl.write_json_atomic(d / "manifest.json", man)
                rem["handle"] = drv.start(d / BUNDLE, extra, run_args(man), env)
                rem["started_ts"] = time.time()
                expctl.write_json_atomic(d / "manifest.json", man)
        if rem.get("started_ts"):  # this controller's own count of the run's time starts where the clock puts it now
            drv.since = time.monotonic() - max(0.0, time.time() - rem["started_ts"])
        if why is None:
            why, state = follow(drv, d, man, st, cfg, flag, t0, was)
    except Unreachable as e:
        # No exit record: the run shows as "lost", its reservation stays booked in full, and attach picks it up.
        print(f"nnremote: {e}. Nothing was torn down. When the target answers again: nnremote.py attach "
              f"{man['run_id']}", flush=True)
        return 1
    except Exception as e:  # noqa: BLE001  the mirror must say why, and finish() must still run
        why, state = f"controller error: {type(e).__name__}: {e}"[:300], {"alive": True}
    finish(root, cfg, st, drv, d, man, why, state, flag)
    return 0


# ---------------------------------------------------------------- remote side (runs on the target)

KIT_TMP = re.compile(r"\..+\.\d+\.[0-9a-f]{6}\.tmp")  # how runlog and expctl name their temporary files


def files_in(run_dir):
    """Paths of what lies below a run directory, without the kit's own temporary files (`.<name>.<pid>.<hex>.tmp`),
    which are gone a moment later. Not rglob: before Python 3.12 it raises when a folder vanishes while it lists,
    and a training script may remove one, an old checkpoint for instance, at any moment."""
    return [Path(top, f) for top, _, names in os.walk(run_dir) for f in names if not KIT_TMP.fullmatch(f)]


def copy_out(run_dir, out, seen, last=False):
    """Copy what changed in the run directory to the mounted result store, so a job that is cut off loses at most
    one interval, and keep the list of the copies' checksums there (SUMS) for the controller's last pull. The exit
    record goes only in the last round and after everything else: the controller reads it as "the store is
    complete" and then removes the store. Returns False when a file could not be copied."""
    ok = True
    for p in sorted(files_in(run_dir), key=lambda p: (p.name == "exit.json", p)):
        rel = p.relative_to(run_dir).as_posix()
        name = RENAME.get(rel, rel)
        if name is None or not p.is_file() or (rel == "exit.json" and not (last and ok)):
            continue
        try:
            s = p.stat()
            if seen.get(rel, ())[:2] == (s.st_size, s.st_mtime_ns):
                continue
            dest = out.joinpath(*name.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")
            sha = digest(p, part)
            os.replace(part, dest)
            if rel != "exit.json":
                sums = {RENAME.get(r, r): v[2] for r, v in seen.items()}
                sums[name] = sha
                part = out / (SUMS + ".part")
                part.write_text(json.dumps(sums), encoding="utf-8")
                os.replace(part, out / SUMS)
            seen[rel] = (s.st_size, s.st_mtime_ns, sha)
        except OSError:
            ok = False  # a file that vanished, or the store was busy: the next round copies it
    return ok


def _compute_elastic_grad_accum(prev_world_size, cur_world_size, base_grad_accum):
    """Preserve effective global batch size across elastic world-size changes (W1 -> W2)."""
    try:
        w1 = int(prev_world_size)
        w2 = int(cur_world_size)
        ga1 = int(base_grad_accum)
    except (TypeError, ValueError):
        return None
    if w1 <= 0 or w2 <= 0 or ga1 <= 0 or w1 == w2:
        return None
    scaled = max(1, int(round(float(ga1) * float(w1) / float(w2))))
    return {
        "schema": "nnharness.elastic_resume/v1",
        "prev_world_size": w1,
        "cur_world_size": w2,
        "prev_grad_accum": ga1,
        "scaled_grad_accum": scaled,
        "effective_scale_ratio": round((w2 * scaled) / float(w1 * ga1), 6),
        "ts": round(time.time(), 3),
    }


def _resolve_elastic_rescale(runs, resume_from, cur_env):
    """Detect world-size change on resume and compute rescaled `NN_GRAD_ACCUM` + telemetry dict."""
    cur_ws_raw = cur_env.get("WORLD_SIZE") or cur_env.get("SLURM_NTASKS") or cur_env.get("NN_WORLD_SIZE")
    prev_ws_raw = cur_env.get("NN_PREV_WORLD_SIZE")
    base_ga_raw = cur_env.get("NN_GRAD_ACCUM") or cur_env.get("NN_BASE_GRAD_ACCUM")
    if resume_from:
        prev_dir = runs / resume_from
        prev_man = expctl.read_json(prev_dir / "manifest.json") or {}
        if not prev_ws_raw and isinstance(prev_man, dict):
            prev_ws_raw = prev_man.get("world_size")
        if not base_ga_raw and isinstance(prev_man, dict):
            base_ga_raw = prev_man.get("grad_accum")
        if not base_ga_raw:
            prev_cfg = expctl.read_json(prev_dir / "config.json") or {}
            if isinstance(prev_cfg, dict):
                base_ga_raw = prev_cfg.get("grad_accum") or prev_cfg.get("gradient_accumulation_steps")
    if cur_ws_raw and prev_ws_raw:
        return _compute_elastic_grad_accum(prev_ws_raw, cur_ws_raw, base_ga_raw or 1)
    return None


def _current_world_size(env):
    for key in ("WORLD_SIZE", "SLURM_NTASKS", "NN_WORLD_SIZE"):
        raw = env.get(key)
        if raw:
            try:
                v = int(raw)
                if v > 0:
                    return v
            except ValueError:
                pass
    return 1


def op_run(a):
    """Run the command under the kit's own supervisor in <work>/<runs_dir>/<id>, as a local launch would."""
    work = Path(a.work).resolve()
    if a.src:  # the code arrived on a mount that may be read-only: work on a copy
        shutil.copytree(a.src, work, dirs_exist_ok=True)
    cfg = expctl.load_config(work)
    runs = expctl.runs_root(work, cfg)
    run_dir = runs / a.id
    run_dir.mkdir(parents=True, exist_ok=True)
    t = time.time()
    deadline = t + a.budget_s if a.budget_s else None
    env = dict(os.environ, EXP_RUN_DIR=str(run_dir), EXP_RUN_ID=a.id, PYTHONUNBUFFERED="1",
               EXP_PROJECT_ROOT=str(work), NN_PREEMPT_FILE=str(run_dir / "preempt.json"))
    cur_ws = _current_world_size(env)
    elastic_info = _resolve_elastic_rescale(runs, a.resume_from, env)
    if elastic_info is not None:
        env["NN_GRAD_ACCUM"] = str(elastic_info["scaled_grad_accum"])
        env["NN_ELASTIC_RESCALED"] = "1"
        env["NN_PREV_WORLD_SIZE"] = str(elastic_info["prev_world_size"])
        env["NN_WORLD_SIZE"] = str(elastic_info["cur_world_size"])
        expctl.write_json_atomic(run_dir / "elastic_resume.json", elastic_info)
    cur_ga = None
    if env.get("NN_GRAD_ACCUM"):
        try:
            cur_ga = int(env["NN_GRAD_ACCUM"])
        except ValueError:
            cur_ga = None
    expctl.write_json_atomic(run_dir / "manifest.json", {
        "schema": expctl.SCHEMA_MANIFEST, "run_id": a.id, "name": a.name, "created_at": expctl.iso(t),
        "created_ts": t, "host": socket.gethostname(), "platform": platform.platform(),
        "cmd": json.loads(bytes.fromhex(a.cmd).decode()), "cwd": str(work), "root": str(work), "seed": a.seed,
        "world_size": cur_ws, "grad_accum": cur_ga,
        # deadline_s: the supervisor counts a duration from the run's start, as after `expctl launch --deadline 90m`
        "deadline": deadline, "deadline_at": expctl.iso(deadline), "deadline_s": a.budget_s or None, "grace_s": 60.0,
        "kill_after_s": float(cfg.get("kill_after_s") or 120), "launched_by": "nnremote", "via": "remote"})
    for key, val in (("EXP_SOURCE_HASH", a.source_hash), ("EXP_SEED", a.seed),
                     ("EXP_DEADLINE", repr(deadline) if deadline else None),
                     ("EXP_RESUME_FROM", runs / a.resume_from if a.resume_from else None)):
        if val is not None:
            env[key] = str(val)
    sup = subprocess.Popen([sys.executable, str(work / KIT_REL / "expctl.py"), "_supervise", str(run_dir)],
                           env=env, cwd=str(work), stdin=subprocess.DEVNULL, **NOWIN)
    preempt_state = {"requested": False, "signal": None}
    if os.name != "nt":  # spot preemption warning (SIGUSR1) or cancel/timeout (SIGTERM): drain & flush checkpoint
        def _on_preempt(signum, _frame):
            sig_name = "SIGUSR1" if (hasattr(signal, "SIGUSR1") and signum == signal.SIGUSR1) else "SIGTERM"
            os.environ["NN_PREEMPT_REQUESTED"] = "1"
            if not preempt_state["requested"]:
                preempt_state["requested"] = True
                preempt_state["signal"] = sig_name
                now_ts = time.time()
                quiet(expctl.write_json_atomic, run_dir / "preempt.json", {
                    "schema": "nnharness.preempt_drain/v1", "preempted": True, "signal": sig_name, "ts": round(now_ts, 3),
                })
                quiet(expctl.write_json_atomic, run_dir / "stop.json", {
                    "requested_ts": now_ts, "reason": "preemption_drain", "signal": sig_name,
                })
            try:
                sup.send_signal(signal.SIGTERM)
            except OSError:
                pass

        signal.signal(signal.SIGTERM, _on_preempt)
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _on_preempt)
    out = Path(a.out) if a.out else None
    seen, stopped = {}, False
    while True:
        try:
            sup.wait(timeout=a.every)
            break
        except subprocess.TimeoutExpired:
            pass
        if out:
            copy_out(run_dir, out, seen)
            if not stopped and (out.parent / "ctl" / "stop.json").exists():
                stopped = True
                # the stop's own --kill-after goes on to the run's supervisor (was until 2 December 2026: left out)
                grace = own_grace(expctl.read_json(out.parent / "ctl" / "stop.json"))
                expctl.write_json_atomic(run_dir / "stop.json", dict(
                    {"requested_ts": time.time()}, **({} if grace is None else {"kill_after_s": grace})))
                if os.name != "nt":
                    sup.send_signal(signal.SIGTERM)
    if out:  # the last round is retried: nothing comes after it, and the job's own disk goes with the job
        t_end = time.monotonic() + 60
        while not copy_out(run_dir, out, seen, last=True) and time.monotonic() < t_end:
            time.sleep(0.5)
    return 0


def op_start(a):
    """ssh-type target: start `_run` detached, with the named variables read from stdin, and return its pid."""
    work = Path(a.work).resolve()
    env = dict(os.environ)
    env.update({str(k): str(v) for k, v in json.load(sys.stdin).items()})
    log = open(work / "nnremote.log", "ab")
    argv = [sys.executable, str(Path(__file__).resolve()), "_run"] + a.raw[a.raw.index("_start") + 1:] \
        + ["--work", str(work)]  # absolute: the child runs in another directory than this command
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                         cwd=str(work), close_fds=True, **DETACH)
    expctl.write_json_atomic(work / ".nnremote.json", {"pid": p.pid, "proc_start": expctl.proc_start_time(p.pid),
                                                       "proc_key": expctl.proc_key(p.pid)})
    print(json.dumps({"ok": True, "pid": p.pid}))
    return 0


def op_pack(a):
    """ssh-type target: a tar stream of the run files changed since --newer, plus the remote state."""
    work = Path(a.work).resolve()
    run_dir = expctl.runs_root(work, expctl.load_config(work)) / a.id
    me = expctl.read_json(work / ".nnremote.json")
    me = me if isinstance(me, dict) else {}
    files, sums = {}, {}
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        for p in sorted(files_in(run_dir)):
            rel = p.relative_to(run_dir).as_posix()
            name = RENAME.get(rel, rel)
            if name is None or not p.is_file():
                continue
            try:
                s = p.stat()
                if max(s.st_mtime, s.st_ctime) >= a.newer:  # ctime: a renamed or copied file keeps an old mtime
                    tar.add(str(p), arcname=name, recursive=False)
                files[name] = s.st_size
                if a.sums:  # the last pull: the controller compares content before it removes this directory
                    sums[name] = digest(p)
            except OSError:
                pass
        alive = bool(me.get("pid")) and expctl.pid_alive(me["pid"]) \
            and expctl.same_process(me["pid"], me.get("proc_start"), me.get("proc_key"))
        blob = json.dumps({"now": time.time(), "alive": alive, "files": files, "sums": sums}).encode()
        info = tarfile.TarInfo(STATE)
        info.size = len(blob)
        tar.addfile(info, io.BytesIO(blob))
    return 0


# ---------------------------------------------------------------- commands

def report(root, cfg, st, r):
    d = r["dir"]
    for _ in range(50):
        if (d / "pid.json").exists() or (d / "exit.json").exists():
            break
        time.sleep(0.1)
    tool = f"{expctl.py_cmd(cfg)} {KIT_REL}/expctl.py"
    out = {"ok": True, "run_id": r["run_id"], "run_dir": expctl.rel_to(root, d), "target": r["target"],
           "type": r["type"], "hours": r["hours"], "usd_per_hour": r["rate"], "reserved_usd": r["usd"],
           "cap_usd": st["cap_usd"], "committed_usd": round(committed(ledger(root)), 4), "note": r["note"],
           # held at home because the name says credentials; remote.files sends one that is needed
           "not_sent": r.get("held") or [],
           "next": {"status": f"{tool} status --run {r['run_id']}",
                    "watch": f"{tool} watch {r['run_id']} --until terminal --max-time 25m",
                    "curve": f"{tool} curve {r['run_id']}", "stop": f"{tool} stop {r['run_id']}"}}
    print(json.dumps(expctl.clean(out), indent=1))
    return 0


def cmd_launch(a):
    root = expctl.find_root(a.root)
    cfg = expctl.load_config(root)
    st = settings(cfg)
    cmd = list(a.cmd or [])
    cmd = cmd[1:] if cmd[:1] == ["--"] else cmd
    if not cmd:
        raise Refuse("no command given; usage: nnremote.py launch --name NAME --on TARGET [--hours H] -- python train.py ...")
    tags = dict(kv.split("=", 1) for kv in (a.tag or []) if "=" in kv)
    return report(root, cfg, st, start_run(root, cfg, st, name=a.name, target=a.on, cmd=cmd, hours=a.hours,
                                           retries=a.retries, seed=a.seed, note=a.note, tags=tags))


def _mirror(a):
    root = expctl.find_root(a.root)
    cfg = expctl.load_config(root)
    d = expctl.resolve_run(root, cfg, a.run)
    man = expctl.read_json(d / "manifest.json")
    if not isinstance(man, dict) or not isinstance(man.get("remote"), dict):
        raise Refuse(f"{d.name} is not a remote run (for a local one: expctl.py resume)")
    return root, cfg, settings(cfg), d, man, expctl.load_run_safe(root, d, cfg, time.time())


def cmd_resume(a):
    root, cfg, st, d, man, run = _mirror(a)
    if run["state"] in expctl.ACTIVE_STATES:
        raise Refuse(f"{d.name} is {run['state']}; resume continues a run that has ended")
    rem = man["remote"]
    return report(root, cfg, st, start_run(
        root, cfg, st, name=man.get("name") or "run", target=a.on or rem["target"], cmd=man["cmd"],
        hours=a.hours if a.hours is not None else rem.get("hours"),
        retries=a.retries if a.retries is not None else rem.get("retries", 0), seed=man.get("seed"),
        note=f"resume of {d.name}", tags=man.get("tags"), resume_of=d, allow_code_change=a.allow_code_change))


def cmd_attach(a):
    root, _cfg, _st, d, man, _run = _mirror(a)
    rem = man["remote"]
    if (d / "exit.json").exists():
        raise Refuse(f"{d.name} has ended; there is nothing to attach to")
    pj = expctl.read_json(d / "pid.json") or {}
    if pj.get("pid") and expctl.pid_alive(pj["pid"]) \
            and expctl.same_process(pj["pid"], pj.get("proc_start"), pj.get("proc_key")):
        raise Refuse(f"the controller of {d.name} is still running")
    if rem.get("handle"):
        # A stop request that the folder holds is one from before, which the new controller does not take (see follow):
        # the answer says so, since the stop that wrote it said that the request was sent (since 2 December 2026)
        held = (d / "stop.json").exists()
        spawn_controller(root, d)
        print(json.dumps(dict({"ok": True, "run_id": d.name, "attached": True}, **({"stop_not_carried_over": (
            f"the folder holds a stop request from before the attach, which is not taken: if {d.name} is to stop, "
            f"ask again with expctl.py stop")} if held else {}))))
        return 0
    # The controller died before it recorded a remote job. If it had not begun to start one, nothing exists and
    # the reservation is released; otherwise something may exist, and the reservation stays booked in full.
    began = bool(rem.get("starting_ts"))
    usd = (rem.get("reserved_usd") or 0.0) if began else 0.0
    if rem.get("reserved_usd"):
        settle_run(root, d.name, usd, confirmed_end=not began)
    t = time.time()
    why = "the controller died before the remote run was recorded" + (
        f"; check the target for leftovers of {d.name}" if began else "; nothing was started")
    quiet((d / BUNDLE).unlink)
    expctl.write_json_atomic(d / "exit.json", {"returncode": None, "error": why, "ended_ts": t,
                                               "ended_at": expctl.iso(t), "remote": {"usd": usd}})
    print(json.dumps({"ok": True, "run_id": d.name, "attached": False, "closed": why, "booked_usd": usd}))
    return 0


_FALLBACK_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|AIzaSy[0-9A-Za-z_-]{30,}|hf_[A-Za-z0-9]{20,}"
    r"|BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY)"
)


def _scan_text_for_secrets(src, cfg):
    """Chunked streaming secret scan delegating to `nnharness._scrub.scrub_text()` (handles files >512 KiB)."""
    scrub_fn = None
    try:
        from nnharness._scrub import scrub_text as _st  # type: ignore

        scrub_fn = _st
    except ImportError:
        scrub_fn = None

    def _chunk_has_secret(text):
        if scrub_fn is not None:
            if scrub_fn(text, cfg, redact_paths=False) != text:
                return True
        return bool(_FALLBACK_SECRET_RE.search(text))

    chunk_bytes = 256 * 1024
    overlap = 256
    if isinstance(src, (bytes, bytearray)):
        total = len(src)
        if b"\x00" in src[:8192]:
            return total, False
        pos = 0
        tail = ""
        while pos < total:
            piece = src[pos:pos + chunk_bytes].decode("utf-8", "ignore")
            window = tail + piece
            if _chunk_has_secret(window):
                return total, True
            tail = piece[-overlap:] if len(piece) > overlap else piece
            pos += chunk_bytes
        return total, False

    p = Path(src)
    total = p.stat().st_size
    with open(p, "rb") as f:
        head = f.read(8192)
        if b"\x00" in head:
            return total, False
        tail = ""
        buf = head
        while True:
            rem = f.read(chunk_bytes - len(buf)) if len(buf) < chunk_bytes else b""
            data = buf + rem
            buf = b""
            if not data:
                break
            piece = data.decode("utf-8", "ignore")
            window = tail + piece
            if _chunk_has_secret(window):
                return total, True
            tail = piece[-overlap:] if len(piece) > overlap else piece
    return total, False


def cmd_dry_run(a):
    """List every file that would be bundled/uploaded to a remote target and scan for potential secrets (ROADMAP 4.8)."""
    root = expctl.find_root(a.root)
    cfg = expctl.load_config(root)
    st = settings(cfg)
    items = bundle(root, cfg, st)
    skipped = held_back(root, cfg)
    secret_hits = []
    total_bytes = 0
    for rel, src in sorted(items.items()):
        rel_s = str(rel)
        try:
            if rel_s.startswith(KIT_REL + "/") or rel_s.startswith(".claude/nnharness/"):
                total_bytes += len(src) if isinstance(src, (bytes, bytearray)) else Path(src).stat().st_size
                continue
            nbytes, hit = _scan_text_for_secrets(src, cfg)
            total_bytes += nbytes
            if hit:
                secret_hits.append(rel_s)
        except OSError:
            pass
    out = {
        "ok": len(secret_hits) == 0,
        "file_count": len(items),
        "total_bytes": total_bytes,
        "files": sorted(str(k) for k in items),
        "held_back": skipped,
        "held_back_count": len(skipped),
        "secret_warnings": secret_hits,
    }
    print(json.dumps(expctl.clean(out), indent=1))
    return 0 if out["ok"] else 1


def cmd_status(a):
    root = expctl.find_root(a.root)
    st = settings(expctl.load_config(root))
    rows = ledger(root)
    settled = {r["run"] for r in rows if r.get("event") == "settle"}
    print(json.dumps(expctl.clean({
        "cap_usd": st["cap_usd"], "committed_usd": round(committed(rows), 4),
        "open": [{"run": r["run"], "target": r.get("target"), "reserved_usd": r["usd"]} for r in rows
                 if r.get("event") == "reserve" and r["run"] not in settled],
        "targets": {k: (v or {}).get("type") for k, v in st["targets"].items()},
        "sent_env": st["env"], "sent_files": st["files"],
        "ledger": expctl.rel_to(root, ledger_path(root))}), indent=1))
    return 0


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="nnremote", description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", help="project root (default: as expctl)")
    sub = ap.add_subparsers(dest="command", metavar="{launch,resume,attach,status,dry-run}")

    s = sub.add_parser("launch", help="start a run on a remote target (asks for approval in an agent session)")
    s.add_argument("--name", required=True)
    s.add_argument("--on", required=True, help='a target from "remote" -> "targets"')
    s.add_argument("--hours", type=float, help="time limit; required for a paid target (hours x price is reserved)")
    s.add_argument("--retries", type=int, default=2, help="automatic resumes after a preemption (default 2)")
    s.add_argument("--seed", type=int)
    s.add_argument("--note")
    s.add_argument("--tag", action="append", help="key=value (repeatable)")
    s.add_argument("cmd", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_launch)

    s = sub.add_parser("resume", help="continue an ended remote run from the checkpoints in its local directory")
    s.add_argument("run")
    s.add_argument("--on")
    s.add_argument("--hours", type=float)
    s.add_argument("--retries", type=int)
    s.add_argument("--allow-code-change", action="store_true",
                   help="resume although the source differs from what the run was launched with")
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("attach", help="restart the local controller of a remote run whose controller died")
    s.add_argument("run")
    s.set_defaults(fn=cmd_attach)

    s = sub.add_parser("status", help="spending cap, committed dollars and open remote runs")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("dry-run", help="list files that a remote launch would upload and scan for secret patterns")
    s.set_defaults(fn=cmd_dry_run)

    # Omitting `help=` keeps internal daemon/transport subcommands hidden from `--help` (combined with `metavar=`).
    s = sub.add_parser("_control")
    s.add_argument("run_dir")
    s.set_defaults(fn=op_control)
    for name, fn in (("_run", op_run), ("_start", op_start)):
        s = sub.add_parser(name)
        s.add_argument("--id", required=True)
        s.add_argument("--name")
        s.add_argument("--work", required=True)
        s.add_argument("--src")
        s.add_argument("--out")
        s.add_argument("--cmd", required=True, help="hex of the JSON argument list")
        s.add_argument("--seed", type=int)
        s.add_argument("--budget-s", type=float, dest="budget_s")
        s.add_argument("--resume-from", dest="resume_from")
        s.add_argument("--source-hash", dest="source_hash")
        s.add_argument("--every", type=float, default=15.0)
        s.set_defaults(fn=fn)
    s = sub.add_parser("_pack")
    s.add_argument("--work", required=True)
    s.add_argument("--id", required=True)
    s.add_argument("--newer", type=float, default=0.0)
    s.add_argument("--sums", action="store_true")
    s.set_defaults(fn=op_pack)

    args = ap.parse_args(raw)
    if not getattr(args, "fn", None):
        ap.print_help()
        return 2
    args.raw = raw
    try:
        return args.fn(args) or 0
    except Refuse as e:
        print(json.dumps({"ok": False, "error": str(e)}, indent=1))
        return 3


if __name__ == "__main__":
    sys.exit(main())
