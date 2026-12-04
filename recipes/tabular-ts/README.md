# Tabular & Time-Series Guard Pack (`recipes/tabular-ts`)

> **Pack Tier — Lightweight Verifier Checker / Guard Stub:** Ships `license_guard.py` (a pure-stdlib non-commercial checkpoint license guard) plus `nn-training.task.json` and `pyproject.toml`. **No AutoGluon, Chronos-2, or GBDT training scripts are bundled here**—bring your own tabular/time-series training pipeline and gate it with `nn audit-splits` and `license_guard.py`.

Intended leak & license governance for external AutoGluon / Chronos-2 / GBDT (XGBoost, LightGBM, CatBoost) pipelines:
- **Leak protection:** Run `nn audit-splits --key entity_id --target-col y --auc-threshold 0.90 --time-col ts --label-leak-cmd "..."` before training.
- **Shipped license guard (`license_guard.py`):** Blocks accidental production use of **TabPFN-2.5/3/3.5 non-commercial checkpoints** when `commercial_use: true` (Apache-2.0 code != commercial weights!).
