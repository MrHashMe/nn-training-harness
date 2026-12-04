# AutoKernel & Multi-Island MAP-Elites Pack (`recipes/autokernel`)

Isolated `uv` pack combining RightNow AutoKernel v1.3 (`torch.profiler` + Amdahl scheduler + 5-stage correctness bench), Triton v3.9 + Gluon, TileLang v0.1.15, and OpenEvolve v0.4.1 / ShinkaEvolve multi-island MAP-Elites search (`nnharness.search.MapElitesArchive`):
- Every candidate kernel MUST pass all 5 stages of `bench_5stage.py` (`compile`, `shape/dtype`, `multi-seed parity <= 1e-4`, `non-pow2/zero edge cases`, `median latency`) before entering the archive.
