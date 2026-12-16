# Runbook

## Install

```bash
python3 -m pip install -r requirements.txt   # jsonschema, requests, pytest
sudo apt-get install poppler-utils           # pdfinfo, pdftotext
```

The OpenCode CLI must be on `PATH`. The project `opencode.json` relies on providers already registered in the harness; do not add duplicate local provider aliases. The cloud research stages need `opencode/big-pickle` access. NInfer lifecycle needs the loopback model-control app at `127.0.0.1:20268`.

## Create and inspect a run

```bash
python3 scripts/new_brief.py --run-id demo-research --file examples/brief.example.json
python3 scripts/run_pipeline.py --run-id demo-research --dry-run
```

The dry run prints each stage, owner, and selected model. NInfer candidates are listed only if the control app confirms their profiles exist.

## Run segments

```bash
# Cloud discovery and plan only
python3 scripts/run_pipeline.py --run-id demo-research --stages research,plan

# Local review after cloud artifacts exist
python3 scripts/run_pipeline.py --run-id demo-research --stages validate_plan,review_plan

# Full run with explicit download consent and a three-document smoke limit
python3 scripts/run_pipeline.py --run-id demo-research --confirm-download --max-docs 3
```

`--no-cloud` skips cloud stages and reuses existing artifacts. `--auto-download` bypasses the interactive gate; use it only for trusted manifests. `--resume/--no-resume` controls skipping of `done` stages.

## Force a model

```bash
python3 scripts/run_pipeline.py --run-id demo-research --local-model 'ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k' --stages review_plan
python3 scripts/run_pipeline.py --run-id demo-research --cloud-model 'opencode/big-pickle' --stages plan
```

A forced `ninfer/*` model still goes through the lifecycle client. Other local models are dispatched directly.

## Model control checks

```bash
python3 scripts/model_control.py profiles
python3 scripts/model_control.py status
python3 scripts/model_control.py ensure --model 'ninfer/qwen3.6-35b-a3b-mtp3#low'
python3 scripts/model_control.py release --model 'ninfer/qwen3.6-35b-a3b-mtp3#low'
```

If `ensure` reports `unavailable`, the runner tries the next role candidate. If it raises a `ModelControlError`, the run stops: check `/status` for a running job, `/sessions` for active sessions, and `state/<run-id>/model_control.json` for the last event.

## Validation

```bash
python3 scripts/validate_artifacts.py --run-id demo-research --check all
python3 scripts/validate_artifacts.py --run-id demo-research --check brief,sources,manifest
python3 -m pytest -q tests/
```

Reports are written to `state/<run-id>/validation/`. `--no-write` suppresses report files.

## Common failures

| Symptom | Cause | Action |
| --- | --- | --- |
| `download requires --confirm-download` | gate is active | rerun with the flag after reviewing the manifest |
| `no live model for role` | no candidate passed preflight | start Ollama or make the control app/profile available |
| `model-control job ... is still running` | async lifecycle in flight | wait and rerun; do not force a fallback |
| `managed engines were not released` | a local engine is still resident | inspect `/status`, release it, rerun |
| `NInfer start refused: another local model engine remains active or unverified` | an unmanaged GPU process is still running | stop or accept that process outside the pipeline, then rerun; the runner will not kill it |
| `sha256 mismatch` | downloaded bytes differ from manifest | reject the source; do not bypass the hash |
| `QA verdict ... after maximum repair attempts` | synthesis failed review twice | inspect `reports/<run>/qa.json` and repair manually |
| `agent returned success but required artifacts were not written` | the agent hit its step cap, lacked a write permission, or only printed the artifact in chat | inspect `state/<run>/logs/<stage>.json`; raise that agent's `steps` or fix its permissions, then rerun the stage with `--no-resume` |
| `provider.free-limit` / `Free usage limit reached` | the OpenCode cloud account is out of free quota | connect a provider or subscribe, or reuse existing local fixtures with `--no-cloud` |
| `provider.auth` / `Reconnect OpenCode Console` | a subprocess used a different harness credential | source `~/.bashrc` so `OPENCODE_PASSWORD` is exported, or let the runner read the active `~/.config/opencode/service.json` value |
| `pdfinfo and pdftotext are required` | poppler missing | install `poppler-utils` |

## Interactive commands

The slash commands in `.opencode/commands/` mirror the agent stages for manual work: `pipeline.research`, `pipeline.plan`, `pipeline.review`, `pipeline.route`, `pipeline.synth`, `pipeline.qa`. They do not replace the runner's gates.
