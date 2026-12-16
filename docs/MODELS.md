# Models and lifecycle

## Cloud

| Role | Model | Use |
| --- | --- | --- |
| `cloud` | `opencode/big-pickle` | Online research and artifact planning only |

The cloud agent never sees downloaded document contents by default. It writes `research/<run>/` and `download_scripts/<run>/manifest.json`.

## Local role ladders

IDs are the exact names from the configured OpenCode harness. Do not add duplicate provider aliases to `opencode.json`; a project-level provider with the same ID can be shadowed by the global config and silently lose its model definitions.

| Role | First candidate | Fallbacks | Typical stages |
| --- | --- | --- | --- |
| `reason` | `ninfer/qwen3.8-27b-nvfp4#medium` | Ollama qwen3.8 128k; `ninfer/qwen3.6-35b-a3b-mtp3#medium` | `plan-reviewer`, `qa-judge` |
| `reason-long` | `ninfer/qwen3.8-27b-nvfp4#medium` | Ollama qwen3.8 256k | `content-extractor` |
| `fast` | `ninfer/qwen3.6-35b-a3b-mtp3#low` | `ninfer/qwen3.6-35b-a3b#low`; Ollama qwen3.8 128k | `ingest-router`, `repairer` |
| `long` | `ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3_maxCTX` | `ninfer/qwen3.8-27b-nvfp4#medium`; Ollama qwen3.8 256k | `pdf-triage`, `synthesizer` |

Effort variants follow the NInfer profiles: MTP3 supports `low`/`medium`, DFlash2 supports `medium`/`high`. Inkling-2 has no reasoning effort variant.

## Preflight

`common.model_candidates()` checks each role ladder in order:

- `ninfer/*` candidates are checked against the control app's `/models` profile catalogue. The OpenAI endpoint at `20260` is intentionally **not** used for preflight; it is closed until a profile is loaded.
- Ollama candidates are checked against `http://127.0.0.1:20261/v1/models`.
- Cloud candidates skip probing.

Use `--local-model <provider/model>` to bypass ladders for testing; use `--cloud-model` to pin a cloud model.

## Model-control API

Base URL: `http://127.0.0.1:20268` (override with `OPENCODE_MODEL_CONTROL_URL` or `config/models.json`).

Read-only:

```text
GET /status     engines, loaded_models, jobs
GET /models     ninfer_profiles catalogue
GET /sessions   must be {"sessions": []} before lifecycle changes
```

Lifecycle (all POST requests include `X-Model-Unload: 1`):

```text
POST /unload                       release all managed engines
POST /ninfer/start                 {"profile": "<id>", "request_id": "<uuid>"}
POST /ninfer/unload                {"model": "<profile-id>"}
```

`scripts/model_control.py` is the only caller. Commands:

```bash
python3 scripts/model_control.py profiles
python3 scripts/model_control.py status
python3 scripts/model_control.py ensure --model 'ninfer/qwen4-35b-a3b#medium'
python3 scripts/model_control.py release --model 'ninfer/qwen4-35b-a3b#medium'
```

`ensure` returns `ready`, `unavailable`, or raises `ModelControlError`. The runner treats `unavailable` as a reason to try the next ladder candidate; an unconfirmed state blocks the run.

## Safety invariants

- Lifecycle changes require idle sessions and no running control job.
- A start is accepted only when the correlated `request_id` and job detail match the requested profile.
- A model is considered loaded only when `/status.ninfer.loaded_models` contains that profile and NInfer is listening.
- An unload is confirmed only when the profile is absent and the unload job has settled.
- Lifecycle events are appended to `state/<run-id>/model_control.json`.
