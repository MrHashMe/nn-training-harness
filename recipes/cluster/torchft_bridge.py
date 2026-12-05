"""Opt-In TorchFT Elastic Quorum & Peer-Recovery Bridge (`recipes/cluster/torchft_bridge.py`).

Pure Python 3.8+ standard library (`dependencies = []`; imports `torchft` strictly lazily if installed).
Logs replica-group quorum changes, ejected ranks, and checkpoint-less peer recoveries directly into
`RunLog` / `metrics.jsonl` so `nnharness.telemetry` accurately credits elastic goodput instead of
misclassifying node dropout as a failed training run.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class TorchFTBridge:
    """Zero-dep event bridge translating TorchFT Manager quorum/recovery callbacks into RunLog records."""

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

    def on_rank_ejected(self, *, step: int, rank: int, reason: str, xid: Optional[int] = None) -> Dict[str, Any]:
        if int(rank) not in self.ejected_ranks:
            self.ejected_ranks.append(int(rank))
        return self._emit(
            "rank_ejected",
            step,
            {"rank": int(rank), "reason": str(reason)[:240], "xid": int(xid) if xid is not None else None},
        )

    def summary(self) -> Dict[str, Any]:
        return {
            "replica_group_id": self.replica_group_id,
            "quorum_resizes": self.quorum_resizes,
            "peer_recoveries": self.peer_recoveries,
            "ejected_ranks": list(self.ejected_ranks),
        }
