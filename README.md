# OpenCode Local Agent Pipeline (OCLAP)

A complete local-first agentic code project pipeline built on OpenCode V2. It combines a research/PDF-ingestion workflow with a local code-implementation stack so projects can go from discovery to implementation, review, and verification under deterministic gates.

- **Cloud (discovery only):** `opencode/big-pickle` performs online research and proposes a download manifest. No document contents are sent to the cloud by default.
- **Local (reasoning and synthesis):** the pipeline dispatches to model IDs already registered in the OpenCode harness — Qwen4 (primary), Qwen3.6 (fast path), Qwen3.8 (fallback) and Inkling-2 (long-context) via NInfer, with Ollama fallbacks.
- **PDF ingest (hybrid):** deterministic extraction via Poppler/pdfinfo/pdftotext/pdfimages (and optional `pdfcraft-cli` when available) plus local VLM page/image descriptions (e.g. `unsloth/lfm3-vl-2b-bf16-vision`) for scans/figures/tables; Inkling-2 or Qwen3.8 summarizes text+vision evidence into page-cited markdown notes.
- **Local code implementation stack:** `local_agent_stack/` contains the migrated local executor/router/runtime stack (Qwen implementation, Inkling test-author/adjudication, GPT-OSS 20B text critic, Gemma 4 26B multimodal critic) with role prompts and routing/config. Cloud GPT planner/research/final-assessment roles are intentionally not included.
- **Deterministic control plane:** Python validates every artifact boundary, renders shell from data, downloads with policy checks, inspects PDFs, enforces QA, owns run state, and manages model lifecycle.

Read [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) before changing the pipeline; [`docs/RUNBOOK.md`](docs/RUNBOOK.md) contains commands.

## Stage map

| Stage | Owner | Model |
| --- | --- | --- |
| `research` | `web-researcher` | cloud `opencode/big-pickle` |
| `plan` | `download-planner` | cloud `opencode/big-pickle` |
| `validate_plan` | `validate_artifacts.py` + `plan-reviewer` | `ninfer/qwen4-35b-a3b#medium` |
| `render`, `download`, `inspect`, `skeleton_ingest` | Python | — |
| `route_ingest`, `repair` | `ingest-router`, `repairer` | `ninfer/qwen3.6-35b-a3b-mtp3#low` |
| `triage_large`, `synthesize` | `pdf-triage`, `synthesizer` | `ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3_maxCTX` |
| `extract`, `qa` | `content-extractor`, `qa-judge` | `ninfer/qwen4-35b-a3b#medium` |
| `finalize` | `finalize.py` | — |

## Model routing

`config/models.json` defines role ladders. NInfer candidates are selected by asking the model-control app at `127.0.0.1:20268` for its `/models` profile catalogue — not by probing the OpenAI port, which is closed until a profile is loaded. The runner then calls `scripts/model_control.py` to:

1. require idle sessions,
2. release managed engines with `POST /unload`,
3. load the exact profile with `POST /ninfer/start`,
4. verify residency through `/status`,
5. unload with `POST /ninfer/unload` when the stage finishes.

Agents never call the control API. Lifecycle state is recorded in `state/<run-id>/model_control.json`. See [`docs/MODELS.md`](docs/MODELS.md).

## Quick start

```bash
python3 scripts/new_brief.py \
  --run-id demo-research \
  --topic "OpenCode local research pipelines" \
  --question "How can a cloud researcher hand off to local models safely?" \
  --scope "Public documentation and PDFs only" \
  --keywords "opencode,local models,pdf ingestion"

python3 scripts/run_pipeline.py --run-id demo-research --dry-run
# Review the printed plan, then run with an explicit download gate:
python3 scripts/run_pipeline.py --run-id demo-research --confirm-download
```

Useful overrides: `--max-docs 3` for a smoke run, `--stages research,plan` for one segment, `--no-cloud` to reuse existing research artifacts, `--local-model <provider/model>` to force a single local model, `--cloud-model` to pin a cloud model.

## Safety rules

- Models emit artifact data only; `scripts/render_download_scripts.py` generates shell with `shlex.quote`.
- Downloads require HTTPS, destination paths under `downloads/<run-id>/`, size limits, and hash checks.
- Downloads stop unless `--confirm-download` or `--auto-download` is passed.
- PDF facts come from `pdfinfo`/`pdftotext`; model routing enriches them but cannot invent page counts or hashes.
- Every claim must be cited as `source_id` plus URL and, for PDFs, `doc_id p.N`.
- QA uses bounded repair loops (maximum two attempts from `config/policy.json`).

## Local implementation stack

The migrated local code-agent stack lives in [`local_agent_stack/`](local_agent_stack/) (copied from `codex_opencode_pipeline`, local models only):

| Component | Purpose | Local models |
|---|---|---|
| `src/executor.py` + `task_router.py` | Route/launch owned local coding sessions, enforce model-control lifecycle and task policy. | Qwen3.6 (fast), Qwen3.8 (deep), Qwen4 via harness profiles |
| `config/v2/implementer.txt`, `test-author.txt` | Bounded implementation and independent real-behavior test authoring. | Qwen (implementer), Inkling (test author) |
| `config/v2/local-critic.txt`, `local-critic-synthesis.txt`, `reviewer.txt` | Independent critique + evidence-weighted adjudication. | GPT-OSS 20B (text critic), Gemma 4 26B (multimodal critic), Inkling (adjudicator) |
| `config/routing.json`, `docs/local-model-stack.md` | Local routing/reference stack and verified model IDs. | NInfer Qwen/Inkling + llama.cpp GPT-OSS/Gemma |

## Layout

```text
opencode.json              V2 harness config (default cloud model, agents, permissions)
AGENTS.md                  project authority for agents
config/                    network/path/limits policy and model ladders
schemas/                   JSON Schemas for brief, sources, manifest, ingest
scripts/                   deterministic control plane and runner
local_agent_stack/         migrated local code-implementation stack (executor/router/prompts/config/docs)
.opencode/agents/          stage agents (markdown + YAML frontmatter)
.opencode/commands/        interactive equivalents
.opencode/skills/          reusable contracts loaded via the skill tool
docs/                      architecture, model, artifact and run documentation
briefs/, research/, ...    run artifacts (see docs/ARTIFACTS.md)
state/<run-id>/            run state, sessions, logs, validations, reviews
```

## Requirements

- Python 3.10+ with `jsonschema` and `requests` (see `requirements.txt`).
- OpenCode CLI with the configured cloud provider and the local providers from the harness config.
- `poppler-utils` (`pdfinfo`, `pdftotext`) for PDF inspection.
- The loopback model-control app for NInfer lifecycle; Ollama fallbacks work without it.
