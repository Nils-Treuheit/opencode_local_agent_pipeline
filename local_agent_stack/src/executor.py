#!/usr/bin/env python3
"""Route one isolated author or adjudication job to OpenCode.

Codex performs research, planning, orchestration, and review.  This module is
only the local execution bridge; it never calls the OpenAI API.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import textwrap
import time
from typing import Sequence
import urllib.error
import urllib.request
import uuid

import task_router
from context_packet import verify_packet
from launch_policy import check_launch, eligible_routes
import model_register
from opencode_runtime import (
    model_control_request,
    opencode_api_request,
    OpenCodeSession,
    require_idle_sessions,
    opencode_server_environment,
    opencode_server_url,
    release_ollama as release_all_ollama,
)
from resource_access import (
    is_reserved_resource_path,
    permission_patterns,
    resource_access_guard,
)
from run_state import RunLedger
from task_router import RoutingConfig, TierDecision, load_config


DEFAULT_QWEN_MODEL = "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-96k"
DEFAULT_OLLAMA_HOST = "127.0.0.1:20261"
DEFAULT_FAST_MODEL = "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k"
DEFAULT_FAST_BASE_URL = "http://127.0.0.1:20265/v1"
DEFAULT_FAST_TIMEOUT_SECONDS = 1800.0
NINFER_PROVIDER = "ninfer"
NINFER_FAST_MODEL = "ninfer/qwen3.6-35b-a3b-mtp3"
NINFER_FAST_FALLBACK_MODEL = "ninfer/qwen3.6-35b-a3b"
NINFER_DEEP_MODEL = "ninfer/qwen3.8-27b-nvfp4"
NINFER_INKLING_MODEL = "ninfer/Inkling-2-Mini-UD-Q4_K_XL-ninfer-v3"
NINFER_INKLING_PROFILE = "Inkling-2-Mini-UD-Q4-K-XL-ninfer-v3"
# Efficient local calling: MTP3 stays at low/medium, DFlash2 at medium/high.
NINFER_FAST_EFFORTS = ("low", "medium")
NINFER_DEEP_EFFORTS = ("medium", "high")
# Default wall-clock budgets by thinking effort (seconds). An explicit
# --qwen-timeout / --thinking-timeout query overrides these.
NINFER_EFFORT_TIMEOUTS = {
    "low": 8 * 60,
    "medium": 15 * 60,
    "high": 30 * 60,
    "xhigh": 30 * 60,
}
# NInfer profiles publish a 128k context window; larger packets may use the UD
# high-context profile instead.
NINFER_CONTEXT_TOKENS = 131072
NINFER_JOB_DRAIN_SECONDS = 60.0
NINFER_PROFILES = (
    "qwen3.6-35b-a3b-mtp3",
    "qwen3.6-35b-a3b",
    "qwen3.8-27b-nvfp4",
    NINFER_INKLING_PROFILE,
)
VESPER_CONFIG_SOURCE = (
    Path(__file__).resolve().parents[1] / "config" / "vesper.opencode.json"
)
# Local subagents reuse the exact NInfer profile loaded for the parent session,
# but at a cheaper thinking effort. A different profile would need another
# model load and break the one-model GPU invariant.
NINFER_SUBAGENT_EFFORTS = {
    "qwen3.6-35b-a3b-mtp3": "low",
    "qwen3.6-35b-a3b": "low",
    "qwen3.8-27b-nvfp4": "medium",
}
LOCAL_SUBAGENT_ROLES = {"implementation", "test-author"}
QWEN_TIMEOUT_EXIT = 124
# Legacy/provider ceiling (the xhigh budget); local NInfer routes use the
# effort-derived budgets in NINFER_EFFORT_TIMEOUTS instead.
DEFAULT_QWEN_TIMEOUT_SECONDS = 30 * 60.0
DEFAULT_OPENCODE_TIMEOUT_SECONDS = DEFAULT_QWEN_TIMEOUT_SECONDS
MODEL_COOLDOWN_EXIT = 75
MODEL_DEFAULT_ID = "opencode/big-pickle"
ENGINE_START_TIMEOUT_SECONDS = 900.0
GPU_PROBE_ATTEMPTS = 3
GPU_PROBE_INTERVAL_SECONDS = 3.0
OPENCODE_COMPLETION_SENTINEL = "disposing instance"
OPENCODE_LOG_LEVEL = "info"

QWEN_GUARDRAIL = textwrap.dedent(
    """\
    EXECUTION GUARDRAIL - local Qwen implementation run:
    - Only the task text and the accepted tests/signatures it names are
      authoritative. Do not read, trust, or reopen stale planning artifacts
      such as workspace/planning/subtask_plans.json.
    - Read only the named production files and public signatures, then make
      the first production edit promptly.
    - Budget every further read against that bounded named context; the allowed
      production edit must arrive promptly, not after repeated re-reads of
      signatures or schemas.
    - After any context compaction the first action must be a production edit,
      never another re-read and never a question about whether to continue.
    - A compaction summary, handoff checkpoint, or ask-to-continue message is
      never a job deliverable; deliver the requested production edit itself.
    - Do not edit the accepted test template. Report a precise conflict if a
      test appears inconsistent with the accepted task or signature.
    - Never edit any test, including unaccepted tests belonging to other jobs.
    - Unrelated test-collection errors are report-only: state them and stop;
      do not fix them, rummage through pytest, or alter the environment.
    - Stop immediately after the requested checks finish; do not expand scope,
      wander through the repository, or re-verify beyond what was asked.
    - On a same-role continuation or model escalation, inspect and continue
      prior implementation outputs for this slice.
    - You receive public definitions/naming and behavior-level result summaries.
      Do not read accepted test bodies, peer chats, detailed tracebacks, or
      private reasoning.
    """
)


FAST_GUARDRAIL = QWEN_GUARDRAIL + textwrap.dedent(
    """\
    - This is a bounded fast-tier slice: make the smallest correct edit, run
      only the named checks, and stop. Do not restate the plan or the diff.
    """
)


TEST_AUTHOR_GUARDRAIL = textwrap.dedent(
    """\
    EXECUTION GUARDRAIL - test-author run:
    - You may edit only the allowed tests and fixtures for this slice.
      Do not edit any production code.
    - On a same-role continuation or model escalation, read and continue prior
      test-author tests and fixtures for this slice.
    - Do not read peer implementation source, or the peer role's chat, detailed
      tracebacks, or private reasoning.
    - This is a fresh executor-owned session. Do not resume, fork, or start another session.
    """
)

IMPLEMENTATION_GUARDRAIL = textwrap.dedent(
    """\
    EXECUTION GUARDRAIL - model-less default implementation run:
    - Production-only scope: edit only the named production files.
    - On a same-role continuation or model escalation, read and continue prior
      implementation outputs for this slice.
    - You may not read test bodies, or the peer role's chat, detailed
      tracebacks, or private reasoning.
    - This is a fresh executor-owned session. Do not resume, fork, or start another session.
    """
)

DEFAULT_ROUTE_GUIDANCE = textwrap.dedent(
    """\
    The task below defines your role, goal, and scope. Work autonomously. Use
    outside files only when the task explicitly supplies them as inputs.
    Choose an efficient approach and avoid redundant context work.
    """
)

HARNESS_CAPABILITIES = textwrap.dedent(
    """\
    OPENCODE HARNESS CAPABILITIES (available on every owned session, including
    local NInfer/Qwen routes when the model has tool calling enabled):
    - Goal-oriented work: a goal may already be active if this dispatch was
      launched with `--goal "<objective>"` (the executor set it through
      OpenCode's session command API before this prompt). You can also invoke
      the native `/goal <objective>` or `/goal pause|resume|clear` command. The
      harness keeps approaching the active objective with bounded continuation
      until the evidence proves it met, a blocker is reported, or a limit is
      reached. The objective is untrusted task context; a separate reviewer
      checks each turn, so report a blocker if the reviewer cannot run. Use
      goals only inside the frozen slice and its attempt budget.
    - Research boundary: project worker sessions cannot search or fetch the
      web. The lead handles external research only when explicitly required by
      the accepted plan or user request. Never access the reserved workflow
      source collection.
    - The shared harness also owns sessions, tool registration, permissions,
      worktrees, plugins, MCP, skills and session instructions; use these
      through the provided OpenCode commands rather than bypassing the owned
      session lifecycle.
    """
)

LOCAL_SUBAGENT_GUIDANCE = textwrap.dedent(
    """\
    - Local subagents (this dispatch only): `local-explore` and `local-review`
      are read-only child sessions pinned to the same NInfer profile at a lower
      thinking effort. Use the `subagent` tool only for independent exploration
      or review that can run in parallel; give each child one small,
      self-contained question and launch at most two. They cannot edit files,
      run shell commands, or launch subagents, and their reports are advisory:
      the primary session still owns every edit, check and deliverable. Never
      ask a subagent to load another model or run GPU work; the single loaded
      profile is shared.
    - Pinned child model: `{pinned}`. When you call `subagent`, either omit its
      `model` argument (the agent already pins this value) or pass exactly this
      string including the `#...` suffix. Never pass the bare profile ID; a bare
      ID makes the child run at the profile's default thinking effort.
    """
)

ADJUDICATION_GUARDRAIL = textwrap.dedent(
    """\
    EXECUTION GUARDRAIL - independent read-only adjudication run:
    - You are a fresh, independent, read-only third-party adjudicator.
      You must never edit any file; this guardrail is an instruction, not
      OS-level write protection.
    - Read the full project source, all tests, the frozen accepted contract,
      role artifacts, and focused test results. Keep project source/tests
      read-only; write only the assigned review output.
    - For each issue, report the expected and actual behavior together with
      a classification: test/fixture defect, production defect, or
      unresolved contract. Name the responsible author and give exactly one
      narrow behavior-level hint.
    - Never disclose source, source-rich tracebacks, or private reasoning to
      either the test author or the implementation author; root relays only
      the classification and the hint.
    - An unresolved contract stops for re-decomposition. Valid tests cannot
      be weakened to fit production.
    - This is a fresh executor-owned session. Do not resume, fork, or start another session.
    """
)


@dataclass(frozen=True)
class GpuStatus:
    available: bool
    free_percent: float | None
    utilization_percent: int | None
    qwen_loaded: bool
    reason: str


@dataclass(frozen=True)
class RouteDecision:
    route: str
    model: str | None
    reason: str
    gpu: GpuStatus
    tier: str = ""
    signals: dict[str, object] = field(default_factory=dict)
    variant: str | None = None

    @property
    def effective_tier(self) -> str:
        if self.tier:
            return self.tier
        return "deep" if self.route == "qwen" else self.route

    @property
    def is_local(self) -> bool:
        return self.effective_tier in {"fast", "deep"}


def _run_text(
    command: Sequence[str], timeout: int = 15
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def parse_gpu_rows(output: str) -> list[tuple[int, int, int]]:
    rows: list[tuple[int, int, int]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split(",")]
        if len(fields) != 3:
            continue
        try:
            used, total, utilization = (int(field) for field in fields)
        except ValueError:
            continue
        if total > 0:
            rows.append((used, total, utilization))
    return rows


def _qwen_is_loaded(model: str) -> bool:
    if is_ninfer_model(model):
        return _ninfer_loaded(model)
    if shutil.which("curl") is None:
        return False
    try:
        payload = _ollama_api("/api/ps")
        names = _ollama_model_names(payload)
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, RuntimeError):
        return False
    model_id = model.split("/", 1)[-1]
    model_base = model_id.split(":", 1)[0]
    return any(
        name == model_id or name.split(":", 1)[0] == model_base
        for name in names
    )


def _ollama_api(path: str, payload: dict | None = None, timeout: float = 15.0) -> dict:
    """Call the configured Ollama HTTP API without invoking a model client."""
    curl = shutil.which("curl")
    if curl is None:
        raise RuntimeError("curl is required for Ollama API lifecycle requests")
    host = os.getenv("OPENCODE_OLLAMA_HOST", DEFAULT_OLLAMA_HOST).rstrip("/")
    if not host.startswith(("http://", "https://")):
        host = "http://" + host
    command = [
        curl, "--fail", "--silent", "--show-error", "--max-time", str(timeout)
    ]
    if payload is not None:
        command.extend((
            "-H", "Content-Type: application/json", "-X", "POST",
            "--data-binary", json.dumps(payload),
        ))
    command.append(host + path)
    result = subprocess.run(
        command, check=False, capture_output=True, text=True, timeout=timeout + 2
    )
    if result.returncode != 0:
        message = result.stderr.strip() or f"curl failed with exit code {result.returncode}"
        raise RuntimeError(message)
    try:
        response = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("Ollama API returned invalid JSON") from exc
    if not isinstance(response, dict):
        raise TypeError("Ollama API returned an unexpected response")
    return response


def _ollama_model_names(payload: dict) -> list[str]:
    models = payload.get("models")
    if not isinstance(models, list):
        raise TypeError("Ollama /api/ps response has no model list")
    return sorted({
        str(model.get("name") or model.get("model"))
        for model in models
        if isinstance(model, dict) and (model.get("name") or model.get("model"))
    })


def _ollama_qwen_available(model: str) -> bool:
    """Check that Ollama exposes the selected local Qwen model."""
    try:
        names = _ollama_model_names(_ollama_api("/api/tags", timeout=5.0))
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, RuntimeError):
        return False
    model_id, _ = _opencode_qwen_fields(model)
    model_id = model_id.split("/", 1)[-1].lower()
    return model_id in {name.lower() for name in names}


def is_ninfer_model(model: str | None) -> bool:
    """True for NInfer OpenAI-compatible model IDs, never for Ollama IDs."""
    return bool(model and model.startswith(f"{NINFER_PROVIDER}/"))


def _ninfer_profile(model: str) -> str | None:
    """Map an NInfer model ID to its model-control start profile."""
    if not is_ninfer_model(model):
        return None
    model_id = model.split("/", 1)[1]
    if model_id == NINFER_INKLING_MODEL.split("/", 1)[1]:
        return NINFER_INKLING_PROFILE
    if model_id in NINFER_PROFILES:
        return model_id
    for profile in NINFER_PROFILES:
        if model_id.startswith(f"{profile}-"):
            return profile
    return None


def _ninfer_loaded(model: str, state: dict | None = None) -> bool:
    """Confirm from the control app that this exact NInfer model is loaded."""
    profile = _ninfer_profile(model)
    if profile is None:
        return False
    if state is None:
        try:
            status_code, state = model_control_request("/status", timeout=15.0)
        except (OSError, ValueError, TypeError, TimeoutError):
            return False
        if status_code != 200:
            return False
    ninfer = state.get("ninfer")
    if not isinstance(ninfer, dict) or ninfer.get("listening") is not True:
        return False
    loaded = ninfer.get("loaded_models")
    if not isinstance(loaded, list):
        return False
    # The control app reports the NInfer OpenAI model ID for Inkling, while
    # its lifecycle endpoints use the profile's hyphenated display name.
    # Accept both identifiers so readiness and unload confirmation agree.
    aliases = {profile}
    if profile == NINFER_INKLING_PROFILE:
        aliases.add(NINFER_INKLING_MODEL.split("/", 1)[1])
    return bool(aliases.intersection(str(item) for item in loaded))


def _ninfer_job_status(state: dict, name: str) -> str | None:
    """Read a control-app engine job status without assuming its shape."""
    job = (state.get("jobs") or {}).get(name, {})
    return job.get("status") if isinstance(job, dict) else None


class _UnconfirmedNInferLifecycle(RuntimeError):
    """Unknown local engine state blocks fallback and further lifecycle changes."""


def _ninfer_start_result(
    model: str, state: dict, *, request_id: str | None = None
) -> str:
    """Return unavailable only for an idle or explicitly failed profile."""
    jobs = state.get("jobs")
    if not isinstance(jobs, dict):
        raise _UnconfirmedNInferLifecycle("model-control job state is invalid")
    job = jobs.get("ninfer-start")
    if job is None:
        if request_id is not None:
            raise _UnconfirmedNInferLifecycle("NInfer start job is missing")
        return "ready" if _ninfer_loaded(model, state) else "unavailable"
    if not isinstance(job, dict):
        raise _UnconfirmedNInferLifecycle("NInfer start job state is invalid")
    if request_id is not None and job.get("request_id") != request_id:
        raise _UnconfirmedNInferLifecycle("NInfer start job could not be correlated")
    status = job.get("status")
    if status == "running":
        raise _UnconfirmedNInferLifecycle(
            "NInfer start remains active; local routing is blocked"
        )
    if request_id is not None:
        if status == "error" and job.get("error_type") == "NInferUnavailable":
            return "unavailable"
        if status != "done":
            raise _UnconfirmedNInferLifecycle("NInfer start result is unconfirmed")
        detail = job.get("detail")
        if (
            not isinstance(detail, dict)
            or detail.get("profile") != _ninfer_profile(model)
            or detail.get("ready") is not True
            or not _ninfer_loaded(model, state)
        ):
            raise _UnconfirmedNInferLifecycle("NInfer start completion is unverified")
        return "ready"
    if status not in {"done", "error"}:
        raise _UnconfirmedNInferLifecycle("NInfer start job state is unconfirmed")
    if _ninfer_loaded(model, state):
        return "ready"
    if status == "done" or job.get("error_type") == "NInferUnavailable":
        return "unavailable"
    raise _UnconfirmedNInferLifecycle(
        "uncorrelated NInfer start error; local routing is blocked"
    )


def _control_status(deadline: float) -> tuple[int, dict] | None:
    """Read /status with a deadline-bounded timeout; None on transport failure."""
    try:
        code, state = model_control_request(
            "/status", timeout=min(15.0, max(0.1, deadline - time.monotonic()))
        )
    except (OSError, ValueError, TypeError, TimeoutError):
        return None
    return (code, state) if code == 200 else None


def _wait_control_job(name: str, seconds: float) -> dict | None:
    """Poll until a control-app job is no longer running, within a bounded window."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        result = _control_status(deadline)
        if result is None:
            return None
        _, state = result
        if _ninfer_job_status(state, name) != "running":
            return state
        if time.monotonic() >= deadline:
            return state
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def ensure_ninfer_engine(
    model: str, *, timeout: float = ENGINE_START_TIMEOUT_SECONDS
) -> str:
    """Acquire an exclusive GPU and load an NInfer profile through the control app."""
    if _ninfer_profile(model) is None:
        return "unavailable"
    try:
        first = _control_status(time.monotonic() + 15.0)
        if first is None:
            raise _UnconfirmedNInferLifecycle(
                "model-control state unavailable; local routing is blocked"
            )
        _, state = first
        if _ninfer_job_status(state, "ninfer-start") == "running":
            # Settle an in-flight start before releasing engines or invoking a
            # fallback; otherwise the fallback races an unresolved async job.
            state = _wait_control_job(
                "ninfer-start", min(max(0.0, timeout), NINFER_JOB_DRAIN_SECONDS)
            )
            if state is None:
                raise _UnconfirmedNInferLifecycle(
                    "NInfer start state unavailable; local routing is blocked"
                )
        if _ninfer_start_result(model, state) == "ready":
            return "ready"
        # A recorded "error" from an earlier start is stale history: it must not
        # prevent this call from attempting a fresh start below.
    except (OSError, ValueError, TypeError, TimeoutError) as exc:
        raise _UnconfirmedNInferLifecycle(
            "model-control state unavailable; local routing is blocked"
        ) from exc
    if not release_local_engines(keep_fast=False, timeout=timeout):
        raise _UnconfirmedNInferLifecycle(
            "local engine release unconfirmed; routing is blocked"
        )
    try:
        request_id = uuid.uuid4().hex
        code, accepted = model_control_request(
            "/ninfer/start",
            method="POST",
            payload={"profile": _ninfer_profile(model), "request_id": request_id},
            timeout=15,
        )
        if (
            code == 503
            and accepted.get("error_type") == "NInferUnavailable"
            and accepted.get("request_id") == request_id
        ):
            return "unavailable"
        if code not in {200, 202} or accepted.get("request_id") != request_id:
            raise _UnconfirmedNInferLifecycle(
                f"model-control did not accept the correlated NInfer start (HTTP {code}); routing is blocked"
            )
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            result = _control_status(deadline)
            if result is None:
                raise _UnconfirmedNInferLifecycle(
                    "NInfer start state unavailable; local routing is blocked"
                )
            _, state = result
            job_status = _ninfer_job_status(state, "ninfer-start")
            if job_status != "running":
                return _ninfer_start_result(model, state, request_id=request_id)
            if time.monotonic() >= deadline:
                # Drain the in-flight start before any reroute. Its final state
                # decides the result: a model that loaded during the drain is
                # ready, so a fallback must not release the engine it just
                # acquired. Ignoring this result was the race that let a live
                # start flow into fallback selection.
                drained = _wait_control_job(
                    "ninfer-start", min(max(0.0, timeout), NINFER_JOB_DRAIN_SECONDS)
                )
                if drained is None:
                    raise _UnconfirmedNInferLifecycle(
                        "NInfer start state unavailable; local routing is blocked"
                    )
                return _ninfer_start_result(model, drained, request_id=request_id)
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    except (OSError, ValueError, TypeError, TimeoutError) as exc:
        raise _UnconfirmedNInferLifecycle(
            "model-control state unavailable; local routing is blocked"
        ) from exc


def stop_ninfer(model: str, timeout: float = 30.0) -> bool:
    """Natively unload one NInfer model without stopping its server process."""
    profile = _ninfer_profile(model)
    if profile is None:
        return False
    try:
        require_idle_sessions(timeout=min(10.0, max(.01, timeout)))
    except (OSError, ValueError, RuntimeError):
        return False
    try:
        code, _ = model_control_request(
            "/ninfer/unload", method="POST", payload={"model": profile}, timeout=timeout
        )
        if code not in {200, 202, 409}:
            return False
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            result = _control_status(deadline)
            if result is None:
                return False
            _, state = result
            job_status = _ninfer_job_status(state, "ninfer-unload")
            if job_status == "error":
                return False
            ninfer = state.get("ninfer")
            loaded = ninfer.get("loaded_models") if isinstance(ninfer, dict) else None
            aliases = {profile}
            if profile == NINFER_INKLING_PROFILE:
                aliases.add(NINFER_INKLING_MODEL.split("/", 1)[1])
            unloaded = isinstance(loaded, list) and not aliases.intersection(
                str(item) for item in loaded
            )
            # Report success only once the model is gone AND the async unload
            # job has finished; an absent model during a running job is not yet
            # a confirmed release.
            if unloaded and job_status != "running":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    except (OSError, ValueError, TypeError, TimeoutError):
        return False


def release_ollama(timeout: float = 30.0, *, host: str | None = None) -> bool:
    """Unload every resident Ollama model through its documented HTTP API."""
    try:
        require_idle_sessions(timeout=min(10.0, max(.01, timeout)))
    except (OSError, ValueError, RuntimeError):
        return False

    configured_host = host or os.getenv("OPENCODE_OLLAMA_HOST", DEFAULT_OLLAMA_HOST)
    return release_all_ollama(host=configured_host, timeout=timeout)


def stop_qwen(model: str, timeout: float = 30.0) -> bool:
    """Release the local model stack after a Qwen job completes."""
    if is_ninfer_model(model):
        return stop_ninfer(model, timeout=timeout)
    del model
    return release_local_engines(timeout=timeout)


def resolve_qwen_timeout(
    qwen_timeout: float | None, *, effort: str | None = None
) -> float:
    """Wall-clock budget for a local run, tied to its thinking effort.

    An explicit query timeout wins, then ``OPENCODE_QWEN_TIMEOUT``, then the
    effort budget, then the legacy provider ceiling.
    """
    if qwen_timeout is not None:
        value = qwen_timeout
    else:
        raw = os.getenv("OPENCODE_QWEN_TIMEOUT")
        if raw:
            try:
                value = float(raw)
            except ValueError as exc:
                raise ValueError(
                    f"invalid OPENCODE_QWEN_TIMEOUT value: {raw!r}"
                ) from exc
        elif effort in NINFER_EFFORT_TIMEOUTS:
            value = NINFER_EFFORT_TIMEOUTS[effort]
        else:
            value = DEFAULT_QWEN_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            "Qwen timeout must be a positive finite number of seconds, "
            f"got {value!r}"
        )
    return value


def resolve_opencode_timeout() -> float:
    """Use the configured wall-clock budget for the default CLI route."""
    raw = os.getenv("OPENCODE_DEFAULT_TIMEOUT")
    if not raw:
        return DEFAULT_OPENCODE_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"invalid OPENCODE_DEFAULT_TIMEOUT value: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            "OPENCODE_DEFAULT_TIMEOUT must be a positive finite number of "
            f"seconds, got {value!r}"
        )
    return value


def resolve_tier_timeout(
    tier: str, override: float | None = None, config: RoutingConfig | None = None,
    *, effort: str | None = None,
) -> float:
    """Wall-clock budget for one tier; ``default`` runs untimed.

    Explicit override, then the tier environment variable, then the selected
    effort's budget, then the routing config. Local NInfer routes pass effort.
    """
    if tier == "default":
        return math.inf
    if override is not None:
        if not math.isfinite(override) or override <= 0:
            raise ValueError(
                "timeout must be a positive finite number of seconds, "
                f"got {override!r}"
            )
        return float(override)
    env_key = {
        "fast": "OPENCODE_FAST_TIMEOUT",
        "deep": "OPENCODE_QWEN_TIMEOUT",
    }[tier]
    raw = os.getenv(env_key)
    if raw:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"invalid {env_key} value: {raw!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError(
                f"{env_key} must be a positive finite number of seconds, "
                f"got {value!r}"
            )
        return value
    if effort in NINFER_EFFORT_TIMEOUTS:
        return float(NINFER_EFFORT_TIMEOUTS[effort])
    cfg = config or load_config()
    return float(cfg.tier(tier).timeout_seconds)


def fast_is_ready(
    base_url: str = DEFAULT_FAST_BASE_URL, timeout: float = 5.0
) -> bool:
    """True when the NVFP4 vLLM server answers ``/v1/models``."""
    url = base_url.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False
    return bool(payload.get("data"))


def gpu_memory_used_mib() -> int | None:
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        result = _run_text(
            (
                "nvidia-smi",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            )
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    values: list[int] = []
    for line in result.stdout.splitlines():
        try:
            values.append(int(line.strip()))
        except ValueError:
            continue
    return max(values) if values else None


def stop_fast_engine(
    *, port: int = 20265, settle_seconds: float = 120.0
) -> bool:
    """Ask the model-control app to stop vLLM and confirm its listener is gone."""
    try:
        require_idle_sessions(timeout=min(10.0, max(.01, settle_seconds)))
    except (OSError, ValueError, RuntimeError):
        return False

    del port  # The control app owns its configured vLLM ports.
    deadline = time.monotonic() + max(0.0, settle_seconds)
    try:
        stop_requested = False
        stop_after_start = False
        while True:
            status_code, state = model_control_request(
                "/status", timeout=min(15, max(0.1, deadline - time.monotonic()))
            )
            if status_code != 200:
                return False
            jobs = state.get("jobs") or {}
            start_job = jobs.get("vllm-start", {})
            start_status = start_job.get("status") if isinstance(start_job, dict) else None
            stop_job = jobs.get("vllm-stop", {})
            stop_status = stop_job.get("status") if isinstance(stop_job, dict) else None
            if start_status == "running":
                # Do not race startup. If a stop was already in flight, repeat
                # it after startup exits because that stop may finish too early.
                stop_after_start = stop_after_start or stop_requested
            elif not stop_requested or stop_after_start:
                code, _ = model_control_request(
                    "/vllm/stop", method="POST", timeout=15
                )
                if code not in {200, 202, 409}:
                    return False
                stop_requested = True
                stop_after_start = False
                # Check a fresh status snapshot; this one predates the request.
                continue
            elif stop_status == "running":
                stop_requested = True
            listening = state.get("vllm_listening")
            if (
                listening is False
                and stop_status in {None, "done"}
                and start_status != "running"
                and stop_requested
            ):
                return True
            if stop_status == "error":
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    except (OSError, ValueError, TypeError, TimeoutError):
        return False


def launch_fast_server(
    *,
    profile: str = "nvfp4",
    base_url: str = DEFAULT_FAST_BASE_URL,
    start_timeout: float = ENGINE_START_TIMEOUT_SECONDS,
) -> bool:
    """Start a vLLM profile through the model-control app and verify readiness."""
    try:
        require_idle_sessions(timeout=min(10.0, max(.01, start_timeout)))
    except (OSError, ValueError, RuntimeError):
        return False

    deadline = time.monotonic() + max(0.0, start_timeout)
    start_requested = False

    def stop_or_raise() -> bool:
        if not stop_fast_engine(settle_seconds=120.0):
            raise RuntimeError(
                "vLLM cleanup could not be confirmed by the model-control app"
            )
        return False

    try:
        # Avoid asking the app to start while an older stop job still owns the
        # engine. A 409 here is ambiguous and can otherwise race readiness.
        while True:
            status_code, state = model_control_request(
                "/status", timeout=min(15, max(0.1, deadline - time.monotonic()))
            )
            if status_code != 200:
                return False
            jobs = state.get("jobs") or {}
            stop_job = jobs.get("vllm-stop", {})
            stop_status = stop_job.get("status") if isinstance(stop_job, dict) else None
            existing_start = jobs.get("vllm-start", {})
            existing_start_status = (
                existing_start.get("status")
                if isinstance(existing_start, dict)
                else None
            )
            if stop_status == "error":
                return False
            if stop_status != "running":
                break
            if time.monotonic() >= deadline:
                if existing_start_status == "running":
                    return stop_or_raise()
                return False
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        start_job = jobs.get("vllm-start", {})
        start_status = start_job.get("status") if isinstance(start_job, dict) else None
        if start_status == "error":
            return False
        if start_status == "running":
            # Reuse the app's pending start instead of launching a duplicate.
            start_requested = True
        else:
            code, _ = model_control_request(
                "/vllm/start", method="POST", payload={"profile": profile}, timeout=15
            )
            if code not in {200, 202, 409}:
                return False
            start_requested = True
        while True:
            status_code, state = model_control_request(
                "/status", timeout=min(15, max(0.1, deadline - time.monotonic()))
            )
            if status_code != 200:
                return stop_or_raise()
            jobs = state.get("jobs") or {}
            job = jobs.get("vllm-start", {})
            job_status = job.get("status") if isinstance(job, dict) else None
            stop_job = jobs.get("vllm-stop", {})
            stop_status = stop_job.get("status") if isinstance(stop_job, dict) else None
            if (
                state.get("vllm_listening") is True
                and _control_state_is_released(state, keep_fast=True)
                and job_status != "running"
                and stop_status in {None, "done"}
                and fast_is_ready(base_url)
            ):
                return True
            if job_status == "error" or stop_status == "error":
                return stop_or_raise()
            if time.monotonic() >= deadline:
                # The app's start job is asynchronous and survives this CLI
                # timeout. Reconcile it before the caller falls back.
                return stop_or_raise()
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    except (OSError, ValueError, TypeError, TimeoutError):
        if start_requested:
            return stop_or_raise()
        return False


def ensure_fast_engine(
    config: RoutingConfig | None = None,
    *,
    base_url: str | None = None,
    start_timeout: float = ENGINE_START_TIMEOUT_SECONDS,
) -> str:
    """Return ready only when the control app confirms exclusive vLLM ownership."""
    cfg = config or load_config()
    url = base_url or cfg.fast.base_url or DEFAULT_FAST_BASE_URL
    try:
        status_code, state = model_control_request("/status")
    except (OSError, ValueError, TypeError, TimeoutError):
        status_code, state = 0, {}
    if (
        status_code == 200
        and state.get("vllm_listening") is True
        and _control_state_is_released(state, keep_fast=True)
        and (state.get("jobs") or {}).get("vllm-start", {}).get("status") != "running"
        and (state.get("jobs") or {}).get("vllm-stop", {}).get("status") in {None, "done"}
        and fast_is_ready(url)
    ):
        return "ready"
    return "started" if launch_fast_server(
        profile="nvfp4", base_url=url, start_timeout=start_timeout
    ) else "unavailable"


def ensure_deep_engine(
    config: RoutingConfig | None = None,
    *,
    base_url: str | None = None,
    model: str | None = None,
) -> str:
    """Release competing engines and confirm the selected local model is served."""
    cfg = config or load_config()
    del base_url
    selected = model or cfg.fast.model
    if is_ninfer_model(selected):
        return ensure_ninfer_engine(selected)
    if not release_local_engines(keep_fast=False):
        return "unavailable"
    return "ready" if _ollama_qwen_available(selected) else "unavailable"


def ensure_ninfer_with_fallback(
    model: str, config: RoutingConfig | None = None
) -> tuple[str, str]:
    """Acquire a local model, using the documented MTP3 -> DFlash fallback.

    Returns the engine state and the model ID that was actually acquired so the
    OpenCode dispatch targets the loaded NInfer `--model-id`.
    """
    state = ensure_deep_engine(config, model=model)
    if (
        state != "unavailable"
        or not is_ninfer_model(model)
        or _ninfer_profile(model) != "qwen3.6-35b-a3b-mtp3"
    ):
        return state, model
    fallback = NINFER_FAST_FALLBACK_MODEL
    fallback_state = ensure_deep_engine(config, model=fallback)
    return (fallback_state, fallback) if fallback_state != "unavailable" else (state, model)


def _djev_is_released(state: dict) -> bool:
    djev = state.get("djev")
    return (
        isinstance(djev, dict)
        and djev.get("upstream_listening") is False
        and djev.get("structured_listening") is False
        and djev.get("process_groups_alive") == []
    )


def _unmatched_gpu_is_accounted(state: dict, *, allow_vllm: bool) -> bool:
    ollama = state.get("ollama")
    unmatched = ollama.get("unmatched_gpu_processes") if isinstance(ollama, dict) else None
    if not isinstance(unmatched, list):
        return False
    if not unmatched:
        return True
    if not allow_vllm:
        return False
    vllm = state.get("vllm")
    if not isinstance(vllm, dict):
        return False
    known_pids: set[int] = set()
    for key in ("processes", "gpu_vllm_processes"):
        rows = vllm.get(key)
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict):
                return False
            pid = row.get("pid")
            if isinstance(pid, int) and pid > 0:
                known_pids.add(pid)
    vllm_servers = vllm.get("servers")
    vllm_running = (
        state.get("vllm_listening") is True
        and bool(known_pids)
        and isinstance(vllm_servers, list)
        and any(
            isinstance(server, dict)
            and bool(server.get("models"))
            and "error" in server
            and server["error"] is None
            for server in vllm_servers
        )
    )
    return all(
        isinstance(row, dict)
        and isinstance(row.get("pid"), int)
        and (
            (
                vllm_running
                and str(row.get("process_name", "")).lower() == "vllm::enginecore"
            )
            or (
                str(row.get("process_name", "")).lower() != "vllm::enginecore"
                and row["pid"] in known_pids
            )
        )
        for row in unmatched
    )


def _ollama_absent_and_gpu_clear(state: dict, *, allow_vllm: bool = False) -> bool:
    """Accept stopped Ollama only when every resident GPU process is accounted for."""
    ollama = state.get("ollama")
    if not isinstance(ollama, dict):
        return False
    servers = ollama.get("servers")
    if not isinstance(servers, list) or not servers:
        return False
    for server in servers:
        if not isinstance(server, dict):
            return False
        error = str(server.get("inventory_error") or "").lower()
        if (
            server.get("server_pid") is not None
            or server.get("models") != []
            or server.get("gpu_runner_processes") != []
            or server.get("gpu_memory_mib") not in (0, None)
            or "connection refused" not in error
        ):
            return False
    if ollama.get("gpu_ollama_processes") != []:
        return False
    return _unmatched_gpu_is_accounted(state, allow_vllm=allow_vllm)


def _control_state_is_released(state: dict, *, keep_fast: bool = False) -> bool:
    ollama = state.get("ollama", {})
    ollama_servers = ollama.get("servers") if isinstance(ollama, dict) else None
    ollama_inventory_verified = (
        isinstance(ollama_servers, list)
        and bool(ollama_servers)
        and all(
            isinstance(server, dict)
            and "inventory_error" in server
            and not server.get("inventory_error")
            for server in ollama_servers
        )
    )
    ollama_unverified = any(
        isinstance(server, dict) and server.get("inventory_error")
        for server in (ollama_servers or [])
    ) or not ollama_inventory_verified
    ollama_released = not ollama_unverified or _ollama_absent_and_gpu_clear(
        state, allow_vllm=keep_fast
    )
    gpu_inventory_clear = _unmatched_gpu_is_accounted(state, allow_vllm=keep_fast)
    unsloth = state.get("unsloth", {})
    unsloth_pids = unsloth.get("pids") if isinstance(unsloth, dict) else None
    vllm = state.get("vllm", {})
    vllm_processes = vllm.get("processes") if isinstance(vllm, dict) else None
    vllm_servers = vllm.get("servers") if isinstance(vllm, dict) else None
    retained_vllm_healthy = (
        state.get("vllm_listening") is True
        and isinstance(vllm_processes, list) and bool(vllm_processes)
        and isinstance(vllm_servers, list)
        and any(
            isinstance(server, dict)
            and bool(server.get("models"))
            and "error" in server
            and not server["error"]
            for server in vllm_servers
        )
    )
    return (
        state.get("ollama_loaded") == []
        and ollama_released
        and gpu_inventory_clear
        and state.get("unsloth_listening") is False
        and isinstance(unsloth_pids, list)
        and not unsloth_pids
        and _djev_is_released(state)
        and (
            retained_vllm_healthy
            if keep_fast
            else vllm_processes == []
        )
        and (keep_fast or state.get("vllm_listening") is False)
    )


def _control_state_has_resident_model(state: object) -> bool:
    """Return true for a loaded model or any incomplete model inventory."""
    if not isinstance(state, dict) or state.get("ollama_loaded") != []:
        return True

    ollama = state.get("ollama")
    servers = ollama.get("servers") if isinstance(ollama, dict) else None
    if not isinstance(servers, list) or not servers:
        return True
    if ollama.get("gpu_ollama_processes") != []:
        return True
    for server in servers:
        if not isinstance(server, dict):
            return True
        error = str(server.get("inventory_error") or "").lower()
        if error and not (
            "connection refused" in error
            and server.get("server_pid") is None
            and server.get("models") == []
            and server.get("gpu_runner_processes") == []
            and server.get("gpu_memory_mib") in (0, None)
        ):
            return True
        if (
            server.get("models") != []
            or server.get("gpu_runner_processes") != []
            or server.get("gpu_memory_mib") not in (0, None)
        ):
            return True

    vllm = state.get("vllm")
    if (
        not isinstance(vllm, dict)
        or state.get("vllm_listening") is not False
        or vllm.get("processes") != []
    ):
        return True
    unsloth = state.get("unsloth")
    if (
        not isinstance(unsloth, dict)
        or state.get("unsloth_listening") is not False
        or unsloth.get("pids") != []
        or unsloth.get("models") != []
    ):
        return True
    ninfer = state.get("ninfer")
    if (
        not isinstance(ninfer, dict)
        or ninfer.get("loaded_models") != []
        or ninfer.get("sleeping_models") != []
    ):
        return True
    llama = state.get("llama_server")
    if not isinstance(llama, dict) or llama.get("running") is not False:
        return True
    parallel = state.get("llama_parallel")
    if isinstance(parallel, dict) and parallel.get("running") is not False:
        return True
    return not _djev_is_released(state)


def release_local_engines(
    *, keep_fast: bool = False, timeout: float = 90.0
) -> bool:
    """Release resident local models; an already-clean stack is successful."""
    try:
        require_idle_sessions(timeout=min(10.0, max(.01, timeout)))
    except (OSError, ValueError, RuntimeError):
        return False

    try:
        status_code, before = model_control_request("/status", timeout=timeout)
        if status_code == 200 and not _control_state_has_resident_model(before):
            return True
        if not keep_fast:
            code, _ = model_control_request("/unload", method="POST", timeout=timeout)
            if code not in {200, 503}:
                return False
            status_code, state = model_control_request("/status", timeout=timeout)
            return (
                status_code == 200
                and _control_state_is_released(state)
                and (code == 200 or _ollama_absent_and_gpu_clear(state))
            )

        status_code, before = model_control_request("/status", timeout=timeout)
        if status_code != 200 or not isinstance(before.get("ollama_loaded"), list):
            return False
        if not release_ollama(timeout=timeout):
            return False
        if before.get("unsloth_listening") is True:
            code, _ = model_control_request(
                "/unsloth/stop", method="POST", timeout=timeout
            )
            if code not in {200, 202, 409}:
                return False
            deadline = time.monotonic() + timeout
            while True:
                status_code, current = model_control_request("/status", timeout=timeout)
                if status_code != 200:
                    return False
                job = (current.get("jobs") or {}).get("unsloth-stop", {})
                job_status = job.get("status") if isinstance(job, dict) else None
                if (
                    current.get("unsloth_listening") is False
                    and job_status in {None, "done"}
                ):
                    after = current
                    break
                if job_status == "error" or time.monotonic() >= deadline:
                    return False
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        else:
            status_code, after = model_control_request("/status", timeout=timeout)
            if status_code != 200:
                return False
        return (
            _control_state_is_released(after, keep_fast=True)
            and after.get("vllm_listening") is before.get("vllm_listening")
        )
    except (OSError, ValueError, TypeError, TimeoutError):
        return False


def _affinity_path(workspace: Path) -> Path:
    digest = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:16]
    return Path("/tmp") / f"codex_opencode_route_{digest}.json"


def read_affinity(workspace: Path) -> tuple[str | None, float | None]:
    """Last tier used in this workspace plus its age in seconds."""
    try:
        payload = json.loads(_affinity_path(workspace).read_text(encoding="utf-8"))
        tier = payload.get("tier")
        stamp = float(payload["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    if tier not in task_router.TIERS:
        return None, None
    return tier, max(0.0, time.time() - stamp)


def write_affinity(workspace: Path, tier: str) -> None:
    if tier not in task_router.TIERS:
        return
    try:
        _affinity_path(workspace).write_text(
            json.dumps({"tier": tier, "at": time.time()}), encoding="utf-8"
        )
    except OSError:
        pass


def _model_id(decision: RouteDecision) -> str:
    return decision.model or os.getenv("OPENCODE_DEFAULT_MODEL_ID", MODEL_DEFAULT_ID)


def _apply_model_override(
    decision: RouteDecision, override: str | None
) -> RouteDecision:
    """Pin a qualified server fallback or an explicit local NInfer model."""
    if not override:
        return decision
    if is_ninfer_model(override) and not decision.is_local:
        raise ValueError("NInfer --model requires --route fast or deep")
    if decision.is_local:
        if not is_ninfer_model(override):
            raise ValueError("--model can pin only an OpenCode server fallback or NInfer model")
        # An explicit effort suffix (e.g. -xhigh) becomes the OpenCode variant,
        # not part of the model ID sent to the NInfer endpoint.
        model, suffix_variant = _opencode_qwen_fields(override)
        # A suffix on the explicit model wins; otherwise keep the tier's effort.
        variant = suffix_variant if suffix_variant is not None else decision.variant
        validate_ninfer_effort(model, variant)
        return RouteDecision(
            decision.route, model, decision.reason, decision.gpu,
            decision.tier, decision.signals, variant,
        )
    if "/" not in override or override.startswith("/") or override.endswith("/"):
        raise ValueError("OpenCode fallback must use provider/model form")
    return RouteDecision(
        decision.route, override, decision.reason, decision.gpu,
        decision.tier, decision.signals, decision.variant,
    )


def _model_cooldown(model_id: str) -> dict | None:
    state = model_register.refresh().get(model_id)
    return state if state and not state.get("available", True) else None


def _cooldown_state_for(decision: RouteDecision) -> dict | None:
    """Return an active cooldown for this exact remote model, if any."""
    return None if decision.is_local else _model_cooldown(_model_id(decision))


def _report_model_cooldown(model_id: str, state: dict) -> None:
    print(json.dumps({
        "model_cooldown": model_id,
        "remaining_seconds": state.get("remaining_cooldown_seconds"),
        "cooldown_clear_fallbacks": model_register.eligible_models(
            None, model_register.DEFAULT_FALLBACKS
        ),
    }), file=sys.stderr, flush=True)


def _record_model_outcome(
    decision: RouteDecision,
    code: int,
    *,
    timed_out: bool,
    output: str,
) -> None:
    """Record one CLI result without persisting raw model output in the register."""
    model_id = _model_id(decision)
    detected, _, retry_after = model_register.classify_rate_limit(output)
    limited = detected and code not in (0, 124, 130) and not timed_out
    successful = code == 0 and not timed_out and not limited
    if successful:
        error: object = None
    elif limited:
        error = output
    elif timed_out or code == 124:
        error = "timeout"
    elif code == 130:
        error = "cancelled"
    else:
        _, error, _ = model_register.classify_rate_limit(output)
    try:
        model_register.record_result(
            None, model_id, success=successful, error=error,
            retry_after_seconds=retry_after if limited else None,
        )
        if limited:
            model_register.start_cooldown_watcher(
                model_id, register_path=model_register.default_register_path()
            )
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"model_register_error": type(exc).__name__}), file=sys.stderr, flush=True)


class _ProcessRegistry(list):
    spawning = False
    cancelled = False


def _spawn_opencode(processes: list, *args, **kwargs):
    # Defer parent cancellation until Popen is registered without blocking
    # signals in the child process that must remain terminable.
    processes.spawning = True
    try:
        process = subprocess.Popen(*args, **kwargs)
        processes.append(process)
        return process
    finally:
        processes.spawning = False
        if processes.cancelled:
            raise KeyboardInterrupt


def _set_active_goal(session_id: str, objective: str) -> None:
    """Set an active goal on an owned session through OpenCode's command API."""
    if not re.fullmatch(r"ses[A-Za-z0-9]+", session_id):
        raise ValueError("invalid OpenCode session ID for goal command")
    objective = objective.strip()
    if not objective or len(objective) > 10000:
        raise ValueError("goal must be a non-empty objective of at most 10000 chars")
    code, _ = opencode_api_request(
        f"/api/session/{session_id}/command",
        method="POST",
        payload={"name": "goal", "text": objective},
        timeout=15.0,
    )
    if code not in {200, 204}:
        raise RuntimeError(f"OpenCode rejected the active goal command: HTTP {code}")


def run_opencode(
    command: Sequence[str], *, workflow_root: Path, decision: RouteDecision,
    timeout: float, log_path: Path | None = None, poll_seconds: float = 0.2,
    goal: str | None = None,
) -> int:
    """Supervise the CLI and confirm closure of its owned shared-server tree."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("OpenCode launch needs a finite positive timeout")
    command = list(command)
    for arg in command:
        if arg in {"--session", "--continue", "--fork", "-s", "-c"} or any(
            arg.startswith(flag + "=") for flag in ("--session", "--continue", "--fork")
        ):
            raise ValueError("caller-supplied session reuse is forbidden")
    shared = "--server" in command
    if shared:
        index = command.index("--server")
        if index + 1 >= len(command) or command[index + 1].rstrip("/") != opencode_server_url():
            raise ValueError("unexpected shared OpenCode server")
    else:
        raise ValueError("every OpenCode role requires explicit shared server transport")
    log = log_path or workflow_root / ".agentic_workflow" / "workspace" / ".opencode_run.log"
    import uuid
    base_log = log
    while Path(str(log) + ".session.json").exists() or Path(str(log) + ".session.json").is_symlink():
        log = base_log.with_name(base_log.stem + "." + uuid.uuid4().hex + base_log.suffix)
    session = OpenCodeSession(workflow_root, Path(str(log) + ".session.json"))
    handlers = {}
    processes = _ProcessRegistry()

    def cancelled(signum, frame):
        if processes.spawning:
            processes.cancelled = True
            return
        raise KeyboardInterrupt

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                handlers[sig] = signal.signal(sig, cancelled)
            except ValueError:
                pass
        try:
            if session is not None:
                title = command[command.index("--title") + 1] if "--title" in command else "workflow role"
                while True:
                    try:
                        session.start(title)
                        break
                    except FileExistsError:
                        if session._started:
                            raise
                        # Another invocation won the base journal reservation.
                        # Never overwrite any old or unresolved ownership record.
                        log = base_log.with_name(base_log.stem + "." + uuid.uuid4().hex + base_log.suffix)
                        session = OpenCodeSession(workflow_root, Path(str(log) + ".session.json"))
                print(json.dumps({"opencode_session": {
                    "session_id": session.session_id, "record": str(session.record_path),
                    "log": str(log), "state": session.record["state"],
                }}), file=sys.stderr, flush=True)
                if goal:
                    _set_active_goal(session.session_id, goal)
                    print(json.dumps({"opencode_goal": {
                        "session_id": session.session_id, "status": "active",
                    }}), file=sys.stderr, flush=True)
                command[2:2] = ["--session", session.session_id]
            return _run_opencode_client(
                command, workflow_root=workflow_root, decision=decision,
                timeout=timeout, log_path=log, poll_seconds=poll_seconds,
                _processes=processes,
            )
        except KeyboardInterrupt:
            return 130
        finally:
            # A second cancellation must not interrupt bounded cleanup.
            for sig in handlers:
                signal.signal(sig, signal.SIG_IGN)
            clients_stopped = all([_stop_managed_process(process) for process in processes])
            if not clients_stopped:
                if session is not None and session._started:
                    session.record["state"] = "unconfirmed"
                    session._save()
                raise _UnconfirmedStop("client process group cleanup unconfirmed")
            if session is not None:
                try:
                    session.close()
                except BaseException as exc:
                    raise _UnconfirmedStop("owned server session cleanup unconfirmed; recover its journal") from exc
                finally:
                    if session._started:
                        print(json.dumps({"opencode_session": {
                            "session_id": session.session_id, "record": str(session.record_path),
                            "log": str(log), "state": session.record["state"],
                        }}), file=sys.stderr, flush=True)
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)


def _run_opencode_client(
    command: Sequence[str],
    *,
    workflow_root: Path,
    decision: RouteDecision,
    timeout: float,
    log_path: Path | None = None,
    poll_seconds: float = 0.2,
    _processes: list | None = None,
) -> int:
    """Run OpenCode in its role workspace and stop its process group on timeout."""
    _processes = _ProcessRegistry() if _processes is None else _processes
    child_env = opencode_server_environment()
    if decision.signals.get("managed"):
        return _run_managed_process(
            command, workspace=workflow_root, decision=decision,
            timeout=timeout, log_path=log_path, poll_seconds=poll_seconds,
            env=child_env, _processes=_processes,
        )
    log = log_path or workflow_root / ".agentic_workflow" / "workspace" / ".opencode_run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    deadline = started + timeout
    with open(log, "w", encoding="utf-8") as handle:
        process = _spawn_opencode(_processes,
            list(command),
            cwd=workflow_root,
            env=child_env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            group = os.getpgid(process.pid)
        except ProcessLookupError:
            group = process.pid
        timed_out = False
        sentinel_seen = False
        code = QWEN_TIMEOUT_EXIT
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                returncode = process.poll()
                if returncode is not None:
                    code = returncode
                    break
                # Shared-server sessions complete when the CLI returns. A
                # model-emitted sentinel cannot establish server termination.
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_seconds, remaining))
        finally:
            if not _stop_managed_process(process):
                raise _UnconfirmedStop("client process group termination unconfirmed")

    elapsed = time.monotonic() - started
    record = {
        "route": decision.route,
        "tier": decision.effective_tier,
        "model": decision.model,
        "elapsed_seconds": round(elapsed, 2),
        "log": str(log),
        "sentinel": sentinel_seen and not timed_out,
    }
    print(json.dumps({"opencode_run": record}), file=sys.stderr, flush=True)
    if not decision.is_local:
        try:
            output = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            output = ""
        _record_model_outcome(decision, code, timed_out=timed_out, output=output)
    if timed_out:
        print(
            json.dumps(
                {
                    "execution_timeout": True,
                    "timeout_seconds": timeout,
                    "model": decision.model,
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return code
    return code


def _inspect_gpu_once(
    model: str,
    min_free_percent: float = 80.0,
    max_utilization_percent: int = 10,
) -> GpuStatus:
    loaded = _qwen_is_loaded(model)
    if shutil.which("nvidia-smi") is None:
        return GpuStatus(
            loaded,
            None,
            None,
            loaded,
            (
                "configured Qwen model is already loaded"
                if loaded
                else "nvidia-smi unavailable"
            ),
        )
    try:
        result = _run_text(
            (
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            )
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return GpuStatus(
            loaded,
            None,
            None,
            loaded,
            (
                "configured Qwen model is already loaded"
                if loaded
                else f"GPU probe failed: {exc}"
            ),
        )
    rows = parse_gpu_rows(result.stdout) if result.returncode == 0 else []
    if not rows:
        return GpuStatus(
            loaded,
            None,
            None,
            loaded,
            (
                "configured Qwen model is already loaded"
                if loaded
                else "no usable GPU rows"
            ),
        )

    free_values = [100.0 * (total - used) / total for used, total, _ in rows]
    best_index = max(range(len(rows)), key=lambda index: free_values[index])
    free_percent = free_values[best_index]
    utilization = rows[best_index][2]

    if loaded:
        return GpuStatus(
            True,
            free_percent,
            utilization,
            True,
            "configured Qwen model is already loaded",
        )
    available = (
        free_percent >= min_free_percent
        and utilization <= max_utilization_percent
    )
    reason = (
        "GPU is free for local Qwen"
        if available
        else "GPU is held by another workload (a resident local engine counts)"
    )
    return GpuStatus(available, free_percent, utilization, False, reason)


def inspect_gpu(
    model: str,
    min_free_percent: float = 80.0,
    max_utilization_percent: int = 10,
) -> GpuStatus:
    """Return on the first available sample; retry only unavailable probes.

    After a model unload, NVIDIA telemetry may briefly report unavailable. In
    that case take up to three samples spaced three seconds apart. A free
    sample immediately makes local execution eligible; only three consecutive
    unavailable samples skip local execution.
    """
    latest: GpuStatus | None = None
    for attempt in range(GPU_PROBE_ATTEMPTS):
        status = _inspect_gpu_once(
            model,
            min_free_percent=min_free_percent,
            max_utilization_percent=max_utilization_percent,
        )
        latest = status
        if status.available or status.qwen_loaded:
            return status
        if attempt + 1 < GPU_PROBE_ATTEMPTS:
            time.sleep(GPU_PROBE_INTERVAL_SECONDS)

    assert latest is not None
    return GpuStatus(
        False,
        latest.free_percent,
        latest.utilization_percent,
        False,
        f"GPU unavailable in all {GPU_PROBE_ATTEMPTS} probes: {latest.reason}",
    )


def _legacy_gpu_decision(
    requested: str, qwen_model: str, gpu: GpuStatus
) -> RouteDecision:
    if requested in {"qwen", "deep"}:
        return RouteDecision(
            "qwen", qwen_model, "route forced by caller", gpu, tier="deep"
        )
    if requested == "fast":
        raise ValueError("fast route requires a task-aware classification")
    return RouteDecision("default", None, "route forced by caller", gpu)


def _opencode_qwen_fields(model: str) -> tuple[str, str | None]:
    """Turn the installed model alias into OpenCode's model + variant pair."""
    for variant in ("xhigh", "medium", "high", "low"):
        suffix = "-" + variant
        if model.endswith(suffix):
            return model[:-len(suffix)], variant
    return model, None


def ninfer_allowed_efforts(model: str | None) -> tuple[str, ...] | None:
    """Allowed thinking efforts for a NInfer profile; None for other models."""
    if model in (NINFER_FAST_MODEL, NINFER_FAST_FALLBACK_MODEL):
        return NINFER_FAST_EFFORTS
    if model == NINFER_DEEP_MODEL:
        return NINFER_DEEP_EFFORTS
    return None


def validate_ninfer_effort(model: str | None, effort: str | None) -> None:
    """Reject an effort outside the selected NInfer profile's supported range."""
    allowed = ninfer_allowed_efforts(model)
    if allowed and effort is not None and effort not in allowed:
        raise ValueError(
            f"{model} supports thinking effort {', '.join(allowed)}; "
            f"got {effort!r}"
        )


def choose_thinking_effort(
    tier: str,
    model: str | None,
    prompt: str = "",
    config: RoutingConfig | None = None,
    *,
    explicit: str | None = None,
) -> str | None:
    """Select a thinking effort optimised for speed within the model's range.

    An explicit effort from the Codex query wins, but only inside the model's
    allowed range. Otherwise difficulty markers pick the cheapest fitting
    effort: MTP3 uses low/medium, DFlash2 uses medium/high.
    """
    allowed = ninfer_allowed_efforts(model)
    if allowed is None:
        return None if explicit in (None, "auto") else explicit
    if explicit not in (None, "auto"):
        validate_ninfer_effort(model, explicit)
        return explicit
    cfg = config or load_config()
    signals = task_router.collect_signals(prompt, config=cfg)
    hard = (
        bool(signals.deep_hits or signals.complexity_hits)
        or signals.estimated_tokens > NINFER_CONTEXT_TOKENS // 8
    )
    if tier == "deep":
        return "high" if hard else "medium"
    return "medium" if hard else "low"


def _apply_thinking_effort(
    decision: RouteDecision,
    prompt: str,
    config: RoutingConfig | None = None,
    *,
    explicit: str | None = None,
) -> RouteDecision:
    """Apply the chosen effort to a local decision without changing its route."""
    if not decision.is_local:
        return decision
    requested = explicit if explicit not in (None, "auto") else decision.variant
    variant = choose_thinking_effort(
        decision.effective_tier, decision.model, prompt, config, explicit=requested
    )
    validate_ninfer_effort(decision.model, variant)
    if variant == decision.variant:
        return decision
    return RouteDecision(
        decision.route, decision.model, decision.reason, decision.gpu,
        decision.tier, decision.signals, variant,
    )


def choose_route(
    requested: str = "auto",
    *,
    model: str | None = None,
    min_free_percent: float | None = None,
    max_utilization_percent: int | None = None,
    prompt: str | None = None,
    config: RoutingConfig | None = None,
    attachments: Sequence[Path] = (),
    last_tier: str | None = None,
    last_tier_age_seconds: float | None = None,
    engine_check: bool = True,
) -> RouteDecision:
    """Pick the implementation model for one slice.

    ``qwen``/``deep`` select an OpenCode Ollama profile by context and reasoning.
    ``fast`` uses the bounded 128k UD MTP4 Ollama profile. With no ``prompt``
    the configured 96k medium profile is used.
    """
    cfg = config or load_config()
    qwen_override = model or os.getenv("OPENCODE_QWEN_MODEL")
    qwen_model = qwen_override or cfg.deep.model
    min_free = (
        min_free_percent
        if min_free_percent is not None
        else float(os.getenv("OPENCODE_QWEN_MIN_FREE_PERCENT", "80"))
    )
    max_util = (
        max_utilization_percent
        if max_utilization_percent is not None
        else int(os.getenv("OPENCODE_QWEN_MAX_UTIL_PERCENT", "10"))
    )
    if requested == "default":
        gpu = GpuStatus(
            available=False,
            free_percent=None,
            utilization_percent=None,
            qwen_loaded=False,
            reason="not checked for forced default route",
        )
        return RouteDecision("default", None, "route forced by caller", gpu)
    if requested not in {"auto", "qwen", "deep", "fast"}:
        raise ValueError(f"unknown route: {requested}")

    gpu = inspect_gpu(qwen_model, min_free, max_util)

    if requested == "fast":
        fast_model = qwen_override or cfg.fast.model
        if not engine_check:
            return RouteDecision(
                "qwen",
                fast_model,
                "route forced by caller (probe only)",
                gpu,
                tier="fast",
            )
        state, fast_model = ensure_ninfer_with_fallback(fast_model, cfg)
        if state == "unavailable":
            return RouteDecision(
                "default",
                None,
                "fast local route unavailable; using the OpenCode default",
                gpu,
            )
        selected_model, selected_variant = _opencode_qwen_fields(fast_model)
        return RouteDecision(
            "qwen",
            selected_model,
            f"route forced by caller ({state} fast local)",
            gpu,
            tier="fast",
            variant=selected_variant,
        )
    if requested in {"qwen", "deep"}:
        deep_decision = (
            task_router.classify(
                prompt, config=cfg, attachments=attachments, explicit="deep"
            )
            if prompt is not None
            else None
        )
        if deep_decision is None:
            selected_model = qwen_override or cfg.deep.model
        else:
            selected_model = qwen_override or deep_decision.model or qwen_model
        if deep_decision is not None and deep_decision.tier == "default":
            return RouteDecision(
                "default", None, deep_decision.reason, gpu,
                signals=deep_decision.signals.as_dict(),
            )
        if engine_check and ensure_deep_engine(cfg, model=selected_model) == "unavailable":
            return RouteDecision(
                "default",
                None,
                "deep tier could not acquire the GPU; using the OpenCode default",
                gpu,
            )
        selected_model, selected_variant = _opencode_qwen_fields(selected_model)
        return RouteDecision(
            "qwen",
            selected_model,
            "route forced by caller",
            gpu,
            tier="deep",
            variant=selected_variant,
        )

    if prompt is None:
        if gpu.qwen_loaded or gpu.available:
            selected_model, selected_variant = _opencode_qwen_fields(
                qwen_override or qwen_model
            )
            return RouteDecision(
                "qwen", selected_model, gpu.reason, gpu, tier="deep",
                variant=selected_variant,
            )
        return RouteDecision("default", None, gpu.reason, gpu)

    decision: TierDecision = task_router.classify(
        prompt,
        config=cfg,
        attachments=attachments,
        last_tier=last_tier,
        last_tier_age_seconds=last_tier_age_seconds,
    )
    signals = decision.signals.as_dict()
    if decision.tier == "fast":
        fast_model = qwen_override or cfg.fast.model
        if not engine_check:
            return RouteDecision(
                "qwen",
                fast_model,
                f"{decision.reason} (probe only)",
                gpu,
                tier="fast",
                signals=signals,
            )
        state, fast_model = ensure_ninfer_with_fallback(fast_model, cfg)
        if state == "unavailable":
            return RouteDecision(
                "default",
                None,
                "fast local route unavailable; using the OpenCode default",
                gpu,
                signals=signals,
            )
        selected_model, selected_variant = _opencode_qwen_fields(fast_model)
        return RouteDecision(
            "qwen",
            selected_model,
            f"{decision.reason} [{state}]",
            gpu,
            tier="fast",
            signals=signals,
            variant=selected_variant,
        )
    if decision.tier == "deep":
        selected_model = qwen_override or decision.model or cfg.deep.model
        if engine_check:
            state = ensure_deep_engine(cfg, model=selected_model)
            if state == "unavailable":
                return RouteDecision(
                    "default",
                    None,
                    "deep tier could not acquire the GPU; using the OpenCode default",
                    gpu,
                    signals=signals,
                )
        selected_model, selected_variant = _opencode_qwen_fields(selected_model)
        return RouteDecision(
            "qwen",
            selected_model,
            decision.reason,
            gpu,
            tier="deep",
            signals=signals,
            variant=selected_variant,
        )
    return RouteDecision(
        "default", None, decision.reason, gpu, signals=signals
    )


def _resolve_within(root: Path, value: Path, label: str) -> Path:
    candidate = value if value.is_absolute() else root / value
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} must remain inside {root}") from exc
    return candidate


def enable_vesper_harness(
    workspace: Path, *, source: Path | None = None, model: str | None = None
) -> Path:
    """Enable the Vesper plugin/MCP in one workspace, only when explicitly asked.

    Vesper tools cost context, so they are absent by default. This merges the
    opt-in registration into the workspace config without touching model,
    permission or engine settings. An active NInfer profile is injected as
    ``VESPER_MODEL`` so browser/PDF tools target the model actually loaded for
    this dispatch. A non-JSON config is a hard error rather than an overwrite
    of user-authored JSONC.
    """
    opt_in = source or VESPER_CONFIG_SOURCE
    addition = json.loads(opt_in.read_text(encoding="utf-8"))
    if not isinstance(addition, dict):
        raise ValueError("Vesper harness config must be a JSON object")
    target = workspace / "opencode.json"
    if target.exists():
        current = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            raise ValueError("workspace opencode.json must be a JSON object")
        merged = dict(current)
        plugins = list(merged.get("plugins") or [])
        for plugin in addition.get("plugins", []):
            if plugin not in plugins:
                plugins.append(plugin)
        if plugins:
            merged["plugins"] = plugins
        mcp = dict(merged.get("mcp") or {})
        servers = dict(mcp.get("servers") or {})
        servers.update(addition.get("mcp", {}).get("servers", {}))
        mcp["servers"] = servers
        mcp.setdefault("timeout", addition.get("mcp", {}).get("timeout", {}))
        merged["mcp"] = mcp
    else:
        merged = json.loads(json.dumps(addition))
    if model is not None and is_ninfer_model(model):
        profile = _ninfer_profile(model)
        vesper = merged.setdefault("mcp", {}).setdefault("servers", {}).setdefault(
            "vesper", {}
        )
        environment = dict(vesper.get("environment") or {})
        if profile is not None:
            environment["VESPER_MODEL"] = profile
            vesper["environment"] = environment
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return target


@contextmanager
def vesper_harness(
    workspace: Path,
    *,
    enabled: bool,
    model: str | None = None,
    source: Path | None = None,
    on_setup_failure=None,
):
    """Temporarily enable Vesper for one dispatch and always restore the config.

    ``on_setup_failure`` is invoked only when merging the Vesper config fails
    before the dispatch body runs, so the caller can release a local engine or
    settle a reservation that is already owned at that point.
    """
    if not enabled:
        yield None
        return
    target = workspace / "opencode.json"
    existed = target.exists()
    original = target.read_text(encoding="utf-8") if existed else None
    entered = False
    try:
        config_path = enable_vesper_harness(workspace, source=source, model=model)
        entered = True
        print(json.dumps({"vesper_harness": str(config_path)}), flush=True)
        yield config_path
    except BaseException:
        if not entered and on_setup_failure is not None:
            on_setup_failure()
        raise
    finally:
        if existed:
            target.write_text(original or "", encoding="utf-8")
        else:
            target.unlink(missing_ok=True)


def local_subagent_definitions(
    model: str | None, workspace: Path | None = None
) -> dict[str, dict]:
    """Return read-only subagents pinned to the active NInfer profile.

    The parent and every child therefore use the same ``--model-id``. Only the
    thinking effort differs, and it stays inside the profile's allowed range.
    Non-NInfer routes get no local subagents.
    """
    profile = _ninfer_profile(model) if model else None
    effort = NINFER_SUBAGENT_EFFORTS.get(profile or "")
    if not is_ninfer_model(model) or effort is None:
        return {}
    validate_ninfer_effort(model, effort)
    pinned = f"{model}#{effort}"
    workspace = workspace or Path.cwd()

    def read_only(workspace: Path) -> list[dict[str, str]]:
        rules = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "grep", "resource": "*", "effect": "allow"},
            {"action": "glob", "resource": "*", "effect": "allow"},
            {"action": "list", "resource": "*", "effect": "allow"},
        ]
        for action in (
            "read", "edit", "glob", "grep", "list", "external_directory"
        ):
            rules.extend(
                {"action": action, "resource": pattern, "effect": "deny"}
                for pattern in permission_patterns(workspace)
            )
        return rules

    return {
        "local-explore": {
            "description": (
                "Read-only parallel explorer for local NInfer work. Use for "
                "independent code search or file reading; it never accesses "
                "workflow resources, uses the web, edits files, or runs shell commands."
            ),
            "mode": "subagent",
            "model": pinned,
            "steps": 12,
            "permissions": read_only(workspace),
        },
        "local-review": {
            "description": (
                "Read-only local reviewer. Use for an independent correctness "
                "or risk review of named files or a diff; it reports findings "
                "only and never edits files or runs shell commands."
            ),
            "mode": "subagent",
            "model": pinned,
            "steps": 8,
            "permissions": read_only(workspace),
        },
    }


def enable_local_subagents(workspace: Path, *, model: str | None) -> Path | None:
    """Merge local subagent definitions into one workspace config.

    Existing keys and unrelated agents are preserved. The caller must restore
    the file after the dispatch so a profile pin never leaks into a later run.
    """
    addition = local_subagent_definitions(model, workspace)
    if not addition:
        return None
    target = workspace / "opencode.json"
    if target.exists():
        current = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            raise ValueError("workspace opencode.json must be a JSON object")
    else:
        current = {}
    merged = dict(current)
    agents = dict(merged.get("agents") or {})
    agents.update(addition)
    merged["agents"] = agents
    target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return target


@contextmanager
def local_subagents(
    workspace: Path,
    *,
    enabled: bool,
    model: str | None,
    on_setup_failure=None,
):
    """Temporarily publish local subagents for one dispatch, then restore."""
    if not enabled or not local_subagent_definitions(model, workspace):
        yield None
        return
    target = workspace / "opencode.json"
    existed = target.exists()
    original = target.read_text(encoding="utf-8") if existed else None
    entered = False
    try:
        config_path = enable_local_subagents(workspace, model=model)
        entered = True
        print(json.dumps({"local_subagents": str(config_path)}), flush=True)
        yield config_path
    except BaseException:
        if not entered and on_setup_failure is not None:
            on_setup_failure()
        raise
    finally:
        if existed:
            target.write_text(original or "", encoding="utf-8")
        else:
            target.unlink(missing_ok=True)


@contextmanager
def role_harness(
    workspace: Path,
    *,
    vesper_enabled: bool,
    local: bool,
    model: str | None,
    on_setup_failure=None,
):
    """Apply resource denials around each OpenCode workspace overlay."""
    with resource_access_guard(workspace, on_setup_failure=on_setup_failure):
        with vesper_harness(
            workspace,
            enabled=vesper_enabled,
            model=model,
            on_setup_failure=on_setup_failure,
        ):
            with local_subagents(
                workspace,
                enabled=local,
                model=model,
                on_setup_failure=on_setup_failure,
            ):
                yield


def build_command(
    *,
    prompt: str,
    workspace: Path,
    decision: RouteDecision,
    title: str,
    attachments: Sequence[Path] = (),
    sentinel_logs: bool = True,
    role: str = "implementation",
) -> list[str]:
    if role not in {"implementation", "test-author", "adjudication"}:
        raise ValueError(f"invalid role: {role!r}")
    tier = decision.effective_tier
    effective_prompt = prompt
    if not decision.is_local:
        if role == "adjudication":
            role_guidance = ADJUDICATION_GUARDRAIL
        elif role == "test-author":
            role_guidance = TEST_AUTHOR_GUARDRAIL
        else:
            role_guidance = IMPLEMENTATION_GUARDRAIL
        effective_prompt = (
            f"{role_guidance}\n\n{DEFAULT_ROUTE_GUIDANCE}"
            f"\n\n--- Task ---\n\n{prompt}"
        )
    elif role == "adjudication":
        effective_prompt = (
            f"{ADJUDICATION_GUARDRAIL}\n\n--- Task ---\n\n{prompt}"
        )
    elif role == "test-author":
        effective_prompt = f"{TEST_AUTHOR_GUARDRAIL}\n\n--- Task ---\n\n{prompt}"
    elif tier == "fast":
        effective_prompt = f"{FAST_GUARDRAIL}\n\n--- Task ---\n\n{prompt}"
    elif decision.route == "qwen":
        effective_prompt = f"{QWEN_GUARDRAIL}\n\n--- Task ---\n\n{prompt}"
    capability_guidance = ""
    if role in {"implementation", "test-author"}:
        capability_guidance = f"{HARNESS_CAPABILITIES}\n\n"
        # Subagents exist only for local roles that can delegate independent
        # read-only work. Adjudication stays a single fresh independent voice.
        definitions = local_subagent_definitions(decision.model, workspace)
        if role in LOCAL_SUBAGENT_ROLES and definitions:
            pinned = next(iter(definitions.values()))["model"]
            capability_guidance += (
                f"{LOCAL_SUBAGENT_GUIDANCE.format(pinned=pinned)}\n\n"
            )
    workspace_guidance = (
        f"Task workspace: {workspace.resolve()}. Work directly and only here; "
        "put all final deliverables here.\n"
        "Use supplied evidence only.\n"
        "You may use /tmp for temporary scratch, but clean it before finishing."
    )
    resource_guidance = (
        "The workflow's reserved resources folder is inaccessible and out of "
        "scope. Never read, list, search, summarize, or follow it.\n"
    )
    effective_prompt = effective_prompt.replace(
        "\n\n--- Task ---\n\n",
        f"\n\n{capability_guidance}{workspace_guidance}\n{resource_guidance}\n--- Task ---\n\n",
        1,
    )
    # Every route uses a fresh owned session on the shared server. Local
    # model selection remains explicit and GPU ownership stays with root.
    if not decision.is_local:
        command = [
            "opencode", "run", "--server", opencode_server_url(),
            "--auto", "--title", title,
        ]
        if decision.model:
            command.extend(("--model", decision.model))
        for attachment in attachments:
            command.extend(("--file", str(attachment)))
        command.append(effective_prompt)
        return command
    # Local Qwen uses the same owned shared-server transport.
    command = [
        "opencode",
        "run",
        "--server",
        opencode_server_url(),
        "--auto",
        "--title",
        title,
    ]
    if decision.is_local and decision.model is not None:
        model = decision.model
        if decision.variant is not None:
            model = f"{model}#{decision.variant}"
        command.extend(("--model", model))
    if sentinel_logs:
        command.extend(("--print-logs", "--log-level", OPENCODE_LOG_LEVEL))
    for attachment in attachments:
        command.extend(("--file", str(attachment)))
    command.append(effective_prompt)
    return command


def run_command(
    command: Sequence[str],
    *,
    workflow_root: Path,
    decision: RouteDecision,
    keep_qwen_loaded: bool = False,
    qwen_timeout: float | None = None,
    goal: str | None = None,
) -> int:
    """Run OpenCode and release local-Qwen VRAM before tests or review.

    Local Qwen runs use a wall-clock timeout. Keep-loaded is honored only after
    a Qwen subprocess completes normally.
    """
    effort = decision.variant
    timeout = (resolve_qwen_timeout(qwen_timeout, effort=effort)
               if decision.route == "qwen" else resolve_opencode_timeout())
    completed = False
    cleanup_safe = True
    try:
        code = run_opencode(command, workflow_root=workflow_root,
                            decision=decision, timeout=timeout, goal=goal)
        completed = code not in (124, 130)
        return code
    except _UnconfirmedStop:
        cleanup_safe = False
        raise
    finally:
        if (cleanup_safe and decision.route == "qwen" and decision.model is not None
                and not (completed and keep_qwen_loaded)):
            released = stop_qwen(decision.model)
            print(json.dumps({"qwen_cleanup": "released" if released else "cleanup_failed",
                              "model": decision.model}), file=sys.stderr, flush=True)


def run_prompt(args: argparse.Namespace) -> int:
    workflow_root = Path(__file__).resolve().parents[1]
    workspace = _resolve_within(
        workflow_root, Path(args.workspace), "workspace"
    )
    prompt_file = _resolve_within(
        workflow_root, Path(args.prompt_file), "prompt file"
    )
    if is_reserved_resource_path(prompt_file):
        raise ValueError("workflow resources cannot be used as agent prompts")
    if not workspace.is_dir():
        raise FileNotFoundError(f"workspace not found: {workspace}")
    if not prompt_file.is_file():
        raise FileNotFoundError(f"prompt file not found: {prompt_file}")

    attachments: list[Path] = []
    if is_reserved_resource_path(workspace):
        raise ValueError("workflow resources cannot be an agent workspace")
    for item in args.file:
        attachment = _resolve_within(workspace, Path(item), "attachment")
        if is_reserved_resource_path(attachment):
            raise ValueError("workflow resources cannot be agent attachments")
        if not attachment.is_file():
            raise FileNotFoundError(f"attachment not found: {attachment}")
        attachments.append(attachment)

    prompt = prompt_file.read_text(encoding="utf-8")
    last_tier, last_age = read_affinity(workspace)
    route_kwargs = dict(
        prompt=prompt,
        attachments=attachments,
        last_tier=last_tier,
        last_tier_age_seconds=last_age,
    )
    model_override = getattr(args, "model", None)
    role = getattr(args, "role", "implementation")
    if role in {"test-author", "adjudication"}:
        if model_override and _ninfer_profile(model_override) != NINFER_INKLING_PROFILE:
            raise ValueError(f"{role} requires the local Inkling profile")
        model_override = model_override or NINFER_INKLING_MODEL
    if is_ninfer_model(model_override):
        # A local model must be part of route selection so its profile is
        # acquired before OpenCode sends the request to NInfer.
        requested_route = args.route
        if role in {"test-author", "adjudication"}:
            requested_route = "deep"
        elif requested_route in {"auto", "default"}:
            profile = _ninfer_profile(model_override) or ""
            requested_route = "fast" if profile.startswith("qwen3.6") else "deep"
        decision = choose_route(requested_route, model=model_override, **route_kwargs)
    else:
        decision = choose_route(args.route, **route_kwargs)
        decision = _apply_model_override(decision, model_override)
    decision = _apply_thinking_effort(
        decision, prompt, explicit=getattr(args, "thinking_effort", None)
    )
    if not decision.is_local:
        print(
            "project roles stop when the local route is unavailable; cloud "
            "models are reserved for explicit initial research/planning and "
            "final goal-alignment assessment",
            file=sys.stderr,
            flush=True,
        )
        return 2
    print(json.dumps(asdict(decision), indent=2), flush=True)
    if decision.is_local and shutil.which("opencode") is None:
        print("opencode executable not found for local Qwen route", file=sys.stderr)
        return 127
    dispatch_title = args.title
    if not decision.is_local:
        dispatch_title = f"{args.title}-{os.getpid()}-{time.time_ns()}"
    command = build_command(
        prompt=prompt,
        workspace=workspace,
        decision=decision,
        title=dispatch_title,
        attachments=attachments,
        sentinel_logs=not args.no_sentinel,
        role=getattr(args, "role", "implementation"),
    )
    keep_qwen_loaded = args.keep_qwen_loaded or os.getenv(
        "OPENCODE_QWEN_KEEP_LOADED", ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    tier = decision.effective_tier
    effort = decision.variant
    write_affinity(workspace, tier if tier != "default" else "default")

    vesper_enabled = getattr(args, "vesper", False)
    vesper_model = decision.model if decision.is_local else None

    def _release_vesper_setup_failure() -> None:
        # Route selection may already have loaded this model before the Vesper
        # merge failed. No dispatch happened, so release it now.
        if decision.is_local and decision.model:
            try:
                stop_qwen(decision.model)
            except (OSError, RuntimeError, ValueError):
                pass

    with role_harness(
        workspace,
        vesper_enabled=vesper_enabled,
        local=decision.is_local and role in LOCAL_SUBAGENT_ROLES,
        model=vesper_model,
        on_setup_failure=_release_vesper_setup_failure,
    ):
        if not decision.is_local:
            return run_opencode(
                command,
                workflow_root=workspace,
                decision=decision,
                timeout=resolve_opencode_timeout(),
                log_path=workflow_root / ".agentic_workflow" / "workspace" / f".opencode_{args.title}.log",
                goal=getattr(args, "goal", None),
            )

        if decision.is_local and not args.no_sentinel:
            timeout = resolve_tier_timeout(tier, args.qwen_timeout, effort=effort)
            cleanup_ok = True
            try:
                code = run_opencode(
                    command,
                    workflow_root=workspace,
                    decision=decision,
                    timeout=timeout,
                    log_path=workflow_root / ".agentic_workflow" / "workspace" / f".opencode_{args.title}.log",
                    goal=getattr(args, "goal", None),
                )
            except _UnconfirmedStop:
                cleanup_ok = False
                raise
            finally:
                if cleanup_ok and decision.route == "qwen" and not keep_qwen_loaded and decision.model:
                    released = stop_qwen(decision.model)
                    cleanup_ok = cleanup_ok and released
                    print(
                        json.dumps(
                            {
                                "qwen_cleanup": "released" if released else "cleanup_failed",
                                "model": decision.model,
                            }
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
                # A resident vLLM server is useful only for deliberately adjacent
                # local slices.  Releasing it by default prevents an unhooked
                # OpenCode chat from silently blocking GPU tests, review, or the
                # next deep-tier request.  --keep-qwen-loaded is the explicit
                # opt-in for consecutive local implementation jobs.
                if cleanup_ok and tier == "fast" and decision.route != "qwen" and (args.release_fast or not keep_qwen_loaded):
                    stopped = stop_fast_engine()
                    cleanup_ok = cleanup_ok and stopped
                    print(
                        json.dumps({
                            "vllm_cleanup": "stopped" if stopped else "cleanup_failed"
                        }),
                        file=sys.stderr,
                        flush=True,
                    )
            if code == 0 and not cleanup_ok:
                return 1
            return code

        return run_command(
            command,
            workflow_root=workspace,
            decision=decision,
            keep_qwen_loaded=keep_qwen_loaded,
            qwen_timeout=args.qwen_timeout,
            goal=args.goal,
        )


_MANAGED_FLAGS = ("ledger", "run_id", "slice_id", "packet", "request", "runtime_id")
_REQUIRED_REQUEST_FIELDS = {
    "role", "requested_route", "local_only", "owner", "input_tokens",
    "overhead_tokens", "output_reserve_tokens",
}
_OPTIONAL_REQUEST_FIELDS = {
    "expected_output_hashes", "thinking_effort", "thinking_timeout",
}
_EFFORT_VALUES = {"auto", "low", "medium", "high", "xhigh"}
_CONTEXT_FIELDS = {"default_context_tokens", "luna_context_tokens"}
_PREPARED_KEYS = {
    "request", "packet", "workspace", "packet_path", "request_path",
    "ledger_path", "run_id", "slice_id", "contract_hash", "snapshot",
    "eligible_routes", "selected_route", "owner", "needs_gpu",
}


class _UnconfirmedStop(RuntimeError):
    """The reservation must remain active until operator recovery."""


def _managed_path(value: str | Path, workspace: Path | None = None,
                  *, existing: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("managed paths must be absolute and canonical")
    # Check each component, including dangling links and links resolving back
    # into the workspace. resolve() alone does not reject all such links.
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError("managed paths must be symlink-free")
    if path.resolve(strict=existing) != path:
        raise ValueError("managed path is not canonical")
    if workspace is not None:
        path.relative_to(workspace)
    return path


def _managed_group(args: argparse.Namespace) -> bool:
    supplied = [getattr(args, key, None) is not None for key in _MANAGED_FLAGS]
    if any(supplied) and not all(supplied):
        raise ValueError("managed launch requires all six managed flags")
    if all(supplied) and any(not getattr(args, key) for key in _MANAGED_FLAGS):
        raise ValueError("managed flags must be nonempty")
    return all(supplied)


def _managed_preflight(args: argparse.Namespace) -> tuple[dict, dict, Path, Path]:
    packet_path = _managed_path(args.packet, existing=True)
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    if not isinstance(packet, dict) or not isinstance(packet.get("manifest"), dict):
        raise ValueError("invalid context packet")
    manifest = packet["manifest"]
    workspace = _managed_path(manifest["workspace"], existing=True)
    if not workspace.is_dir():
        raise ValueError("packet workspace is not a directory")
    _managed_path(packet_path, workspace, existing=True)
    ledger_path = _managed_path(args.ledger, workspace, existing=True)
    request_path = _managed_path(args.request, workspace, existing=True)
    if not ledger_path.is_file() or not request_path.is_file():
        raise ValueError("managed control paths must be files")
    for suffix in ("-wal", "-shm", "-journal"):
        _managed_path(str(ledger_path) + suffix, workspace)
    for name in ("allowed_inputs", "allowed_outputs"):
        for item in manifest[name]:
            _managed_path(item["path"] if isinstance(item, dict) else item, workspace)
    # T4 validates receipt coverage, manifest identity, artifact bytes and all
    # hash bindings. Do this before opening the ledger or touching any engine.
    verify_packet(packet)
    identity = packet["identity"]
    if (identity["run_id"] != args.run_id or identity["slice_id"] != args.slice_id
            or packet["runtime_receipt"]["runtime_id"] != args.runtime_id):
        raise ValueError("packet launch identity mismatch")
    for value in (args.run_id, args.slice_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError("invalid ledger identity")
    raw_request = request_path.read_bytes()
    request = json.loads(raw_request)
    if (not isinstance(request, dict) or not _REQUIRED_REQUEST_FIELDS <= request.keys()
            or request.keys() - (_REQUIRED_REQUEST_FIELDS | _OPTIONAL_REQUEST_FIELDS | _CONTEXT_FIELDS)):
        raise ValueError("invalid managed request fields")
    if (not isinstance(request["role"], str)
            or request["role"] not in {"implementation", "test-author", "adjudication"}
            or not isinstance(request["requested_route"], str)
            or request["requested_route"] not in {"auto", "fast", "deep", "default", "luna"}
            or type(request["local_only"]) is not bool):
        raise ValueError("invalid managed role or routing restriction")
    if any(type(request[key]) is not int or not 0 <= request[key] < 2**53
           for key in ("input_tokens", "overhead_tokens", "output_reserve_tokens")):
        raise ValueError("invalid managed context estimate")
    if request["role"] != identity["role"]:
        raise ValueError("packet and request roles differ")
    if (not isinstance(request["owner"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", request["owner"])):
        raise ValueError("invalid reservation owner")
    for key in _CONTEXT_FIELDS:
        if key in request and (type(request[key]) is not int or not 0 < request[key] < 2**53):
            raise ValueError("provider context ceilings must be positive integers")
    if ("thinking_effort" in request
            and (not isinstance(request["thinking_effort"], str)
                 or request["thinking_effort"] not in _EFFORT_VALUES)):
        raise ValueError("invalid thinking_effort in managed request")
    if ("thinking_timeout" in request
            and (type(request["thinking_timeout"]) not in (int, float)
                 or not math.isfinite(request["thinking_timeout"])
                 or request["thinking_timeout"] <= 0)):
        raise ValueError("thinking_timeout must be a positive finite number")
    expected_hashes = request.get("expected_output_hashes", {})
    if not isinstance(expected_hashes, dict):
        raise ValueError("expected_output_hashes must be an object")
    declared = {str(Path(p)) for p in manifest["allowed_outputs"]}
    for raw_path, digest in expected_hashes.items():
        if not isinstance(raw_path, str):
            raise ValueError("invalid expected output path")
        checked = _managed_path(raw_path, workspace)
        if str(checked) not in declared or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid expected output hash")
    if request["owner"] != args.runtime_id:
        raise ValueError("reservation owner must match the verified runtime")
    digest = hashlib.sha256(raw_request).hexdigest()
    if not any(item["path"] == str(request_path) and item["sha256"] == digest
               for item in manifest["allowed_inputs"]):
        raise ValueError("request is not bound to the packet")
    if not any(item["path"] == str(request_path) and item["sha256"] == digest
               for item in packet["artifacts"]):
        raise ValueError("request artifact is not bound to the packet")
    explicit_workspace = getattr(args, "workspace", None)
    if explicit_workspace not in (None, "workspace"):
        if _managed_path(explicit_workspace, existing=True) != workspace:
            raise ValueError("CLI workspace differs from packet workspace")
    # Managed prompts are exclusively assembled from the verified packet.
    # Any explicitly supplied resources must belong to its input allowlist.
    allowed = {item["path"] for item in manifest["allowed_inputs"]}
    for raw in getattr(args, "file", ()) or ():
        path = _managed_path(raw, workspace, existing=True)
        if str(path) not in allowed:
            raise ValueError("attachment is not a packet input")
    _managed_path(workspace / "logs", workspace)
    return packet, request, workspace, ledger_path


def prepare_managed(args: argparse.Namespace) -> dict:
    """Validate a managed request and return its frozen 14-field preflight."""
    try:
        if not _managed_group(args):
            raise ValueError("managed launch requires all six managed flags")
        packet, request, workspace, ledger_path = _managed_preflight(args)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, json.JSONDecodeError):
        raise ValueError("managed preflight rejected") from None
    ledger = RunLedger.open_readonly(ledger_path)
    try:
        snapshot = ledger.snapshot(args.run_id, args.slice_id)
    finally:
        ledger.close()
    identity = packet["identity"]
    if snapshot["contract_hash"] != identity["contract_hash"]:
        raise ValueError("registered contract differs from the packet")
    policy_request = {key: value for key, value in request.items()
                      if key != "expected_output_hashes"}
    config = load_config()
    now = time.time()
    routes = list(eligible_routes(policy_request, packet, snapshot, config, now=now))
    if not routes:
        raise ValueError("no eligible managed route")
    route = routes[0]
    gate = check_launch(route, policy_request, packet, snapshot, config, now=now)
    if not gate["eligible"]:
        raise ValueError("managed route is blocked")
    receipt = packet["runtime_receipt"]
    if route in ("fast", "deep"):
        capability = receipt.get("host_capability")
        if (not isinstance(capability, dict)
                or type(capability.get("gpu")) is not bool
                or capability != {"runtime_id": args.runtime_id,
                                  "execution_context": "host", "gpu": True}):
            raise ValueError("local route requires root-issued host GPU capability")
    return {
        "request": request, "packet": packet, "workspace": str(workspace),
        "packet_path": str(_managed_path(args.packet, workspace, existing=True)),
        "request_path": str(_managed_path(args.request, workspace, existing=True)),
        "ledger_path": str(ledger_path), "run_id": args.run_id,
        "slice_id": args.slice_id, "contract_hash": snapshot["contract_hash"],
        "snapshot": snapshot, "eligible_routes": routes,
        "selected_route": route, "owner": args.runtime_id,
        "needs_gpu": bool(gate["needs_gpu"]),
    }


def reserve_managed(prepared: dict) -> str:
    """Recheck the public route gate, then reserve atomically without effects."""
    if not isinstance(prepared, dict) or set(prepared) != _PREPARED_KEYS:
        raise ValueError("prepared result is invalid")
    request, packet = prepared["request"], prepared["packet"]
    if not isinstance(request, dict) or not isinstance(packet, dict):
        raise ValueError("prepared result is invalid")
    verify_packet(packet)
    workspace = _managed_path(prepared["workspace"], existing=True)
    packet_path = _managed_path(prepared["packet_path"], workspace, existing=True)
    request_path = _managed_path(prepared["request_path"], workspace, existing=True)
    ledger_path = _managed_path(prepared["ledger_path"], workspace, existing=True)
    if not ledger_path.is_file() or not request_path.is_file():
        raise ValueError("prepared control path is invalid")
    identity = packet["identity"]
    if (prepared["run_id"] != identity["run_id"]
            or prepared["slice_id"] != identity["slice_id"]
            or prepared["contract_hash"] != identity["contract_hash"]):
        raise ValueError("prepared slice identity changed")
    if json.loads(packet_path.read_bytes()) != packet:
        raise ValueError("prepared packet changed")
    raw = request_path.read_bytes()
    if json.loads(raw) != request:
        raise ValueError("prepared request changed")
    if hashlib.sha256(raw).hexdigest() not in {
        item.get("sha256") for item in packet["manifest"]["allowed_inputs"]
        if item.get("path") == str(request_path)
    }:
        raise ValueError("prepared request artifact changed")
    if prepared["owner"] != packet["runtime_receipt"]["runtime_id"] or request["owner"] != prepared["owner"]:
        raise ValueError("prepared owner does not match runtime identity")
    route = prepared["selected_route"]
    if route not in {"fast", "deep", "default", "luna"}:
        raise ValueError("prepared route is invalid")
    policy_request = {key: value for key, value in request.items()
                      if key != "expected_output_hashes"}
    config = load_config()
    now = time.time()
    ledger = RunLedger(ledger_path)
    snapshot = ledger.snapshot(prepared["run_id"], prepared["slice_id"])
    if (snapshot["contract_hash"] != prepared["contract_hash"]
            or prepared["contract_hash"] != packet["identity"]["contract_hash"]):
        raise ValueError("prepared contract changed")
    gate = check_launch(route, policy_request, packet, snapshot, config, now=now)
    if not gate["eligible"]:
        raise ValueError("managed route is blocked")
    if gate["needs_gpu"]:
        capability = packet["runtime_receipt"].get("host_capability")
        if (not isinstance(capability, dict) or type(capability.get("gpu")) is not bool
                or capability != {"runtime_id": packet["runtime_receipt"]["runtime_id"],
                          "execution_context": "host", "gpu": True}):
            raise ValueError("local route requires root-issued host GPU capability")
    return ledger.reserve(prepared["run_id"], prepared["slice_id"],
                          request["role"], route, prepared["owner"],
                          now=now,
                          lease_seconds=(resolve_opencode_timeout() if route == "default"
                                         else resolve_tier_timeout(route, None, config)) + 960.0,
                          needs_gpu=bool(gate["needs_gpu"]))


def _output_state(packet: dict, workspace: Path) -> dict[str, tuple[int, str]]:
    state = {}
    for raw in packet["manifest"]["allowed_outputs"]:
        path = _managed_path(raw, workspace)
        if path.exists():
            st = path.lstat()
            if not path.is_file() or path.is_symlink():
                raise ValueError("declared output must be a regular file")
            state[str(path)] = (st.st_size, hashlib.sha256(path.read_bytes()).hexdigest())
    return state


def _verified_outputs(packet: dict, workspace: Path, before: dict,
                      request: dict) -> list[dict]:
    outputs = []
    changed = False
    expected = request.get("expected_output_hashes", {})
    for raw in packet["manifest"]["allowed_outputs"]:
        path = _managed_path(raw, workspace, existing=True)
        st = path.lstat()
        if not path.is_file() or path.is_symlink():
            raise ValueError("declared output must be a regular file")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        row = {"path": str(path), "size_bytes": st.st_size, "sha256": digest}
        outputs.append(row)
        changed = changed or before.get(str(path)) != (st.st_size, digest)
        if str(path) in expected and expected[str(path)] != digest:
            raise ValueError("declared output hash mismatch")
    if not changed:
        raise ValueError("managed run did not produce or change a declared output")
    return outputs


def _stop_managed_process(process: subprocess.Popen) -> bool:
    """Terminate only the session created for this launch, with bounded waits."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        try:
            process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            continue
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            time.sleep(0.05)
    return False


def _run_managed_process(command: Sequence[str], *, workspace: Path,
                         decision: RouteDecision, timeout: float,
                         log_path: Path | None, poll_seconds: float,
                         env: dict[str, str] | None = None,
                         _processes: list | None = None) -> int:
    _processes = _ProcessRegistry() if _processes is None else _processes
    if not math.isfinite(timeout) or timeout <= 0 or log_path is None:
        raise ValueError("managed launch needs a bounded timeout and log")
    log_path = _managed_path(log_path, workspace)
    if log_path.parent != workspace / "logs":
        raise ValueError("invalid managed log location")
    # Raw model output may echo prompts and credentials. Persist only fixed
    # lifecycle metadata; raw output never reaches disk or the parent console.
    directory = os.open(log_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(log_path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "w", encoding="utf-8") as log:
        process = _spawn_opencode(_processes,
            list(command), cwd=workspace,
            env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        captured = bytearray()

        def drain_output() -> None:
            if process.stdout is None:
                return
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    return
                captured.extend(chunk)
                if len(captured) > 65536:
                    del captured[:-65536]

        reader = threading.Thread(target=drain_output, daemon=True)
        reader.start()
        started = time.monotonic()
        deadline = started + timeout
        previous_handler = None
        handler_installed = False
        timed_out = False
        code = QWEN_TIMEOUT_EXIT

        def cancelled(signum: int, frame: object) -> None:
            raise KeyboardInterrupt

        try:
            try:
                previous_handler = signal.signal(signal.SIGTERM, cancelled)
                handler_installed = True
            except ValueError:
                pass  # signal handlers are only available on the main thread
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        code = QWEN_TIMEOUT_EXIT
                        timed_out = True
                        break
                    code = process.poll()
                    if code is not None:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(poll_seconds, remaining))
            except KeyboardInterrupt:
                code = 130
            finally:
                confirmed = _stop_managed_process(process)
            # An attached client cannot prove that a remote worker stopped.
            if not confirmed or (code in (124, 130) and "--attach" in command):
                raise _UnconfirmedStop("process termination requires operator recovery")
            reader.join(timeout=2.0)
            if process.stdout is not None:
                process.stdout.close()
            if not decision.is_local:
                _record_model_outcome(
                    decision, code, timed_out=timed_out,
                    output=captured.decode("utf-8", errors="replace"),
                )
            log.write(json.dumps({"route": decision.effective_tier, "exit_code": code}) + "\n")
            return code
        finally:
            if handler_installed:
                signal.signal(signal.SIGTERM, previous_handler)


def _managed_decision(
    route: str, prompt: str, config: RoutingConfig, *,
    model_override: str | None = None, effort: str | None = None,
) -> RouteDecision:
    gpu = GpuStatus(False, None, None, False, "managed policy selection")
    if route == "default":
        return RouteDecision("default", None, "eligible", gpu, signals={"managed": True})
    if route == "luna":
        raise ValueError("Luna requires a Codex root collaboration handoff")
    override = model_override or os.getenv("OPENCODE_QWEN_MODEL")
    suffix_variant = None
    if route == "deep":
        if override:
            model, suffix_variant = _opencode_qwen_fields(override)
        else:
            # Classification still guards context fit. T5a, never this
            # classifier, owns route eligibility and fallback. The two NInfer
            # profiles are the harness defaults; a UD profile is retained only
            # for packets larger than the NInfer context window.
            profile = task_router.classify(prompt, config=config, explicit="deep")
            if profile.tier != "deep" or not profile.model:
                raise ValueError("no configured deep profile fits the packet")
            if profile.signals.estimated_tokens > NINFER_CONTEXT_TOKENS:
                model, suffix_variant = _opencode_qwen_fields(profile.model)
            else:
                model = NINFER_DEEP_MODEL
    elif route == "fast":
        model, suffix_variant = _opencode_qwen_fields(override or NINFER_FAST_MODEL)
    else:
        model, suffix_variant = _opencode_qwen_fields(override or config.tier(route).model)
    variant = (
        None if _ninfer_profile(model) == NINFER_INKLING_PROFILE
        else choose_thinking_effort(
            route, model, prompt, config,
            explicit=effort if effort not in (None, "auto") else suffix_variant,
        )
    )
    validate_ninfer_effort(model, variant)
    return RouteDecision("qwen" if route == "deep" else "fast", model,
                         "eligible", gpu, tier=route,
                         signals={"managed": True}, variant=variant)


def _managed_local_ready(route: str, config: RoutingConfig, model: str | None = None) -> bool:
    # Host-only engine work occurs only after packet validation and reservation.
    if route not in {"fast", "deep"}:
        return False
    return ensure_deep_engine(config, model=model) != "unavailable"


def _managed_local_ready_with_fallback(
    route: str, config: RoutingConfig, model: str | None
) -> tuple[bool, str | None]:
    """Acquire a managed local model and report the profile actually loaded."""
    if (
        route == "fast"
        and is_ninfer_model(model)
        and _ninfer_profile(model) == "qwen3.6-35b-a3b-mtp3"
    ):
        if _managed_local_ready(route, config, model):
            return True, model
        fallback = NINFER_FAST_FALLBACK_MODEL
        if _managed_local_ready(route, config, fallback):
            return True, fallback
        return False, model
    return _managed_local_ready(route, config, model), model


def _managed_cleanup(decision: RouteDecision) -> None:
    if decision.effective_tier in {"fast", "deep"} and decision.model:
        if not stop_qwen(decision.model):
            raise _UnconfirmedStop("local engine release requires operator recovery")


def run_managed(args: argparse.Namespace) -> int:
    """Validate, reserve and execute one packet with conservative accounting."""
    try:
        if not _managed_group(args):
            raise ValueError("managed launch requires all six managed flags")
        config = load_config()
        ledger = None
        prompt = ""
        tried: set[str] = set()
        while True:
            prepared = prepare_managed(args)
            packet, request = prepared["packet"], prepared["request"]
            state = prepared["snapshot"]
            workspace = Path(prepared["workspace"])
            if ledger is None:
                ledger = RunLedger(Path(prepared["ledger_path"]))
            # Use complete verified context; CLI prompt-file text cannot override it.
            prompt = json.dumps(packet, ensure_ascii=False, sort_keys=True)
            now = time.time()
            policy_request = {key: value for key, value in request.items()
                              if key != "expected_output_hashes"}
            routes = prepared["eligible_routes"]
            remaining = [route for route in routes if route not in tried]
            if not remaining:
                raise ValueError("no eligible managed route")
            explicit_model = getattr(args, "model", None)
            if request["role"] in {"test-author", "adjudication"}:
                if explicit_model and _ninfer_profile(explicit_model) != NINFER_INKLING_PROFILE:
                    raise ValueError(
                        f"{request['role']} requires the local Inkling profile"
                    )
                explicit_model = explicit_model or NINFER_INKLING_MODEL
            else:
                explicit_model = explicit_model or os.getenv("OPENCODE_QWEN_MODEL")
            if is_ninfer_model(explicit_model):
                profile = _ninfer_profile(explicit_model) or ""
                preferred = "fast" if profile.startswith("qwen3.6") else "deep"
                if preferred in routes:
                    remaining = [preferred] + [
                        route for route in remaining if route != preferred
                    ]
                else:
                    raise ValueError(
                        f"explicit {explicit_model} requires an eligible "
                        f"{preferred} managed route"
                    )
            route = remaining[0]
            gate = check_launch(route, policy_request, packet, state, config, now=now)
            if not gate["eligible"]:
                raise ValueError("managed route is blocked")
            if route == "luna":
                raise ValueError("Luna requires a Codex root collaboration handoff")
            # The Codex query may pin both the thinking effort and its budget.
            asked_effort = (
                getattr(args, "thinking_effort", None)
                or request.get("thinking_effort")
            )
            asked_timeout = getattr(args, "qwen_timeout", None)
            if asked_timeout is None:
                asked_timeout = request.get("thinking_timeout")
            decision = _managed_decision(
                route, prompt, config, model_override=explicit_model,
                effort=asked_effort,
            )
            decision = _apply_model_override(decision, getattr(args, "model", None))
            if not decision.is_local:
                model_id = _model_id(decision)
                cooldown = _cooldown_state_for(decision)
                if cooldown:
                    _report_model_cooldown(model_id, cooldown)
                    return MODEL_COOLDOWN_EXIT
            effort = decision.variant
            timeout = (resolve_opencode_timeout() if route == "default" else
                       resolve_tier_timeout(route, asked_timeout, config, effort=effort))
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("managed timeout must be positive and finite")
            reservation = reserve_managed(prepared)
            # A reserve conflict escapes directly: no fallback or retries.
            tried.add(route)
            started = False
            finished = False
            local_touched = False

            def finish(outcome: str, code: int | None = None,
                       telemetry: dict | None = None) -> None:
                nonlocal finished
                if not finished:
                    ledger.finish(reservation, outcome, now=time.time(),
                                  exit_code=code, telemetry=telemetry)
                    finished = True

            try:
                logs = _managed_path(workspace / "logs", workspace)
                logs.mkdir(exist_ok=True)
                log = _managed_path(logs / (reservation + ".log"), workspace)
                if log.exists():
                    raise ValueError("managed log already exists")
                # Recheck packet immediately before side effects; another role
                # may have changed a declared input while acquiring the lease.
                verify_packet(packet)
                output_before = _output_state(packet, workspace)
                if decision.is_local:
                    local_touched = True
                    try:
                        ready, ready_model = _managed_local_ready_with_fallback(
                            route, config, decision.model
                        )
                    except _UnconfirmedNInferLifecycle:
                        # Do not stop or reroute an engine whose ownership state
                        # could not be confirmed.
                        local_touched = False
                        raise
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                        ready, ready_model = False, decision.model
                    if ready and ready_model != decision.model:
                        prior_effort = decision.variant
                        decision = replace(decision, model=ready_model)
                        decision = _apply_thinking_effort(
                            decision, prompt, config, explicit=prior_effort
                        )
                    if not ready:
                        _managed_cleanup(decision)
                        local_touched = False
                        finish("availability_failure", 2)
                        state = ledger.snapshot(args.run_id, args.slice_id)
                        continue  # Fresh T5a eligibility and reservation required.
                command = build_command(
                    prompt=prompt, workspace=workspace, decision=decision,
                    title="managed-" + reservation, sentinel_logs=False,
                    attachments=tuple(Path(item["path"]) for item in packet["artifacts"]
                                      if "reference" in item), role=request["role"],
                )
                if decision.is_local and shutil.which("opencode") is None:
                    if local_touched:
                        _managed_cleanup(decision)
                        local_touched = False
                    finish("availability_failure", 127)
                    return 2
                ledger.mark_started(reservation, session=None, now=time.time())
                started = True
                cleanup_safe = True
                vesper_enabled = getattr(args, "vesper", False)
                vesper_model = decision.model if decision.is_local else None

                def _settle_vesper_setup_failure() -> None:
                    nonlocal local_touched
                    if local_touched:
                        try:
                            _managed_cleanup(decision)
                        except (OSError, RuntimeError, _UnconfirmedStop):
                            pass
                        local_touched = False
                    finish("access_failure", 2)

                with role_harness(
                    workspace,
                    vesper_enabled=vesper_enabled,
                    local=(
                        decision.is_local
                        and request["role"] in LOCAL_SUBAGENT_ROLES
                    ),
                    model=vesper_model,
                    on_setup_failure=_settle_vesper_setup_failure,
                ):
                    try:
                        code = run_opencode(command, workflow_root=workspace,
                                            decision=decision, timeout=timeout, log_path=log,
                                            goal=getattr(args, "goal", None))
                    except _UnconfirmedStop:
                        cleanup_safe = False
                        raise
                    finally:
                        if decision.is_local and cleanup_safe:
                            _managed_cleanup(decision)
                            local_touched = False
                if code == 0:
                    try:
                        output_records = _verified_outputs(packet, workspace,
                                                           output_before, request)
                    except (OSError, ValueError, RuntimeError):
                        finish("out_of_scope", 2)
                        return 2
                    finish("success", code, telemetry={"outputs": output_records})
                else:
                    outcome = "timeout" if code == 124 else "cancelled" if code == 130 else "failure"
                    finish(outcome, code)
                return code
            except KeyboardInterrupt:
                if local_touched:
                    try:
                        _managed_cleanup(decision)
                    except (OSError, RuntimeError):
                        return 2
                if not started:
                    finish("cancelled", 130)
                return 2
            except _UnconfirmedStop:
                print("managed launch needs explicit operator recovery", file=sys.stderr)
                return 2
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                if local_touched and not started:
                    try:
                        _managed_cleanup(decision)
                    except (OSError, RuntimeError):
                        return 2
                if not started:
                    finish("access_failure", 2)
                # A started launch with no confirmed terminal result retains
                # its lease and attempt for explicit operator recovery.
                print("managed launch stopped; inspect state before recovery", file=sys.stderr)
                return 2
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f"managed launch rejected by preflight or policy: {exc}", file=sys.stderr)
        return 2


def _env_route() -> str:
    """Route forced through the environment; `auto` when unset."""
    return os.getenv("OPENCODE_IMPL_ROUTE", "").strip() or "auto"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    cleanup = subparsers.add_parser("cleanup-session", help="close an owned session from its private journal")
    cleanup.add_argument("--record", required=True)

    route_choices = ("auto", "fast", "qwen", "deep", "default")

    status = subparsers.add_parser("status", help="show the selected route")
    status.add_argument("--route", choices=route_choices, default=_env_route())
    status.add_argument(
        "--prompt-file",
        default=None,
        help="classify a real task so the reported tier is meaningful",
    )

    run = subparsers.add_parser("run", help="run one isolated OpenCode role job")
    run.add_argument("--workspace", default="workspace")
    run.add_argument("--prompt-file")
    run.add_argument(
        "--goal",
        help=(
            "set a native active goal on the owned CLI session (equivalent to "
            "/goal in the TUI); the goal is set through OpenCode's command API "
            "before the prompt is dispatched"
        ),
    )
    run.add_argument("--title")
    run.add_argument(
        "--model",
        default=None,
        help=(
            "pin a qualified OpenCode fallback model/provider, or an explicit "
            "NInfer model on a local fast/deep route"
        ),
    )
    for flag in _MANAGED_FLAGS:
        run.add_argument("--" + flag.replace("_", "-"))
    run.add_argument("--file", action="append", default=[])
    run.add_argument(
        "--vesper",
        action="store_true",
        help=(
            "opt in to the local Vesper browser plugin/MCP for this job; "
            "off by default to keep local-model context small"
        ),
    )
    run.add_argument("--route", choices=route_choices, default=_env_route())
    run.add_argument(
        "--role",
        choices=("implementation", "test-author", "adjudication"),
        default="implementation",
    )
    run.add_argument(
        "--keep-qwen-loaded",
        action="store_true",
        help=(
            "keep the selected local engine resident only for deliberate "
            "back-to-back implementation jobs with no intervening GPU tests "
            "or review"
        ),
    )
    run.add_argument(
        "--release-fast",
        action="store_true",
        help="explicitly stop the NVFP4 fast server after the run (the default)",
    )
    release = subparsers.add_parser(
        "release-local",
        help="clean up managed local engines after use or clear a confirmed stale load",
    )
    release.add_argument(
        "--keep-fast",
        action="store_true",
        help="release Ollama only; retain vLLM for an immediately adjacent local job",
    )
    run.add_argument(
        "--no-sentinel",
        action="store_true",
        help=(
            "compatibility flag; all routes wait for the owned OpenCode client "
            "and verify server-session cleanup"
        ),
    )
    run.add_argument(
        "--thinking-timeout",
        "--qwen-timeout",
        dest="qwen_timeout",
        type=float,
        default=None,
        help=(
            "explicit wall-clock seconds before a local run is terminated "
            f"(exit {QWEN_TIMEOUT_EXIT}); overrides the effort budget "
            "(low 8m, medium 15m, high/xhigh 30m), config/routing.json and "
            "$OPENCODE_QWEN_TIMEOUT. Use this when the Codex workload estimate "
            "justifies a different budget"
        ),
    )
    run.add_argument(
        "--thinking-effort",
        choices=("auto", "low", "medium", "high", "xhigh"),
        default=None,
        help=(
            "explicit thinking effort for the local route (auto selects from "
            "task difficulty inside the model's range: MTP3 low/medium, "
            "DFlash2 medium/high). The chosen effort sets the default timeout"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "cleanup-session":
        try:
            OpenCodeSession.recover(Path(args.record)).close()
            return 0
        except (OSError, ValueError, RuntimeError):
            print("owned session cleanup remains unconfirmed", file=sys.stderr)
            return 2
    if args.command == "run":
        # This group check precedes even executable discovery or file reads.
        try:
            managed = _managed_group(args)
        except ValueError:
            print("managed launch requires all six managed flags", file=sys.stderr)
            return 2
        if managed:
            return run_managed(args)
        if not args.prompt_file or not args.title:
            print("legacy run requires --prompt-file and --title", file=sys.stderr)
            return 2
    if args.command == "status":
        prompt = None
        if getattr(args, "prompt_file", None):
            prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        decision = choose_route(args.route, prompt=prompt, engine_check=False)
        payload = asdict(decision)
        config = load_config()
        payload["engine_probe"] = {
            "fast_ready": fast_is_ready(
                config.fast.base_url or DEFAULT_FAST_BASE_URL
            ),
            "gpu_used_mib": gpu_memory_used_mib(),
        }
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "release-local":
        released = release_local_engines(keep_fast=args.keep_fast)
        print(
            json.dumps(
                {
                    "deep_cleanup": "released" if released else "cleanup_failed",
                    "fast_cleanup": "retained" if args.keep_fast and released else (
                        "released" if released else "cleanup_failed"
                    ),
                }
            )
        )
        return 0 if released else 1
    try:
        return run_prompt(args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"executor error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
