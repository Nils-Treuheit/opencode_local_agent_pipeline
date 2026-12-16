"""Deterministic, role-scoped context packets and resumable checkpoints."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from resource_access import is_reserved_resource_path

_SCHEMA_VERSION = 1
_ROLES = {"test-author", "implementation", "adjudication", "reviewer"}
_AUTHOR_ROLES = {"test-author", "implementation"}
_KINDS = {"inline", "reference", "fixture", "dependency"}
_SHA = re.compile(r"^[0-9a-f]{64}$")


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("value is not canonical JSON") from exc


def _fingerprint(value: Any, field: str) -> str:
    clone = dict(value)
    clone.pop(field, None)
    return hashlib.sha256(_canonical(clone)).hexdigest()


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
    except (OSError, ValueError) as exc:
        raise ValueError(f"inaccessible file: {path}") from exc
    return h.hexdigest()


def _abs_path(value: Any, label: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{label} must be an absolute path")
    p = Path(value)
    if not p.is_absolute():
        raise ValueError(f"{label} must be absolute: {value}")
    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} does not resolve: {value}") from exc
    if resolved != p:
        raise ValueError(f"{label} must be canonical and symlink-free: {value}")
    return p


def _abs_destination(value: Any, label: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{label} must be an absolute path")
    p = Path(value)
    if not p.is_absolute():
        raise ValueError(f"{label} must be absolute: {value}")
    parent = p.parent
    try:
        if parent.resolve(strict=True) != parent:
            raise ValueError(f"{label} parent must be canonical: {parent}")
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} parent is inaccessible: {parent}") from exc
    if p.exists() and p.resolve(strict=True) != p:
        raise ValueError(f"{label} must not be a symlink")
    return p


def _declared_path(value: Any, label: str) -> Path:
    """Validate a canonical absolute path whose final component may not exist yet."""
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{label} must be an absolute path")
    p = Path(value)
    if not p.is_absolute():
        raise ValueError(f"{label} must be absolute: {value}")
    # Resolve the nearest existing ancestor so missing output leaves are allowed,
    # while parent symlinks and inaccessible directories still fail closed.
    ancestor = p
    tail = []
    while not ancestor.exists():
        if ancestor == ancestor.parent:
            raise ValueError(f"{label} has no existing parent: {value}")
        tail.append(ancestor.name)
        ancestor = ancestor.parent
    try:
        resolved = ancestor.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} does not resolve: {value}") from exc
    rebuilt = resolved.joinpath(*reversed(tail))
    if rebuilt != p:
        raise ValueError(f"{label} must be canonical and symlink-free: {value}")
    if p.exists() and p.resolve(strict=True) != p:
        raise ValueError(f"{label} must be canonical and symlink-free: {value}")
    return p


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_identity(identity: Any) -> dict:
    if not isinstance(identity, dict):
        raise ValueError("identity must be an object")
    required = ("run_id", "slice_id", "contract_hash", "role", "objective")
    if any(k not in identity for k in required):
        raise ValueError("identity is missing required fields")
    for key in ("run_id", "slice_id"):
        v = identity[key]
        if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", v):
            raise ValueError(f"identity.{key} is unsafe")
    if identity["role"] not in _ROLES:
        raise ValueError("identity.role is invalid")
    if not isinstance(identity["objective"], str) or not identity["objective"].strip():
        raise ValueError("identity.objective must be nonempty")
    if not isinstance(identity["contract_hash"], str) or not _SHA.fullmatch(identity["contract_hash"]):
        raise ValueError("identity.contract_hash must be lowercase SHA-256")
    return identity


def _validate_ref_list(value: Any, key: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{key} must be an array")
    for i, ref in enumerate(value):
        if not isinstance(ref, dict):
            raise ValueError(f"{key}[{i}] must be a file reference")
        if "path" not in ref or "sha256" not in ref:
            raise ValueError(f"{key}[{i}] requires path and sha256")
        if not isinstance(ref["sha256"], str) or not _SHA.fullmatch(ref["sha256"]):
            raise ValueError(f"{key}[{i}] has an invalid SHA-256")
    return value


def _validate_manifest(manifest: Any) -> tuple[dict, Path, dict[str, dict]]:
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    if manifest.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("unsupported manifest schema")
    required = {"identity", "workspace", "allowed_inputs", "allowed_outputs",
                "effective_instructions", "contract", "fixtures", "dependencies",
                "commands", "ledger_snapshot", "same_role_progress", "runtime_receipt"}
    missing = required - manifest.keys()
    if missing:
        raise ValueError(f"manifest missing required fields: {', '.join(sorted(missing))}")
    identity = _validate_identity(manifest["identity"])
    workspace = _abs_path(manifest["workspace"], "workspace")
    if is_reserved_resource_path(workspace):
        raise ValueError("workflow resources are not a valid task workspace")
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    instructions = manifest["effective_instructions"]
    if not isinstance(instructions, list) or not instructions or any(not isinstance(x, str) or not x.strip() for x in instructions):
        raise ValueError("effective_instructions must be ordered nonempty strings")
    if not isinstance(manifest["contract"], str) or not manifest["contract"].strip():
        raise ValueError("contract must contain required inline material")
    for key in ("ledger_snapshot", "same_role_progress"):
        if not isinstance(manifest[key], dict):
            raise ValueError(f"{key} must be an object")
    inputs = manifest["allowed_inputs"]
    outputs = manifest["allowed_outputs"]
    if not isinstance(inputs, list) or not inputs:
        raise ValueError("allowed_inputs must be a nonempty array")
    if not isinstance(outputs, list) or not outputs:
        raise ValueError("allowed_outputs must be a nonempty array")
    input_map: dict[str, dict] = {}
    for item in inputs:
        if not isinstance(item, dict):
            raise ValueError("allowed input entries must be objects")
        for key in ("path", "sha256", "kind", "owner_role", "label"):
            if key not in item:
                raise ValueError(f"allowed input missing {key}")
        p = _abs_path(item["path"], "allowed input")
        if is_reserved_resource_path(p):
            raise ValueError("workflow resources cannot be packet inputs")
        if not _is_under(p, workspace) or not p.is_file():
            raise ValueError(f"allowed input escapes workspace or is not a file: {p}")
        if item["kind"] not in _KINDS or item["owner_role"] not in ({"shared"} | _AUTHOR_ROLES):
            raise ValueError(f"invalid kind or owner role for {p}")
        if not isinstance(item["label"], str) or not item["label"].strip():
            raise ValueError(f"allowed input label must be nonempty: {p}")
        if not isinstance(item["sha256"], str) or not _SHA.fullmatch(item["sha256"]):
            raise ValueError(f"invalid SHA-256 for {p}")
        if str(p) in input_map:
            raise ValueError(f"duplicate allowed input: {p}")
        input_map[str(p)] = item
    output_paths = []
    for raw in outputs:
        p = _declared_path(raw, "allowed output")
        if is_reserved_resource_path(p):
            raise ValueError("workflow resources cannot be packet outputs")
        if not _is_under(p, workspace):
            raise ValueError(f"allowed output escapes workspace: {p}")
        output_paths.append(p)
    for key in ("fixtures", "dependencies"):
        _validate_ref_list(manifest[key], key)
    if not isinstance(manifest["commands"], list):
        raise ValueError("commands must be an array")
    for i, command in enumerate(manifest["commands"]):
        if isinstance(command, str):
            if not command.strip():
                raise ValueError(f"commands[{i}] must be nonempty")
        elif isinstance(command, dict):
            if not isinstance(command.get("command"), str) or not command["command"].strip():
                raise ValueError(f"commands[{i}] requires a declared command")
            if "path" in command or "sha256" in command:
                if "path" not in command or "sha256" not in command:
                    raise ValueError(f"commands[{i}] file reference is incomplete")
                if not isinstance(command["sha256"], str) or not _SHA.fullmatch(command["sha256"]):
                    raise ValueError(f"commands[{i}] has an invalid SHA-256")
        else:
            raise ValueError(f"commands[{i}] is malformed")
    receipt = manifest["runtime_receipt"]
    if not isinstance(receipt, dict):
        raise ValueError("runtime_receipt is required")
    for key in ("runtime_id", "identity", "manifest_fingerprint", "read_paths", "traverse_paths", "list_paths", "write_paths", "opencode_config_sha256"):
        if key not in receipt:
            raise ValueError(f"runtime receipt missing {key}")
    if not isinstance(receipt["runtime_id"], str) or not receipt["runtime_id"].strip():
        raise ValueError("runtime_id must be nonempty")
    if "host_capability" in receipt:
        capability = receipt["host_capability"]
        if (not isinstance(capability, dict)
                or set(capability) != {"runtime_id", "execution_context", "gpu"}
                or capability["runtime_id"] != receipt["runtime_id"]
                or capability["execution_context"] != "host"
                or type(capability["gpu"]) is not bool):
            raise ValueError("invalid host capability")
    if receipt["identity"] != identity:
        raise ValueError("runtime receipt identity mismatch")
    if receipt["manifest_fingerprint"] != _fingerprint(manifest, "runtime_receipt"):
        raise ValueError("runtime receipt manifest fingerprint mismatch")
    config_hash = receipt["opencode_config_sha256"]
    if config_hash is not None and (not isinstance(config_hash, str) or not _SHA.fullmatch(config_hash)):
        raise ValueError("invalid OpenCode config SHA-256")
    receipt_paths = {}
    for key in ("read_paths", "traverse_paths", "list_paths", "write_paths"):
        vals = receipt[key]
        if not isinstance(vals, list):
            raise ValueError(f"runtime receipt {key} must be an array")
        parsed = set()
        for raw in vals:
            p = _declared_path(raw, f"runtime receipt {key} path")
            parsed.add(str(p))
        receipt_paths[key] = parsed
    must_read = set(input_map)
    must_write = {str(p) for p in output_paths}
    if not must_read <= receipt_paths["read_paths"]:
        raise ValueError("runtime receipt does not cover all allowlisted inputs")
    if not must_write <= receipt_paths["write_paths"]:
        raise ValueError("runtime receipt does not cover all allowed outputs")
    dirs = {str(workspace), str(workspace.parent)}
    for raw in list(input_map) + [str(p) for p in output_paths]:
        p = Path(raw)
        dirs.update(str(parent) for parent in p.parents if _is_under(parent, workspace))
    if not dirs <= receipt_paths["traverse_paths"] or not dirs <= receipt_paths["list_paths"]:
        raise ValueError("runtime receipt does not cover required directory traversal/list access")
    for key in ("fixtures", "dependencies"):
        for ref in manifest[key]:
            p = _abs_path(ref["path"], f"{key} reference")
            if str(p) not in input_map:
                raise ValueError(f"{key} reference is not allowlisted: {p}")
            if input_map[str(p)]["sha256"] != ref["sha256"]:
                raise ValueError(f"{key} reference hash conflicts with allowlist: {p}")
            if key == "fixtures" and input_map[str(p)]["kind"] not in ("inline", "fixture"):
                raise ValueError(f"required fixture must be inline: {p}")
    for command in manifest["commands"]:
        if isinstance(command, dict) and "path" in command:
            p = _abs_path(command["path"], "command file reference")
            if str(p) not in input_map or input_map[str(p)]["sha256"] != command["sha256"]:
                raise ValueError(f"command file is not an allowlisted verified input: {p}")
    for entry in inputs:
        role = identity["role"]
        if role != "reviewer" and entry["owner_role"] not in ("shared", role):
            raise ValueError(f"role-forbidden input: {entry['path']}")
    return manifest, workspace, input_map


def _read_artifacts(manifest: dict, input_map: dict[str, dict]) -> list[dict]:
    rows = []
    role = manifest["identity"]["role"]
    for name in sorted(input_map):
        item = input_map[name]
        path = Path(name)
        actual = _sha_file(path)
        if actual != item["sha256"]:
            raise ValueError(f"stale input hash: {path}")
        row = {"path": name, "sha256": actual, "bytes": path.stat().st_size,
               "kind": item["kind"], "owner_role": item["owner_role"]}
        if item["kind"] in ("inline", "fixture"):
            try:
                row["content"] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValueError(f"inline input is not readable UTF-8: {path}") from exc
        else:
            row["reference"] = {"path": name, "sha256": actual}
        if role != "reviewer" and item["owner_role"] not in ("shared", role):
            raise ValueError(f"role-forbidden input: {path}")
        rows.append(row)
    return rows


def _packet_base(manifest: dict, artifacts: list[dict], chars_per_token: float) -> dict:
    estimate = math.ceil(len(_canonical({"contract": manifest["contract"], "instructions": manifest["effective_instructions"], "artifacts": artifacts,
                                         "fixtures": manifest["fixtures"], "dependencies": manifest["dependencies"], "commands": manifest["commands"]})) / chars_per_token)
    return {"schema_version": _SCHEMA_VERSION,
            "identity": manifest["identity"], "objective": manifest["identity"]["objective"],
            "workspace": manifest["workspace"], "instructions": manifest["effective_instructions"],
            "contract": manifest["contract"], "fixtures": manifest["fixtures"],
            "dependencies": manifest["dependencies"], "commands": manifest["commands"],
            "runtime_receipt": manifest["runtime_receipt"],
            "ledger_snapshot": manifest["ledger_snapshot"],
            "same_role_progress": manifest["same_role_progress"],
            "artifacts": artifacts, "token_estimate": estimate,
            "chars_per_token": chars_per_token, "manifest": manifest}


def _finalize_packet(base: dict) -> dict:
    packet = dict(base)
    packet["packet_fingerprint"] = _fingerprint(packet, "packet_fingerprint")
    return packet


def build_packet(manifest: dict, *, budget_tokens: int, chars_per_token: float = 3.6) -> dict:
    if isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int) or budget_tokens <= 0:
        raise ValueError("budget_tokens must be a positive integer")
    if isinstance(chars_per_token, bool) or not isinstance(chars_per_token, (int, float)) or not math.isfinite(chars_per_token) or chars_per_token <= 0:
        raise ValueError("chars_per_token must be positive and finite")
    m, _, input_map = _validate_manifest(manifest)
    artifacts = _read_artifacts(m, input_map)
    base = _packet_base(m, artifacts, float(chars_per_token))
    base["token_budget"] = budget_tokens
    if base["token_estimate"] > budget_tokens:
        raise ValueError(f"context packet estimate {base['token_estimate']} exceeds budget {budget_tokens}; replan the slice or raise the token budget")
    packet = _finalize_packet(base)
    verify_packet(packet)
    return packet


def _verify_packet_packet(packet: Any) -> tuple[dict, Path, dict[str, dict]]:
    if not isinstance(packet, dict) or packet.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("unsupported or malformed packet schema")
    if not isinstance(packet.get("packet_fingerprint"), str) or not _SHA.fullmatch(packet["packet_fingerprint"]):
        raise ValueError("packet fingerprint is missing or malformed")
    if packet["packet_fingerprint"] != _fingerprint(packet, "packet_fingerprint"):
        raise ValueError("packet fingerprint mismatch")
    manifest, workspace, input_map = _validate_manifest(packet.get("manifest"))
    if packet.get("identity") != manifest["identity"] or packet.get("objective") != manifest["identity"]["objective"]:
        raise ValueError("packet identity/objective mismatch")
    expected = {"workspace": manifest["workspace"], "instructions": manifest["effective_instructions"],
                "contract": manifest["contract"], "fixtures": manifest["fixtures"],
                "dependencies": manifest["dependencies"], "commands": manifest["commands"],
                "runtime_receipt": manifest["runtime_receipt"], "ledger_snapshot": manifest["ledger_snapshot"],
                "same_role_progress": manifest["same_role_progress"]}
    if any(packet.get(k) != v for k, v in expected.items()):
        raise ValueError("packet fields conflict with bound manifest")
    if not isinstance(packet.get("chars_per_token"), (int, float)) or isinstance(packet.get("chars_per_token"), bool) or not math.isfinite(packet["chars_per_token"]) or packet["chars_per_token"] <= 0:
        raise ValueError("invalid packet token estimator")
    if not isinstance(packet.get("token_budget"), int) or packet["token_budget"] <= 0:
        raise ValueError("invalid packet token budget")
    artifacts = _read_artifacts(manifest, input_map)
    expected_base = _packet_base(manifest, artifacts, float(packet["chars_per_token"]))
    if packet.get("artifacts") != artifacts or packet.get("token_estimate") != expected_base["token_estimate"]:
        raise ValueError("packet artifacts or token estimate are stale")
    if packet["token_estimate"] > packet["token_budget"]:
        raise ValueError("packet exceeds its token budget")
    return manifest, workspace, input_map


def verify_packet(packet: dict) -> None:
    _verify_packet_packet(packet)
    return None


def _allowed_output_path(manifest: dict, destination: Any) -> Path:
    _, workspace, _ = _validate_manifest(manifest)
    p = _abs_destination(destination, "destination")
    if not _is_under(p, workspace) or str(p) not in {str(Path(x)) for x in manifest["allowed_outputs"]}:
        raise ValueError(f"destination is not an allowed output: {p}")
    return p


def write_packet(packet: dict, destination: Path) -> None:
    manifest, _, _ = _verify_packet_packet(packet)
    path = _allowed_output_path(manifest, destination)
    data = _canonical(packet) + b"\n"
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".packet-", dir=str(path.parent))
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with open(temp_name, "rb") as stream:
            reread = json.loads(stream.read().decode("utf-8"))
        verify_packet(reread)
        os.replace(temp_name, path)
        temp_name = None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"atomic packet write failed: {path}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _validate_checkpoint_progress(progress: Any, packet: dict) -> dict:
    if not isinstance(progress, dict):
        raise ValueError("checkpoint progress must be an object")
    required = {"material_edit", "allowed_changed_paths", "same_role_outcome", "counters", "next_gate", "artifact_hashes"}
    merged = dict(packet.get("same_role_progress", {}))
    merged.update(progress)
    if not required <= merged.keys():
        missing = ", ".join(sorted(required - merged.keys()))
        raise ValueError(f"checkpoint progress missing fields: {missing}")
    if not isinstance(merged["material_edit"], str) or not isinstance(merged["allowed_changed_paths"], list):
        raise ValueError("invalid checkpoint material edit or changed paths")
    if not isinstance(merged["same_role_outcome"], (str, dict)) or not isinstance(merged["counters"], dict):
        raise ValueError("invalid checkpoint outcome or counters")
    if not isinstance(merged["next_gate"], str) or not isinstance(merged["artifact_hashes"], dict):
        raise ValueError("invalid checkpoint next gate or artifact hashes")
    allowed = {str(Path(x)) for x in packet["manifest"]["allowed_outputs"]}
    input_paths = {a["path"] for a in packet.get("artifacts", [])}
    for raw in merged["allowed_changed_paths"]:
        p = _declared_path(raw, "checkpoint changed path")
        if str(p) not in allowed:
            raise ValueError(f"checkpoint changed path is not allowed: {p}")
    for raw, expected in merged["artifact_hashes"].items():
        p = _abs_path(raw, "checkpoint artifact")
        if str(p) not in allowed and str(p) not in input_paths:
            raise ValueError(f"checkpoint artifact is outside the packet scope: {p}")
        if not isinstance(expected, str) or not _SHA.fullmatch(expected) or _sha_file(p) != expected:
            raise ValueError(f"checkpoint artifact hash mismatch: {p}")
    return merged


def save_checkpoint(path: Path, packet: dict, progress: dict) -> None:
    verify_packet(packet)
    manifest = packet["manifest"]
    dest = _allowed_output_path(manifest, path)
    state = {"schema_version": 1, "packet_fingerprint": packet["packet_fingerprint"],
             "identity": packet["identity"], "role": packet["identity"]["role"],
             "permission_receipt": packet["runtime_receipt"],
             "dependencies": packet["dependencies"], "contract": packet["contract"],
             "ledger_snapshot": packet["ledger_snapshot"],
             "input_artifacts": [{"path": a["path"], "sha256": a["sha256"]} for a in packet["artifacts"]],
             "progress": _validate_checkpoint_progress(progress, packet)}
    state["checkpoint_fingerprint"] = _fingerprint(state, "checkpoint_fingerprint")
    data = _canonical(state) + b"\n"
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".checkpoint-", dir=str(dest.parent))
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Validate the complete serialized state before replacing the destination.
        decoded = json.loads(Path(temp_name).read_text(encoding="utf-8"))
        if decoded.get("checkpoint_fingerprint") != _fingerprint(decoded, "checkpoint_fingerprint"):
            raise ValueError("checkpoint serialization fingerprint mismatch")
        os.replace(temp_name, dest)
        temp_name = None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"atomic checkpoint write failed: {dest}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def load_checkpoint(path: Path, packet: dict) -> dict:
    verify_packet(packet)
    dest = _abs_path(path, "checkpoint path")
    manifest = packet["manifest"]
    _, workspace, _ = _validate_manifest(manifest)
    if not _is_under(dest, workspace) or str(dest) not in {str(Path(x)) for x in manifest["allowed_outputs"]}:
        raise ValueError("checkpoint path is not an allowed output")
    try:
        state = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("checkpoint is inaccessible or malformed") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("unsupported checkpoint schema")
    if state.get("checkpoint_fingerprint") != _fingerprint(state, "checkpoint_fingerprint"):
        raise ValueError("checkpoint fingerprint mismatch")
    if (state.get("packet_fingerprint") != packet["packet_fingerprint"] or
        state.get("identity") != packet["identity"] or
        state.get("role") != packet["identity"]["role"] or
        state.get("permission_receipt") != packet["runtime_receipt"] or
        state.get("dependencies") != packet["dependencies"] or
        state.get("contract") != packet["contract"] or
        state.get("ledger_snapshot") != packet["ledger_snapshot"]):
        raise ValueError("checkpoint belongs to a different packet, role, contract, dependency, or permission receipt")
    expected_inputs = [{"path": a["path"], "sha256": a["sha256"]} for a in packet["artifacts"]]
    if state.get("input_artifacts") != expected_inputs:
        raise ValueError("checkpoint input artifact binding mismatch")
    progress = _validate_checkpoint_progress(state.get("progress"), packet)
    # The root packet owns ledger authority; same-role progress cannot supply it.
    progress["ledger_snapshot"] = packet["ledger_snapshot"]
    return progress
