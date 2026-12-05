#!/usr/bin/env python3
"""v8.1.0 Competitive Leap End-to-End Test Suite (Python 3.8+, stdlib only).

Covers all 7 Competitive Leap workstreams:
  1. 1-line `wandb` drop-in shim (`nnharness.wandb_shim`) + `nn wrap --wandb-shim`
  2. Safe SQL-like Query DSL (`nnharness.query`) + `nn ls --where` + `LoggedModel` (`nnharness.models`)
  3. MCP tools #20-21 (`nn_query_runs`, `nn_logged_models`) + `nn://models` resource (read-only)
  4. WebUI `/api/query`, `/api/models`, Parallel-Coordinates + Models tab + `--export-pages` & `--export-hf-space`
  5. Core-8 default `nn --help` + `nn help --all` + 1-command `nn quickstart`
  6. `MetaStrategyEvolver` + `SemanticNoveltyFilter` + `nnloop.py` volatile-suffix prefix stability
  7. `figure_audit.py` + `nn audit-figure` + `score.py`/`cards.py` integration + `requirements-build.txt` CVE fix
"""
from __future__ import annotations

import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

KIT = kitlib.KIT
SRC = KIT / "src"
PY = sys.executable
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _make_valid_png(width: int = 120, height: int = 80) -> bytes:
    """Create a valid minimal pure-stdlib RGB PNG with real multi-color plot content."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            if abs(y - int(height * (1.0 - x / max(1, width)))) <= 1:
                row.extend((34, 197, 94))
            else:
                row.extend((15 + (x % 40), 23 + (y % 40), 42))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", raw) + _chunk(b"IEND", b"")


def _http_json(url: str) -> Tuple[int, Dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _seed_v81_project(root: Path) -> Path:
    (root / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    cfg = {
        "name": "v81-demo",
        "runs_dir": "runs",
        "metric": {"name": "val/loss", "direction": "minimize", "select": "best"},
        "sealed_paths": ["data/sealed/**"],
        "sealed_tokens": ["CANARY_SECRET_V81"],
    }
    (root / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # Seed 3 runs with hyperparams, metrics, checkpoints, and verification artifacts
    run_specs = [
        ("r1-base", "base", "completed", 1, 1.95, 42.0, 0.001, 32, ["baseline", "cnn"], True, True, True),
        ("r2-good", "norm_v2", "completed", 2, 1.42, 36.0, 0.0003, 64, ["transformer", "norm"], True, True, False),
        ("r3-fail", "bad_lr", "failed", 3, 2.80, 12.0, 0.05, 16, ["experimental"], False, False, False),
    ]
    for rid, name, state, seed, loss, dur, lr, bs, tags, scored, exp_ok, signed in run_specs:
        rdir = root / "runs" / rid
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "manifest.json").write_text(
            json.dumps({
                "run_id": rid,
                "name": name,
                "state": state,
                "seed": seed,
                "tags": tags,
                "git": {"commit": "a" * 40},
            }),
            encoding="utf-8",
        )
        (rdir / "config.json").write_text(
            json.dumps({"lr": lr, "batch_size": bs, "secret_note": "CANARY_SECRET_V81"}),
            encoding="utf-8",
        )
        (rdir / "result.json").write_text(
            json.dumps({
                "state": state,
                "duration_s": dur,
                "best": {"value": loss, "step": 100, "ckpt": "best.pt"},
                "metrics": {"val/loss": loss, "mfu": 0.42 if scored else 0.11},
            }),
            encoding="utf-8",
        )
        (rdir / "metrics.jsonl").write_text(
            json.dumps({"step": 1, "t": 1.0, "val/loss": loss + 0.3}) + "\n"
            + json.dumps({"step": 100, "t": dur, "val/loss": loss}) + "\n",
            encoding="utf-8",
        )
        (rdir / "best.pt").write_bytes(b"SAFE_MOCK_CKPT_" + rid.encode("ascii"))
        if scored:
            (rdir / "score.json").write_text(
                json.dumps({
                    "schema": "expctl.score/v1",
                    "ok": True,
                    "status": "ok",
                    "run_id": rid,
                    "metric": "val/loss",
                    "direction": "minimize",
                    "source": "evaluator",
                    "value": loss,
                    "constraints_ok": True,
                }),
                encoding="utf-8",
            )
        if exp_ok:
            (rdir / "export_check.json").write_text(json.dumps({"ok": True, "max_abs_diff": 1e-6}), encoding="utf-8")
        if signed:
            (rdir / "best.pt.sig").write_text("-----BEGIN SSH SIGNATURE-----\nmock\n-----END SSH SIGNATURE-----\n", encoding="utf-8")
    return root


# --------------------------------------------------------------------------- 1. W&B Drop-In Shim
def test_wandb_shim(s: kitlib.Suite) -> None:
    from nnharness import wandb_shim

    with tempfile.TemporaryDirectory(prefix="v81-wandb-") as td:
        root = Path(td)
        rdir = root / "runs" / "wb-unit"
        old_env = os.environ.get("EXP_RUN_DIR")
        os.environ["EXP_RUN_DIR"] = str(rdir)
        try:
            run = wandb_shim.init(
                project="unit-proj",
                name="lr_sweep_1",
                config={"lr": 3e-4, "batch_size": 64, "arch": "transformer"},
                tags=["v81", "shim"],
            )
            wandb_shim.define_metric("val/loss", summary="min")
            wandb_shim.watch(object(), log="gradients")
            wandb_shim.log({"train/loss": 2.1, "val/loss": 1.9}, step=10)
            wandb_shim.log({"train/loss": 1.5, "val/loss": 1.4, "tbl": wandb_shim.Table(["k"], [[1]]), "img": wandb_shim.Image("plot.png")}, step=20)
            wandb_shim.alert(title="Check", text="Loss improving")
            art = wandb_shim.Artifact("my-model", type="model", metadata={"step": 20})
            ckpt = root / "weights.bin"
            ckpt.write_bytes(b"weights-payload")
            art.add_file(str(ckpt))
            wandb_shim.log_artifact(art)
            run.summary["final_val"] = 1.4
            wandb_shim.finish(exit_code=0)
        finally:
            if old_env is None:
                os.environ.pop("EXP_RUN_DIR", None)
            else:
                os.environ["EXP_RUN_DIR"] = old_env

        metrics_rows = [json.loads(ln) for ln in (rdir / "metrics.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        cfg_d = json.loads((rdir / "config.json").read_text(encoding="utf-8"))
        res_d = json.loads((rdir / "result.json").read_text(encoding="utf-8"))
        art_rows = [json.loads(ln) for ln in (rdir / "artifacts_manifest.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]

        s.check(
            len(metrics_rows) == 2
            and metrics_rows[-1]["step"] == 20
            and abs(metrics_rows[-1]["val/loss"] - 1.4) < 1e-9
            and cfg_d.get("lr") == 3e-4
            and res_d.get("state") == "completed"
            and len(art_rows) == 1
            and art_rows[0].get("schema") == "nnharness.wandb_artifact/v1",
            "wandb_shim direct API records metrics.jsonl, config.json, result.json & artifacts_manifest.jsonl",
            "v81.wandb.direct_api",
        )

    # 1b. End-to-end `nn wrap --wandb-shim` intercepting unmodified `import wandb` script
    with tempfile.TemporaryDirectory(prefix="v81-wrap-wb-") as td:
        proj = Path(td)
        (proj / ".claude").mkdir()
        (proj / ".claude" / "nn-training.json").write_text(
            json.dumps({"runs_dir": "runs", "metric": {"name": "val/loss", "direction": "minimize"}}),
            encoding="utf-8",
        )
        trainer = proj / "train_wb.py"
        trainer.write_text(
            "import wandb\n"
            "wandb.init(project='wrap-demo', config={'lr': 0.002})\n"
            "for s, v in [(1, 2.5), (2, 1.8), (3, 1.25)]:\n"
            "    wandb.log({'val/loss': v}, step=s)\n"
            "wandb.finish()\n",
            encoding="utf-8",
        )
        env = dict(os.environ, PYTHONPATH=str(SRC))
        r = subprocess.run(
            [PY, "-m", "nnharness.cli", "--root", str(proj), "wrap", "--wandb-shim", "--name", "wb_wrap", "--", PY, str(trainer)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        runs_found = list((proj / "runs").glob("*")) if (proj / "runs").is_dir() else []
        m_ok = False
        if runs_found:
            mp = runs_found[0] / "metrics.jsonl"
            if mp.is_file():
                rows = [json.loads(ln) for ln in mp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                m_ok = len(rows) == 3 and abs(rows[-1].get("val/loss", 0.0) - 1.25) < 1e-9
        s.check(
            r.returncode == 0 and len(runs_found) == 1 and m_ok,
            f"nn wrap --wandb-shim intercepts unmodified `import wandb` script into metrics.jsonl (rc={r.returncode})",
            "v81.wandb.wrap_cli_intercept",
        )


# --------------------------------------------------------------------------- 2. Query DSL + LoggedModel + MCP
def test_query_models_and_mcp(s: kitlib.Suite) -> None:
    from nnharness import cli, mcp_server, models, query

    with tempfile.TemporaryDirectory(prefix="v81-qm-") as td:
        proj = _seed_v81_project(Path(td))

        # 2a. Query DSL filtering, ordering, limit, dotted fields, IN/CONTAINS, scrubbing
        q1 = query.query_runs(proj, "state == 'completed' and config.lr <= 5e-4 order by metrics.val/loss asc limit 5")
        q2 = query.query_runs(proj, "tags contains 'norm' or name startswith 'ba' order by duration_s desc")
        q3 = query.query_runs(proj, "state in ('completed', 'failed') and independently_scored is true")

        # Safety bounds: deep nesting + injection must raise QuerySyntaxError
        depth_blocked = False
        try:
            query.parse_query("(" * 40 + "state == 'completed'" + ")" * 40)
        except query.QuerySyntaxError:
            depth_blocked = True

        inj_blocked = False
        try:
            query.parse_query("__import__('os').system('echo pwn')")
        except query.QuerySyntaxError:
            inj_blocked = True

        s.check(
            q1["ok"]
            and q1["schema"] == "nnharness.query_result/v1"
            and [r["run_id"] for r in q1["runs"]] == ["r2-good"]
            and "CANARY_SECRET_V81" not in json.dumps(q1)
            and q2["total_matched"] == 2
            and q3["total_matched"] == 2
            and depth_blocked
            and inj_blocked,
            "query.query_runs SQL-like DSL filters/sorts/limits/scrubs & blocks nesting/code injection",
            "v81.query.dsl_and_safety",
        )

        # 2b. `nn ls --where` and `nn query` CLI
        buf_ls = io.StringIO()
        with redirect_stdout(buf_ls):
            rc_ls = cli.main(["--root", str(proj), "ls", "--where", "metrics.val/loss < 1.6"])
        ls_obj = json.loads(buf_ls.getvalue()) if buf_ls.getvalue().strip() else {}
        ls_runs = ls_obj.get("runs") if isinstance(ls_obj, dict) else ls_obj
        buf_q = io.StringIO()
        with redirect_stdout(buf_q):
            rc_q = cli.main(["--root", str(proj), "query", "state == 'completed' order by metric asc", "--json"])
        q_obj = json.loads(buf_q.getvalue()) if buf_q.getvalue().strip() else {}
        s.check(
            rc_ls == 0
            and isinstance(ls_runs, list)
            and len(ls_runs) == 1
            and ls_runs[0]["run_id"] == "r2-good"
            and rc_q == 0
            and [r["run_id"] for r in q_obj.get("runs") or []] == ["r2-good", "r1-base"],
            "nn ls --where and nn query CLI return exact filtered/sorted runs",
            "v81.query.cli_ls_where",
        )

        # 2c. LoggedModel multi-checkpoint ontology + `nn models`
        m_all = models.collect_logged_models(proj)
        m_ver = models.collect_logged_models(proj, verified_only=True)
        by_run = {m["run_id"]: m for m in m_all["models"]}
        s.check(
            m_all["ok"]
            and m_all["schema"] == "nnharness.logged_models/v1"
            and m_all["total_models"] == 3
            and m_ver["total_models"] == 2
            and by_run["r1-base"]["signed"] is True
            and by_run["r1-base"]["export_parity_ok"] is True
            and by_run["r1-base"]["independently_scored"] is True
            and by_run["r3-fail"]["verified"] is False,
            "models.collect_logged_models tracks SHA-256, scored/export/signed badges & verified_only",
            "v81.models.ontology",
        )

        # 2d. MCP tools #20 (`nn_query_runs`) & #21 (`nn_logged_models`) + `nn://models`
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nn_query_runs", "arguments": {"expr": "state == 'completed' order by metric asc", "limit": 5}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nn_logged_models", "arguments": {"verified_only": True}}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "nn://models"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nn_query_runs", "arguments": {"expr": "((("}}},
        ]
        in_b = io.BytesIO(("\n".join(json.dumps(x) for x in reqs) + "\n").encode("utf-8"))
        out_b = io.BytesIO()
        mcp_server.serve_stdio(proj, stdin=in_b, stdout=out_b)
        resps = [json.loads(ln) for ln in out_b.getvalue().decode("utf-8").splitlines() if ln.strip()]
        r_q = resps[0]["result"]["structuredContent"]
        r_m = resps[1]["result"]["structuredContent"]
        r_res = json.loads(resps[2]["result"]["contents"][0]["text"])
        bad_q_err = (
            ("error" in resps[3] and resps[3]["error"]["code"] == -32602)
            or (isinstance(resps[3].get("result"), dict) and resps[3]["result"].get("isError") is True)
        )
        s.check(
            len(mcp_server.TOOLS) == 21
            and [r["run_id"] for r in r_q["runs"]] == ["r2-good", "r1-base"]
            and r_m["total_models"] == 2
            and r_res["total_models"] == 3
            and bad_q_err,
            "MCP exposes 21 read-only tools including nn_query_runs, nn_logged_models & nn://models",
            "v81.mcp.query_and_models",
        )


# --------------------------------------------------------------------------- 3. WebUI Cockpit + Static Site Exports
def test_webui_cockpit_and_exports(s: kitlib.Suite) -> None:
    from nnharness import webui

    with tempfile.TemporaryDirectory(prefix="v81-ui-") as td:
        root = Path(td)
        proj = _seed_v81_project(root / "proj")
        srv = webui.create_server(proj, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as resp:
                html_doc = resp.read().decode("utf-8")
            st_q, d_q = _http_json(f"http://127.0.0.1:{port}/api/query?q=state%20==%20%27completed%27")
            st_bad, d_bad = _http_json(f"http://127.0.0.1:{port}/api/query?q=(((")
            st_m, d_m = _http_json(f"http://127.0.0.1:{port}/api/models?verified_only=1")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)

        pages_dir = root / "gh_pages"
        hf_dir = root / "hf_space"
        res_pages = webui.export_static_site(proj, pages_dir, hf_space=False)
        res_hf = webui.export_static_site(proj, hf_dir, hf_space=True)
        hf_readme = (hf_dir / "README.md").read_text(encoding="utf-8")
        pages_html = (pages_dir / "index.html").read_text(encoding="utf-8")

        s.check(
            'id="curve-mode-pcoords"' in html_doc
            and 'id="runs-query-input"' in html_doc
            and 'id="tab-btn-models"' in html_doc
            and st_q == 200 and d_q["total_matched"] == 2
            and st_bad == 400 and not d_bad["ok"]
            and st_m == 200 and d_m["total_models"] == 2
            and res_pages["ok"] and (pages_dir / "index.html").is_file() and (pages_dir / "snapshot.json").is_file() and (pages_dir / ".nojekyll").is_file()
            and "CANARY_SECRET_V81" not in pages_html
            and "https://cdn." not in pages_html
            and res_hf["ok"] and "sdk: static" in hf_readme and (hf_dir / "index.html").is_file(),
            "WebUI serves /api/query, /api/models, Parallel-Coords/Models tabs & exports scrubbed Pages/HF Space bundles",
            "v81.webui.cockpit_and_exports",
        )


# --------------------------------------------------------------------------- 4. Core-8 CLI + `nn quickstart`
def test_core8_cli_and_quickstart(s: kitlib.Suite) -> None:
    from nnharness import cli

    buf_short = io.StringIO()
    with redirect_stdout(buf_short):
        rc_s = cli.main(["--help"])
    buf_all = io.StringIO()
    with redirect_stdout(buf_all):
        rc_a = cli.main(["help", "--all"])
    short_txt = buf_short.getvalue()
    all_txt = buf_all.getvalue()

    s.check(
        rc_s == 0
        and rc_a == 0
        and "Core 8 Workflow" in short_txt
        and "quickstart" in short_txt
        and "radar" in short_txt
        and "nn help --all" in short_txt
        and len(short_txt.splitlines()) < len(all_txt.splitlines())
        and "audit-figure" in all_txt
        and "determinism-check" in all_txt,
        f"Core-8 default `nn --help` ({len(short_txt.splitlines())} lines) vs `nn help --all` ({len(all_txt.splitlines())} lines)",
        "v81.cli.core8_help",
    )

    with tempfile.TemporaryDirectory(prefix="v81-qs-") as td:
        target = Path(td) / "my_qs"
        buf_qs = io.StringIO()
        with redirect_stdout(buf_qs):
            rc_qs = cli.main(["quickstart", "--template", "perf", "--dir", str(target), "--json"])
        qs_obj = json.loads(buf_qs.getvalue()) if buf_qs.getvalue().strip() else {}
        s.check(
            rc_qs == 0
            and qs_obj.get("ok") is True
            and qs_obj.get("kit_installed") is True
            and qs_obj.get("vaccine_ok") is True
            and qs_obj.get("frozen") is True
            and (target / "target.py").is_file()
            and (target / "eval.py").is_file()
            and (target / "program.md").is_file(),
            "nn quickstart scaffolds 3-file autoresearch folder + installs guard + 7/7 vaccine + freeze",
            "v81.cli.quickstart",
        )


# --------------------------------------------------------------------------- 5. MetaStrategyEvolver & SemanticNoveltyFilter
def test_evolver_and_semantic_novelty(s: kitlib.Suite) -> None:
    from nnharness.search import MetaStrategyEvolver, SemanticNoveltyFilter

    # 5a. SemanticNoveltyFilter catches renames + loop-vs-listcomp semantic rewrite + embed_fn
    base_fn = (
        "def transform(xs):\n"
        "    out = []\n"
        "    for x in xs:\n"
        "        if x > 0:\n"
        "            out.append(x * 2 + 1)\n"
        "    return out\n"
    )
    rename_fn = (
        "def compute_values(items):\n"
        "    # comment padding\n"
        "    res = []\n"
        "    for v in items:\n"
        "        if v > 0:\n"
        "            res.append(v * 2 + 1)\n"
        "    return res\n"
    )
    comp_fn = (
        "def transform(xs):\n"
        "    return [x * 2 + 1 for x in xs if x > 0]\n"
    )
    distinct_fn = (
        "import math\n"
        "def softmax(logits):\n"
        "    m = max(logits)\n"
        "    exps = [math.exp(z - m) for z in logits]\n"
        "    t = sum(exps)\n"
        "    return [e / t for e in exps]\n"
    )
    snf = SemanticNoveltyFilter(threshold=0.80)
    snf.register(base_fn, "base")
    c_ren = snf.check(rename_fn)
    c_comp = snf.check(comp_fn)
    c_dist = snf.check(distinct_fn)
    # Hyperparameter numeric change (e.g. multiplier 2 -> 5) must NOT be misclassified as a clone!
    hparam_fn = base_fn.replace("x * 2 + 1", "x * 5 + 3")
    c_hparam = snf.check(hparam_fn)
    # Round-trip serialization
    snf2 = SemanticNoveltyFilter.from_dict(snf.to_dict())
    # Custom embedding hook test
    snf_emb = SemanticNoveltyFilter(threshold=0.90, embed_fn=lambda txt: [1.0, 0.0] if "alpha" in txt else [0.0, 1.0])
    snf_emb.register("alpha variant one", "e1")
    emb_dup = snf_emb.check("alpha completely different wording")

    s.check(
        not c_ren["novel"]
        and not c_comp["novel"]
        and c_hparam["novel"]
        and c_dist["novel"]
        and not snf2.check(rename_fn)["novel"]
        and not emb_dup["novel"]
        and emb_dup["signals"]["embed_cosine"] == 1.0,
        f"SemanticNoveltyFilter catches rename ({c_ren['max_similarity']}), loop/comp ({c_comp['max_similarity']}), allows hparam sweep ({c_hparam['max_similarity']}) & distinct ({c_dist['max_similarity']})",
        "v81.search.semantic_novelty",
    )

    # 5b. MetaStrategyEvolver adapts to high-yield arm + stagnation auto-shift + atomic persistence
    with tempfile.TemporaryDirectory(prefix="v81-mse-") as td:
        mse = MetaStrategyEvolver(seed=42, stall_shift_after=3)
        for _ in range(4):
            sel = mse.select(stall_streak=0)
            mse.observe(sel["arm"], kept=(sel["arm"] == "hyperparam_sweep"), gain=0.15 if sel["arm"] == "hyperparam_sweep" else 0.0, usd=0.05)
        for _ in range(6):
            mse.observe("hyperparam_sweep", kept=True, gain=0.18, usd=0.04)
            mse.observe("minimal_diff", kept=False, gain=0.0, usd=0.05)
        lead = mse.summary()["leading_arm"]
        # Trigger stagnation auto-shift after forcing last_arm='hyperparam_sweep'
        mse._last_arm = "hyperparam_sweep"
        shifted = mse.select(stall_streak=4)
        p = Path(td) / "strategy_bandit.json"
        mse.save(p)
        mse_re = MetaStrategyEvolver.load(p)
        s.check(
            lead == "hyperparam_sweep"
            and shifted["reason"] == "stagnation_auto_shift"
            and shifted["arm"] != "hyperparam_sweep"
            and mse_re.summary()["leading_arm"] == "hyperparam_sweep"
            and mse_re.to_dict()["schema"] == "nnharness.meta_strategy/v1",
            f"MetaStrategyEvolver converges to leading arm ({lead}), auto-shifts on stall ({shifted['arm']}), and round-trips",
            "v81.search.meta_strategy_evolver",
        )

    # 5c. nnloop.py MetaStrategyEvolver prompt injection stays strictly in volatile suffix (prefix_stable_ratio == 1.0)
    import importlib.util
    spec = importlib.util.spec_from_file_location("nnloop_v81", str(KIT / ".claude/skills/nn-training/scripts/nnloop.py"))
    assert spec is not None and spec.loader is not None
    nnloop_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nnloop_mod)
    with tempfile.TemporaryDirectory(prefix="v81-loop-pfx-") as td:
        lp = Path(td)
        (lp / ".claude").mkdir()
        (lp / "experiments" / "loop" / "c1").mkdir(parents=True)
        lcfg = {
            "runs_dir": "runs",
            "metric": {"name": "val/loss", "direction": "minimize"},
            "loop": {
                "task": "Lower loss",
                "train_command": [PY, "train.py"],
                "eval_command": [PY, "eval.py"],
                "direction": "minimize",
                "seeds": [1],
                "run_budget_s": 30,
                "editable_paths": ["train.py"],
            },
        }
        (lp / ".claude" / "nn-training.json").write_text(json.dumps(lcfg), encoding="utf-8")
        camp = nnloop_mod.Campaign(lp, lcfg, "c1", type("A", (), {"root": str(lp)})())
        camp.st = {
            "campaign": "c1",
            "agent": "codex",
            "base_commit": "0" * 40,
            "kept_commit": "0" * 40,
            "start_mean": 2.0,
            "margin": 0.01,
            "baseline": {"mean": 2.0, "scores": {"1": 2.0}},
            "hypotheses": [],
            "iteration": 0,
        }
        camp.lineage = lambda: {"0" * 40}
        camp.curve = lambda: ""
        p1, s1 = camp._build_worker_prompt_parts(strategy_ctx=MetaStrategyEvolver().select(stall_streak=0))
        p2, s2 = camp._build_worker_prompt_parts(strategy_ctx={"arm": "structural_refactor", "reason": "stagnation_auto_shift", "temperature_hint": "high", "guidance": "STRATEGY=structural_refactor: try a new architecture."})
        s.check(
            p1 == p2
            and "MetaStrategyEvolver guidance" not in p1
            and "MetaStrategyEvolver guidance" in s1
            and "structural_refactor" in s2,
            "nnloop MetaStrategyEvolver injects strictly into volatile suffix (100% KV-cache prefix stability preserved)",
            "v81.loop.meta_strategy_prefix_stable",
        )


# --------------------------------------------------------------------------- 6. Figure Auditor + Score/Card Integration + CVE Hygiene
def test_figure_audit_and_supply_chain(s: kitlib.Suite) -> None:
    from nnharness import cards, figure_audit, score

    with tempfile.TemporaryDirectory(prefix="v81-fig-") as td:
        root = Path(td)
        # 6a. Good SVG, XSS SVG, blank SVG, overlapping-text SVG, good PNG, corrupt PNG, VLM hook
        good_svg = root / "good.svg"
        good_svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="500" height="300">'
            '<line x1="50" y1="250" x2="460" y2="250" stroke="#333"/>'
            '<line x1="50" y1="20" x2="50" y2="250" stroke="#333"/>'
            '<polyline points="50,230 200,140 460,60" fill="none" stroke="#22c55e" stroke-width="2"/>'
            '<text x="250" y="285">Training Steps</text>'
            '<text x="15" y="130">Val Loss</text>'
            '</svg>',
            encoding="utf-8",
        )
        xss_svg = root / "xss.svg"
        xss_svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200"><script>alert(1)</script><rect width="10" height="10"/></svg>',
            encoding="utf-8",
        )
        overlap_svg = root / "overlap.svg"
        overlap_svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200">'
            '<line x1="0" y1="100" x2="400" y2="100"/>'
            '<text x="100" y="100">Series Alpha Label</text>'
            '<text x="102" y="101">Series Beta Label</text>'
            '</svg>',
            encoding="utf-8",
        )
        good_png = root / "good.png"
        good_png.write_bytes(_make_valid_png(240, 160))
        bad_png = root / "bad.png"
        bad_png.write_bytes(b"NOT_A_PNG_FILE")

        r_good = figure_audit.audit_figure(good_svg)
        r_xss = figure_audit.audit_figure(xss_svg)
        r_ovl = figure_audit.audit_figure(overlap_svg)
        r_png = figure_audit.audit_figure(good_png, vlm_fn=lambda p, meta: {"ok": True, "score": 0.95, "notes": ["crisp legend"]})
        r_bad = figure_audit.audit_figure(bad_png)

        s.check(
            r_good["ok"] and r_good["quality_score"] >= 0.9
            and (not r_xss["ok"]) and any(i["code"] == "SVG_UNSAFE_ACTIVE_CONTENT" for i in r_xss["issues"])
            and any(w["code"] == "TEXT_OVERLAP" for w in r_ovl["warnings"])
            and r_png["ok"] and r_png["vlm_review"]["score"] == 0.95
            and (not r_bad["ok"]) and any(i["code"] == "INVALID_PNG_SIGNATURE" for i in r_bad["issues"]),
            "figure_audit validates clean SVG/PNG, blocks XSS/corrupt PNG, flags label overlap & runs VLM hook",
            "v81.figure_audit.core",
        )

        # 6b. Wired into score.py -> score.json -> cards.py Reproducibility Card
        proj = root / "proj"
        (proj / ".claude" / "state").mkdir(parents=True)
        rdir = proj / "runs" / "r1"
        rdir.mkdir(parents=True)
        (rdir / "manifest.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
        (rdir / "result.json").write_text(json.dumps({"state": "completed", "duration_s": 5.0}), encoding="utf-8")
        (rdir / "plot.svg").write_text(good_svg.read_text(encoding="utf-8"), encoding="utf-8")
        (proj / "ev.py").write_text("print('1.23')\n", encoding="utf-8")
        cfg = {
            "name": "fig-proj",
            "runs_dir": "runs",
            "metric": {"name": "val/loss", "direction": "minimize"},
            "evaluator": {"command": [PY, "ev.py"]},
        }
        (proj / ".claude" / "nn-training.json").write_text(json.dumps(cfg), encoding="utf-8")
        srec = score.score_run(proj, cfg, rdir, allow_tampered=True, visual_artifacts=["plot.svg"])
        card_out = cards.generate_card(proj, fmt="md")
        s.check(
            srec["ok"]
            and len(srec.get("figure_audits") or []) == 1
            and srec["figure_audits"][0]["ok"] is True
            and "## Figure & Plot Quality Audits" in card_out["content"]
            and "plot.svg" in card_out["content"],
            "score_run attaches figure_audits to score.json & cards.py renders Figure Quality Audits section",
            "v81.figure_audit.score_and_cards",
        )

    # 6c. OpenSSF Scorecard CVE fix verified in requirements-build.txt (`setuptools>=84.1.0` with sha256 hashes)
    req_txt = (KIT / "requirements-build.txt").read_text(encoding="utf-8")
    m_st = re.search(r"setuptools==(\d+)\.(\d+)\.(\d+)", req_txt)
    ver_tuple = tuple(int(g) for g in m_st.groups()) if m_st else (0, 0, 0)
    s.check(
        ver_tuple >= (84, 1, 0) and "--hash=sha256:" in req_txt,
        f"requirements-build.txt pins hash-verified setuptools=={'.'.join(map(str, ver_tuple))} (>=84.1.0, closes Scorecard CVEs)",
        "v81.security.setuptools_cve_fixed",
    )


def main() -> int:
    s = kitlib.Suite("v8.1.0 Competitive Leap Suite")
    test_wandb_shim(s)
    test_query_models_and_mcp(s)
    test_webui_cockpit_and_exports(s)
    test_core8_cli_and_quickstart(s)
    test_evolver_and_semantic_novelty(s)
    test_figure_audit_and_supply_chain(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
