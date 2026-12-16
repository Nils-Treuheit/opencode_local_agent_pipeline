#!/usr/bin/env python3
"""Strict, deterministic validation of every artifact contract.

Agents may propose artifacts; only this script decides whether a stage may
advance. Reports are written to state/<run-id>/validation/.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from common import (
    ROOT,
    SCHEMAS,
    PipelineError,
    check_run_id,
    die,
    load_json,
    load_jsonl,
    load_policy,
    safe_relative_path,
    sha256_file,
    validate_url,
    write_json,
)


class Report:
    def __init__(self, name: str) -> None:
        self.name = name
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.checked: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def ok(self, message: str) -> None:
        self.checked.append(message)

    def as_dict(self) -> dict:
        return {
            "check": self.name,
            "passed": not self.errors,
            "errors": self.errors,
            "warnings": self.warnings,
            "checked": self.checked,
        }


def schema_validator(name: str):
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return None
    return Draft202012Validator(load_json(SCHEMAS / f"{name}.schema.json"))


def validate_one(report: Report, schema_name: str, row: dict, label: str) -> None:
    validator = schema_validator(schema_name)
    if validator is None:
        report.warn("jsonschema unavailable; schema not enforced")
        return
    errors = sorted(validator.iter_errors(row), key=lambda e: list(e.path))
    for err in errors[:5]:
        location = "/".join(str(p) for p in err.absolute_path) or "<root>"
        report.error(f"{label}: {location}: {err.message}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--check",
        default="all",
        help="comma-separated subset of brief,sources,manifest,ingest (default: all)",
    )
    parser.add_argument("--no-write", action="store_true", help="do not persist the validation report")
    args = parser.parse_args()

    run_id = check_run_id(args.run_id)
    policy = load_policy()
    limits = policy["limits"]
    if args.check == "all":
        checks = ["brief", "sources", "manifest", "ingest"]
    else:
        checks = [part.strip() for part in args.check.split(",") if part.strip()]
        unknown = [part for part in checks if part not in {"brief", "sources", "manifest", "ingest"}]
        if unknown:
            die(f"unknown check(s): {', '.join(unknown)}")
    reports: list[Report] = []

    sources: list[dict] = []
    manifest: dict = {}

    if "brief" in checks:
        report = Report("brief")
        path = ROOT / "briefs" / f"{run_id}.json"
        if not path.exists():
            report.error(f"missing brief: {path.relative_to(ROOT)}")
        else:
            validate_one(report, "brief", load_json(path), "brief")
            report.ok(f"schema: {path.relative_to(ROOT)}")
        reports.append(report)

    if "sources" in checks:
        report = Report("sources")
        path = ROOT / "research" / run_id / "sources.jsonl"
        sources = load_jsonl(path)
        if not sources:
            report.error(f"no sources found: {path.relative_to(ROOT)}")
        ids: set[str] = set()
        urls: set[str] = set()
        for i, row in enumerate(sources, 1):
            validate_one(report, "sources", row, f"sources line {i}")
            sid = row.get("id", "")
            if sid in ids:
                report.error(f"duplicate source id: {sid}")
            ids.add(sid)
            url = row.get("url", "")
            if url in urls:
                report.warn(f"duplicate source URL: {url}")
            urls.add(url)
            try:
                validate_url(url, policy)
            except PipelineError as exc:
                report.error(f"sources line {i}: {exc}")
            if row.get("source_type") == "pdf" and not row.get("is_pdf"):
                report.error(f"sources line {i}: source_type=pdf requires is_pdf=true")
        if len(sources) > limits["max_sources"]:
            report.error(f"too many sources: {len(sources)} > {limits['max_sources']}")
        report.ok(f"{len(sources)} source records")
        reports.append(report)

    if "manifest" in checks:
        report = Report("manifest")
        path = ROOT / "download_scripts" / run_id / "manifest.json"
        if not path.exists():
            report.error(f"missing manifest: {path.relative_to(ROOT)}")
        else:
            manifest = load_json(path)
            validate_one(report, "manifest", manifest, "manifest")
            items = manifest.get("items", [])
            if len(items) > limits["max_downloads"]:
                report.error(f"too many downloads: {len(items)} > {limits['max_downloads']}")
            known_ids = {row.get("id") for row in sources} if sources else None
            seen_ids: set[str] = set()
            seen_urls: set[str] = set()
            total = 0
            for i, item in enumerate(items, 1):
                try:
                    safe_relative_path(item["dest"], under="downloads")
                except (PipelineError, KeyError) as exc:
                    report.error(f"manifest item {i}: {exc}")
                    continue
                parts = item["dest"].split("/")
                if len(parts) != 3 or parts[1] != run_id or parts[2] != item.get("filename"):
                    report.error(f"manifest item {i}: dest must be downloads/{run_id}/<filename>")
                url = item.get("url", "")
                if url in seen_urls:
                    report.error(f"manifest item {i}: duplicate URL {url}")
                seen_urls.add(url)
                try:
                    validate_url(url, policy, for_download=True)
                except PipelineError as exc:
                    report.error(f"manifest item {i}: {exc}")
                if item.get("id") in seen_ids:
                    report.error(f"manifest item {i}: duplicate id {item.get('id')}")
                seen_ids.add(item.get("id"))
                if known_ids is not None and item.get("source_id") not in known_ids:
                    report.error(f"manifest item {i}: unknown source_id {item.get('source_id')}")
                size = item.get("expected_bytes")
                if isinstance(size, int):
                    if size > limits["max_bytes_per_file"]:
                        report.error(f"manifest item {i}: file too large: {size}")
                    total += size
                if item.get("sha256") and len(item["sha256"]) != 64:
                    report.error(f"manifest item {i}: sha256 must be 64 hex characters")
            if total > limits["max_total_bytes"]:
                report.error(f"total download size too large: {total}")
            report.ok(f"{len(items)} download items")
        reports.append(report)

    if "ingest" in checks:
        report = Report("ingest")
        path = ROOT / "pdf_ingest_lists" / run_id / "ingest.jsonl"
        rows = load_jsonl(path)
        if not rows:
            report.error(f"no ingest records: {path.relative_to(ROOT)}")
        known_docs = {item.get("id") for item in manifest.get("items", [])} if manifest else None
        seen: set[str] = set()
        for i, row in enumerate(rows, 1):
            validate_one(report, "ingest", row, f"ingest line {i}")
            if row.get("doc_id") in seen:
                report.error(f"ingest line {i}: duplicate doc_id {row.get('doc_id')}")
            seen.add(row.get("doc_id"))
            if known_docs is not None and row.get("doc_id") not in known_docs:
                report.error(f"ingest line {i}: unknown doc_id {row.get('doc_id')}")
            try:
                safe_relative_path(row.get("path", ""), under="downloads")
            except PipelineError as exc:
                report.error(f"ingest line {i}: {exc}")
            pages = row.get("pages", 0)
            for rng in row.get("page_ranges", []):
                if not (1 <= rng.get("start", 0) <= rng.get("end", 0) <= pages):
                    report.error(f"ingest line {i}: invalid page range {rng}")
            file_path = ROOT / row.get("path", "missing")
            if file_path.exists():
                actual = sha256_file(file_path)
                if actual != row.get("sha256"):
                    report.error(f"ingest line {i}: sha256 mismatch for {row['path']}")
        report.ok(f"{len(rows)} ingest records")
        reports.append(report)

    for report in reports:
        if not args.no_write:
            write_json(ROOT / "state" / run_id / "validation" / f"{report.name}.json", report.as_dict())
        status = "PASS" if not report.errors else "FAIL"
        print(f"[{status}] {report.name}: {len(report.errors)} errors, {len(report.warnings)} warnings")
        for err in report.errors[:20]:
            print(f"  - {err}")
    if any(report.errors for report in reports):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
