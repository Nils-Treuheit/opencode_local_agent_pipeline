"""Shared helpers for the deterministic control plane.

Everything in this module is plain Python: no model calls, no side effects beyond
explicit file writes requested by the caller.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"
SCHEMAS = ROOT / "schemas"
STATE = ROOT / "state"

RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class PipelineError(RuntimeError):
    pass


def die(message: str, code: int = 2) -> "NoReturn":  # type: ignore[name-defined]
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(code)


def opencode_auth_env(service_path: Path | None = None) -> dict[str, str]:
    """Return a child environment carrying the active harness token.

    The canonical value is exported as ``OPENCODE_PASSWORD`` from ``~/.bashrc``.
    Fall back to the managed service config so pipeline runs started by an
    already-open harness session still authenticate with the same token.
    """
    env = os.environ.copy()
    password = env.get("OPENCODE_PASSWORD") or env.get("OPENCODE_SERVER_PASSWORD")
    if not password:
        path = service_path or (Path.home() / ".config/opencode/service.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
        value = data.get("password") if isinstance(data, dict) else None
        password = value if isinstance(value, str) and value else None
    env.pop("OPENCODE_SERVER_PASSWORD", None)
    if password:
        env["OPENCODE_PASSWORD"] = password
    return env


def load_json(path: Path | str) -> Any:
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    with p.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path | str, obj: Any) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, p)
    return p


def load_jsonl(path: Path | str) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    rows: list[dict[str, Any]] = []
    if not p.exists():
        return rows
    for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PipelineError(f"{p}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise PipelineError(f"{p}:{lineno}: expected a JSON object")
        rows.append(row)
    return rows


def write_jsonl(path: Path | str, rows: Iterable[dict[str, Any]]) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=False) + "\n")
    os.replace(tmp, p)
    return p


def load_policy() -> dict[str, Any]:
    return load_json(CONFIG / "policy.json")


def check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.match(run_id):
        raise PipelineError(f"invalid run id {run_id!r}: use lowercase letters, digits, _ or -")
    return run_id


def run_dir(run_id: str) -> Path:
    return STATE / check_run_id(run_id)


def state_path(run_id: str) -> Path:
    return run_dir(run_id) / "run.json"


def load_state(run_id: str) -> dict[str, Any]:
    path = state_path(run_id)
    if not path.exists():
        return {
            "run_id": check_run_id(run_id),
            "status": "created",
            "created_at": None,
            "stages": {},
        }
    return load_json(path)


def save_state(run_id: str, state: dict[str, Any]) -> Path:
    state["run_id"] = check_run_id(run_id)
    return write_json(state_path(run_id), state)


def mark_stage(
    run_id: str,
    name: str,
    status: str,
    *,
    model: str | None = None,
    artifacts: list[str] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    from datetime import datetime, timezone

    state = load_state(run_id)
    entry = dict(state["stages"].get(name, {}))
    entry.update(
        {
            "status": status,
            "model": model or entry.get("model"),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    if entry.get("started_at") is None:
        entry["started_at"] = entry["updated_at"]
    if artifacts is not None:
        entry["artifacts"] = artifacts
    if error is not None:
        entry["error"] = error
    elif status in {"done", "skipped"}:
        entry.pop("error", None)
    state["stages"][name] = entry
    state["status"] = "running" if status not in {"done", "skipped", "failed"} else state.get("status", "running")
    save_state(run_id, state)
    return state


def sha256_file(path: Path | str) -> str:
    import hashlib

    p = Path(path)
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_path(value: str, *, under: str | None = None) -> str:
    """Reject absolute paths, traversal, backslashes and hidden segments."""
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise PipelineError(f"unsafe path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise PipelineError(f"unsafe path: {value!r}")
    if any(part.startswith(".") for part in path.parts):
        raise PipelineError(f"hidden path segment: {value!r}")
    if under is not None and path.parts[0] != under:
        raise PipelineError(f"path {value!r} is not under {under!r}")
    return str(path)


def validate_url(url: str, policy: dict[str, Any], *, for_download: bool = False) -> str:
    """Validate a URL against the network policy. DNS resolution is not attempted."""
    net = policy["network"]
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise PipelineError(f"invalid URL {url!r}: {exc}") from exc
    if parsed.scheme not in net["allowed_schemes"]:
        raise PipelineError(f"URL scheme not allowed: {url!r}")
    if parsed.username or parsed.password:
        raise PipelineError(f"URL credentials are not allowed: {url!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise PipelineError(f"URL has no host: {url!r}")
    if for_download and net["require_https_for_download"] and parsed.scheme != "https":
        raise PipelineError(f"downloads require https: {url!r}")
    if host in net["blocked_hosts"] or any(host.endswith(s) for s in net["blocked_host_suffixes"]):
        raise PipelineError(f"blocked host: {host}")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
            raise PipelineError(f"blocked IP address: {host}")
    return url


def probe_endpoint(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def ninfer_profile_live(model: str, cfg: dict[str, Any]) -> bool:
    """Check the control app's profile catalogue instead of the OpenAI port."""
    from model_control import control_config, control_request, profile_available

    section = control_config(cfg)
    probe_url = section.get("probe_endpoint")
    if probe_url and not probe_endpoint(str(probe_url)):
        return False
    try:
        code, body = control_request("/models", cfg=cfg)
    except PipelineError:
        return False
    profiles = body.get("ninfer_profiles") if code == 200 else None
    return isinstance(profiles, list) and profile_available(model, profiles)


def model_candidates(
    role: str, models_cfg: dict[str, Any] | None = None, *, probe: bool = True
) -> list[str]:
    """Return every live candidate for a role, in policy order."""
    cfg = models_cfg or load_json(CONFIG / "models.json")
    spec = cfg["roles"].get(role)
    if spec is None:
        raise PipelineError(f"unknown model role: {role}")
    if spec["kind"] == "cloud":
        return [spec["model"]]
    out: list[str] = []
    for candidate in spec["candidates"]:
        if not probe:
            out.append(candidate["model"])
        elif candidate.get("control") == "ninfer":
            if ninfer_profile_live(candidate["model"], cfg):
                out.append(candidate["model"])
        elif probe_endpoint(candidate["endpoint"]):
            out.append(candidate["model"])
    return out


def resolve_model(
    role: str, models_cfg: dict[str, Any] | None = None, *, probe: bool = True
) -> str | None:
    """Pick the first live candidate for a role; cloud roles skip probing."""
    candidates = model_candidates(role, models_cfg, probe=probe)
    return candidates[0] if candidates else None


def _collect_text(node: Any, out: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"text", "content", "output"} and isinstance(value, str):
                out.append(value)
            else:
                _collect_text(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_text(item, out)


def extract_agent_text(raw: str) -> str:
    """Best-effort extraction of the final text from `opencode run --format json`."""
    texts: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            _collect_text(json.loads(line), texts)
        except json.JSONDecodeError:
            continue
    if texts:
        return "\n\n".join(t for t in texts if t.strip())
    return raw.strip()


def opencode_error_text(raw: str) -> str:
    """Extract OpenCode JSON error events from stdout or stderr."""
    errors: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            node = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(node, dict):
            continue
        error = node.get("error")
        candidates: list[dict[str, Any]] = []
        if isinstance(error, dict):
            candidates.append(error)
        elif isinstance(error, str) and error.strip():
            errors.append(error.strip())
        for candidate in candidates:
            pieces: list[str] = []
            for key in ("type", "message"):
                value = candidate.get(key)
                if isinstance(value, str) and value.strip():
                    pieces.append(value.strip())
            status = candidate.get("status")
            if status is not None:
                pieces.append(f"status {status}")
            text = ": ".join(pieces) if pieces else json.dumps(candidate, sort_keys=True)
            if text not in errors:
                errors.append(text)
    return "; ".join(errors)


def opencode_run(
    *,
    agent: str,
    model: str,
    prompt: str,
    session_id: str,
    title: str,
    timeout: int = 1800,
    extra: list[str] | None = None,
) -> dict[str, Any]:
    """Run one OpenCode agent non-interactively and capture its JSON output."""
    cmd = [
        "opencode",
        "run",
        "--agent",
        agent,
        "--model",
        model,
        "--session",
        session_id,
        "--title",
        title,
        "--format",
        "json",
        "--auto",
        prompt,
    ]
    if extra:
        cmd[1:1] = extra
    try:
        completed = subprocess.run(
            cmd,
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=timeout,
            env=opencode_auth_env(),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "command": cmd, "error": f"timeout after {timeout}s", "stdout": "", "stderr": ""}
    error = opencode_error_text(completed.stdout) or opencode_error_text(completed.stderr)
    return {
        "ok": completed.returncode == 0 and not error,
        "returncode": completed.returncode,
        "command": cmd,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "error": error or None,
        "text": extract_agent_text(completed.stdout),
    }
