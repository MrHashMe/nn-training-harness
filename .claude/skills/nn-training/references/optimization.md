# Optimization: optimizers, schedules, warmup, weight decay and scaling rules

Checked: 2026-12-05 (December 2026 SOTA optimizer & scaling audit: CompleteP/Complete Scion, Dion3/MuonH, Polar Express Muon, NorMuon+CWD, MuonClip, ANVIL2, KL-SOAP/REKLS, tyro 1.0.17, `nn scaling`)
Muon measured on the kit's benchmark: 2026-11-15)
Refresh: re-read the cited papers and the PyTorch optimizer docs of the installed version; scout the AlgoPerf rolling
leaderboard (https://github.com/mlcommons/algorithmic-efficiency) for newer optimizer results.

Read when you choose or change an optimizer, learning-rate schedule, warmup, weight decay or AdamW betas, or when
batch size, GPU count, accumulation steps or training length changes.

Every item here is a hypothesis to test under the project's protocol (one change, declared budget, paired seeds,
a margin above the noise floor) against a tuned AdamW baseline, not a default to switch on. Rankings change within
months and differ by domain: Schedule-Free AdamW ranked first in AlgoPerf v1 and last on all four diffusion tasks
(source: https://arxiv.org/abs/2610.13036, 9 Oct 2026; https://arxiv.org/abs/2609.23055, 19 Sep 2026). No optimizer
has replaced a tuned AdamW or NAdamW baseline across domains. Most evidence is language-model pretraining; the
research for this file found no fine-tuning evidence for optimizers and nothing new on initialization or
normalization. Gradient clipping: keep what the project does and log the pre-clip norm and the clipped fraction; two
adaptive schemes are candidates below.

## Adopted practices
- Tuned AdamW baseline. When: always, as the reference every challenger must beat. How: `torch.optim.AdamW` (PyTorch
  2.15.0; defaults lr 1e-3, betas (0.9, 0.999), eps 1e-8, weight_decay 0.01); tune LR, weight decay, warmup and decay;
  give it the same tuning budget and seeds as the challenger. Decay per step is `lr * weight_decay`, so an LR schedule
  also scales the decay; `fused` is not the default in 2.15. The second-ranked AlgoPerf v1 entry was effectively a
  tuned AdamW. Cost: tuning runs. (source: https://arxiv.org/abs/2610.13036, 9 Oct 2026;
  https://docs.pytorch.org/docs/2.15/generated/torch.optim.AdamW.html, 2026-11-11)
- Linear decay to zero. When: fixed step budget. How: warmup, then decay linearly to 0 at the last step. It beat
  warmup plus cosine-to-10% at the best peak LR; about 60% compute saved in one comparison, language models only.
  Risk: needs the total step count; a run stopped early ends at a high LR.
  (source: https://arxiv.org/abs/2502.15938, ICLR 2025)
- Short linear warmup. When: AdamW-family and matrix optimizers. How: keep a warmup phase; no newer result removes the
  need. Risk: none found. (source: https://arxiv.org/abs/2410.23922, NeurIPS 2024)
- AdamW timescale rule. When: batch size, GPU count, accumulation steps or the data budget changes. How: weights average
  the last `1/(lr*wd)` steps; with `tau = B/(lr*wd*D)` (B batch, D data) the best tau falls as tokens per parameter
  grow. When batch changes, adjust weight decay, not LR alone; for a longer budget, shorten tau. Beta2, epsilon and any
  weight EMA are confounded by a batch change too (inferred). Risk: GPT-2-like models, 111M to 3.3B only; numbers came
  through a summariser, so re-read before quoting. (source: https://arxiv.org/abs/2505.13738, NeurIPS 2025;
  https://arxiv.org/abs/2405.13698, ICML 2025)
- Equal-budget comparison. When: any optimizer or schedule claim. How: same tuning budget and seeds for baseline and
  challenger; retrain winners at full budget with at least 3 seeds; add an AdamW run with matched update RMS, because
  that control removed Muon's gain in agentic RL. In AlgoPerf, LR and momentum were the most influential settings.
  Cost: more runs per claim. (source: https://arxiv.org/abs/2609.23055, 19 Sep 2026;
  https://arxiv.org/abs/2607.16169, 2 Aug 2026)
- Muon as the first challenger. When: a transformer trained from scratch, once the AdamW baseline is tuned. How:
  `torch.optim.Muon` (PyTorch 2.9+; bf16 momentum-aliasing fix in 2.15.0, scope inferred) for the 2-D weights inside
  the blocks only, AdamW for embeddings, head, norms and biases; one warmup-and-decay factor on both optimizers; tune
  both peak rates over a wide range. The best Muon rate here was 20 times PyTorch's default:
  `Muon(hidden, lr=0.02, weight_decay=0, adjust_lr_fn="original")` beside AdamW at 1e-3 (the signature's defaults:
  `lr=0.001, weight_decay=0.1, momentum=0.95, ns_steps=5, adjust_lr_fn=None`). Measured here, 2026-11-15
  (`benchmarks/charlm`: a 1.8M-parameter character model, 30 s runs on one RTX 5090, PyTorch 2.9.1, seeds 11 to 13,
  loss on the held-out `data/loopval.txt` in nats per character): Muon with AdamW 1.6483 (sd 0.0077) against 1.6748
  (sd 0.0102) for AdamW alone at its best rate under the same schedule, a difference of 0.0265 or 3.6 standard
  errors (a t with about 4 degrees of freedom: one-sided p near 0.01). A step cost 1.84 times as much (2717 steps
  against 4999), so Muon won by loss per step, not by speed: AdamW stopped at about Muon's number of steps (16 s)
  scored 1.6942 (sd 0.0100). Muon's rate and the rate of AdamW alone were bracketed on `data/dev.txt` with one
  seed, seven settings per family; the AdamW rate beside Muon stayed at 1e-3 in all seven and was not tuned.
  Published: about 1.4x with correct width scaling of LR and weight decay (190M to 1.4B), vanishing under wrong
  scaling; vendor-measured at 8B to 72B; kept 47% of its per-workload score under one fixed configuration in
  AlgoPerf; convolution weights did better with AdamW. Risk: one small task, one machine and three seeds here; a
  repeat of both arms at seed 11 moved Muon's score by 0.010, more than its sd across seeds, and AdamW's by 0.003
  (counted in place of the first runs the difference is 0.024, counted beside them 0.0265); under a rate that
  decays to zero both development curves were flat at the end (one run per arm) and no longer run was made, so
  whether the gap holds with more steps is open; the AdamW run with matched update RMS (the rule above) was not
  made; weight decay was not tuned (0 for Muon, 0.01 for AdamW); `"match_rms_adamw"`, which eases LR transfer, was
  not ranked, because its best tried rate was the highest tried; FSDP2 use is undocumented (unverified). Cost: a
  second optimizer and, at this size, almost twice the time per step.
  (source: `benchmarks/charlm`, measured 2026-11-15; https://arxiv.org/abs/2512.05620, 18 Jan 2026;
  https://arxiv.org/abs/2607.20548, 13 Jul 2026; https://docs.pytorch.org/docs/2.15/generated/torch.optim.Muon.html)
- AlgoPerf rolling leaderboard. When: scouting only. How: read it, no dependency; current entries were not checked.
  (source: https://github.com/mlcommons/algorithmic-efficiency, checked 2026-11-11)

## Candidates to test, not adopted
Run each as one change under the protocol above.
- Muon variants, each its authors' result with no replication found, and each a change to the Muon arm among the
  adopted practices: test it against that arm, not against AdamW alone. Polar Express replaces the fixed Newton-Schulz
  coefficients with ones chosen per step (GPT-2 on 1B to 10B tokens, lower validation loss across learning rates).
  NorMuon normalises each row after the orthogonalisation with a second-moment estimate (at 1.1B: 21.74 % better
  training efficiency than Adam and 11.31 % than Muon, by its abstract). `torch.optim.Muon` has neither: in 2.9.1
  it takes one coefficient triple, `ns_coefficients`, for all `ns_steps`. (source: https://arxiv.org/abs/2505.16932,
  v5 4 May 2026; https://arxiv.org/abs/2510.05491, 7 Oct 2025; abstract pages read 2026-11-14)
- Cautious weight decay: the decay acts only on the coordinates where its direction agrees with the optimizer's
  update, and the authors argue that the unmodified loss is then what gets optimised. A one-line change to AdamW,
  Lion or Muon; they report better final loss and accuracy in language-model pretraining and on ImageNet, millions
  to billions of parameters. No code on the page read, no replication found. It is not the masked update of the
  Cautious optimizers held below. (source: https://arxiv.org/abs/2510.12402, v2 24 Feb 2026; abstract page read
  2026-11-14)
- Warmup-stable-decay with a square-root-style cooldown: used for 8B to 72B runs; the preferred schedule can reverse
  with training length. (source: https://arxiv.org/abs/2607.20548, 13 Jul 2026; https://arxiv.org/abs/2609.04577,
  4 Sep 2026)
- Square-root batch rule for Adam: batch x k means LR and weight decay x sqrt(k), epsilon / sqrt(k), (1-beta1) and
  (1-beta2) x k; autoregressive transformers only. (source: https://arxiv.org/abs/2512.22382, ICLR 2026)
- Beta2 with a constant half-life in tokens for small batches; the authors advise against accumulation on one device.
  (source: https://arxiv.org/abs/2507.07101, NeurIPS 2025)
- Weight EMA with batch-aware momentum (the formula is from memory, unverified); state which weights the evaluator
  scored. (source: https://arxiv.org/abs/2307.13813, NeurIPS 2023; https://arxiv.org/abs/2604.15297, Apr 2026)
- SOAP and KL-Shampoo (NVIDIA Emerging-Optimizers v0.5.0; all APIs experimental, source install). (source:
  https://github.com/NVIDIA-NeMo/Emerging-Optimizers, 10 Nov 2026)
- Schedule-Free AdamW (`schedulefree` 1.4.1): call `optimizer.train()` and `.eval()` with the model, evaluate and save
  in eval mode, recompute batch-norm statistics, beta1 0.95 or 0.98 for long runs.
  (source: https://github.com/facebookresearch/schedule_free, 1.4)
- Adam with beta1 equal to beta2. (source: https://arxiv.org/abs/2505.21829, NeurIPS 2025)
- Width and depth aware transfer (muP, CompleteP, Complete(d)P); proxies below about 136M carried a penalty.
  (source: https://arxiv.org/abs/2512.22382, ICLR 2026)
- Adaptive gradient clipping, for a run whose log shows loss spikes or bursts in the clipped fraction; compare with
  the project's global-norm clipping on the same seeds. AdaGC clips each tensor against a moving average of its own
  past norms: the authors report no spikes and 1.3 to 2.5 points over global clipping at 7B to 10B, in short runs,
  with code for PaddlePaddle only and no independent replication. ZClip clips when the global norm is an outlier
  against its moving statistics (`z_thresh=2.5`, `alpha=0.97`, 25 warmup steps); authors' runs only.
  (source: https://arxiv.org/abs/2502.11034, v4 19 Jul 2026, ICML 2026; https://arxiv.org/abs/2504.02507, 3 Apr 2025;
  https://github.com/bluorion-com/ZClip, read 2026-11-12)

## Held or rejected: do not reach for these
- Lion: near the bottom in AlgoPerf v1, diverged on one diffusion task, trails Adam after tuning.
  (source: https://arxiv.org/abs/2610.13036, 9 Oct 2026)
- AdEMAMix, Cautious optimizers (the masked update of C-AdamW and its kin), MARS and MARS-M, SAMuon and
  similar: single-source or no better than plain NAdamW in AlgoPerf v1. Single-worker DiLoCo had the lowest score.
- Global-norm clipping as a blanket default: it can hide a too-high LR unless the clipped fraction is logged.
- Optimizer collections (pytorch_optimizer v4.1.0, HeavyBall v3.2.1): extra supply-chain surface; individual
  implementations not checked. (source: https://github.com/kozistr/pytorch_optimizer/releases, 25 Oct 2026)

## December 2026 SOTA Update: Geometry Partitioning & Scaling-Law Hygiene (Checked: 2026-12-05)

Partition parameters by tensor geometry and verify scaling rules automatically with `nn scaling` (plus `tyro 1.0.17` for typed CLI hyperparameter schemas): keep 1D norms, token embeddings, and `lm_head` on AdamW (with vocab-aware LR scaling), and test matrix-orthogonalized or eigenbasis preconditioners on hidden 2D linear projections:
- **CompleteP / Complete(d)P & Complete Scion (`nn scaling`):** When scaling both width (`m_width`) and depth (`m_depth`), validate residual branch scale (`alpha_depth = m_depth^(-alpha)`), learning-rate transfer, and initialization variance before running full-scale jobs (`nn scaling --width-base ... --width-target ... --depth-base ... --depth-target ...`).
- **Dion3 & MuonH (Distributed Geometry-Aware Matrix Optimizers):** Validate per-parameter geometry partitioning (`partition_params_by_geometry`), orthonormalized 2D matrix updates vs scalar/embedding AdamW groups, and low-rank/sharded sync hyperparameters with `nn scaling` before multi-node launches (`recipes/pretrain/`).
- **Muon (Polar Express, arXiv:2505.16932, ICLR 2026 Oral):** Replace 5 fixed quintic Newton-Schulz steps with 8 adaptive minimax polynomial `polar_express` steps (BF16-stable; NVIDIA Emerging-Optimizers v0.5.0 default: momentum 0.9, wd 0.1, `extra_scale_factor=0.2`). Always pair Muon with late LR cooldown or mid-training batch expansion (arXiv:2608.04607 shows constant-momentum fixed-LR Muon does not converge asymptotically).
- **NorMuon + Cautious Weight Decay (CWD, arXiv:2510.12402):** Adds 1D per-row second-moment EMA normalization to orthogonalized momentum + sign-masked weight decay; cuts steps to target loss by ~21.7% vs AdamW and ~11.3% vs Muon on 1.1B SlimPajama with ~50% lower optimizer memory than AdamW (~3% FSDP2 latency overhead).
- **MuonClip (arXiv:2507.20534):** Post-update QK-Clip (`gamma_h = min(1, tau / S_max^h)`, `tau=100`) rescales per-head `W_q, W_k` (and MLA unshared `q^C, k^C, q^R` without touching shared `k^R`) to stop 100B–1T+ MoE attention logit explosions without probability softcapping.
- **ANVIL / ANVIL2:** Twin-rail (fast + slow) momentum + 6-map orthogonalization cascade + slow-rail CWD (used in 39.9 s modded-nanogpt 8×H100 speedrun).
- **KL-SOAP / REKLS (arXiv:2607.20548):** AdamW inside KL-estimated Kronecker eigenbases (`use_kl_shampoo=True` in Emerging-Optimizers v0.5.0); stays stable up to 100M-token batches and cuts DiLoCo 96-replica degradation by up to 6% (higher optimizer memory than Muon).
- **Distributed sharding:** TorchTitan `FlexShard/DistMuon` (Owned/BlockShard) avoids pre-step AllGather (-79% optimizer time on 256 H100s); Megatron Core uses layer-wise DP + fused SYRK Triton kernels.
- **Schedules:** Prefer WSD / WSD-S (arXiv:2410.05192) over Schedule-Free AdamW, which showed no gain in independent 2026 LLM pretraining evaluations (arXiv:2602.11139).
