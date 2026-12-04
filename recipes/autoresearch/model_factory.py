"""Trusted fixed-architecture model factory & pinned byte-level tokenizer for autoresearch compatibility.

Works in pure stdlib (for zero-dependency CPU CI parity verification) and accelerates cleanly
on PyTorch CPU/CUDA (e.g., WSL2 RTX 5090) when `--backend torch` is selected.
Because the evaluator constructs the model from this FROZEN factory and only loads validated
weight tensors/arrays from the candidate artifact, arbitrary executable code inside a checkpoint
is never executed during independent verification (Codex Rank 1 & Rank 4).
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

ARTIFACT_SCHEMA = "autoresearch.fixed_arch/v1"
UPSTREAM_REV = "228791fb499afffb54b46200aca536f79142f117"

# Deterministic pinned byte-level corpus for offline parity tests (override with external dataset file).
DEFAULT_TRAIN_TEXT = (
    "To be, or not to be, that is the question: whether 'tis nobler in the mind to suffer "
    "the slings and arrows of outrageous fortune, or to take arms against a sea of troubles.\n"
) * 24
DEFAULT_VAL_TEXT = (
    "All the world's a stage, and all the men and women merely players: they have their exits "
    "and their entrances; and one man in his time plays many parts.\n"
) * 6


class ByteTokenizer:
    """Pinned UTF-8 byte tokenizer with deterministic fingerprint (vocab_size = 256)."""

    vocab_size = 256
    name = "utf8-bytes-v1"

    def encode(self, text: str) -> List[int]:
        return list(text.encode("utf-8"))

    def byte_length(self, token_ids: Sequence[int]) -> int:
        # Each token is exactly 1 UTF-8 byte, so byte denominator is exact and invariant.
        return len(token_ids)

    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.name}:{self.vocab_size}".encode("utf-8")).hexdigest()[:16]


def dataset_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class BigramLM:
    """Trusted fixed-architecture neural-logit language model (W: [vocab, vocab] + bias [vocab]).

    Simple enough to run identically in pure Python AND PyTorch with exact numerical parity (<1e-6)
    between native forward pass and independent logit-based val_bpb verification!
    """

    def __init__(self, vocab_size: int = 256, seed: int = 42):
        self.vocab_size = int(vocab_size)
        rng = random.Random(int(seed))
        scale = 0.05
        # Sparse-friendly compact parameterization: only store rows touched or full 256x256
        self.weights: List[List[float]] = [
            [rng.uniform(-scale, scale) for _ in range(self.vocab_size)]
            for _ in range(self.vocab_size)
        ]
        self.bias: List[float] = [0.0 for _ in range(self.vocab_size)]

    def logits_for(self, token_id: int) -> List[float]:
        row = self.weights[token_id]
        b = self.bias
        return [row[j] + b[j] for j in range(self.vocab_size)]

    def save_artifact(self, path: Path, meta: Dict[str, Any]) -> None:
        obj = {
            "schema": ARTIFACT_SCHEMA,
            "architecture": "BigramLM",
            "vocab_size": self.vocab_size,
            "weights": self.weights,
            "bias": self.bias,
            "meta": meta,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")

    @classmethod
    def load_artifact(cls, path: Path) -> Tuple["BigramLM", Dict[str, Any]]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != ARTIFACT_SCHEMA:
            raise ValueError(f"Unsupported or untrusted artifact schema: {data.get('schema')!r}")
        if data.get("architecture") != "BigramLM":
            raise ValueError(f"Architecture changes require qualified inference worker; got {data.get('architecture')!r}")
        v = int(data["vocab_size"])
        w = data["weights"]
        b = data["bias"]
        if not (isinstance(w, list) and len(w) == v and all(isinstance(r, list) and len(r) == v for r in w)):
            raise ValueError("Invalid weight matrix dimensions")
        if not (isinstance(b, list) and len(b) == v):
            raise ValueError("Invalid bias vector dimensions")
        m = cls.__new__(cls)
        m.vocab_size = v
        m.weights = [[float(x) for x in r] for r in w]
        m.bias = [float(x) for x in b]
        return m, dict(data.get("meta") or {})


def compute_val_bpb_from_logits(model: BigramLM, token_ids: Sequence[int]) -> Dict[str, Any]:
    """Independent verifier calculation: obtains raw logits, computes exact cross-entropy in bits per byte.

    Never calls any trainer-supplied loss method!
    """
    if len(token_ids) < 2:
        raise ValueError("Evaluation sequence must contain at least 2 tokens")
    total_nats = 0.0
    n_pred = len(token_ids) - 1
    for i in range(n_pred):
        logits = model.logits_for(token_ids[i])
        target = token_ids[i + 1]
        m = max(logits)
        log_z = m + math.log(sum(math.exp(x - m) for x in logits))
        total_nats += log_z - logits[target]
    total_bytes = n_pred  # UTF-8 byte tokenizer: 1 token == 1 byte
    val_bpb = (total_nats / math.log(2.0)) / float(total_bytes)
    return {
        "val_bpb": round(val_bpb, 8),
        "total_nats": round(total_nats, 6),
        "total_bytes": total_bytes,
        "tokens_evaluated": n_pred,
    }
