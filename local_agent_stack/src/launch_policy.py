"""Pure route eligibility policy for managed agent launches."""

from __future__ import annotations

import math
from collections.abc import Mapping

from task_router import RoutingConfig


_LADDERS = {
    # Managed project-work roles stay on the local OpenCode/GPU stack.
    # Cloud research/planning and final assessment are separate roles.
    "test-author": ("deep",),
    "implementation": ("fast", "deep"),
    "adjudication": ("deep",),
}
_STAGE_ROLES = {"tests": "test-author", "implementation": "implementation", "adjudication": "adjudication"}
_KNOWN_STAGES = {
    "tests", "implementation", "evaluation", "adjudication",
    "slice_review", "accepted", "promoted",
}
_FAMILY = {"fast": "qwen", "deep": "qwen", "default": "default", "luna": "luna"}
_MAX_JSON_INT = (1 << 53) - 1


def _mapping(value: object) -> bool:
    return isinstance(value, Mapping)


def _integer(value: object, *, positive: bool = False) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and (value > 0 if positive else value >= 0)
        and value <= _MAX_JSON_INT
    )


def _top_level(request: object, packet: object, state: object, config: object, now: object) -> None:
    if not _mapping(request) or not _mapping(packet) or not _mapping(state):
        raise ValueError("request, packet, and state must be mappings")
    if not isinstance(config, RoutingConfig):
        raise ValueError("config must be a RoutingConfig")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError("now must be a finite number")


def _packet_ok(packet: Mapping) -> bool:
    identity = packet.get("identity")
    return (
        isinstance(packet.get("packet_fingerprint"), str)
        and bool(packet["packet_fingerprint"].strip())
        and _mapping(identity)
        and isinstance(identity.get("contract_hash"), str)
        and bool(identity["contract_hash"].strip())
        and _mapping(packet.get("runtime_receipt"))
    )


def _state_ok(state: Mapping) -> bool:
    if not all(key in state for key in ("stage", "failed_loops", "attempts", "outages", "reservations")):
        return False
    stage = state.get("stage")
    if not isinstance(stage, str) or stage not in _KNOWN_STAGES or not _integer(state.get("failed_loops")):
        return False
    attempts = state.get("attempts")
    outages = state.get("outages")
    reservations = state.get("reservations")
    if not _mapping(attempts) or not _mapping(outages) or not isinstance(reservations, list):
        return False
    for role_counts in attempts.values():
        if not _mapping(role_counts) or any(
            not isinstance(family, str) or not _integer(count)
            for family, count in role_counts.items()
        ):
            return False
    for provider, outage in outages.items():
        if not isinstance(provider, str) or not _mapping(outage):
            return False
        until = outage.get("until")
        if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
            return False
    for reservation in reservations:
        if not _mapping(reservation) or not {"role", "finished", "needs_gpu"}.issubset(reservation):
            return False
        if not isinstance(reservation.get("role"), str):
            return False
        finished = reservation.get("finished")
        if finished is not None and (
            isinstance(finished, bool)
            or not isinstance(finished, (int, float))
            or not math.isfinite(finished)
        ):
            return False
        if not isinstance(reservation.get("needs_gpu"), bool):
            return False
        if reservation.get("finished") is None and "expires" in reservation:
            expiry = reservation["expires"]
            if expiry is not None and (
                isinstance(expiry, bool)
                or not isinstance(expiry, (int, float))
                or not math.isfinite(expiry)
            ):
                return False
    return True


def _validate_state(state: Mapping) -> None:
    """Reject malformed ledger snapshots before applying launch policy."""
    if not _state_ok(state):
        raise ValueError("state must be a type-valid RunLedger.snapshot mapping")


def _validate_request(request: Mapping) -> None:
    """Reject an incomplete schema before either public API evaluates routes."""
    role = request.get("role")
    if not isinstance(role, str) or role not in _LADDERS:
        raise ValueError("request.role is invalid")
    requested = request.get("requested_route")
    if not isinstance(requested, str) or requested not in ("auto", *_FAMILY):
        raise ValueError("request.requested_route is invalid")
    if not isinstance(request.get("local_only"), bool):
        raise ValueError("request.local_only must be boolean")
    if not isinstance(request.get("owner"), str) or not request["owner"].strip():
        raise ValueError("request.owner must be nonempty")
    if any(not _integer(request.get(name)) for name in ("input_tokens", "overhead_tokens", "output_reserve_tokens")):
        raise ValueError("request token estimates must be nonnegative integers")
    # Provider ceilings are route-level eligibility inputs: an absent or
    # invalid ceiling excludes that provider without invalidating the request.


def _limit(route: str, request: Mapping, config: RoutingConfig) -> int | None:
    if route in ("fast", "deep"):
        tier = config.tier(route)
        context = tier.context_tokens
        estimate = tier.max_estimated_tokens
        if not _integer(context, positive=True) or not _integer(estimate, positive=True):
            return None
        return min(context, estimate)
    name = "default_context_tokens" if route == "default" else "luna_context_tokens"
    value = request.get(name)
    return value if _integer(value, positive=True) else None


def _context(route: str, request: Mapping, config: RoutingConfig) -> dict:
    limit = _limit(route, request, config)
    inputs = request.get("input_tokens", 0)
    overhead = request.get("overhead_tokens", 0)
    reserve = request.get("output_reserve_tokens", 0)
    total = inputs + overhead + reserve if all(_integer(v) for v in (inputs, overhead, reserve)) else 0
    if total > _MAX_JSON_INT:
        limit = None
    return {
        "input_tokens": inputs if _integer(inputs) else 0,
        "overhead_tokens": overhead if _integer(overhead) else 0,
        "output_reserve_tokens": reserve if _integer(reserve) else 0,
        "total_tokens": total if total <= _MAX_JSON_INT else 0,
        "limit_tokens": limit,
    }


def _reason(
    route: str,
    request: Mapping,
    packet: Mapping,
    state: Mapping,
    config: RoutingConfig,
    *,
    now: float,
) -> tuple[str, str | None, dict]:
    context = _context(route, request, config)
    role = request.get("role")
    if not _packet_ok(packet):
        return "packet_incomplete", None, context
    if state["failed_loops"] >= 3:
        return "failed_loop_limit", "Request independent re-decomposition before continuing.", context
    if state["stage"] not in _KNOWN_STAGES or _STAGE_ROLES.get(state["stage"]) != role:
        return "stage_gate", None, context

    ladder = _LADDERS[role]
    requested = request.get("requested_route", "auto")
    if route not in ladder:
        return "role_restriction", None, context
    if requested != "auto" and requested != route:
        return "restriction", None, context
    if request["local_only"] and route not in ("fast", "deep"):
        return "local_only", None, context

    # An unfinished role reservation remains held after lease expiry.
    if any(r["role"] == role and r["finished"] is None for r in state["reservations"]):
        return "active_reservation", None, context
    if any(
        r["role"] == role
        and r.get("route") == route
        and r.get("finished") is not None
        and r.get("outcome") in ("access_failure", "availability_failure")
        for r in state["reservations"]
    ):
        return "route_unavailable", None, context
    if route in ("fast", "deep") and any(
        r["finished"] is None and r["needs_gpu"] for r in state["reservations"]
    ):
        return "gpu_owned", None, context

    family = _FAMILY[route]
    outage = state["outages"].get(family)
    if outage is not None and now < outage["until"]:
        return "provider_outage", None, context

    counts = state["attempts"].get(role, {})
    limits = {"qwen": 3, "default": 2, "luna": 2}
    if counts.get(family, 0) >= limits[family]:
        return "attempt_budget_exhausted", None, context

    def advanced(previous_family: str) -> bool:
        if counts.get(previous_family, 0) >= limits[previous_family]:
            return True
        old_outage = state["outages"].get(previous_family)
        if old_outage is not None and now < old_outage["until"]:
            return True
        return any(
            r["role"] == role
            and _FAMILY.get(r.get("route")) == previous_family
            and r.get("finished") is not None
            and r.get("outcome") in ("access_failure", "availability_failure")
            for r in state["reservations"]
        )

    if route == "default" and role != "adjudication" and not advanced("qwen"):
        return "fallback_not_ready", None, context
    if route == "luna":
        if role != "adjudication" and not advanced("qwen"):
            return "fallback_not_ready", None, context
        if not advanced("default"):
            return "fallback_not_ready", None, context

    limit = context["limit_tokens"]
    total = context["total_tokens"]
    if limit is None:
        return "context_limit_invalid", None, context
    if total > limit:
        return "context_overflow", "Reduce the context or re-plan this slice for a smaller request.", context
    return "eligible", None, context


def eligible_routes(request: dict, packet: dict, state: dict, config: RoutingConfig, *, now: float) -> tuple[str, ...]:
    """Return the eligible routes in the role's fixed fallback order."""
    _top_level(request, packet, state, config, now)
    _validate_state(state)
    _validate_request(request)
    role = request.get("role")
    if not isinstance(role, str) or role not in _LADDERS:
        return ()
    requested = request.get("requested_route", "auto")
    candidates = (requested,) if requested != "auto" else _LADDERS[role]
    return tuple(
        route for route in candidates
        if _reason(route, request, packet, state, config, now=now)[0] == "eligible"
    )


def check_launch(route: str, request: dict, packet: dict, state: dict, config: RoutingConfig, *, now: float) -> dict:
    """Explain whether one route may be reserved, without performing a launch."""
    _top_level(request, packet, state, config, now)
    _validate_state(state)
    _validate_request(request)
    if not isinstance(route, str) or route not in _FAMILY:
        raise ValueError("route must be fast, deep, default, or luna")
    reason, hint, context = _reason(route, request, packet, state, config, now=now)
    return {
        "eligible": reason == "eligible",
        "route": route,
        "reason": reason,
        "hint": hint,
        "needs_gpu": route in ("fast", "deep"),
        "context": {**context, "total_tokens": context["total_tokens"]},
    }
