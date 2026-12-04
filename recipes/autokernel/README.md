# AutoKernel & Multi-Island MAP-Elites Pack (`recipes/autokernel`)

> **Pack Tier — Lightweight Verifier Checker / Guard Stub:** Ships `bench_5stage.py` (a pure-stdlib 5-stage numerical correctness & latency verification checker) plus `nn-training.task.json` and `pyproject.toml`. **No Triton, CUDA, or TileLang kernel implementations or profiler drivers are bundled here**—bring your own kernel code and wire it into `bench_5stage.py` and `nnharness.search.MapElitesArchive`.

Intended integration blueprint for RightNow AutoKernel (`torch.profiler` + Amdahl scheduler), Triton, TileLang, and multi-island MAP-Elites search (`nnharness.search.MapElitesArchive`):
- Every candidate kernel MUST pass all 5 stages of `bench_5stage.py` (`compile`, `shape/dtype`, `multi-seed parity <= 1e-4`, `non-pow2/zero edge cases`, `median latency`) before entering the archive.
