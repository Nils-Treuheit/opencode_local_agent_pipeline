#!/usr/bin/env python3
"""Inspect downloaded PDFs with pdftotext/pdfinfo; write per-page text samples.

No model is involved: page counts, hashes and text density are facts. Local
models consume these facts to decide ingest strategy and page ranges.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from datetime import datetime, timezone

from common import ROOT, check_run_id, load_json, load_jsonl, load_policy, sha256_file, write_json, write_jsonl

STOPWORDS = {
    "en": {"the", "and", "of", "to", "in", "a", "is", "that", "for", "with", "on", "this"},
    "de": {"der", "die", "das", "und", "von", "zu", "im", "den", "ist", "mit", "auf"},
    "fr": {"le", "la", "les", "de", "des", "et", "un", "une", "est", "pour", "avec"},
    "es": {"el", "la", "los", "las", "de", "y", "un", "una", "es", "para", "con"},
}


def _guess_language(text: str) -> str:
    words = {w.lower() for w in text.split()[:4000]}
    scores = {lang: len(words & stops) for lang, stops in STOPWORDS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] >= 4 else "unknown"


def _pdfinfo(path: Path) -> dict:
    out = subprocess.run(["pdfinfo", str(path)], text=True, capture_output=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:300])
    info = {}
    for line in out.stdout.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            info[key.strip()] = value.strip()
    return info


def _page_text(path: Path, page: int) -> str:
    out = subprocess.run(
        ["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(path), "-"],
        text=True,
        capture_output=True,
        timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:300])
    return out.stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--sample-pages", type=int, default=10, help="pages sampled for density/language")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    if not shutil.which("pdfinfo") or not shutil.which("pdftotext"):
        raise SystemExit("pdfinfo and pdftotext are required (poppler-utils)")

    run_id = check_run_id(args.run_id)
    policy = load_policy()
    manifest = load_json(ROOT / "download_scripts" / run_id / "manifest.json")
    report = load_jsonl(ROOT / "downloads" / run_id / "report.jsonl")
    ok_ids = {row["id"] for row in report if row["status"] in {"ok", "cached"}}
    work = ROOT / "work" / run_id
    inspections: list[dict] = []
    page_index: list[dict] = []

    for item in manifest["items"]:
        if not item.get("extract_pdf") or item["id"] not in ok_ids:
            continue
        path = ROOT / item["dest"]
        if not path.exists():
            continue
        dest = work / "inspection" / f"{item['id']}.json"
        if dest.exists() and not args.force:
            inspections.append(load_json(dest))
            continue
        record = {
            "doc_id": item["id"],
            "source_id": item["source_id"],
            "path": item["dest"],
            "title": item["title"],
            "sha256": sha256_file(path),
            "pages": 0,
            "language": "unknown",
            "chars_per_page": 0,
            "empty_pages": 0,
            "scanned_likely": False,
            "status": "ok",
            "error": None,
            "inspected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        try:
            info = _pdfinfo(path)
            pages = int(info.get("Pages", "0"))
            record["pages"] = pages
            if pages > policy["limits"]["max_pdf_pages"]:
                raise RuntimeError(f"PDF has {pages} pages, limit is {policy['limits']['max_pdf_pages']}")
            step = max(1, pages // max(1, args.sample_pages))
            sampled = sorted({1} | {min(pages, i) for i in range(1, pages + 1, step)} | {pages})
            page_dir = work / "pages" / item["id"]
            page_dir.mkdir(parents=True, exist_ok=True)
            all_text: list[str] = []
            empty = 0
            for page in sampled:
                text = _page_text(path, page)
                (page_dir / f"page-{page:04d}.txt").write_text(text, encoding="utf-8")
                all_text.append(text)
                if len(text.strip()) < 80:
                    empty += 1
                page_index.append(
                    {
                        "doc_id": item["id"],
                        "page": page,
                        "chars": len(text.strip()),
                        "sample": text.strip()[:500],
                    }
                )
            joined = "\n".join(all_text)
            record["chars_per_page"] = round(len(joined.strip()) / max(1, len(sampled)))
            record["empty_pages"] = empty
            record["scanned_likely"] = record["chars_per_page"] < 80
            record["language"] = _guess_language(joined)
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            record.update(status="failed", error=str(exc))
        write_json(dest, record)
        inspections.append(record)
        print(f"{item['id']}: {record['pages']} pages, {record['chars_per_page']} chars/page ({record['status']})")

    write_json(work / "inspection" / "inspection.json", inspections)
    write_jsonl(work / "inspection" / "page_index.jsonl", page_index)
    print(f"inspected {len(inspections)} PDF(s)")


if __name__ == "__main__":
    main()
