# FLoRa (`arXiv:2611.33896`) Looped Multi-Token Predictor Pack (`recipes/flora-floodgates`)

Implements the complete **4-Stage Lifecycle (`Plan → Train → Eval → Export`)** motivated by Suleymanzade et al., *"Looped Models are Fast Multi-Token Predictors"* (`arXiv:2611.33896`, `MisakiTaro0414/floodgates`):
1. **Plan (`nn plan`):** Declares `time_to_quality` / decode-speedup objective with hard lossless gates (`lossless_max_diff <= 1e-4`, `min_fidelity >= 0.999`, `max_vram_gb`).
2. **Train (`nn profile` + `runlog.preflight_check`):** Verifies looped recurrence weights mutate after step 1 and logs VRAM/latency constraints.
3. **Eval (`nn score --isolate`):** Independently evaluates acceptance rate, tokens/sec, and fidelity without trusting trainer self-reports.
4. **Export (`nn export-check --verify-cmd "python recipes/flora-floodgates/flora_export_verify.py --run-dir {run_dir}" --tol 1e-4`):** Verifies fresh-process reload and exact lossless token parity before deployment.

## Executable Smoke Test (PyTorch CUDA / CPU + stdlib fallback)

```bash
# Live PyTorch (uses CUDA/RTX 5090 automatically if available; runs fresh-process export + flora_export_verify.py):
python recipes/flora-floodgates/smoke_flora.py --backend auto --steps 40 --lora-steps 30 --output-dir /tmp/flora-run
python recipes/flora-floodgates/flora_export_verify.py --run-dir /tmp/flora-run

# Pure-stdlib offline contract check (no PyTorch required):
python recipes/flora-floodgates/smoke_flora.py --backend stdlib
```
