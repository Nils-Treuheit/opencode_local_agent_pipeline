"""Persistent, model-specific OpenCode availability and cooldown state."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any


DEFAULT_COOLDOWN_SECONDS = 9 * 60 * 60
REPEAT_COOLDOWN_SECONDS = 3 * 60 * 60
WATCH_INTERVAL_SECONDS = 60 * 60
DEFAULT_FALLBACKS = (
    "opencode/space-bunny-free",
    "opencode/exo-free",
    "google/gemini-3-flash-preview",
    "google/gemini-3.1-flash-lite",
    "google/gemma-4-26b-a4b-it",
    "unsloth/gemma4-31b-ud-q4-k-xl-mtp-vision",
)


def default_register_path() -> Path:
    override = os.getenv("OPENCODE_MODEL_REGISTER")
    if override:
        return Path(override).expanduser()
    project = Path(__file__).resolve().parents[1]
    root = project if project.name == ".agentic_workflow" else project / ".agentic_workflow"
    return root / "workspace" / "model-register.json"


def classify_rate_limit(error: object) -> tuple[bool, str, float | None]:
    """Recognize explicit quota/rate-limit errors and parse provider retry timing."""
    text = str(error or "")
    lower = text.lower()

    # ── capacity forms (must be checked before the explicit regex) ──────────
    # provider.rate-limit  with  "context cache exhausted" + "no placement"
    # provider.rate-limit  with  response.body.code == "server_overloaded"
    msg: str | None = None
    obj: Any = None
    if isinstance(error, dict):
        msg = error.get("message")
        obj = error
    else:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                msg = parsed.get("message")
                obj = parsed
        except (json.JSONDecodeError, TypeError):
            pass
    if msg is None:
        m = re.search(r'"message"\s*:\s*"([^"]*)"', text)
        msg = m.group(1) if m else None
    if msg is not None:
        ml = msg.lower()
        top_code: str | None = None
        if isinstance(obj, dict):
            top_code = obj.get("code")
        else:
            m = re.search(r'"code"\s*:\s*"([^"]*)"', text)
            top_code = m.group(1) if m else None
        if top_code == "provider.rate-limit":
            if (
                "context cache exhausted" in ml
                and "no placement" in ml
            ):
                return False, "capacity", None
            if isinstance(obj, dict):
                body_code: str | None = None
                resp = obj.get("response")
                if isinstance(resp, dict):
                    body = resp.get("body")
                    if isinstance(body, dict):
                        body_code = body.get("code")
                if body_code == "server_overloaded":
                    return False, "capacity", None
            elif "server_overloaded" in ml:
                return False, "capacity", None

    explicit = bool(
        re.search(
            r"\bhttp(?:\s+status)?(?:\s+code)?\s*[:=]?\s*429\b|"
            r"\bstatus(?:\s+code)?\s*[:=]?\s*429\b|"
            r"\bresponse(?:\s+code)?\s*[:=]?\s*429\b|"
            r"\b429\s+(?:too many requests|rate[ _-]?limit|quota)\b|"
            r"rate[ _-]?limit|too many requests|provider\.quota|"
            r"quota.{0,30}(?:exceed|limit|exhaust|reached)|exceed.{0,20}quota|"
            r"free.?tier.{0,30}(?:limit|quota)|freeusagelimit|resource[_ ]exhausted",
            lower,
        )
    )
    if not explicit:
        if isinstance(error, BaseException):
            error_type = type(error).__name__
        elif "timeout" in lower or "timed out" in lower:
            error_type = "timeout"
        elif any(word in lower for word in ("unavailable", "not found", "connection refused", "could not reach")):
            error_type = "unavailable"
        elif any(word in lower for word in ("unauthorized", "authentication", "permission denied")):
            error_type = "authentication"
        else:
            error_type = "other_error"
        return False, error_type, None
    retry: float | None = None
    patterns = (
        r"(?:retry[- _]?after|retrydelay|retry\s+(?:in|after)|cooldown(?:\s+in)?|reset\s+in)\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(milliseconds?|msecs?|ms|seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)?",
    )
    for pattern in patterns:
        match = re.search(pattern, lower)
        if match:
            value = float(match.group(1))
            unit = (match.group(2) or "seconds").lower()
            multiplier = (
                0.001 if unit.startswith(("ms", "msec", "millisecond"))
                else 3600 if unit.startswith(("h", "hr"))
                else 60 if unit.startswith(("m", "min"))
                else 1
            )
            retry = max(1.0, value * multiplier)
            break
    if retry is None:
        duration = re.search(r"(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)", lower)
        if duration and re.search(r"retry|reset|cooldown|available", lower):
            value = float(duration.group(1))
            unit = duration.group(2)
            retry = value * (3600 if unit.startswith(("h", "hr")) else 60 if unit.startswith(("m", "min")) else 1)
    error_type = "rate_limit"
    if "quota" in lower or "free tier" in lower:
        error_type = "quota"
    return True, error_type, retry


def _now_value(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _read(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "models": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("models", {}), dict):
        raise ValueError(f"invalid model register: {path}")
    payload.setdefault("version", 1)
    return payload


@contextmanager
def _register_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a", encoding="utf-8") as handle:
        os.chmod(lock_path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _state(model_id: str, raw: dict[str, Any] | None, now: float) -> dict[str, Any]:
    item = dict(raw or {})
    until = item.get("cooldown_until")
    remaining = max(0, int(float(until) - now + 0.999)) if until is not None else None
    available = remaining is None or remaining == 0
    if not available:
        remaining = int(remaining)
    item.setdefault("last_response", "none")
    item.setdefault("error", "")
    item["model_id"] = model_id
    item["available"] = available
    item["remaining_cooldown_seconds"] = remaining if not available else None
    item["last_updated"] = now
    return item


def refresh(path: str | Path | None = None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Recalculate cooldowns from saved timestamps without contacting providers."""
    target = Path(path) if path is not None else default_register_path()
    timestamp = _now_value(now)
    with _register_lock(target):
        payload = _read(target)
        states = {key: _state(key, value, timestamp) for key, value in payload["models"].items()}
        payload["models"] = states
        _write(target, payload)
        return states


def record_result(
    path: str | Path | None,
    model: str,
    *,
    success: bool,
    error: object = None,
    retry_after_seconds: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Record one result; only explicit rate-limit errors create a cooldown."""
    target = Path(path) if path is not None else default_register_path()
    timestamp = _now_value(now)
    with _register_lock(target):
        payload = _read(target)
        prior = payload["models"].get(model, {})
        prior_until = prior.get("cooldown_until")
        try:
            active_until = float(prior_until) if prior_until is not None else None
        except (TypeError, ValueError):
            active_until = None
        if active_until is not None and active_until <= timestamp:
            active_until = None
        limited, error_type, parsed_retry = classify_rate_limit(error)
        if retry_after_seconds is not None:
            parsed_retry = max(1.0, float(retry_after_seconds))
        if success:
            count = 0
            # A concurrent success cannot erase a rate limit already observed
            # by another in-flight request. It still resets escalation.
            until = active_until
            message = ""
            response = "successful"
        else:
            message = error_type if error is None else str(error_type)
            response = "failed"
            count = int(prior.get("rate_limit_count", 0) or 0)
            if limited:
                duration = parsed_retry or (DEFAULT_COOLDOWN_SECONDS if count == 0 else REPEAT_COOLDOWN_SECONDS)
                count += 1
                candidate_until = timestamp + duration
                # In-flight calls can report the same quota at different
                # times. Never let a later report shorten an active deadline.
                until = max(active_until or candidate_until, candidate_until)
            else:
                until = active_until
        raw = {
            "last_response": response,
            "error": message,
            "cooldown_until": until,
            "rate_limit_count": count,
            "last_updated": timestamp,
        }
        state = _state(model, raw, timestamp)
        payload["models"][model] = state
        _write(target, payload)
        return state


def eligible_models(
    path: str | Path | None,
    candidates: tuple[str, ...] | list[str] = DEFAULT_FALLBACKS,
    now: float | None = None,
) -> list[str]:
    """Return non-cooled candidates in caller order; cooldowns are model-bound."""
    states = refresh(path, now=now)
    return [model for model in candidates if states.get(model, {}).get("available", True)]


def start_cooldown_watcher(
    model_id: str,
    *,
    register_path: str | Path | None = None,
) -> bool:
    """Start a detached timer that refreshes this model's register hourly."""
    path = Path(register_path) if register_path is not None else default_register_path()
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "watch", "--model", model_id, "--register", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def watch(model_id: str, path: Path) -> int:
    """Refresh hourly from saved time only and exit when this cooldown expires."""
    while True:
        states = refresh(path)
        state = states.get(model_id, {})
        remaining = state.get("remaining_cooldown_seconds")
        if state.get("available", True) or not remaining:
            return 0
        time.sleep(min(WATCH_INTERVAL_SECONDS, remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("status", help="refresh and show the local register")
    show.add_argument("--register", type=Path, default=default_register_path())
    timer = sub.add_parser("watch", help="refresh one model cooldown hourly")
    timer.add_argument("--model", required=True)
    timer.add_argument("--register", type=Path, default=default_register_path())
    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(refresh(args.register), indent=2, sort_keys=True))
        return 0
    return watch(args.model, args.register)


if __name__ == "__main__":
    raise SystemExit(main())
