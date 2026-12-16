#!/usr/bin/env python3
"""Deterministic NInfer lifecycle client for the pipeline.

The control app at 127.0.0.1:20268 owns local engine lifecycles. The runner uses
this module to load a configured NInfer profile before an agent stage and to
unload it afterwards. Models and agents never call this API themselves.

Read-only routes: GET /status, GET /models, GET /sessions.
Lifecycle routes: POST /unload, POST /ninfer/start, POST /ninfer/unload.
POST requests carry the required ``X-Model-Unload: 1`` header.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from common import CONFIG, PipelineError, load_json

DEFAULT_CONTROL_URL = "http://127.0.0.1:20268"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class ModelControlError(PipelineError):
    """Raised when a local engine transition cannot be confirmed."""


def control_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    if cfg is None:
        cfg = load_json(CONFIG / "models.json")
    section = cfg.get("model_control")
    return section if isinstance(section, dict) else {}


def control_url(cfg: dict[str, Any] | None = None) -> str:
    section = control_config(cfg)
    url = os.getenv("OPENCODE_MODEL_CONTROL_URL") or section.get("url") or DEFAULT_CONTROL_URL
    return str(url).rstrip("/")


def control_request(
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
    cfg: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Call the loopback control app, preserving HTTP error responses."""
    if not path.startswith("/") or path.startswith("//"):
        raise ModelControlError(f"invalid control path: {path!r}")
    method = method.upper()
    if method not in {"GET", "POST"}:
        raise ModelControlError(f"unsupported control method: {method}")
    base = control_url(cfg)
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ModelControlError("model-control URL must use a loopback host")
    if parsed.username or parsed.password:
        raise ModelControlError("model-control URL must not contain credentials")

    headers = {"Accept": "application/json"}
    data = None
    if method == "POST":
        headers.update({"Content-Type": "application/json", "X-Model-Unload": "1"})
        data = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    except (OSError, TimeoutError) as exc:
        raise ModelControlError(f"model-control request failed: {exc}") from exc
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelControlError("model-control app returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise ModelControlError("model-control app returned an unexpected response")
    return status, body


def get_status(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    code, body = control_request("/status", cfg=cfg)
    if code != 200:
        raise ModelControlError(f"/status returned HTTP {code}")
    return body


def get_profiles(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    code, body = control_request("/models", cfg=cfg)
    if code != 200:
        raise ModelControlError(f"/models returned HTTP {code}")
    profiles = body.get("ninfer_profiles")
    return [p for p in profiles if isinstance(p, dict)] if isinstance(profiles, list) else []


def _base_model_id(model: str) -> str:
    value = model.split("/", 1)[-1].split("#", 1)[0].strip()
    if value.endswith("_maxCTX"):
        value = value[: -len("_maxCTX")]
    return value


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def find_profile(model: str, profiles: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Map a harness model ID (including variants) to a control-app profile."""
    target = _norm(_base_model_id(model))
    for profile in profiles:
        candidates = [profile.get("id"), profile.get("model_id")]
        if any(_norm(str(item)) == target for item in candidates if isinstance(item, str)):
            return profile
    return None


def profile_available(model: str, profiles: list[dict[str, Any]]) -> bool:
    profile = find_profile(model, profiles)
    return bool(profile and profile.get("exists") is not False)


def is_loaded(status: dict[str, Any], profile: dict[str, Any]) -> bool:
    ninfer = status.get("ninfer")
    if not isinstance(ninfer, dict) or ninfer.get("listening") is not True:
        return False
    loaded = ninfer.get("loaded_models")
    if not isinstance(loaded, list):
        return False
    targets = {
        _norm(str(profile.get("id", ""))),
        _norm(str(profile.get("model_id", ""))),
    }
    targets.discard("")
    return any(_norm(str(item)) in targets for item in loaded)


def job_status(status: dict[str, Any], name: str) -> str | None:
    jobs = status.get("jobs")
    if not isinstance(jobs, dict):
        return None
    job = jobs.get(name)
    return job.get("status") if isinstance(job, dict) else None


def require_idle(status: dict[str, Any], cfg: dict[str, Any] | None = None) -> None:
    code, body = control_request("/sessions", cfg=cfg)
    if code != 200 or body.get("sessions") != [] or body.get("error"):
        raise ModelControlError("cannot confirm idle model-control sessions")
    # Also fail if an unrelated lifecycle transition is still in flight.
    for name in ("load", "unload", "ninfer-start", "ninfer-unload"):
        if job_status(status, name) == "running":
            raise ModelControlError(f"control job {name} is still running")


def _managed_engines_released(status: dict[str, Any]) -> bool:
    ollama = status.get("ollama_loaded")
    ninfer = status.get("ninfer") if isinstance(status.get("ninfer"), dict) else {}
    llama = status.get("llama_server") if isinstance(status.get("llama_server"), dict) else {}
    return (
        isinstance(ollama, list)
        and not ollama
        and ninfer.get("listening") is not True
        and not ninfer.get("loaded_models")
        and status.get("vllm_listening") is not True
        and not (isinstance(status.get("unsloth"), dict) and status["unsloth"].get("listening") is True)
        and llama.get("running") is not True
    )


def release_all(cfg: dict[str, Any] | None = None) -> None:
    timeout = float(control_config(cfg).get("unload_timeout_seconds", 120))
    code, _ = control_request("/unload", method="POST", timeout=timeout, cfg=cfg)
    # 409 means there was nothing resident to release; confirm from status.
    if code not in {200, 409, 503}:
        raise ModelControlError(f"/unload returned HTTP {code}")
    status = get_status(cfg)
    if any(job_status(status, name) == "running" for name in ("load", "unload", "ninfer-start", "ninfer-unload")):
        raise ModelControlError("a control job is still running; refusing to load NInfer")
    if not _managed_engines_released(status):
        raise ModelControlError("managed engines were not released; refusing to load NInfer")


def _wait_job(name: str, seconds: float, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, seconds)
    status: dict[str, Any] = {}
    while True:
        status = get_status(cfg)
        if job_status(status, name) != "running":
            return status
        if time.monotonic() >= deadline:
            raise ModelControlError(f"control job {name} did not settle within {seconds:g}s")
        time.sleep(1.0)


def _start_result(
    model: str,
    profile: dict[str, Any],
    status: dict[str, Any],
    request_id: str,
) -> str:
    """Return ready/unavailable only when the correlated job is conclusive."""
    jobs = status.get("jobs")
    if not isinstance(jobs, dict):
        raise ModelControlError("model-control job state is invalid")
    job = jobs.get("ninfer-start")
    if job is None:
        return "ready" if is_loaded(status, profile) else "unavailable"
    if not isinstance(job, dict):
        raise ModelControlError("NInfer start job state is invalid")
    if job.get("request_id") is not None and job.get("request_id") != request_id:
        raise ModelControlError("NInfer start job could not be correlated")
    state = job.get("status")
    if state == "running":
        raise ModelControlError("NInfer start is still running")
    if state == "error":
        if job.get("error_type") == "NInferUnavailable":
            return "unavailable"
        detail = job.get("error") or job.get("error_type") or "unknown error"
        raise ModelControlError(f"NInfer start failed: {detail}")
    if state != "done":
        raise ModelControlError("NInfer start result is unconfirmed")
    detail = job.get("detail")
    if (
        not isinstance(detail, dict)
        or _norm(str(detail.get("profile", ""))) != _norm(str(profile.get("id", "")))
        or detail.get("ready") is not True
        or not is_loaded(status, profile)
    ):
        raise ModelControlError("NInfer start completion is unverified")
    return "ready"


def ensure_model(model: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load a harness NInfer model profile and confirm residency."""
    cfg = cfg if cfg is not None else load_json(CONFIG / "models.json")
    section = control_config(cfg)
    profiles = get_profiles(cfg)
    profile = find_profile(model, profiles)
    if profile is None:
        return {"status": "unavailable", "model": model, "reason": "no matching NInfer profile"}
    profile_id = str(profile.get("id") or profile.get("model_id"))

    status = get_status(cfg)
    if job_status(status, "ninfer-start") == "running":
        status = _wait_job("ninfer-start", float(section.get("drain_timeout_seconds", 60)), cfg)
    if is_loaded(status, profile):
        return {"status": "ready", "model": model, "profile": profile_id, "action": "already-loaded"}

    require_idle(status, cfg)
    release_all(cfg)

    request_id = uuid.uuid4().hex
    code, accepted = control_request(
        "/ninfer/start",
        method="POST",
        payload={"profile": profile_id, "request_id": request_id},
        timeout=15.0,
        cfg=cfg,
    )
    if code == 503 and accepted.get("error_type") == "NInferUnavailable" and accepted.get("request_id") == request_id:
        return {"status": "unavailable", "model": model, "profile": profile_id, "reason": "NInferUnavailable"}
    if code not in {200, 202} or accepted.get("request_id") != request_id:
        raise ModelControlError(f"NInfer start was not accepted (HTTP {code})")

    deadline = time.monotonic() + float(section.get("start_timeout_seconds", 600))
    while True:
        status = get_status(cfg)
        if job_status(status, "ninfer-start") != "running":
            result = _start_result(model, profile, status, request_id)
            return {"status": result, "model": model, "profile": profile_id, "action": "loaded"}
        if time.monotonic() >= deadline:
            status = _wait_job("ninfer-start", float(section.get("drain_timeout_seconds", 60)), cfg)
            result = _start_result(model, profile, status, request_id)
            return {"status": result, "model": model, "profile": profile_id, "action": "loaded-after-drain"}
        time.sleep(1.0)


def release_model(model: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Unload a harness NInfer model natively without stopping its server."""
    cfg = cfg if cfg is not None else load_json(CONFIG / "models.json")
    profiles = get_profiles(cfg)
    profile = find_profile(model, profiles)
    if profile is None:
        return {"status": "already-released", "model": model, "reason": "no matching NInfer profile"}
    profile_id = str(profile.get("id") or profile.get("model_id"))
    # The control app starts a profile by its id, but NInfer unloads by the
    # exact model_id it published (they differ for Inkling-2 profiles).
    unload_id = str(profile.get("model_id") or profile_id)
    status = get_status(cfg)
    if not is_loaded(status, profile):
        return {"status": "already-released", "model": model, "profile": profile_id}

    require_idle(status, cfg)
    timeout = float(control_config(cfg).get("unload_timeout_seconds", 120))
    code, _ = control_request(
        "/ninfer/unload",
        method="POST",
        payload={"model": unload_id},
        timeout=timeout,
        cfg=cfg,
    )
    if code not in {200, 202, 409}:
        raise ModelControlError(f"/ninfer/unload returned HTTP {code}")

    deadline = time.monotonic() + timeout
    while True:
        status = get_status(cfg)
        if job_status(status, "ninfer-unload") == "error":
            raise ModelControlError("NInfer unload job failed")
        if not is_loaded(status, profile) and job_status(status, "ninfer-unload") != "running":
            return {"status": "released", "model": model, "profile": profile_id, "unload_model": unload_id}
        if time.monotonic() >= deadline:
            raise ModelControlError("NInfer unload could not be confirmed")
        time.sleep(1.0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status", "ensure", "release", "profiles"])
    parser.add_argument("--model", help="harness model ID, e.g. ninfer/qwen3.8-27b-nvfp4#medium")
    parser.add_argument("--url", help="override the model-control base URL")
    parser.add_argument("--run-id", help="optional run id for log messages")
    args = parser.parse_args()

    cfg = load_json(CONFIG / "models.json")
    if args.url:
        cfg.setdefault("model_control", {})["url"] = args.url
    try:
        if args.command == "status":
            result = get_status(cfg)
        elif args.command == "profiles":
            result = {"ninfer_profiles": get_profiles(cfg)}
        else:
            if not args.model:
                parser.error(f"--model is required for {args.command}")
            result = ensure_model(args.model, cfg) if args.command == "ensure" else release_model(args.model, cfg)
    except ModelControlError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
