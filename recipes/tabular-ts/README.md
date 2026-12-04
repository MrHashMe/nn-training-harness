# 2026 SOTA Tabular & Time-Series Pack (`recipes/tabular-ts`)

Isolated `uv` pack combining AutoGluon v1.6 (`extreme` / `chronos2`), the GBDT Triad (XGBoost 3.4, LightGBM 4.7 from `lightgbm-org/LightGBM`, CatBoost 1.2), and Weco AIDE ML under strict leak & license controls:
- **Leak protection:** Run `nn audit-splits --key entity_id --target-col y --auc-threshold 0.90 --time-col ts --label-leak-cmd "..."` before training.
- **License protection:** `license_guard.py` blocks accidental production use of **TabPFN-2.5/3/3.5 non-commercial checkpoints** when `commercial_use: true` (Apache-2.0 code != commercial weights!).
