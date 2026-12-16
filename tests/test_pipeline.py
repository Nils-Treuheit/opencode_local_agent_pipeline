from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import common
import model_control
import render_download_scripts
import run_pipeline
import validate_artifacts


ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 64
PROFILES = [
    {"id": "qwen3.6-35b-a3b-mtp3", "model_id": "qwen3.6-35b-a3b-mtp3", "exists": True},
    {"id": "qwen3.8-27b-nvfp4", "model_id": "qwen3.8-27b-nvfp4", "exists": True},
    {
        "id": "Inkling-2-Mini-UD-Q4-K-XL-ninfer-v3",
        "model_id": "Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3",
        "exists": True,
    },
]


def write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def sample_run(tmp_path: Path, *, bad_url: bool = False) -> None:
    run = "smoke-test"
    write_json(
        tmp_path / "briefs" / f"{run}.json",
        {
            "id": run,
            "topic": "Local-first research pipelines",
            "question": "How can a cloud researcher safely hand off evidence?",
            "scope": "Public documentation",
            "created_at": "2026-11-26T00:00:00Z",
            "keywords": ["opencode", "local models"],
            "max_sources": 5,
        },
    )
    write_jsonl(
        tmp_path / "research" / run / "sources.jsonl",
        [
            {
                "id": "S001",
                "url": "https://example.com/report",
                "title": "Example Report",
                "publisher": "Example Org",
                "accessed_date": "2026-11-26",
                "source_type": "pdf",
                "relevance": 0.9,
                "credibility": 0.8,
                "evidence": "Primary source with a stable URL.",
                "is_pdf": True,
                "tags": ["research"],
            }
        ],
    )
    url = "http://example.com/doc.pdf" if bad_url else "https://example.com/doc.pdf"
    write_json(
        tmp_path / "download_scripts" / run / "manifest.json",
        {
            "schema_version": 1,
            "run_id": run,
            "brief_id": run,
            "generated_by": "download-planner",
            "created_at": "2026-11-26T00:00:00Z",
            "items": [
                {
                    "id": "D001",
                    "source_id": "S001",
                    "url": url,
                    "dest": f"downloads/{run}/doc.pdf",
                    "filename": "doc.pdf",
                    "sha256": SHA,
                    "expected_bytes": 1024,
                    "license": "CC-BY-4.0",
                    "title": "Example PDF",
                    "priority": 80,
                    "reason": "Primary source cited by the brief.",
                    "extract_pdf": True,
                    "tags": ["research"],
                }
            ],
        },
    )
    write_jsonl(
        tmp_path / "pdf_ingest_lists" / run / "ingest.jsonl",
        [
            {
                "doc_id": "D001",
                "source_id": "S001",
                "path": f"downloads/{run}/doc.pdf",
                "sha256": SHA,
                "url": "https://example.com/doc.pdf",
                "title": "Example PDF",
                "pages": 12,
                "language": "en",
                "strategy": "text",
                "page_ranges": [{"start": 1, "end": 12, "focus": "full document"}],
                "priority": 80,
                "tags": ["research"],
                "reason": "Text layer confirmed by pdfinfo.",
                "status": "ingest",
                "quality": "good",
                "reviewer_model": None,
                "reviewed_at": "2026-11-26T00:00:00Z",
            }
        ],
    )


def test_safe_relative_path_policy() -> None:
    policy = common.load_policy()
    assert common.safe_relative_path("downloads/smoke/doc.pdf", under="downloads")
    for bad in ("/etc/passwd", "../escape", "downloads/../x", "downloads/.hidden/x", "a\\b"):
        with pytest.raises(common.PipelineError):
            common.safe_relative_path(bad, under="downloads")
    assert policy["network"]["require_https_for_download"] is True


def test_url_policy() -> None:
    policy = common.load_policy()
    assert common.validate_url("https://example.com/a", policy, for_download=True)
    for bad in (
        "http://example.com/a",
        "ftp://example.com/a",
        "https://localhost/a",
        "https://127.0.0.1/a",
        "https://user:pass@example.com/a",
        "https://169.254.169.254/latest/meta-data",
    ):
        with pytest.raises(common.PipelineError):
            common.validate_url(bad, policy, for_download=True)


def test_model_profile_mapping() -> None:
    assert model_control.find_profile("ninfer/qwen3.8-27b-nvfp4#medium", PROFILES)["id"] == "qwen3.8-27b-nvfp4"
    assert (
        model_control.find_profile("ninfer/qwen3.6-35b-a3b-mtp3#low", PROFILES)["id"]
        == "qwen3.6-35b-a3b-mtp3"
    )
    inkling = model_control.find_profile(
        "ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3_maxCTX", PROFILES
    )
    assert inkling and inkling["id"] == "Inkling-2-Mini-UD-Q4-K-XL-ninfer-v3"


def test_start_error_is_not_treated_as_success() -> None:
    profile = PROFILES[0]
    status = {
        "ninfer": {"listening": True, "loaded_models": [profile["id"]]},
        "jobs": {
            "ninfer-start": {
                "status": "error",
                "error_type": "RuntimeError",
                "error": "NInfer start refused: engine in use",
                "request_id": "req-1",
            }
        },
    }
    with pytest.raises(model_control.ModelControlError, match="engine in use"):
        model_control._start_result("ninfer/qwen3.6-35b-a3b-mtp3", profile, status, "req-1")


def test_release_uses_published_model_id(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = PROFILES[2]
    loaded = {
        "ninfer": {"listening": True, "loaded_models": [profile["model_id"]]},
        "jobs": {"ninfer-unload": {"status": "done"}},
    }
    released = {"ninfer": {"listening": False, "loaded_models": []}, "jobs": {}}
    statuses = iter([loaded, released])
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(model_control, "get_profiles", lambda cfg=None: PROFILES)
    monkeypatch.setattr(model_control, "get_status", lambda cfg=None: next(statuses))
    monkeypatch.setattr(model_control, "require_idle", lambda status, cfg=None: None)
    monkeypatch.setattr(
        model_control,
        "control_request",
        lambda path, **kwargs: calls.append((path, kwargs)) or (200, {}),
    )

    result = model_control.release_model(
        "ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3_maxCTX", {}
    )
    assert result["unload_model"] == profile["model_id"]
    assert calls[0][1]["payload"] == {"model": profile["model_id"]}


def test_release_all_accepts_409_when_already_released(monkeypatch: pytest.MonkeyPatch) -> None:
    released = {
        "ollama_loaded": [],
        "ninfer": {"listening": False, "loaded_models": []},
        "vllm_listening": False,
        "unsloth": {"listening": False},
        "llama_server": {"running": False},
        "jobs": {},
    }
    monkeypatch.setattr(model_control, "control_request", lambda path, **kwargs: (409, {}))
    monkeypatch.setattr(model_control, "get_status", lambda cfg=None: released)
    model_control.release_all({})


def test_role_ladder_uses_control_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = common.load_json(ROOT / "config" / "models.json")
    monkeypatch.setattr(common, "probe_endpoint", lambda url, timeout=2.0: True)
    monkeypatch.setattr(
        model_control,
        "control_request",
        lambda path, **kwargs: (200, {"ninfer_profiles": PROFILES}),
    )
    assert common.resolve_model("fast", cfg) == "ninfer/qwen3.6-35b-a3b-mtp3#low"
    assert common.resolve_model("reason", cfg) == "ninfer/qwen3.8-27b-nvfp4#medium"
    assert (
        common.resolve_model("long", cfg)
        == "ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3_maxCTX"
    )


def test_renderer_quotes_manifest_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample_run(tmp_path)
    manifest_path = tmp_path / "download_scripts" / "smoke-test" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    hostile = "https://example.com/a;touch${IFS}pwn"
    manifest["items"][0]["url"] = hostile
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(render_download_scripts, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["render_download_scripts.py", "--run-id", "smoke-test", "--skip-policy-check"])
    render_download_scripts.main()

    script = (tmp_path / "download_scripts" / "smoke-test" / "fetch_all.sh").read_text(encoding="utf-8")
    assert shlex.quote(hostile) in script
    assert f";touch${{IFS}}pwn\n" not in script
    assert "set -euo pipefail" in script


def test_validator_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample_run(tmp_path)
    monkeypatch.setattr(validate_artifacts, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["validate_artifacts.py", "--run-id", "smoke-test", "--no-write"])
    validate_artifacts.main()

    sample_run(tmp_path, bad_url=True)
    monkeypatch.setattr(sys, "argv", ["validate_artifacts.py", "--run-id", "smoke-test", "--no-write"])
    with pytest.raises(SystemExit) as exc:
        validate_artifacts.main()
    assert exc.value.code == 1


def test_agent_stage_requires_written_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_pipeline, "ROOT", tmp_path)
    runner = object.__new__(run_pipeline.Runner)
    artifacts = ["research/smoke-test/sources.jsonl"]

    with pytest.raises(common.PipelineError, match="required artifacts were not written"):
        runner.require_artifacts(artifacts)

    write_jsonl(tmp_path / artifacts[0], [{"id": "S001"}])
    fingerprints = runner.require_artifacts(artifacts)
    assert fingerprints == [{"path": artifacts[0], "sha256": fingerprints[0]["sha256"]}]


def test_state_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(common, "STATE", tmp_path / "state")
    common.mark_stage("smoke-test", "research", "done", model="cloud/test", artifacts=["research/smoke-test/sources.jsonl"])
    state = common.load_state("smoke-test")
    assert state["stages"]["research"]["status"] == "done"
    assert state["stages"]["research"]["model"] == "cloud/test"
    assert "error" not in state["stages"]["research"]

    common.mark_stage("smoke-test", "research", "failed", error="boom")
    assert common.load_state("smoke-test")["stages"]["research"]["error"] == "boom"
    common.mark_stage("smoke-test", "research", "done")
    assert "error" not in common.load_state("smoke-test")["stages"]["research"]

    with pytest.raises(common.PipelineError):
        common.check_run_id("../bad")

    args = SimpleNamespace(stages=[], skip=[], no_cloud=False, resume=True)
    runner = object.__new__(run_pipeline.Runner)
    runner.args = args
    runner.state = common.load_state("smoke-test")
    assert not runner.wanted(run_pipeline.STAGES[0])
    assert runner.wanted(run_pipeline.STAGES[1])


def test_opencode_error_text_surfaces_json_errors() -> None:
    raw = "\n".join([
        '{"type":"step_start"}',
        '{"type":"error","error":{"type":"provider.free-limit","message":"Free usage limit reached","status":429}}',
    ])
    assert common.opencode_error_text(raw) == (
        "provider.free-limit: Free usage limit reached: status 429"
    )


def test_opencode_auth_env_prefers_exported_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_PASSWORD", "shell-secret")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "legacy-secret")
    env = common.opencode_auth_env()
    assert env["OPENCODE_PASSWORD"] == "shell-secret"
    assert "OPENCODE_SERVER_PASSWORD" not in env


def test_opencode_auth_env_falls_back_to_managed_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    service = tmp_path / "service.json"
    write_json(service, {"password": "managed-secret", "port": 12345})
    env = common.opencode_auth_env(service)
    assert env["OPENCODE_PASSWORD"] == "managed-secret"
    assert "OPENCODE_SERVER_PASSWORD" not in env
