#!/usr/bin/env python3
"""Create and validate a research brief, then initialise run state."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from common import ROOT, SCHEMAS, check_run_id, die, load_json, save_state, write_json


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--file", help="JSON file with brief fields; CLI flags override it")
    parser.add_argument("--topic")
    parser.add_argument("--question")
    parser.add_argument("--scope")
    parser.add_argument("--keywords", help="comma-separated")
    parser.add_argument("--max-sources", type=int)
    parser.add_argument("--include-domains", help="comma-separated")
    parser.add_argument("--exclude-domains", help="comma-separated")
    parser.add_argument("--constraints")
    args = parser.parse_args()

    run_id = check_run_id(args.run_id)
    brief: dict = load_json(args.file) if args.file else {}
    overrides = {
        "topic": args.topic,
        "question": args.question,
        "scope": args.scope,
        "max_sources": args.max_sources,
        "constraints": args.constraints,
    }
    for key, value in overrides.items():
        if value is not None:
            brief[key] = value
    if args.keywords:
        brief["keywords"] = [k.strip() for k in args.keywords.split(",") if k.strip()]
    if args.include_domains:
        brief["include_domains"] = [k.strip() for k in args.include_domains.split(",") if k.strip()]
    if args.exclude_domains:
        brief["exclude_domains"] = [k.strip() for k in args.exclude_domains.split(",") if k.strip()]

    brief.setdefault("id", run_id)
    brief.setdefault("target_formats", ["pdf"])
    brief.setdefault("created_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if brief["id"] != run_id:
        die(f"brief id {brief['id']!r} does not match --run-id {run_id!r}")

    try:
        from jsonschema import Draft202012Validator

        schema = load_json(SCHEMAS / "brief.schema.json")
        Draft202012Validator(schema).validate(brief)
    except ImportError:
        print("WARNING: jsonschema not installed; skipping schema validation", file=__import__("sys").stderr)
    except Exception as exc:
        die(f"brief failed schema validation: {exc}")

    path = write_json(ROOT / "briefs" / f"{run_id}.json", brief)
    state = {
        "run_id": run_id,
        "status": "created",
        "created_at": brief["created_at"],
        "brief": str(path.relative_to(ROOT)),
        "stages": {},
    }
    save_state(run_id, state)
    print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
