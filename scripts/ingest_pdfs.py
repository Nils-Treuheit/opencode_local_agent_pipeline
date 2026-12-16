#!/usr/bin/env python3
"""Turn an enriched ingest list into page-cited corpus documents and chunks."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from common import ROOT, check_run_id, load_json, load_jsonl, load_policy, write_jsonl


def _page_text(path: Path, page: int) -> str:
    out = subprocess.run(
        ["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(path), "-"],
        text=True,
        capture_output=True,
        timeout=60,
    )
    if out.returncode != 0:
        return f"[pdftotext failed on page {page}: {out.stderr.strip()[:200]}]"
    return out.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    run_id = check_run_id(args.run_id)
    policy = load_policy()
    manifest = {item["id"]: item for item in load_json(ROOT / "download_scripts" / run_id / "manifest.json")["items"]}
    rows = [row for row in load_jsonl(ROOT / "pdf_ingest_lists" / run_id / "ingest.jsonl") if row["status"] == "ingest"]
    out_dir = ROOT / "corpus" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    chunks = []

    for row in rows:
        path = ROOT / row["path"]
        if not path.exists():
            print(f"skip {row['doc_id']}: missing file")
            continue
        frontmatter = {
            "doc_id": row["doc_id"],
            "source_id": row["source_id"],
            "title": row["title"],
            "url": row["url"],
            "sha256": row["sha256"],
            "pages": row["pages"],
            "language": row["language"],
            "strategy": row["strategy"],
            "quality": row["quality"],
            "tags": row["tags"],
            "ingested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        lines = ["---", json.dumps(frontmatter, ensure_ascii=False, indent=2), "---", "", f"# {row['title']}", ""]
        for rng in row["page_ranges"]:
            size = policy["limits"]["inkling_chunk_pages"] if row["strategy"] == "vision" else policy["limits"]["qwen_chunk_pages"]
            start, end = rng["start"], rng["end"]
            chunk_pages: list[str] = []
            for page in range(start, end + 1):
                text = _page_text(path, page)
                lines.append(f"## {row['doc_id']} p.{page}")
                lines.append(f"> focus: {rng['focus']}")
                lines.append("")
                lines.append(text or "[no extractable text; OCR/vision required]")
                lines.append("")
                chunk_pages.append(f"## {row['doc_id']} p.{page}\n\n{text}\n")
                if len(chunk_pages) >= size:
                    _append_chunk(chunks, row, start, page, chunk_pages)
                    chunk_pages = []
                    start = page + 1
            if chunk_pages:
                _append_chunk(chunks, row, start, end, chunk_pages)
        doc_path = out_dir / "docs" / f"{row['doc_id']}.md"
        doc_path.parent.mkdir(parents=True, exist_ok=True)
        doc_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {doc_path.relative_to(ROOT)}")

    write_jsonl(out_dir / "chunks.jsonl", chunks)
    print(f"wrote {len(chunks)} chunk(s) to corpus/{run_id}/chunks.jsonl")


def _append_chunk(chunks: list, row: dict, start: int, end: int, pages: list[str]) -> None:
    chunks.append(
        {
            "doc_id": row["doc_id"],
            "source_id": row["source_id"],
            "start_page": start,
            "end_page": end,
            "strategy": row["strategy"],
            "text": "\n".join(pages)[:200000],
        }
    )


if __name__ == "__main__":
    main()
