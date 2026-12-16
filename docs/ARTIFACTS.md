# Artifact contract

Every stage reads named inputs and writes named outputs. Schemas are in `schemas/`; validators in `scripts/validate_artifacts.py`.

## Directory map

```text
briefs/<run-id>.json
research/<run-id>/sources.jsonl
research/<run-id>/findings.md
research/<run-id>/coverage.json
download_scripts/<run-id>/manifest.json
download_scripts/<run-id>/fetch_all.sh          generated, never model-written
download_scripts/<run-id>/verify_all.sh         generated
download_scripts/<run-id>/download_order.jsonl  generated
downloads/<run-id>/report.jsonl
work/<run-id>/inspection/inspection.json
work/<run-id>/inspection/page_index.jsonl
work/<run-id>/pages/<doc-id>/page-*.txt
work/<run-id>/triage/<doc-id>.json
pdf_ingest_lists/<run-id>/plan.md
pdf_ingest_lists/<run-id>/ingest.jsonl
corpus/<run-id>/docs/<doc-id>.md
corpus/<run-id>/notes/<doc-id>.md
corpus/<run-id>/chunks.jsonl
reports/<run-id>/synthesis.md
reports/<run-id>/qa.json
reports/<run-id>/final/{synthesis.md,qa.json,summary.json}
state/<run-id>/{run.json,sessions.json,model_control.json,logs/,
                validation/,reviews/,repairs/}
```

## Schemas

| Artifact | Schema | Key rules |
| --- | --- | --- |
| Brief | `brief.schema.json` | `id` matches run id, question >= 10 chars, `max_sources` <= 40 |
| Source | `sources.schema.json` | one JSON object per line, `S###` id, URL, dates, source type, evidence, `is_pdf` |
| Manifest | `manifest.schema.json` | one object, `D###` items, HTTPS URL, `dest = downloads/<run>/<filename>`, hash/optional size, priority, extraction flag |
| Ingest | `ingest.schema.json` | one JSON object per line, known `doc_id`, path under `downloads`, valid page ranges, hash must match file |

Unknown fields are rejected (`additionalProperties: false`) so agents cannot silently add competing authority.

## JSONL conventions

- One compact JSON object per line; no blank lines.
- Deterministic writers use a `.tmp` file plus `os.replace`.
- Arrays such as `inspection.json` are JSON, not JSONL.

## Citation format

Notes use `[D001 p.12]` style page cites. Synthesis must cite `source_id` plus URL for web claims and `doc_id p.N` for PDF claims. QA spot-checks these against local notes.

## Hashes and state

`mark_stage()` records `sha256` for declared artifacts. `finalize.py` writes `summary.json` with hashes of the brief, sources, manifest, download report, ingest list, and final synthesis. A stage is skipped on `--resume` only when its state is `done`.
