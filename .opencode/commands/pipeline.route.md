---
description: Enrich the PDF ingest list on the local qwen3.6 router
agent: ingest-router
model: ninfer/qwen3.6-35b-a3b-mtp3#low
---

Route PDF ingestion for run `$ARGUMENTS`. Enrich `pdf_ingest_lists/$ARGUMENTS/ingest.jsonl` in place: strategy, page ranges, priority, tags, reason and status. Preserve all fact fields.
