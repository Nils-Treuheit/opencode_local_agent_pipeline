#!/usr/bin/env python3
"""Publish final artifacts and a hash-verified run summary."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from common import (
    ROOT,
    check_run_id,
    die,
    load_json,
    load_jsonl,
    load_state,
    sha256_file,
    write_json,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    run_id = check_run_id(args.run_id)

    synthesis = ROOT / "reports" / run_id / "synthesis.md"
    qa_path = ROOT / "reports" / run_id / "qa.json"
    if not synthesis.exists():
        die(f"missing synthesis: {synthesis.relative_to(ROOT)}")
    if not qa_path.exists():
        die(f"missing QA report: {qa_path.relative_to(ROOT)}")
    qa = load_json(qa_path)
    if qa.get("verdict") != "pass":
        die(f"QA verdict is {qa.get('verdict')!r}; refusing to finalize")

    final_dir = ROOT / "reports" / run_id / "final"
    final_dir.mkdir(parents=True, exist_ok=True)
    published = final_dir / "synthesis.md"
    published.write_text(synthesis.read_text(encoding="utf-8"), encoding="utf-8")
    (final_dir / "qa.json").write_text(qa_path.read_text(encoding="utf-8"), encoding="utf-8")

    state = load_state(run_id)
    artifact_hashes = []
    for path in [
        ROOT / "briefs" / f"{run_id}.json",
        ROOT / "research" / run_id / "sources.jsonl",
        ROOT / "download_scripts" / run_id / "manifest.json",
        ROOT / "downloads" / run_id / "report.jsonl",
        ROOT / "pdf_ingest_lists" / run_id / "ingest.jsonl",
        published,
    ]:
        if path.exists():
            artifact_hashes.append({"path": str(path.relative_to(ROOT)), "sha256": sha256_file(path)})

    summary = {
        "run_id": run_id,
        "finalized_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "completed",
        "qa_score": qa.get("score"),
        "stages": {
            name: {"status": entry.get("status"), "model": entry.get("model")}
            for name, entry in state.get("stages", {}).items()
        },
        "artifacts": artifact_hashes,
    }
    write_json(final_dir / "summary.json", summary)
    state["status"] = "completed"
    from common import save_state

    save_state(run_id, state)
    print(published.relative_to(ROOT))
    print((final_dir / "summary.json").relative_to(ROOT))


if __name__ == "__main__":
    main()
