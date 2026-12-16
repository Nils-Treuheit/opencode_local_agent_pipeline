#!/usr/bin/env python3
"""Resumable orchestrator for the hybrid cloud/local pipeline.

The runner owns the state machine. Agents propose artifacts; Python validates
them and decides whether the next stage may start. Every agent run gets a
stable session id so a failed stage can be retried without losing its context.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import (
    ROOT,
    PipelineError,
    check_run_id,
    die,
    load_json,
    load_jsonl,
    load_policy,
    load_state,
    mark_stage,
    model_candidates,
    opencode_run,
    save_state,
    sha256_file,
    write_json,
)
from model_control import ensure_model, release_model

STAGES: list[dict[str, Any]] = [
    {"name": "research", "owner": "web-researcher", "role": "cloud", "kind": "agent"},
    {"name": "plan", "owner": "download-planner", "role": "cloud", "kind": "agent"},
    {"name": "validate_plan", "owner": "validate_artifacts.py", "role": None, "kind": "code"},
    {"name": "review_plan", "owner": "plan-reviewer", "role": "reason", "kind": "agent"},
    {"name": "render", "owner": "render_download_scripts.py", "role": None, "kind": "code"},
    {"name": "download", "owner": "download.py", "role": None, "kind": "code", "gate": "download"},
    {"name": "inspect", "owner": "pdf_inspect.py", "role": None, "kind": "code"},
    {"name": "skeleton_ingest", "owner": "build_ingest_list.py", "role": None, "kind": "code"},
    {"name": "route_ingest", "owner": "ingest-router", "role": "fast", "kind": "agent"},
    {"name": "validate_ingest", "owner": "validate_artifacts.py", "role": None, "kind": "code"},
    {"name": "triage_large", "owner": "pdf-triage", "role": "long", "kind": "agent", "per_doc": True, "optional": True},
    {"name": "ingest", "owner": "ingest_pdfs.py", "role": None, "kind": "code"},
    {"name": "extract", "owner": "content-extractor", "role": "reason-long", "kind": "agent", "per_doc": True},
    {"name": "synthesize", "owner": "synthesizer", "role": "long", "kind": "agent"},
    {"name": "qa", "owner": "qa-judge", "role": "reason", "kind": "agent"},
    {"name": "finalize", "owner": "finalize.py", "role": None, "kind": "code"},
]

PROMPTS = {
    "research": "Run the online research stage for run {run}. Read briefs/{run}.json. Write only research/{run}/ sources.jsonl, findings.md and coverage.json. Report source and PDF counts.",
    "plan": "Run the artifact planning stage for run {run}. Use research/{run}/ and the brief. Write download_scripts/{run}/manifest.json and pdf_ingest_lists/{run}/plan.md. Emit data only, never shell.",
    "review_plan": "Independently review the download manifest for run {run}. Write state/{run}/reviews/manifest-review.json with verdict, confidence, findings and summary. Do not edit the manifest.",
    "route_ingest": "Route PDF ingestion for run {run}. Enrich pdf_ingest_lists/{run}/ingest.jsonl in place using work/{run}/inspection/. Preserve all fact fields.",
    "triage_large": "Triage doc {doc} for run {run}. Read exact paths: briefs/{run}.json, pdf_ingest_lists/{run}/ingest.jsonl (line {doc}), work/{run}/inspection/inspection.json, and work/{run}/pages/{doc}/page-*.txt. Write work/{run}/triage/{doc}.json with strategy, page_map and recommended_ranges.",
    "extract": "Extract doc {doc} for run {run}. Read corpus/{run}/docs/{doc}.md and any triage file. Write corpus/{run}/notes/{doc}.md with [D### p.N] citations for every claim.",
    "synthesize": "Synthesize run {run} from local notes only. Read the brief, research/{run}/findings.md and corpus/{run}/notes/*.md. Write reports/{run}/synthesis.md with cited findings, contradictions, coverage table and recommendations.",
    "qa": "Independently QA run {run}. Spot-check citations in reports/{run}/synthesis.md against corpus/{run}/notes/*.md. Write reports/{run}/qa.json with verdict, per-check scores, findings and summary. Do not edit the synthesis.",
    "repair_manifest": "Repair exactly one artifact for run {run}: download_scripts/{run}/manifest.json. The failure evidence is in {evidence}. Change only what the report identifies; preserve URLs, source ids, hashes and paths. Write a repair log to state/{run}/repairs/manifest-attempt-{attempt}.md.",
    "repair_synthesis": "Repair exactly one artifact for run {run}: reports/{run}/synthesis.md. The failure evidence is in {evidence}. Fix only the cited problems, keep all other citations intact, and write a repair log to state/{run}/repairs/qa-attempt-{attempt}.md.",
}


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.run_id = check_run_id(args.run_id)
        self.policy = load_policy()
        self.models = load_json(ROOT / "config" / "models.json")
        self.control_cfg = self.models.get("model_control", {})
        self.state = load_state(self.run_id)
        self.log_dir = ROOT / "state" / self.run_id / "logs"
        self.repairs = 0
        self.sessions_path = ROOT / "state" / self.run_id / "sessions.json"
        self.sessions: dict[str, str] = load_json(self.sessions_path) if self.sessions_path.exists() else {}
        self.active_control_model: str | None = None
        self.control_hold = 0
        self.control_log: list[dict[str, object]] = []

    # ---------------------------------------------------------------- helpers

    def wanted(self, stage: dict[str, Any]) -> bool:
        name = stage["name"]
        if self.args.stages and name not in self.args.stages:
            return False
        if name in self.args.skip:
            return False
        if stage["role"] == "cloud" and self.args.no_cloud:
            return False
        if self.args.resume and self.state.get("stages", {}).get(name, {}).get("status") == "done":
            return False
        return True

    def models_for(self, role: str | None) -> list[str | None]:
        if role is None:
            return [None]
        if self.args.local_model and role != "cloud":
            return [self.args.local_model]
        if self.args.cloud_model and role == "cloud":
            return [self.args.cloud_model]
        return list(model_candidates(role, self.models)) or [None]

    def model_for(self, role: str | None) -> str | None:
        return self.models_for(role)[0]

    # ------------------------------------------------------ model lifecycle

    def is_control_model(self, model: str | None) -> bool:
        return bool(
            model
            and model.startswith("ninfer/")
            and self.control_cfg.get("enabled", True)
        )

    def record_control(self, result: dict[str, object]) -> None:
        self.control_log.append(result)
        write_json(
            ROOT / "state" / self.run_id / "model_control.json",
            {"run_id": self.run_id, "events": self.control_log},
        )

    def acquire_model(self, model: str) -> bool:
        if not self.is_control_model(model):
            return True
        if self.active_control_model == model:
            return True
        self.release_active_model()
        result = ensure_model(model, self.models)
        self.record_control(result)
        if result.get("status") != "ready":
            return False
        self.active_control_model = model
        return True

    def release_active_model(self) -> None:
        if self.active_control_model is None or self.control_hold > 0:
            return
        result = release_model(self.active_control_model, self.models)
        self.record_control(result)
        if result.get("status") in {"released", "already-released"}:
            self.active_control_model = None

    def release_all_control(self) -> None:
        self.control_hold = 0
        self.release_active_model()

    def timeout_for(self, role: str | None) -> int:
        if role is None:
            return 600
        return int(self.models.get("timeouts_seconds", {}).get(role, 900))

    def session_id(self, stage: str, suffix: str = "") -> str:
        key = f"{stage}:{suffix}"
        if key not in self.sessions:
            digest = hashlib.sha256(f"{self.run_id}:{key}".encode()).hexdigest()[:16]
            # OpenCode session IDs must start with "ses".
            self.sessions[key] = f"ses{digest}"
            write_json(self.sessions_path, self.sessions)
        return self.sessions[key]

    def fingerprint(self, artifacts: list[str] | None) -> list[dict[str, str]]:
        out = []
        for rel in artifacts or []:
            path = ROOT / rel
            if path.exists() and path.is_file():
                out.append({"path": rel, "sha256": sha256_file(path)})
        return out

    def require_artifacts(self, artifacts: list[str]) -> list[dict[str, str]]:
        """Fail when an agent exits successfully without writing its artifacts."""
        missing: list[str] = []
        for rel in artifacts:
            path = ROOT / rel
            if not path.is_file():
                missing.append(f"{rel} (missing)")
            elif path.stat().st_size == 0:
                missing.append(f"{rel} (empty)")
        if missing:
            raise PipelineError(
                "agent returned success but required artifacts were not written: "
                + ", ".join(missing)
            )
        return self.fingerprint(artifacts)

    def log(self, name: str, text: str) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        (self.log_dir / f"{name}.log").write_text(text, encoding="utf-8")

    def stop(self, name: str, message: str) -> None:
        print(f"STOP at {name}: {message}", file=sys.stderr)
        state = load_state(self.run_id)
        state["status"] = "blocked" if "confirm" in message else "failed"
        save_state(self.run_id, state)
        raise SystemExit(3)

    # ------------------------------------------------------------- executors

    def code_stage(self, stage: dict[str, Any]) -> None:
        name = stage["name"]
        script = stage["owner"]
        cmd = [sys.executable, str(ROOT / "scripts" / script), "--run-id", self.run_id]
        if name == "validate_plan":
            cmd += ["--check", "brief,sources,manifest"]
        elif name == "validate_ingest":
            cmd += ["--check", "ingest"]
        elif name == "download":
            if not (self.args.auto_download or self.args.confirm_download):
                mark_stage(self.run_id, name, "blocked", error="download requires --confirm-download or --auto-download")
                self.stop(name, "download requires --confirm-download or --auto-download")
            if self.args.max_docs:
                cmd += ["--max-files", str(self.args.max_docs)]
        print(f"[code] {name}: {' '.join(cmd)}", flush=True)
        import subprocess

        started = time.monotonic()
        try:
            result = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=1800)
        except subprocess.TimeoutExpired:
            mark_stage(self.run_id, name, "failed", error="timeout")
            self.stop(name, "timeout after 1800s")
        self.log(name, result.stdout + "\n" + result.stderr)
        print(result.stdout.strip()[-2000:], flush=True)
        if result.returncode != 0:
            mark_stage(self.run_id, name, "failed", error=result.stderr.strip()[:1000])
            self.stop(name, f"{script} exited {result.returncode}: {result.stderr.strip()[:400]}")
        artifacts = {
            "research": ["research/{r}/sources.jsonl", "research/{r}/findings.md"],
            "plan": ["download_scripts/{r}/manifest.json", "pdf_ingest_lists/{r}/plan.md"],
            "render": ["download_scripts/{r}/fetch_all.sh"],
            "download": ["downloads/{r}/report.jsonl"],
            "inspect": ["work/{r}/inspection/inspection.json"],
            "skeleton_ingest": ["pdf_ingest_lists/{r}/ingest.jsonl"],
            "ingest": ["corpus/{r}/chunks.jsonl"],
            "finalize": ["reports/{r}/final/summary.json"],
        }.get(name, [])
        artifacts = [a.format(r=self.run_id) for a in artifacts]
        state = mark_stage(self.run_id, name, "done", artifacts=artifacts)
        state["stages"][name]["seconds"] = round(time.monotonic() - started, 1)
        save_state(self.run_id, state)

    def agent_stage(self, stage: dict[str, Any], doc_id: str | None = None, suffix: str = "") -> dict[str, Any]:
        name = stage["name"]
        role = stage["role"]
        candidates = [m for m in self.models_for(role) if m is not None]
        if not candidates:
            if stage.get("optional"):
                mark_stage(self.run_id, name, "skipped", error="no live model for role " + str(role))
                return {"ok": True, "skipped": True}
            mark_stage(self.run_id, name, "failed", error="no live model for role " + str(role))
            self.stop(name, f"no live model for role {role}")
        prompt = PROMPTS[name].format(run=self.run_id, doc=doc_id or "")
        session = self.session_id(name, suffix or (doc_id or ""))
        title = f"olp-{self.run_id}-{name}" + (f"-{doc_id}" if doc_id else "")
        model: str | None = None
        result: dict[str, Any] | None = None
        last_problem = "agent did not run"
        for candidate in candidates:
            if not self.acquire_model(candidate):
                last_problem = f"model-control could not load {candidate}"
                continue
            model = candidate
            print(f"[agent] {name}{':' + doc_id if doc_id else ''}: {model}", flush=True)
            try:
                result = opencode_run(
                    agent=stage["owner"],
                    model=model,
                    prompt=prompt,
                    session_id=session,
                    title=title,
                    timeout=self.timeout_for(role),
                )
            finally:
                self.release_active_model()
            if result["ok"]:
                break
            last_problem = result.get("error") or result.get("stderr") or "agent failed"
            if not self.is_control_model(candidate):
                break
        if result is None:
            mark_stage(self.run_id, name, "failed", error=last_problem[:1000])
            self.stop(name, last_problem[:300])
        write_json(self.log_dir / f"{name}{'-' + doc_id if doc_id else ''}.json", result)
        if not result["ok"]:
            mark_stage(self.run_id, name, "failed", model=model, error=last_problem[:1000])
            self.stop(name, f"{stage['owner']} failed: {last_problem[:300]}")
        self.log(name + (f"-{doc_id}" if doc_id else ""), result.get("text", ""))
        artifacts = {
            "research": ["research/{r}/sources.jsonl", "research/{r}/findings.md", "research/{r}/coverage.json"],
            "plan": ["download_scripts/{r}/manifest.json", "pdf_ingest_lists/{r}/plan.md"],
            "review_plan": ["state/{r}/reviews/manifest-review.json"],
            "route_ingest": ["pdf_ingest_lists/{r}/ingest.jsonl"],
            "triage_large": ["work/{r}/triage/" + (doc_id or "") + ".json"],
            "extract": ["corpus/{r}/notes/" + (doc_id or "") + ".md"],
            "synthesize": ["reports/{r}/synthesis.md"],
            "qa": ["reports/{r}/qa.json"],
        }.get(name, [])
        artifacts = [a.format(r=self.run_id) for a in artifacts]
        try:
            fingerprints = self.require_artifacts(artifacts)
        except PipelineError as exc:
            mark_stage(self.run_id, name, "failed", model=model, error=str(exc)[:1000])
            self.stop(name, str(exc)[:300])
        mark_stage(self.run_id, name, "done", model=model, artifacts=fingerprints)
        return result

    def repair(self, kind: str, evidence: str, artifact: str) -> None:
        if self.repairs >= self.policy["qa"]["max_repair_attempts"]:
            return
        self.repairs += 1
        role = "fast"
        candidates = [m for m in self.models_for(role) if m is not None]
        if not candidates:
            self.stop("repair", f"no live model for role {role}")
        prompt = PROMPTS[f"repair_{kind}"].format(run=self.run_id, evidence=evidence, attempt=self.repairs)
        result: dict[str, Any] | None = None
        model: str | None = None
        last_problem = "repair did not run"
        for candidate in candidates:
            if not self.acquire_model(candidate):
                last_problem = f"model-control could not load {candidate}"
                continue
            model = candidate
            try:
                result = opencode_run(
                    agent="repairer",
                    model=model,
                    prompt=prompt,
                    session_id=self.session_id("repair", f"{kind}-{self.repairs}"),
                    title=f"olp-{self.run_id}-repair-{kind}-{self.repairs}",
                    timeout=self.timeout_for(role),
                )
            finally:
                self.release_active_model()
            if result["ok"]:
                break
            last_problem = result.get("stderr") or result.get("error") or "repairer failed"
            if not self.is_control_model(candidate):
                break
        if result is None or not result["ok"]:
            self.stop("repair", f"repairer failed: {last_problem[:300]}")
        write_json(self.log_dir / f"repair-{kind}-{self.repairs}.json", result)
        log_kind = "qa" if kind == "synthesis" else kind
        artifacts = [artifact, f"state/{self.run_id}/repairs/{log_kind}-attempt-{self.repairs}.md"]
        try:
            fingerprints = self.require_artifacts(artifacts)
        except PipelineError as exc:
            self.stop("repair", str(exc)[:300])
        mark_stage(self.run_id, f"repair_{kind}", "done", model=model, artifacts=fingerprints)

    def gate_plan(self) -> None:
        for attempt in range(self.policy["qa"]["max_repair_attempts"] + 1):
            review_path = ROOT / "state" / self.run_id / "reviews" / "manifest-review.json"
            review = load_json(review_path) if review_path.exists() else {}
            if review.get("verdict") != "reject":
                return
            if attempt == self.policy["qa"]["max_repair_attempts"]:
                self.stop("review_plan", "manifest rejected after maximum repair attempts")
            self.repair("manifest", f"state/{self.run_id}/reviews/manifest-review.json", f"download_scripts/{self.run_id}/manifest.json")
            self.code_stage({"name": "validate_plan", "owner": "validate_artifacts.py", "role": None, "kind": "code"})
            self.agent_stage({"name": "review_plan", "owner": "plan-reviewer", "role": "reason", "kind": "agent"})

    def gate_qa(self) -> None:
        for attempt in range(self.policy["qa"]["max_repair_attempts"] + 1):
            qa_path = ROOT / "reports" / self.run_id / "qa.json"
            qa = load_json(qa_path) if qa_path.exists() else {}
            if qa.get("verdict") == "pass":
                return
            if attempt == self.policy["qa"]["max_repair_attempts"]:
                self.stop("qa", f"QA verdict {qa.get('verdict')!r} after maximum repair attempts")
            self.repair("synthesis", f"reports/{self.run_id}/qa.json", f"reports/{self.run_id}/synthesis.md")
            self.agent_stage({"name": "qa", "owner": "qa-judge", "role": "reason", "kind": "agent"})

    def per_doc_ids(self, stage: dict[str, Any]) -> list[str]:
        if stage["name"] == "triage_large":
            rows = load_jsonl(ROOT / "pdf_ingest_lists" / self.run_id / "ingest.jsonl")
            threshold = self.policy["limits"]["large_document_pages"]
            return [r["doc_id"] for r in rows if r["pages"] > threshold or r["strategy"] == "vision" or r["quality"] == "poor"]
        rows = [r for r in load_jsonl(ROOT / "pdf_ingest_lists" / self.run_id / "ingest.jsonl") if r["status"] == "ingest"]
        if self.args.max_docs:
            rows = rows[: self.args.max_docs]
        return [r["doc_id"] for r in rows]

    # ------------------------------------------------------------------- main

    def dry_run(self) -> None:
        print(f"run: {self.run_id}")
        for stage in STAGES:
            if not self.wanted(stage):
                continue
            model = self.model_for(stage["role"]) or "-"
            extra = ""
            if stage.get("per_doc"):
                extra = " (per document)"
            print(f"  {stage['name']:<18} {stage['kind']:<6} {stage['owner']:<24} {model}{extra}")

    def run(self) -> None:
        brief = ROOT / "briefs" / f"{self.run_id}.json"
        if not brief.exists():
            die(f"missing brief: {brief.relative_to(ROOT)}; run scripts/new_brief.py first")
        if self.args.dry_run:
            self.dry_run()
            return
        self.state["status"] = "running"
        self.state.setdefault("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        save_state(self.run_id, self.state)

        for stage in STAGES:
            if not self.wanted(stage):
                continue
            name = stage["name"]
            if self.args.no_cloud and stage["role"] == "cloud" and self.args.stages:
                mark_stage(self.run_id, name, "skipped", error="--no-cloud")
                continue
            if stage["kind"] == "code":
                self.code_stage(stage)
            elif stage.get("per_doc"):
                doc_ids = self.per_doc_ids(stage)
                if not doc_ids:
                    mark_stage(self.run_id, name, "skipped", error="no matching documents")
                    continue
                self.control_hold += 1
                try:
                    for doc_id in doc_ids:
                        self.agent_stage(stage, doc_id=doc_id)
                finally:
                    self.control_hold -= 1
                    self.release_active_model()
            else:
                self.agent_stage(stage)
            if name == "review_plan":
                self.gate_plan()
            elif name == "qa":
                self.gate_qa()
        print(f"run {self.run_id}: {load_state(self.run_id)['status']}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stages", help="comma-separated stage names to run")
    parser.add_argument("--skip", help="comma-separated stage names to skip")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-cloud", action="store_true", help="skip cloud stages; use existing research/plan artifacts")
    parser.add_argument("--cloud-model", help="override the cloud model for this run")
    parser.add_argument("--local-model", help="override every local stage model (testing/fallback)")
    parser.add_argument("--confirm-download", action="store_true")
    parser.add_argument("--auto-download", action="store_true", help="skip the download confirmation gate")
    parser.add_argument("--max-docs", type=int, help="limit downloads/extractions for a smoke run")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    args.stages = [s.strip() for s in args.stages.split(",") if s.strip()] if args.stages else []
    args.skip = [s.strip() for s in args.skip.split(",") if s.strip()] if args.skip else []
    runner = Runner(args)
    try:
        runner.run()
    except PipelineError as exc:
        die(str(exc))
    finally:
        runner.release_all_control()


if __name__ == "__main__":
    main()
