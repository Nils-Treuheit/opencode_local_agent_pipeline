# Local decision-model pilot

> Historical local model notes. This document is not active routing policy.
> Use docs/local-model-stack.md for current provisional role recommendations
> and docs/workflow-policy.md for lifecycle controls.

## Active policy

OpenJev is user-reported working with a 64k context window. Its existing local
API may be used directly for bounded decision advice without calling SemIf
first. Root verifies the exact service and model before use, reserves output
headroom within the context limit, and checks each recommendation against the
contract and source. Run queries outside the sandbox with host loopback access.
Serialize GPU ownership with Qwen and GPU application tests. Invalid or
unavailable responses fall back to deterministic policy without resetting limits.

This permission does not authorize automatic gate bypass, replace independent
review, or enable the separate external Decisions API. No new accuracy or
latency claim is made for the current service. The results below describe
historical pilots and must not be treated as current availability evidence.

## Historical pilot results

The SemIf Qwen3.5-4B profile is the best first candidate for such a shadow
trial. Its native-logit adapter completed the local 72-item public JevBench
pilot with 70 correct, 97.2% accuracy, 72 valid responses, 0.0373 Brier score,
0.0339 ECE, and 33.9 ms median / 37.7 ms p95 latency. These numbers describe
the 72 original public items only. They do not establish performance on the
full benchmark or on this workflow's task distribution.

The standalone OpenJev Q4_K_M GGUF also completed all 72 items with 72 correct
and no request or schema failures. It used 16.1 GiB of CUDA VRAM through Ollama.
Its measured median / p95 latency was 2.75 / 4.19 seconds. Its probabilities
were verbalized in generated JSON, not read from native decision logits. The
perfect accuracy on this small public set does not establish calibrated
probabilities. Its latency makes it a poor first choice for token-saving routing.

SemIf Qwen3.8-27B EXL3 loaded on CUDA and passed one synthetic ConceptGraphs
relation smoke in 35.0 seconds, with about 19.1 GiB peak process memory. This
confirms the model can run, but it has no JevBench score from this pilot. The
released Open-Jev adapter over the local Qwen3.8 NVFP4 snapshot loaded but
failed during scoring with a BF16/Float8 mismatch, then a missing compressed
linear weight. Testing compressed-tensors 0.19 did not resolve this. The
standalone OpenJev Q4 result is a different checkpoint and does not validate
that adapter.

An alternate prototype did run: the exact Qwen3.8-27B base revision specified
by Open-Jev was loaded with bitsandbytes NF4 double quantization and BF16
compute, then paired with the released Open-Jev LoRA, scalar head and
temperature. It completed all 231 public JevBench original, easy and hard items:
198/231 (85.7%). The original split scored 69/72 (95.8%), easy scored 48/48
(100%), and hard scored 81/111 (73.0%). Load took 125.4 seconds. Inference took
214.8 seconds, with 0.199-second median and 4.69-second p95 latency. This is
not the requested NVFP4 or Ollama UD/MTP4 base. It is a local runtime-NF4
prototype, and it has not been integrated as a workflow route.

On the same 231 public items, standalone Open-Jev Q4_K_M scored 207/231
(89.6%): original 72/72, easy 48/48 and hard 87/111. Inference took 1,532.5
seconds, with 3.28-second median and 21.08-second p95 latency. The NF4
prototype used native decision logits. Q4 generated verbalized JSON through the
OpenAI-compatible Ollama interface. The speed and accuracy results are useful
operational evidence, but they are not a controlled comparison of quantization
alone. NF4 inference was 7.1 times faster overall and its median case was 16.5
times faster, while accuracy was 3.9 percentage points lower. The NF4 median
is about six times SemIf Qwen3.5-4B's 33.9 ms median on the 72-item original
pilot. Run a matched-interface evaluation before choosing between these routes.

The SemIf EXL3 bridge also completed the same 72 public JevBench original cases
on the local `SC_5.00bpw_H6` base: 58/72 correct (80.6%), all outputs valid,
0.125 s median and 0.149 s p95 per case. It used native last-position option
logits, ExLlamaV3 1.4.4, PyTorch 2.10.0+cu128 and a 16,384-token cache. The
quantization metadata reports EXL3 5.0 bpw, a 6-bit output head and a built-in
4-bit MTP head. This is a Qwen direct-logit baseline, not the trained Open-Jev
adapter. On this small set, it scored below SemIf Qwen3.5-4B (70/72) and the
verbalized OpenJev Q4_K_M run (72/72). The output methods differ, so these
figures are pilot comparisons rather than a quantization-controlled result.

Hermi's `mtp-4.4bpw.safetensors` sidecar loaded with the H6 model under
ExLlamaV3 1.4.4 and replaced 39 MTP tensors. In a three-prompt, 128-token
generation check, the built-in 4-bit MTP median was 95.5 tokens/s. The Hermi
sidecar median was 39.1 tokens/s. Both produced identical target output, but
the Hermi run accepted 73 and rejected 1,103 draft tokens, versus 226 accepted
and 338 rejected with the built-in head. The Hermi head did not improve this
local EXL3 profile. This small speed check does not measure decision accuracy.
The sidecar is EXL3-formatted for ExLlamaV3. It cannot be loaded directly by
the NVFP4 vLLM profile. No supported conversion or vLLM bridge was found, so
the workflow should keep vLLM's built-in MTP for NVFP4 models unless a
validated conversion is developed. Hermi's MTP sidecar is also distinct from
Open-Jev's trained LoRA, scalar decision head and calibration temperature.

The D-Jev NVFP4 snapshot is complete: its index references two shards, and
both files match the index. The model-control app now exposes separate
`/djev/start` and `/djev/stop` jobs, reports the route in `/status` and
`/models`, and releases it before other model starts. This DiffusionGemma route
uses `/home/nils/djev-serve`, separate from Qwen's `/home/nils/qwen-serve`.
Its structured API binds to loopback port 20267; the upstream engine uses port
20269. The workflow client is `src/djev_runtime.py`.

The route now runs through the dedicated model-control job. Its pinned vLLM
runtime and structured server are installed in `/home/nils/djev-serve`. The
first SM120 startup compiled 90 FlashInfer kernel objects and cached the vLLM
graph for later starts. Startup requires a longer first-run wait than the old
15-minute control-app default. The RTX 5090 recipe pins vLLM nightly base
`e9757321`, `mmastrac/vllm` commit
`2751ece02505565231a1368b21f43825a1637192`, and `mmastrac/djev` commit
`9a67e54845388020a223c87c42b2dc5133f39e0e`. It specifies NVFP4 expert weights,
BF16 remaining weights, FP8 KV cache, a 2 GiB cache pool, a 64-token canvas,
32 sequences and prefix caching. The route uses the local NVFP4 checkpoint and
serves the structured `/v1/systemone` API. A local positive-review smoke
returned probability 0.960 over four reads, using 92 input and 8 output tokens
in 0.93 seconds. This verifies the route and format only. It is not an accuracy
benchmark. Ordinary chat is not a D-Jev test.

The model card reports 74.8% on 2,800 text decisions, 86.7% on 640 image
decisions, 91.4% on 175 documents up to 30k tokens, and 88.3% on 60 documents
at 64k or 116k tokens. Those are publisher results, not local measurements or
JevBench scores. After installation, verify startup, structured decisions, GPU
residency, timeout cleanup and stop behavior before a shadow trial. D-Jev may
suit image-based or long-context classification, such as visual relation
proposals. It is not a coding agent or independent implementation adjudicator.

## Benchmark interpretation

The quick JevBench run used `public/original.jsonl`: 72 items arranged as 36
paraphrase pairs. The later comparison used the complete locally available
public original, easy and hard files: 231 items. Neither run includes private
benchmark items. Label Q4 results `verbalized`; label the Qwen3.8 adapter
results `native logits`. Their output methods differ.

The OpenJev model card reports 84.0% on 10,000 questions for its served 16-bit
build. It reports Q4_K_M at 82.8% on a separate 1,789-question held-out set.
Those are useful reference points, but neither uses our 72-item pilot protocol.
The latest JevBench board also reports full-suite results on 534 decisions and
a composite score. Its current SemIf and D-Jev entries are different complete
runs, not measurements of these local checkpoints. Do not compare those
composite scores directly with 72-item accuracy.

Sources: OpenJev model card,
JevBench,
D-Jev NVFP4 model card,
D-Jev serving implementation.

## Conditions before workflow use

1. Add an adviser only for one named, bounded decision with a fixed label set.
2. Run it in shadow mode on representative workflow examples. Keep decisions,
   gold labels, invalid outputs, latency, model revision and GPU use.
3. Compare it with the deterministic baseline and a suitable human-reviewed
   sample. Include ambiguous and adversarial cases, not only easy public items.
4. Keep hard checks deterministic. An invalid, unavailable or uncertain model
   answer must leave the current route unchanged.
5. Start and stop the model through `127.0.0.1:20268`; confirm residency and
   unload it before another local model job.
6. For D-Jev, install the dedicated pinned runtime under
   `/home/nils/djev-serve`. Start it through model-control and verify
   `/v1/systemone`, GPU residency, timeout cleanup and stop behavior before a
   workflow shadow trial.
7. For feature-code overlap advice, run deterministic Git and source searches
   first. Send only a bounded changed-code excerpt and plausible existing
   symbols. Use the fixed labels `EXISTING_REUSE`, `POSSIBLE_DUPLICATE`,
   `NEW_BEHAVIOR` or `UNCERTAIN`. Treat every result as a nonbinding lead that
   root verifies against source and the accepted contract. This use does not
   qualify any model for automatic code removal, routing or test acceptance.

Comparison summaries, item-level JSONL and the Q4 runner are in
`/mnt/HDD1/Project_Code/concept-graphs/.agentic_workflow/workspace/models-smoke-20261021/benchmark-runs/openjev-qwen38-nf4-vs-q4-public231/`.
