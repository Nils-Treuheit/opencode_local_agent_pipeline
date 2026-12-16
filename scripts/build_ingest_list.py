#!/usr/bin/env python3
"""Build the deterministic skeleton of pdf_ingest_lists/<run>/ingest.jsonl.

Local agents later enrich `strategy`, `page_ranges`, `tags`, `priority`, and
`reason`. Facts (path, hash, pages, language hint) come from this script only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from common import (
    ROOT,
    check_run_id,
    die,
    load_json,
    load_jsonl,
    write_jsonl,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    run_id = check_run_id(args.run_id)

    manifest = load_json(ROOT / "download_scripts" / run_id / "manifest.json")
    downloads = {row["id"]: row for row in load_jsonl(ROOT / "downloads" / run_id / "report.jsonl")}
    sources = {row["id"]: row for row in load_jsonl(ROOT / "research" / run_id / "sources.jsonl")}
    inspection_rows = load_json(ROOT / "work" / run_id / "inspection" / "inspection.json")
    inspections = {row["doc_id"]: row for row in inspection_rows}
    if not inspections:
        die("no inspection results; run pdf_inspect.py first")

    rows = []
    for item in manifest["items"]:
        if not item.get("extract_pdf") or item["id"] not in inspections:
            continue
        info = inspections[item["id"]]
        if info["status"] != "ok":
            continue
        dl = downloads.get(item["id"], {})
        src = sources.get(item["source_id"], {})
        pages = int(info["pages"])
        strategy = "text" if not info["scanned_likely"] else "ocr"
        quality = "good" if info["chars_per_page"] >= 800 else "medium" if info["chars_per_page"] >= 200 else "poor"
        rows.append(
            {
                "doc_id": item["id"],
                "source_id": item["source_id"],
                "path": item["dest"],
                "sha256": dl.get("sha256") or info["sha256"],
                "url": item["url"],
                "title": item["title"] or src.get("title", "unknown title"),
                "pages": pages,
                "language": info.get("language", "unknown"),
                "strategy": strategy,
                "page_ranges": [{"start": 1, "end": pages, "focus": "full document"}],
                "priority": item["priority"],
                "tags": list(src.get("tags", [])),
                "reason": "skeleton generated from pdfinfo/pdftotext; awaiting local model routing",
                "status": "ingest" if quality != "poor" else "needs_ocr",
                "quality": quality,
                "reviewer_model": None,
                "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )

    path = write_jsonl(ROOT / "pdf_ingest_lists" / run_id / "ingest.jsonl", rows)
    print(f"wrote {len(rows)} ingest records to {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
