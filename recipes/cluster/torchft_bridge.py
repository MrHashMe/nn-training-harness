"""Opt-In TorchFT Elastic Quorum & Peer-Recovery Bridge (`recipes/cluster/torchft_bridge.py`).

Pure Python 3.8+ standard library (`dependencies = []`; imports `torchft` strictly lazily if installed).
Logs replica-group quorum changes, ejected ranks (including optional NVIDIA XID codes), and
checkpoint-less peer recoveries into `<run_dir>/torchft_events.jsonl`.

Telemetry Consumption Contract (`src/nnharness/telemetry.py`):
  - `telemetry.parse_flight_recorder_dump(..., run_dir=<run_dir>)` automatically ingests
    `<run_dir>/torchft_events.jsonl` to distinguish TorchFT-recovered rank ejections
    (`elastic_quorum_recovered: True`, `failure_class: "infra_elastic_recovered"`) from
    unrecovered NCCL collective hangs (`infra_collective_hang`).
  - `telemetry.parse_nvidia_hardware_faults(..., run_dir=<run_dir>)` automatically merges
    any `rank_ejected` events carrying an NVIDIA `xid` code into `xid_events`, `affected_nodes`,
    and `slurm_exclude_hint`.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class TorchFTBridge:
    """Zero-dep event bridge translating TorchFT Manager quorum/recovery callbacks into `torchft_events.jsonl`."""

    def __init__(self, run_dir: Path, *, replica_group_id: int = 0, world_size: int = 1) -> None:
        self.run_dir = Path(run_dir)
        self.replica_group_id = int(replica_group_id)
        self.world_size = max(1, int(world_size))
        self.events_path = self.run_dir / "torchft_events.jsonl"
        self.quorum_resizes = 0
        self.peer_recoveries = 0
        self.ejected_ranks: List[int] = []

    def _emit(self, event_type: str, step: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        rec = {
            "schema": "nnharness.torchft_event/v1",
            "t": round(time.time(), 3),
            "step": int(step),
            "replica_group_id": self.replica_group_id,
            "event": event_type,
            **payload,
        }
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with open(self.events_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def on_quorum(self, *, step: int, active_replicas: int, total_replicas: int, shrink_only: bool = False) -> Dict[str, Any]:
        self.quorum_resizes += 1
        return self._emit(
            "quorum_update",
            step,
            {
                "active_replicas": int(active_replicas),
                "total_replicas": int(total_replicas),
                "shrink_only": bool(shrink_only),
                "availability_ratio": round(float(active_replicas) / float(max(1, total_replicas)), 4),
            },
        )

    def on_peer_recovery(self, *, step: int, source_replica: int, duration_s: float, checkpointless: bool = True) -> Dict[str, Any]:
        self.peer_recoveries += 1
        return self._emit(
            "peer_recovery",
            step,
            {
                "source_replica": int(source_replica),
                "duration_s": round(max(0.0, float(duration_s)), 4),
                "checkpointless": bool(checkpointless),
            },
        )

    def on_rank_ejected(
        self,
        *,
        step: int,
        rank: int,
        reason: str,
        xid: Optional[int] = None,
        node: Optional[str] = None,
    ) -> Dict[str, Any]:
        if int(rank) not in self.ejected_ranks:
            self.ejected_ranks.append(int(rank))
        payload: Dict[str, Any] = {
            "rank": int(rank),
            "reason": str(reason)[:240],
            "xid": int(xid) if xid is not None else None,
        }
        if node:
            payload["node"] = str(node)
        return self._emit("rank_ejected", step, payload)

    def summary(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "replica_group_id": self.replica_group_id,
            "quorum_resizes": self.quorum_resizes,
            "peer_recoveries": self.peer_recoveries,
            "ejected_ranks": list(self.ejected_ranks),
            "events_path": str(self.events_path),
        }

    @staticmethod
    def load_summary(run_dir: Path) -> Dict[str, Any]:
        """Summarize an existing `<run_dir>/torchft_events.jsonl` log."""
        p = Path(run_dir) / "torchft_events.jsonl"
        quorum_resizes = 0
        peer_recoveries = 0
        ejected_ranks: List[int] = []
        xids: List[int] = []
        events_count = 0
        if p.is_file():
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                events_count += 1
                ev = str(row.get("event") or "").lower()
                if ev == "quorum_update":
                    quorum_resizes += 1
                elif ev == "peer_recovery":
                    peer_recoveries += 1
                elif ev == "rank_ejected":
                    rk = row.get("rank")
                    if isinstance(rk, int) and not isinstance(rk, bool) and rk not in ejected_ranks:
                        ejected_ranks.append(rk)
                    xr = row.get("xid")
                    if isinstance(xr, int) and not isinstance(xr, bool) and xr not in xids:
                        xids.append(xr)
        return {
            "ok": True,
            "events_path": str(p),
            "present": p.is_file(),
            "events_count": events_count,
            "quorum_resizes": quorum_resizes,
            "peer_recoveries": peer_recoveries,
            "ejected_ranks": sorted(ejected_ranks),
            "xids_reported": sorted(xids),
        }


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for recording or summarizing TorchFT elastic quorum & peer-recovery events."""
    ap = argparse.ArgumentParser(
        prog="torchft_bridge",
        description="Record/summarize TorchFT elastic quorum, peer-recovery, and rank-ejection events for nnharness.telemetry.",
    )
    ap.add_argument("--run-dir", required=True, help="Target run directory containing torchft_events.jsonl")
    ap.add_argument("--group-id", type=int, default=0, help="Replica group ID (default: 0)")
    ap.add_argument("--world-size", type=int, default=1, help="World size (default: 1)")
    sub = ap.add_subparsers(dest="subcmd")

    p_q = sub.add_parser("quorum", help="Record a quorum_update event")
    p_q.add_argument("--step", type=int, required=True)
    p_q.add_argument("--active", type=int, required=True)
    p_q.add_argument("--total", type=int, required=True)
    p_q.add_argument("--shrink-only", action="store_true")

    p_r = sub.add_parser("recovery", help="Record a peer_recovery event")
    p_r.add_argument("--step", type=int, required=True)
    p_r.add_argument("--source-replica", type=int, required=True)
    p_r.add_argument("--duration-s", type=float, required=True)
    p_r.add_argument("--checkpointed", action="store_true", help="Mark recovery as checkpoint-based rather than checkpointless")

    p_e = sub.add_parser("eject", help="Record a rank_ejected event (with optional NVIDIA XID)")
    p_e.add_argument("--step", type=int, required=True)
    p_e.add_argument("--rank", type=int, required=True)
    p_e.add_argument("--reason", required=True)
    p_e.add_argument("--xid", type=int, default=None)
    p_e.add_argument("--node", default=None)

    sub.add_parser("summary", help="Summarize torchft_events.jsonl in --run-dir")

    args = ap.parse_args(argv)
    bridge = TorchFTBridge(Path(args.run_dir), replica_group_id=args.group_id, world_size=args.world_size)
    out: Dict[str, Any]
    if args.subcmd == "quorum":
        out = bridge.on_quorum(step=args.step, active_replicas=args.active, total_replicas=args.total, shrink_only=bool(args.shrink_only))
    elif args.subcmd == "recovery":
        out = bridge.on_peer_recovery(
            step=args.step,
            source_replica=args.source_replica,
            duration_s=args.duration_s,
            checkpointless=not bool(args.checkpointed),
        )
    elif args.subcmd == "eject":
        out = bridge.on_rank_ejected(step=args.step, rank=args.rank, reason=args.reason, xid=args.xid, node=args.node)
    elif args.subcmd == "summary":
        out = TorchFTBridge.load_summary(Path(args.run_dir))
    else:
        ap.print_help()
        return 2
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
