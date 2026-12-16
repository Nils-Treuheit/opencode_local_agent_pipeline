# Local model stack

## Role recommendations

The 21-row full comparison passed `verify_results.py` for every row. These
benchmarks measure general tasks, not critic precision or test quality.

| Role | Recommended candidate | Evidence and limit |
|---|---|---|
| Structured task/risk advice | D-Jev v10 step160 NVFP4 | 228 decisions: 201 correct, 0.8816 accuracy, 0.8856 macro, ECE 0.0460, Brier 0.1652, p50/p95 0.070/0.190 s. Advisory only; never lower deterministic safety gates. |
| Bounded implementation | NInfer Qwen3.6 35B A3B MTP3 | 65K profile: 592.6 tok/s, 8/10 battery, 0.9222 composite, 24,979 MiB peak. Fastest listed Qwen route. |
| Harder implementation | NInfer Qwen3.8 27B NVFP4 DFlash2 | 131K, 257.2 tok/s, 9/10, 0.9111 composite, 30,135 MiB. Escalate for reasoning or context needs. |
| Independent test author | NInfer Inkling-2-Mini Q4_K_XL | 131K, 189.4 tok/s, 9/10, 0.9556 composite, 25,824 MiB peak. Q8 scored 0.975 on HumanEval but uses more memory; do not infer that either score predicts test quality. |
| Independent text critic | llama.cpp gpt-oss-20b F16 | 128K effective, 267.2 tok/s, 9/10, 0.9708 text-only composite, 15,584 MiB peak. Medium reasoning; text-only; retain final `content`, not `reasoning_content`. |
| Independent multimodal critic | Gemma 4 26B-A4B Q4_K_XL MTP2 | 256K, 308.7 tok/s, 10/10, 0.9167 composite, 25,094 MiB peak. Vision input; disable thinking for short structured reviews. |
| Local adjudicator / reviewer | NInfer Inkling-2-Mini Q4_K_XL | Use an owned OpenCode session after both local critics close. Weigh their reports against the contract, source, and checks; recommend acceptance or a bounded local repair. |
| Final goal-alignment assessor | Capable cloud model | One assessment after all implementation reports and checks are complete. Compare the finished product with the initial research and plan. |

## Cloud model selection

(omitted in OCLAP copy — cloud GPT models intentionally not copied)

## How to route them

1. Let D-Jev suggest a task category or route only when its structured endpoint is available. Root checks the recommendation; deterministic risk flags and user authority still set minimum gates.
2. Use Qwen3.6 MTP3 for normal bounded implementation. Escalate to Qwen3.8 DFlash2 when a task needs more reasoning or evidence shows a gap.
3. Use an owned Inkling OpenCode session to author accepted behavior tests and to adjudicate local critique reports. Keep test files closed to implementers. Managed execution selects Inkling for both roles and starts its verified NInfer profile through model-control.
4. For substantive code, ask gpt-oss-20b and Gemma 4 26B to critique the same immutable candidate independently. Each report must identify correct behavior and search for defects. Never share one report with the other critic.
5. Use one dual-lens prompt per model for bounded work. For critical, ambiguous, or disputed changes, run a separate positive-evidence pass and adversarial defect pass per model. Keep GPT-OSS text-only; do not imply it reviewed pixels. Gemma can inspect images when available.
6. After both reports are complete, ask Inkling to adjudicate the evidence. Root verifies each claim and authorizes any repair. Avoid adding separate local synthesis and reviewer calls when one Inkling report can cover both.
7. For text-only tasks, run GPT-OSS first, then Gemma. Start with Gemma when visual evidence matters, then GPT-OSS on the shared text evidence. Counterbalance order across repeated benchmarks where order may affect timing.
8. Use cloud specialist calls only for hard initial research/planning and the final goal-alignment assessment. Routine research, implementation, tests, critiques, and repairs stay local.
9. Load only one local model at a time. Before each switch, confirm the prior owned session is closed, release the prior engine, load the next profile through model-control, wait for the job, and verify status plus `/v1/models`. Include model switching in elapsed cost and GPU scheduling.

## Route limits

Managed execution uses its `deep` route for Inkling test-author and adjudication roles, with the verified OpenCode ID `ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3` and model-control profile `Inkling-2-Mini-UD-Q4-K-XL-ninfer-v3`. Implementation `fast` and `deep` routes remain Qwen. Load only after checking GPU state and owning the OpenCode session.

Inkling Q4_K_XL is the default test-author and local adjudicator choice: the verified 131K row reports 189.4 tok/s, 9/10, 0.9556 composite, and 25,824 MiB peak. The 256K row reports 189.6 tok/s and 30,469 MiB, but the supplied NInfer preflight caps managed server context at 131,072. Choose Q8 only when its higher HumanEval score addresses a measured need; choose Q4 for these roles and lower memory use.

The supplied local preflight lists managed NInfer starts at 131,072 server tokens. An `_maxCTX` OpenCode alias cannot expand that server window. Treat the benchmark’s Inkling Q4 256K row as a result for its tested configuration, not a promise that the current managed NInfer endpoint serves 256K. Verify `/status`, `/models`, and `/v1/models` before dispatch.

Profile names differ from OpenAI model IDs. Inkling Q8 uses lifecycle profile `Inkling-2-Mini-UD-Q8-K-XL-ninfer-v3` and OpenAI ID `Inkling-2-Mini-UD-Q8_K_XL-ninfer-v3`.

The verified local critique routes are `unsloth/gpt-oss-20b-f16-maxctx` and
`unsloth/gemma4-26b-a4b-ud-q4-k-xl-mtp-vision-maxctx`, both served by
llama.cpp on port 20263. GPT-OSS uses `CONTEXT=131072`, medium reasoning,
temperature 1.0, top-p 1.0, top-k 0, and a 2048-token output ceiling. Gemma
uses the `gemma4-26b-a4b-ud-q4-k-xl-mtp-vision-maxctx` model-control profile,
temperature 1.0, top-p 0.95, top-k 64, disabled thinking, and a 262144 context
request with `--fit on`. Confirm actual residency because this profile leaves
less GPU headroom. Inkling adjudication uses
`ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3` through its 131072-token NInfer
profile. The local benchmark supports a critic workflow on one task, not broad
accuracy claims.

These llama.cpp profiles require managed load/unload through
`127.0.0.1:20268`, an owned OpenCode session, and a real role call. Do not load
or switch engines while another session is active.

Before a local model run, check `nvidia-smi` for VRAM use and active compute
processes, then inspect model-control `/status`, `/models`, and `/sessions`.
When the GPU is free, load the requested profile directly. Run
`python3 src/executor.py release-local` after managed model work when that
model is no longer needed, or to clear a confirmed stale managed load. Do not
use it as a GPU-availability check or preflight unload. Protected lifecycle
POSTs require `X-Model-Unload: 1`; wait for accepted jobs and verify the
resulting state. A 503 indicates an active OpenCode session is blocking the
change.

Do not use DiffusionGemma for code work: its verified rows scored 1/10 or 2/10, with composites 0.1958 or 0.0667. Long-context DeepSeek-R1 32B also falls sharply in speed under partial offload; keep it for tasks that specifically justify that trade-off.

## Evidence limits

The full comparison is at `/home/nils/Project_Code/llm_benchmark/results/full-comparison-20261127/report.md`; the README is `/home/nils/Project_Code/llm_benchmark/README.md`. All 21/21 table rows passed `verify_results.py`.

Gemma 4 31B has the highest composite in that table at 0.9861, but the 156K profile peaks at 31,355 MiB and runs at 130.7 tok/s. The workflow benchmark validates the critique sequence's lifecycle and use on one task; it does not establish broad review accuracy.

The OpenCode agentic comparison covers one task. Each Qwen solver has one episode; Inkling NInfer routes have three. Inkling Q8’s GPT mean was 1.000, but judge methods and episode counts limit comparison. This supports testing Inkling as a separate test author, not assuming it is a better reviewer.

The earlier implementer-only pilot in ../evaluation/quick-pilot.md is invalid
as a workflow comparison. The full end-to-end protocol is in
../evaluation/workflow-benchmark-plan.md. Neither
pilot ranks local models.
