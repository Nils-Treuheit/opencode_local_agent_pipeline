#!/usr/bin/env python3
"""Deterministic, policy-enforced download executor.

This is the only component allowed to touch the network for manifest URLs.
It never shells out and never interprets file contents as instructions.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from common import (
    ROOT,
    PipelineError,
    check_run_id,
    load_json,
    load_policy,
    safe_relative_path,
    sha256_file,
    validate_url,
    write_jsonl,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fetch(item: dict, policy: dict, force: bool) -> dict:
    limits = policy["limits"]
    out = ROOT / item["dest"]
    part = out.with_suffix(out.suffix + ".part")
    expected = item.get("sha256")
    row = {
        "id": item["id"],
        "source_id": item["source_id"],
        "path": item["dest"],
        "url": item["url"],
        "final_url": None,
        "bytes": 0,
        "sha256": None,
        "content_type": None,
        "status": "pending",
        "downloaded_at": _now(),
        "error": None,
    }
    try:
        validate_url(item["url"], policy, for_download=True)
        safe_relative_path(item["dest"], under="downloads")
        if out.exists() and not force:
            actual = sha256_file(out)
            if expected and actual != expected:
                raise PipelineError(f"existing file has wrong sha256: {out}")
            row.update(status="cached", bytes=out.stat().st_size, sha256=actual)
            return row

        headers = {"User-Agent": policy["network"]["user_agent"]}
        resume = part.exists() and part.stat().st_size > 0
        if resume:
            headers["Range"] = f"bytes={part.stat().st_size}-"
        last_error = "unknown error"
        response = None
        for attempt in range(limits["retries"] + 1):
            try:
                response = requests.get(
                    item["url"],
                    stream=True,
                    headers=headers,
                    timeout=limits["request_timeout_seconds"],
                    allow_redirects=True,
                )
                if response.status_code in (200, 206):
                    break
                last_error = f"HTTP {response.status_code}"
            except requests.RequestException as exc:
                last_error = str(exc)
            if attempt < limits["retries"]:
                time.sleep(min(2**attempt, 8))
        if response is None or response.status_code not in (200, 206):
            raise PipelineError(last_error)

        validate_url(response.url, policy, for_download=True)
        row["final_url"] = response.url
        row["content_type"] = response.headers.get("Content-Type")
        declared = response.headers.get("Content-Length")
        if declared and int(declared) > limits["max_bytes_per_file"]:
            raise PipelineError(f"declared size {declared} exceeds limit")
        if item.get("expected_bytes") and declared and int(declared) != item["expected_bytes"]:
            row["error"] = f"declared size {declared} differs from expected {item['expected_bytes']}"

        out.parent.mkdir(parents=True, exist_ok=True)
        mode = "ab" if response.status_code == 206 and resume else "wb"
        digest = __import__("hashlib").sha256()
        written = 0
        with part.open(mode) as fh:
            for chunk in response.iter_content(chunk_size=1024 * 256):
                if not chunk:
                    continue
                written += len(chunk)
                if written > limits["max_bytes_per_file"]:
                    raise PipelineError("download exceeded max_bytes_per_file")
                digest.update(chunk)
                fh.write(chunk)
        response.close()

        actual = digest.hexdigest() if mode == "wb" else sha256_file(part)
        if expected and actual != expected:
            raise PipelineError(f"sha256 mismatch: expected {expected}, got {actual}")
        if item.get("extract_pdf"):
            with part.open("rb") as fh:
                if fh.read(5) != b"%PDF-":
                    raise PipelineError("extract_pdf=true but payload is not a PDF")
        part.replace(out)
        row.update(status="ok", bytes=out.stat().st_size, sha256=actual)
    except (PipelineError, OSError, ValueError) as exc:
        row.update(status="failed", error=str(exc))
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--max-files", type=int)
    parser.add_argument("--only", help="comma-separated download ids")
    parser.add_argument("--force", action="store_true", help="redownload even if cached")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    run_id = check_run_id(args.run_id)
    policy = load_policy()
    manifest = load_json(ROOT / "download_scripts" / run_id / "manifest.json")
    items = sorted(manifest["items"], key=lambda x: (-x["priority"], x["id"]))
    if args.only:
        wanted = {x.strip() for x in args.only.split(",")}
        items = [item for item in items if item["id"] in wanted]
    if args.max_files:
        items = items[: args.max_files]

    if args.dry_run:
        for item in items:
            print(f"{item['id']}\t{item['priority']}\t{item['url']}\t{item['dest']}")
        return

    rows = []
    for index, item in enumerate(items, 1):
        print(f"[{index}/{len(items)}] {item['id']}", flush=True)
        row = _fetch(item, policy, args.force)
        rows.append(row)
        print(f"  {row['status']}: {row['error'] or row['path']}", flush=True)
    path = write_jsonl(ROOT / "downloads" / run_id / "report.jsonl", rows)
    failed = [row for row in rows if row["status"] == "failed"]
    print(f"report: {path.relative_to(ROOT)}")
    if failed:
        raise SystemExit(f"{len(failed)} download(s) failed")


if __name__ == "__main__":
    main()
