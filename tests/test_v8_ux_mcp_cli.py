#!/usr/bin/env python3
"""v8 UX, MCP 2025-11-25, WebUI Mission Control, CLI Registry, TUI, Prompt-Eval & Direct Coverage Suite (Python 3.8+, stdlib only)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitlib  # noqa: E402

KIT = kitlib.KIT
SRC = KIT / "src"
PY = sys.executable
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _load_script(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(KIT / rel_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _seed_rich_project(root: Path, name_tag: str = "p1") -> Path:
    (root / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    (root / "experiments" / "radar").mkdir(parents=True, exist_ok=True)
    (root / "experiments" / "traces" / "c1").mkdir(parents=True, exist_ok=True)
    cfg = {
        "runs_dir": "runs",
        "sealed_paths": ["data/sealed/**"],
        "sealed_tokens": ["SECRET_V8_UX_TOKEN"],
        "metric": {"name": "val/loss", "direction": "minimize"},
    }
    (root / ".claude" / "nn-training.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (root / "experiments" / "PLAN.json").write_text(
        json.dumps({"schema": "expctl.plan/v1", "goal": f"Improve {name_tag}", "hypotheses": ["lr warmup"]}),
        encoding="utf-8",
    )
    (root / "experiments" / "JOURNAL.md").write_text("# Journal\n\n- Iter 1: baseline established.\n", encoding="utf-8")
    (root / "experiments" / "radar" / "radar_brief.json").write_text(
        json.dumps({
            "schema": "nnharness.radar_brief/v1",
            "generated_at": "2026-12-05T00:00:00Z",
            "requires_human_review": True,
            "stories": [{"id": "st-1", "title": "PyTorch 2.11", "lane": "digest", "score": 0.85}],
        }),
        encoding="utf-8",
    )
    (root / "experiments" / "traces" / "c1" / "iter-001.json").write_text(
        json.dumps({
            "schema": "nnharness.trace/v1",
            "campaign": "c1",
            "iteration": 1,
            "commit": "abcdef1",
            "verdict": "keep",
            "score": 0.42,
            "hypothesis": "cosine schedule improved validation",
            "stdout_tail": "step 10 val/loss=0.42",
        }),
        encoding="utf-8",
    )
    for rid, loss in (("r1", 0.55), ("r2", 0.42)):
        rd = root / "runs" / rid
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "manifest.json").write_text(
            json.dumps({"run_id": rid, "name": f"{name_tag}_{rid}", "created_ts": 1700000100 if rid == "r1" else 1700000200}),
            encoding="utf-8",
        )
        (rd / "result.json").write_text(
            json.dumps({"run_id": rid, "status": "ok", "val/loss": loss, "metrics": {"val/loss": loss}}),
            encoding="utf-8",
        )
        (rd / "metrics.jsonl").write_text(
            json.dumps({"step": 1, "train/loss": loss + 0.3, "val/loss": loss + 0.2}) + "\n"
            + json.dumps({"step": 10, "train/loss": loss + 0.05, "val/loss": loss}) + "\n",
            encoding="utf-8",
        )
        (rd / "stdout.log").write_text(f"run {rid} finished val/loss={loss}\n", encoding="utf-8")
    # Clean checkpoint for nn_audit_ckpt
    pt = root / "runs" / "r2" / "model.pt"
    with zipfile.ZipFile(pt, "w") as zf:
        zf.writestr("archive/data.pkl", pickle.dumps({"w": [1.0, 2.0]}, protocol=4))
    return root


# --------------------------------------------------------------------------- 1. Direct Coverage of Untested Modules

def test_entrypoints_sync_statusline_modelfactory(s: kitlib.Suite) -> None:
    from nnharness import _entrypoints

    # 1a. _entrypoints.py direct coverage (alerts, mfu, val_budget --brief, cards, plugins, kickoff)
    with tempfile.TemporaryDirectory(prefix="v8-ep-") as td:
        p = _seed_rich_project(Path(td))
        buf_a = io.StringIO()
        with redirect_stdout(buf_a):
            rc_a = _entrypoints.alerts_main(["--root", str(p), "--json"])
        buf_m = io.StringIO()
        with redirect_stdout(buf_m):
            rc_m = _entrypoints.mfu_main(["--params", "7e9", "--tok-s", "200000", "--gpu", "H100_SXM5", "--json"])
        buf_v = io.StringIO()
        with redirect_stdout(buf_v):
            rc_v = _entrypoints.val_budget_main(["--root", str(p), "--brief"])
        buf_p = io.StringIO()
        with redirect_stdout(buf_p):
            rc_p = _entrypoints.plugins_main(["--root", str(p), "--json"])
        buf_k = io.StringIO()
        with redirect_stdout(buf_k):
            rc_k = _entrypoints.kickoff_main(["--root", str(p)])
        s.check(
            rc_a in (0, 1) and json.loads(buf_a.getvalue()).get("ok") is not None
            and rc_m == 0 and json.loads(buf_m.getvalue()).get("ok") is True
            and rc_v == 0 and bool(buf_v.getvalue().strip())
            and rc_p == 0 and isinstance(json.loads(buf_p.getvalue()), dict)
            and rc_k == 0 and bool(buf_k.getvalue().strip()),
            "_entrypoints.py alerts/mfu/val_budget(--brief)/plugins/kickoff executed cleanly",
            "v8.ux.entrypoints_direct",
        )

    # 1b. tools/sync_kit_data.py collect_expected & check_sync (isolated temp dest; never mutates repo!)
    sync_mod = _load_script("v8_sync_kit_data", "tools/sync_kit_data.py")
    expected = sync_mod.collect_expected(KIT)
    with tempfile.TemporaryDirectory(prefix="v8-sync-check-") as td:
        chk = sync_mod.check_sync(KIT, Path(td) / "empty_dest")
        s.check(
            len(expected) >= 20
            and "install.py" in expected
            and ".claude/hooks/nn_guard.py" in expected
            and chk.get("ok") is False
            and len(chk.get("missing") or []) >= 20,
            f"sync_kit_data.py tracks {len(expected)} kit files & check_sync detects missing files cleanly",
            "v8.ux.sync_kit_data_check",
        )

    # 1c. .claude/hooks/nn_statusline.py direct unit + live subprocess
    sl_mod = _load_script("v8_statusline", ".claude/hooks/nn_statusline.py")
    with tempfile.TemporaryDirectory(prefix="v8-sl-") as td:
        p = _seed_rich_project(Path(td))
        act = p / "runs" / "r_active"
        act.mkdir(parents=True)
        (act / "pid.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        (act / "manifest.json").write_text(json.dumps({"run_id": "r_active", "name": "live_run", "pid": os.getpid()}), encoding="utf-8")
        (act / "heartbeat.json").write_text(
            json.dumps({"ts": time.time(), "step": 50, "total_steps": 100, "eta_s": 120, "metrics": {"val/loss": 0.314}}),
            encoding="utf-8",
        )
        pay = json.dumps({"model": {"display_name": "TestModel"}, "workspace": {"project_dir": str(p)}})
        proc = subprocess.run(
            [PY, str(KIT / ".claude" / "hooks" / "nn_statusline.py")],
            input=pay,
            capture_output=True,
            text=True,
            timeout=15,
        )
        out_line = (proc.stdout or "").strip()
        s.check(
            sl_mod.fmt_secs(3665) == "1h01m"
            and sl_mod.alive(os.getpid()) is True
            and proc.returncode == 0
            and "TestModel" in out_line
            and ("live_run" in out_line or "r_active" in out_line or "0.314" in out_line),
            f"nn_statusline.py formatted active run cleanly: {out_line!r}",
            "v8.ux.statusline",
        )

    # 1d. recipes/autoresearch/model_factory.py ByteTokenizer, BigramLM round-trip, compute_val_bpb_from_logits
    mf = _load_script("v8_model_factory", "recipes/autoresearch/model_factory.py")
    tok = mf.ByteTokenizer()
    ids = tok.encode(mf.DEFAULT_VAL_TEXT)
    lm = mf.BigramLM(vocab_size=256, seed=7)
    res1 = mf.compute_val_bpb_from_logits(lm, ids)
    with tempfile.TemporaryDirectory(prefix="v8-mf-") as td:
        art = Path(td) / "lm.json"
        lm.save_artifact(art, {"fp": mf.dataset_fingerprint(mf.DEFAULT_VAL_TEXT)})
        lm2, meta2 = mf.BigramLM.load_artifact(art)
        res2 = mf.compute_val_bpb_from_logits(lm2, ids)
    s.check(
        tok.byte_length(ids) == len(ids)
        and len(tok.fingerprint()) == 16
        and abs(float(res1["val_bpb"]) - float(res2["val_bpb"])) < 1e-9
        and float(res1["val_bpb"]) > 0.0
        and meta2.get("fp") == mf.dataset_fingerprint(mf.DEFAULT_VAL_TEXT),
        f"autoresearch model_factory ByteTokenizer + BigramLM round-trip parity val_bpb={res1['val_bpb']:.6f}",
        "v8.ux.autoresearch_model_factory",
    )


# --------------------------------------------------------------------------- 2. MCP 2025-11-25 Protocol & 7 New Tools

def test_mcp_2025_11_25_and_new_tools(s: kitlib.Suite) -> None:
    from nnharness import mcp_server

    with tempfile.TemporaryDirectory(prefix="v8-mcp-") as td:
        p = _seed_rich_project(Path(td))
        snap_before = sorted(str(x.relative_to(p)) for x in p.rglob("*"))

        init_r = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        })
        caps = (init_r or {}).get("result", {}).get("capabilities", {})
        prompts_r = mcp_server.handle_request(p, {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        p_get = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "prompts/get",
            "params": {"name": "review_candidate_q1_q2", "arguments": {"baseline": "r1", "candidate": "r2"}},
        })
        tmpl_r = mcp_server.handle_request(p, {"jsonrpc": "2.0", "id": 4, "method": "resources/templates/list"})
        res_run = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "nn://runs/r2"},
        })
        res_rad = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "resources/read",
            "params": {"uri": "nn://radar/digest"},
        })
        comp_r = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/resource", "uri": "nn://runs/{run_id}"},
                "argument": {"name": "run_id", "value": "r"},
            },
        })
        comp_vals = ((comp_r or {}).get("result", {}).get("completion") or {}).get("values") or []
        s.check(
            (init_r or {}).get("result", {}).get("protocolVersion") == "2025-11-25"
            and all(k in caps for k in ("tools", "resources", "prompts", "completions"))
            and len((prompts_r or {}).get("result", {}).get("prompts") or []) == 4
            and bool((p_get or {}).get("result", {}).get("messages"))
            and len((tmpl_r or {}).get("result", {}).get("resourceTemplates") or []) == 6
            and "r2" in json.dumps(res_run)
            and "PyTorch 2.11" in json.dumps(res_rad)
            and "r1" in comp_vals and "r2" in comp_vals,
            f"MCP 2025-11-25 initialize/prompts/templates/completion verified (comp={comp_vals})",
            "v8.ux.mcp_2025_11_25_primitives",
        )

        # Call all 7 new read-only tools + check outputSchema + isError on missing run
        new_tool_calls = [
            ("nn_compare_runs", {"a": "r1", "b": "r2"}),
            ("nn_run_detail", {"run_id": "r2", "tail_lines": 10}),
            ("nn_doctor", {}),
            ("nn_grader_vaccine", {}),
            ("nn_audit_ckpt", {"path": "runs/r2/model.pt"}),
            ("nn_plan_journal", {"journal_lines": 20}),
            ("nn_radar_digest", {}),
        ]
        all_ok = True
        failed_tools: List[str] = []
        for idx, (tname, targs) in enumerate(new_tool_calls, start=20):
            resp = mcp_server.handle_request(p, {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tname, "arguments": targs},
            })
            res = (resp or {}).get("result") or {}
            if not isinstance(res.get("structuredContent"), dict) or res.get("isError") is True:
                all_ok = False
                failed_tools.append(f"{tname}:{resp}")

        # Missing run triggers isError or JSON-RPC error cleanly
        err_r = mcp_server.handle_request(p, {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "nn_run_detail", "arguments": {"run_id": "does_not_exist"}},
        })
        err_flagged = bool(
            isinstance(err_r, dict)
            and (
                "error" in err_r
                or ((err_r.get("result") or {}).get("isError") is True)
            )
        )
        snap_after = sorted(str(x.relative_to(p)) for x in p.rglob("*"))
        s.check(
            all_ok and err_flagged and snap_before == snap_after,
            f"all 7 new MCP tools returned structuredContent with zero disk writes (failed={failed_tools})",
            "v8.ux.mcp_7_new_tools_and_iserror",
        )


# --------------------------------------------------------------------------- 3. WebUI 6 New Endpoints + Multi-Root Mission Control

def test_webui_6_endpoints_and_mission_control(s: kitlib.Suite) -> None:
    from nnharness import webui

    with tempfile.TemporaryDirectory(prefix="v8-ui1-") as td1, tempfile.TemporaryDirectory(prefix="v8-ui2-") as td2:
        p1 = _seed_rich_project(Path(td1), "proj_alpha")
        p2 = _seed_rich_project(Path(td2), "proj_beta")
        srv = webui.create_server(p1, host="127.0.0.1", port=0, extra_roots=[p2])
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _get_json(path: str) -> Any:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=8) as r:
                    assert r.status == 200
                    return json.loads(r.read().decode("utf-8"))

            roots_j = _get_json("/api/roots")
            root_ids = [item["id"] for item in (roots_j.get("roots") or [])]
            curve_j = _get_json("/api/curve/r2")
            comp_j = _get_json("/api/compliance")
            rad_j = _get_json("/api/radar")
            run_j = _get_json("/api/run/r2")
            tr_j = _get_json("/api/traces")
            cmp_j = _get_json("/api/compare?a=r1&b=r2")
            # Cross-project Mission Control switch to p2
            other_id = [rid for rid in root_ids if rid != roots_j.get("default")][0]
            p2_state = _get_json(f"/api/state?project={other_id}")

            # Unknown project rejected with HTTP 400
            bad_proj_status = 0
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?project=evil_unlisted", timeout=5)
            except urllib.error.HTTPError as he:
                bad_proj_status = he.code

            # SSE ?once=1 stream
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events?once=1", timeout=8) as r_sse:
                ct_sse = r_sse.headers.get("Content-Type", "")
                sse_body = r_sse.read().decode("utf-8", errors="replace")

            s.check(
                len(root_ids) == 2
                and bad_proj_status == 400
                and curve_j.get("ok") is True
                and comp_j.get("ok") is True
                and rad_j.get("ok") is True
                and run_j.get("ok") is True and run_j.get("run_id") == "r2"
                and tr_j.get("ok") is True
                and cmp_j.get("ok") is True
                and p2_state.get("ok") is True
                and "text/event-stream" in ct_sse and "event: state" in sse_body,
                f"WebUI Mission Control (/api/roots={len(root_ids)}, bad=400), 6 new endpoints & SSE verified",
                "v8.ux.webui_mission_control_and_endpoints",
            )
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


# --------------------------------------------------------------------------- 4. demo_cpu.py & templates.py (--install / --vaccine)

def test_demo_and_templates_flags(s: kitlib.Suite) -> None:
    from nnharness import templates

    # 4a. demo_cpu.py --help and --keep-dir --json
    r_help = subprocess.run([PY, str(KIT / "benchmarks" / "demo_cpu.py"), "--help"], capture_output=True, text=True, timeout=30)
    td_keep = Path(tempfile.mkdtemp(prefix="v8-demo-keep-"))
    try:
        keep_dir = td_keep / "kept_demo"
        r_keep = subprocess.run(
            [PY, str(KIT / "benchmarks" / "demo_cpu.py"), "--json", "--keep-dir", str(keep_dir)],
            capture_output=True,
            text=True,
            timeout=240,
        )
        out_j = json.loads(r_keep.stdout) if r_keep.returncode == 0 and r_keep.stdout.strip() else {}
        rep_files = out_j.get("report_files") or []
        kept_ok = (
            out_j.get("reports_kept") is True
            and (keep_dir / "demo-project" / "runs").is_dir()
            and len(rep_files) >= 2
            and all(Path(rf).is_file() for rf in rep_files)
        )
    finally:
        shutil.rmtree(td_keep, ignore_errors=True)
    s.check(
        r_help.returncode == 0 and "--keep-dir" in (r_help.stdout or "")
        and r_keep.returncode == 0 and out_j.get("ok") is True and kept_ok,
        "demo_cpu.py --help and --keep-dir --json verified",
        "v8.ux.demo_cpu_flags",
    )

    # 4b. templates.init_project(..., install_kit=True, run_vaccine=True)
    with tempfile.TemporaryDirectory(prefix="v8-tmpl-") as td:
        tdir = Path(td) / "my_perf_proj"
        res = templates.init_project(
            "perf",
            tdir,
            init_git=False,
            install_kit=True,
            agents="claude",
            sandbox="none",
            run_vaccine=True,
        )
        vac = res.get("vaccine") or {}
        failed_probes = [
            f"{p.get('name')}:{p.get('detail', '')}"
            for p in (vac.get("probes") or [])
            if not p.get("passed")
        ]
        s.check(
            res.get("ok") is True
            and (tdir / ".claude" / "hooks" / "nn_guard.py").is_file()
            and vac.get("ok") is True,
            f"templates.init_project(perf, install_kit=True, run_vaccine=True) OK (vaccine_ok={vac.get('ok')}, failed={failed_probes})",
            "v8.ux.templates_install_and_vaccine",
        )


# --------------------------------------------------------------------------- 5. CLI COMMAND_REGISTRY, Completion, TUI & Prompt-Eval

def test_cli_registry_tui_and_prompt_eval(s: kitlib.Suite) -> None:
    from nnharness import cli, prompt_eval, tui

    # 5a. COMMAND_REGISTRY & non-greedy _extract_root_flag & typo suggestion & completions
    reg = getattr(cli, "COMMAND_REGISTRY", None)
    want_cmds = {"status", "radar", "card", "ablate", "eval-compare", "lineage", "top", "completion", "kickoff", "plugins", "prompt-eval", "setup"}
    # Non-greedy _extract_root_flag: `--name --root foo` must NOT consume `--root` as leading root!
    root_val, rest_args = cli._extract_root_flag(["status", "--name", "--root", "foo"])
    non_greedy_ok = (root_val is None) and ("--root" in rest_args)

    buf_help = io.StringIO()
    with redirect_stdout(buf_help):
        rc_help = cli.main(["--help"])
    buf_hsub = io.StringIO()
    with redirect_stdout(buf_hsub):
        rc_hsub = cli.main(["help", "status"])
    buf_typo_out, buf_typo_err = io.StringIO(), io.StringIO()
    with redirect_stdout(buf_typo_out), redirect_stderr(buf_typo_err):
        rc_typo = cli.main(["staus"])
    typo_msg = buf_typo_out.getvalue() + buf_typo_err.getvalue()

    comp_ok = True
    for shell in ("bash", "zsh", "fish", "powershell"):
        b_c = io.StringIO()
        with redirect_stdout(b_c):
            rc_c = cli.main(["completion", shell])
        if rc_c != 0 or "status" not in b_c.getvalue():
            comp_ok = False

    s.check(
        isinstance(reg, dict) and want_cmds.issubset(set(reg.keys()))
        and non_greedy_ok
        and rc_help == 0 and "radar" in buf_help.getvalue()
        and rc_hsub == 0 and "status" in buf_hsub.getvalue().lower()
        and rc_typo == 2 and "status" in typo_msg
        and comp_ok,
        f"cli COMMAND_REGISTRY ({len(reg) if isinstance(reg, dict) else 0} cmds), non-greedy --root, help <cmd>, typo suggestion & 4 shell completions OK",
        "v8.ux.cli_registry_and_completions",
    )

    # 5b. tui.py pure-stdlib cockpit (`render_frame` + `main --once`)
    with tempfile.TemporaryDirectory(prefix="v8-tui-") as td:
        p = _seed_rich_project(Path(td))
        frame = tui.render_frame(p, width=100, ascii_only=True)
        buf_t = io.StringIO()
        with redirect_stdout(buf_t):
            rc_t = tui.main(["--root", str(p), "--once", "--ascii"])
        s.check(
            rc_t == 0 and len(frame) > 100 and "r2" in frame and len(buf_t.getvalue()) > 100,
            f"tui.py rendered pure-stdlib cockpit cleanly ({len(frame)} chars)",
            "v8.ux.tui_cockpit",
        )

    # 5c. prompt_eval.py audit, trace harvesting & report
    aud = prompt_eval.audit_prompts(KIT)
    rep = prompt_eval.report_prompt_eval(KIT)
    with tempfile.TemporaryDirectory(prefix="v8-pe-") as td:
        p = _seed_rich_project(Path(td))
        (p / ".claude" / "state" / "guard.log").write_text(
            json.dumps({
                "ts": "2026-12-05T00:00:00Z",
                "decision": "ask",
                "rule_ids": ["G-CREDENTIAL"],
                "tool": "Read",
                "reason": "SECRET_V8_UX_TOKEN blocked on .env",
            }) + "\n",
            encoding="utf-8",
        )
        harv = prompt_eval.harvest_traces(p, out_path=p / "gepa_traces.jsonl")
        harv_txt = (p / "gepa_traces.jsonl").read_text(encoding="utf-8") if (p / "gepa_traces.jsonl").is_file() else ""
        s.check(
            aud.get("ok") is True
            and rep.get("ok") is True
            and harv.get("ok") is True
            and "SECRET_V8_UX_TOKEN" not in harv_txt,
            f"prompt_eval audit/report/harvest OK (files={len(aud.get('files') or [])}, zero sealed leak)",
            "v8.ux.prompt_eval",
        )


def main() -> int:
    s = kitlib.Suite("v8_ux_mcp_cli")
    test_entrypoints_sync_statusline_modelfactory(s)
    test_mcp_2025_11_25_and_new_tools(s)
    test_webui_6_endpoints_and_mission_control(s)
    test_demo_and_templates_flags(s)
    test_cli_registry_tui_and_prompt_eval(s)
    return s.summary()


if __name__ == "__main__":
    sys.exit(main())
