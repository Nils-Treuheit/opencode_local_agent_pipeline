"""Path restrictions for workflow-owned source collections."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from typing import Callable, Iterator


WORKFLOW_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_RESOURCES_ROOT = WORKFLOW_PACKAGE_ROOT / "resources"
_PATH_TOOLS = ("read", "edit", "glob", "grep", "list", "external_directory")


def is_reserved_resource_path(path: str | Path) -> bool:
    candidate = Path(path).resolve(strict=False)
    reserved = WORKFLOW_RESOURCES_ROOT.resolve(strict=False)
    try:
        candidate.relative_to(reserved)
    except ValueError:
        return False
    return True


def permission_patterns(workspace: Path) -> tuple[str, ...]:
    reserved = WORKFLOW_RESOURCES_ROOT.resolve(strict=False)
    relative = Path(os.path.relpath(reserved, workspace.resolve())).as_posix()
    return tuple(sorted({
        str(reserved),
        f"{reserved}/**",
        relative,
        f"{relative}/**",
        f"{relative}/**/*",
    }))


def _deny_patterns(value: object, patterns: tuple[str, ...]) -> dict[str, str]:
    if isinstance(value, str):
        result = {"*": value}
    elif isinstance(value, dict):
        result = {str(key): str(action) for key, action in value.items()}
    elif value is None:
        result = {}
    else:
        raise ValueError("OpenCode permission rules must be strings or objects")
    result.update({pattern: "deny" for pattern in patterns})
    return result


def restricted_permissions(config: dict, workspace: Path) -> dict:
    result = dict(config)
    permission = result.get("permission", {})
    if not isinstance(permission, dict):
        raise ValueError("OpenCode permission config must be an object")
    permission = dict(permission)
    patterns = permission_patterns(workspace)
    for action in _PATH_TOOLS:
        permission[action] = _deny_patterns(permission.get(action), patterns)
    bash_rules = _deny_patterns(permission.get("bash"), ())
    bash_rules["*resources*"] = "deny"
    permission["bash"] = bash_rules
    result["permission"] = permission
    return result


@contextmanager
def resource_access_guard(
    workspace: Path, *, on_setup_failure: Callable[[], None] | None = None
) -> Iterator[Path]:
    """Apply reserved-path denials for one OpenCode run, then restore config."""
    target = workspace / "opencode.json"
    existed = target.exists()
    original = target.read_text(encoding="utf-8") if existed else None
    try:
        current = json.loads(original) if original is not None else {}
        if not isinstance(current, dict):
            raise ValueError("workspace opencode.json must be a JSON object")
        guarded = restricted_permissions(current, workspace)
        target.write_text(json.dumps(guarded, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        if on_setup_failure is not None:
            on_setup_failure()
        raise
    try:
        yield target
    finally:
        if existed:
            target.write_text(original or "", encoding="utf-8")
        else:
            target.unlink(missing_ok=True)
