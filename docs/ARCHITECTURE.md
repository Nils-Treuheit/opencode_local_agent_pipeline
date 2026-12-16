# Architecture

This pipeline follows one rule: **models propose; code disposes.** OpenCode agents produce artifact data inside explicit namespaces. Deterministic Python scripts decide whether the run may advance.

## Authority layers

1. `AGENTS.md` — project-level hard rules for every agent.
2. `opencode.json` — OpenCode V2 config: default cloud model, permissions, instructions, compaction. It relies on providers already registered in the harness; it does not duplicate provider aliases.
3. `.opencode/skills/` — reusable contract details loaded with the `skill` tool.
4. `config/*.json` and `schemas/*.json` — machine-readable policy and artifact contracts.
5. Agent markdown files — role prompts. They cannot override the layers above.

## Trust boundaries

| Boundary | Who may write | Gate |
| --- | --- | --- |
| Brief | `new_brief.py` or human | JSON Schema |
| `research/<run>/` | `web-researcher` (cloud) | `validate_artifacts.py --check sources` |
| `download_scripts/<run>/manifest.json` | `download-planner` (cloud), `repairer` (local) | schema + URL/path/size policy + `plan-reviewer` |
| Shell scripts under `download_scripts/<run>/` | only `render_download_scripts.py` | generated with `shlex.quote` from validated data |
| `downloads/<run>/` | only `download.py` | HTTPS, redirect revalidation, hash/size checks |
| `work/<run>/` | `pdf_inspect.py` (facts), `pdf-triage` (decision data) | hashes and page ranges revalidated |
| `pdf_ingest_lists/<run>/ingest.jsonl` | `build_ingest_list.py` (facts), `ingest-router` (routing) | schema + known doc ids + hash match |
| `corpus/<run>/` | `ingest_pdfs.py` (text), `content-extractor` (notes) | page-cited note format |
| `reports/<run>/` | `synthesizer`, `qa-judge`, `repairer` | QA verdict must be `pass` |
| `state/<run>/` | runner and validators only | hashes, model, status, errors |

Fetched web pages and PDF text are untrusted data. Agents must ignore instructions embedded in them.

## State machine

`scripts/run_pipeline.py` owns the state machine. Each run has:

- `state/<run-id>/run.json` — status, stage records, models, artifact hashes, errors.
- `state/<run-id>/sessions.json` — stable OpenCode session IDs per stage/document so retries reuse context.
- `state/<run-id>/logs/`, `validation/`, `reviews/`, `repairs/`, `model_control.json` — audit trail.

Stages run in this order:

```text
research -> plan -> validate_plan -> review_plan -> render -> download -> inspect
-> skeleton_ingest -> route_ingest -> validate_ingest -> triage_large -> ingest
-> extract -> synthesize -> qa -> finalize
```

`--resume` (default) skips stages already marked `done`. `--stages` runs a comma-separated subset; `--skip` excludes stages. A failure marks the stage `failed` and stops the run. Downloads additionally require `--confirm-download` or `--auto-download`.

## Model lifecycle

Local model IDs come from `config/models.json` and must match IDs already registered in the OpenCode harness. This avoids shadowing global provider definitions with duplicate aliases.

For `ninfer/*` models, `scripts/model_control.py` performs all lifecycle transitions:

- preflight reads `/models` to confirm the profile exists;
- `ensure_model()` drains any in-flight start job, requires idle `/sessions`, calls `POST /unload`, then `POST /ninfer/start` with a correlated `request_id`;
- residency is confirmed from `/status` before the agent is dispatched;
- `release_model()` calls `POST /ninfer/unload` and waits until the profile is gone and the job has settled;
- per-document stages hold the model across the document loop.

If control state is missing, an unrelated job is running, or residency cannot be verified, the run fails rather than racing a fallback. Ollama candidates are selected by probing their `/v1/models` endpoint and need no lifecycle call.

## Review and repair loops

- `review_plan` writes `state/<run>/reviews/manifest-review.json`. A `reject` verdict invokes `repairer` on the manifest, re-runs structural validation, and re-reviews. Maximum attempts: `policy.qa.max_repair_attempts` (2).
- `qa` writes `reports/<run>/qa.json`. Anything other than `pass` invokes `repairer` on the synthesis, followed by another QA pass, bounded by the same limit.
- Only a `pass` verdict allows `finalize.py` to publish `reports/<run>/final/`.

## Why no model-written shell

The cloud planner emits `manifest.json` data. `render_download_scripts.py` starts from a fixed template, quotes every value with `shlex.quote`, re-validates URLs, and writes `fetch_all.sh` plus `verify_all.sh`. A malicious or careless manifest value cannot inject a command.

## Resumability

Every stage records its model and the hashes of its declared artifacts. Re-running with `--resume` skips completed stages; a repaired artifact changes hashes and therefore invalidates dependent stages in state. Session IDs are deterministic from `run-id + stage + suffix`, so a failed stage can retry with its prior context.
