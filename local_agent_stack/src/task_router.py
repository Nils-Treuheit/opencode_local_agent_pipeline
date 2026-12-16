#!/usr/bin/env python3
"""Deterministic implementation-slice router.

The orchestrator decides *what* to build; this module only decides *which local
model* builds it.  It is pure: no network, no GPU probes, no clock, so the
classification is reproducible and cheap to unit test.

Two local tiers, both benchmark-validated:

* ``fast`` - local UD-Q4_K_XL Qwen3.8 on Ollama (MTP4, 128k, Q8_0 KV,
  thinking off). It preserves the fast 96k profile's speed with more context.
* ``deep`` - OpenCode's Ollama UD variants: MTP4 at 96k/128k and MTP2 at
  256k. Context size selects the smallest fitting model; reasoning markers
  select the requested level or the closest supported level for that profile.

``default`` is the escape hatch: no local model is pinned and OpenCode's own
configured default runs instead.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
from typing import Iterable, Sequence


TIERS: tuple[str, ...] = ("fast", "deep", "default")

DEFAULT_FAST_MODEL = "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k"
DEFAULT_DEEP_MODEL = "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-96k-medium"

_ROUTE_DIRECTIVE = re.compile(
    r"\[\s*route\s*[:=]\s*(fast|deep|default)\s*\]", re.IGNORECASE
)
_PATH_LIKE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+|[\w-]+\.[A-Za-z0-9]{1,6})"
)
_WORD = re.compile(r"[a-z0-9_+.-]+")
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}

DEFAULT_COMPLEXITY_MARKERS: tuple[str, ...] = (
    "refactor",
    "architecture",
    "design",
    "trade-off",
    "tradeoff",
    "root cause",
    "deadlock",
    "race condition",
    "concurrency",
    "async",
    "lifecycle",
    "migration",
    "migrate",
    "schema",
    "protocol",
    "performance",
    "optimize",
    "profil",
    "security",
    "vulnerab",
    "backward compat",
    "cross-runtime",
    "end-to-end",
    "end to end",
    "why does",
    "explain",
    "investigate",
    "diagnose",
    "dead code",
    "audit",
)

DEFAULT_DEEP_ONLY_MARKERS: tuple[str, ...] = (
    "think step by step",
    "step by step",
    "reason carefully",
    "think hard",
    "deeply",
    "prove",
    "formal reasoning",
)


@dataclass(frozen=True)
class TierSpec:
    """One local serving tier."""

    name: str
    model: str
    context_tokens: int
    max_estimated_tokens: int
    timeout_seconds: float
    thinking: bool
    base_url: str | None = None
    ollama_host: str | None = None
    profiles: tuple["DeepProfile", ...] = ()


@dataclass(frozen=True)
class DeepProfile:
    max_estimated_tokens: int
    context_tokens: int
    models: tuple[tuple[str, str], ...]
    vision_models: tuple[tuple[str, str], ...] = ()

    def model_for(self, reasoning: str) -> str | None:
        return dict(self.models).get(reasoning)

    def vision_model_for(self, reasoning: str) -> str | None:
        return dict(self.vision_models).get(reasoning)


@dataclass(frozen=True)
class RoutingConfig:
    """Everything the router needs, resolved once per run."""

    fast: TierSpec
    deep: TierSpec
    chars_per_token: float = 3.6
    max_files_fast: int = 3
    hysteresis: int = 2
    affinity_window_seconds: float = 900.0
    fast_margin_tokens: int = 6000
    complexity_markers: tuple[str, ...] = DEFAULT_COMPLEXITY_MARKERS
    deep_only_markers: tuple[str, ...] = DEFAULT_DEEP_ONLY_MARKERS

    def tier(self, name: str) -> TierSpec:
        if name == "fast":
            return self.fast
        if name == "deep":
            return self.deep
        raise KeyError(name)


@dataclass(frozen=True)
class Signals:
    """Evidence behind a classification, kept for the decision record."""

    estimated_tokens: int
    files: tuple[str, ...]
    complexity_hits: tuple[str, ...]
    deep_hits: tuple[str, ...]
    image_count: int = 0
    explicit: str | None = None
    score: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "estimated_tokens": self.estimated_tokens,
            "files": list(self.files),
            "complexity_hits": list(self.complexity_hits),
            "deep_hits": list(self.deep_hits),
            "image_count": self.image_count,
            "explicit": self.explicit,
            "score": self.score,
        }


@dataclass(frozen=True)
class TierDecision:
    """Router output: a tier plus why."""

    tier: str
    reason: str
    signals: Signals
    marginal: bool = False
    model: str | None = None


def default_config() -> RoutingConfig:
    """Config used when ``config/routing.json`` is missing or unreadable."""
    return RoutingConfig(
        fast=TierSpec(
            name="fast",
            model=DEFAULT_FAST_MODEL,
            context_tokens=131072,
            max_estimated_tokens=48000,
            timeout_seconds=1800.0,
            thinking=False,
            base_url=None,
        ),
        deep=TierSpec(
            name="deep",
            model=DEFAULT_DEEP_MODEL,
            context_tokens=262144,
            max_estimated_tokens=240000,
            timeout_seconds=2700.0,
            thinking=True,
            ollama_host="127.0.0.1:20261",
            profiles=(
                DeepProfile(90000, 98304, (
                    ("low", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-96k-low"),
                    ("medium", DEFAULT_DEEP_MODEL),
                ), vision_models=(
                    ("low", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-96k-low"),
                    ("medium", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-96k-medium"),
                )),
                DeepProfile(120000, 131072, (
                    ("low", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-low"),
                    ("medium", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-medium"),
                    ("xhigh", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-xhigh"),
                ), vision_models=(
                    ("low", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-low"),
                    ("medium", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-medium"),
                    ("xhigh", "ollama/qwen3.8:27b-mtp4-ud_q4_K_XL-128k-xhigh"),
                )),
                DeepProfile(240000, 262144, (
                    ("low", "ollama/qwen3.8:27b-mtp2-ud_q4_K_XL-256k-low"),
                    ("medium", "ollama/qwen3.8:27b-mtp2-ud_q4_K_XL-256k-medium"),
                    ("high", "ollama/qwen3.8:27b-mtp2-ud_q4_K_XL-256k-high"),
                )),
            ),
        ),
    )


def _tier_from_json(name: str, payload: dict) -> TierSpec:
    fallback = default_config().tier(name)
    profiles = []
    if name == "deep":
        for row in payload.get("profiles", ()):
            models = row.get("models", {})
            profiles.append(DeepProfile(
                int(row["max_estimated_tokens"]),
                int(row["context_tokens"]),
                tuple((str(level), str(model)) for level, model in models.items()),
                tuple(
                    (str(level), str(model))
                    for level, model in row.get("vision_models", {}).items()
                ),
            ))
    return TierSpec(
        name=name,
        model=str(payload.get("model", fallback.model)),
        context_tokens=int(payload.get("context_tokens", fallback.context_tokens)),
        max_estimated_tokens=int(
            payload.get("max_estimated_tokens", fallback.max_estimated_tokens)
        ),
        timeout_seconds=float(
            payload.get("timeout_seconds", fallback.timeout_seconds)
        ),
        thinking=bool(payload.get("thinking", fallback.thinking)),
        base_url=payload.get("base_url", fallback.base_url),
        ollama_host=payload.get("ollama_host", fallback.ollama_host),
        profiles=tuple(profiles) or fallback.profiles,
    )


def _positive(value: str | None, fallback: float) -> float:
    if value is None:
        return fallback
    try:
        parsed = float(value)
    except ValueError:
        return fallback
    return parsed if parsed > 0 else fallback


def load_config(path: Path | None = None) -> RoutingConfig:
    """Load ``config/routing.json``, then apply environment overrides."""
    if path is None:
        path = Path(__file__).resolve().parents[1] / "config" / "routing.json"
    data: dict = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    tiers = data.get("tiers") or {}
    classification = data.get("classification") or {}
    base = default_config()

    fast = _tier_from_json("fast", tiers.get("fast") or {})
    deep = _tier_from_json("deep", tiers.get("deep") or {})

    fast = TierSpec(**{**fast.__dict__, "model": os.getenv("OPENCODE_FAST_MODEL", fast.model)})
    deep = TierSpec(**{**deep.__dict__, "model": os.getenv("OPENCODE_DEEP_MODEL", deep.model)})

    return RoutingConfig(
        fast=fast,
        deep=deep,
        chars_per_token=_positive(
            os.getenv("OPENCODE_ROUTER_CHARS_PER_TOKEN"),
            float(classification.get("chars_per_token", base.chars_per_token)),
        ),
        max_files_fast=int(
            classification.get("max_files_fast", base.max_files_fast)
        ),
        hysteresis=int(classification.get("hysteresis", base.hysteresis)),
        affinity_window_seconds=_positive(
            os.getenv("OPENCODE_ROUTER_AFFINITY_SECONDS"),
            float(
                classification.get(
                    "affinity_window_seconds", base.affinity_window_seconds
                )
            ),
        ),
        fast_margin_tokens=int(
            classification.get("fast_margin_tokens", base.fast_margin_tokens)
        ),
        complexity_markers=tuple(
            str(marker).lower()
            for marker in classification.get(
                "complexity_markers", base.complexity_markers
            )
        ),
        deep_only_markers=tuple(
            str(marker).lower()
            for marker in classification.get(
                "deep_only_markers", base.deep_only_markers
            )
        ),
    )


def estimate_tokens(text: str, chars_per_token: float = 3.6) -> int:
    """Rough prompt-size estimate, deliberately pessimistic."""
    if not text:
        return 0
    return int(len(text) / max(chars_per_token, 1.0)) + 1


def mentioned_files(prompt: str) -> tuple[str, ...]:
    """File-ish tokens named by the task, deduplicated in first-seen order."""
    seen: list[str] = []
    for match in _PATH_LIKE.finditer(prompt or ""):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return tuple(seen)


def _matched(prompt: str, markers: Iterable[str]) -> tuple[str, ...]:
    lowered = (prompt or "").lower()
    return tuple(marker for marker in markers if marker in lowered)


def explicit_route(prompt: str) -> str | None:
    """Honour an inline ``[route:fast]`` / ``[route:deep]`` directive."""
    match = _ROUTE_DIRECTIVE.search(prompt or "")
    return match.group(1).lower() if match else None


def collect_signals(
    prompt: str,
    *,
    config: RoutingConfig,
    attachments: Sequence[Path] = (),
) -> Signals:
    """Reduce a task description to the evidence the rules act on."""
    text = prompt or ""
    image_count = 0
    for attachment in attachments:
        path = Path(attachment)
        if path.suffix.lower() in _IMAGE_SUFFIXES:
            image_count += 1
            text += "\n" + path.name
            continue
        try:
            text += "\n" + path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    files = mentioned_files(text)
    return Signals(
        estimated_tokens=estimate_tokens(text, config.chars_per_token),
        files=files,
        complexity_hits=_matched(text, config.complexity_markers),
        deep_hits=_matched(text, config.deep_only_markers),
        image_count=image_count,
        explicit=explicit_route(prompt or ""),
    )


def complexity_score(
    signals: Signals, config: RoutingConfig
) -> int:
    """Additive evidence that a slice deserves the deep tier.

    Each signal is weighted so that one hard signal (context over budget, wide
    scope) outweighs a single soft marker, which keeps ordinary mechanical work
    on the fast tier.
    """
    score = 0
    if signals.estimated_tokens > config.fast.max_estimated_tokens:
        score += 2
    elif (
        signals.estimated_tokens
        > config.fast.max_estimated_tokens - config.fast_margin_tokens
    ):
        score += 1
    file_count = len(signals.files)
    if file_count > config.max_files_fast:
        score += 2
    elif file_count == config.max_files_fast:
        score += 1
    score += len(signals.complexity_hits)
    return score


def _deep_model_for(signals: Signals, config: RoutingConfig) -> str | None:
    level = "xhigh" if signals.deep_hits else (
        "medium" if signals.complexity_hits else "low"
    )
    profiles = config.deep.profiles or (DeepProfile(
        config.deep.max_estimated_tokens, config.deep.context_tokens,
        (("low", config.deep.model), ("medium", config.deep.model)),
    ),)
    for profile in profiles:
        if signals.estimated_tokens > profile.max_estimated_tokens:
            continue
        model = profile.vision_model_for(level) if signals.image_count else profile.model_for(level)
        if model is not None:
            return model
    fallbacks = ("high", "medium") if level == "xhigh" else ("medium",)
    for fallback in fallbacks:
        for profile in profiles:
            if signals.estimated_tokens <= profile.max_estimated_tokens:
                model = profile.vision_model_for(fallback) if signals.image_count else profile.model_for(fallback)
                if model is not None:
                    return model
    return None


def classify(
    prompt: str,
    *,
    config: RoutingConfig | None = None,
    attachments: Sequence[Path] = (),
    explicit: str | None = None,
    last_tier: str | None = None,
    last_tier_age_seconds: float | None = None,
) -> TierDecision:
    """Pick ``fast``, ``deep``, or ``default`` for one implementation slice.

    ``default`` is only returned for an explicit request; ordinary ambiguity
    resolves to ``fast`` because UD MTP4 is the validated speed leader.
    Near-threshold slices keep the previous tier while it is still warm, so a
    run of related slices does not thrash the two mutually exclusive engines.
    """
    cfg = config or load_config()
    signals = collect_signals(prompt, config=cfg, attachments=attachments)
    forced = (explicit or signals.explicit or "").strip().lower() or None
    if forced is not None and forced not in TIERS:
        raise ValueError(f"unknown route: {forced}")
    if forced is not None:
        model = _deep_model_for(signals, cfg) if forced == "deep" else None
        if forced == "deep" and (
            signals.estimated_tokens > cfg.deep.max_estimated_tokens or model is None
        ):
            return TierDecision(
                "default", "no installed local model fits the requested context/reasoning", signals
            )
        return TierDecision(forced, f"route forced to {forced}", signals, model=model)

    if signals.estimated_tokens > cfg.deep.max_estimated_tokens:
        return TierDecision(
            "default",
            f"estimated {signals.estimated_tokens} tokens exceeds the largest "
            f"local context budget {cfg.deep.max_estimated_tokens}",
            signals,
        )

    def deep_decision(reason: str) -> TierDecision:
        model = _deep_model_for(signals, cfg)
        if model is not None:
            return TierDecision("deep", reason, signals, model=model)
        return TierDecision("default", "no installed local model fits the requested context/reasoning", signals)

    if signals.image_count:
        return deep_decision("image input requires the Ollama VLM profile")

    if signals.deep_hits:
        return deep_decision(f"explicit reasoning requested ({signals.deep_hits[0]})")

    if signals.estimated_tokens > cfg.fast.max_estimated_tokens:
        return deep_decision(
            f"estimated {signals.estimated_tokens} tokens exceeds the fast "
            f"budget {cfg.fast.max_estimated_tokens}"
        )

    score = complexity_score(signals, cfg)
    signals = replace(signals, score=score)
    threshold = max(1, cfg.hysteresis)
    warm = (
        last_tier in {"fast", "deep"}
        and last_tier_age_seconds is not None
        and 0.0 <= last_tier_age_seconds <= cfg.affinity_window_seconds
    )

    if score >= threshold and warm and last_tier == "fast" and score < threshold + 2:
        return TierDecision(
            "fast",
            f"affinity keeps the fast tier (score {score} within the "
            f"{cfg.affinity_window_seconds:.0f}s hysteresis window)",
            signals,
            marginal=True,
        )
    if score < threshold and warm and last_tier == "deep" and score >= threshold - 1:
        return deep_decision(
            f"affinity keeps the deep tier for a continuing slice (score "
            f"{score} within the {cfg.affinity_window_seconds:.0f}s "
            "hysteresis window)"
        )

    if score >= threshold:
        drivers: list[str] = []
        if signals.estimated_tokens > cfg.fast.max_estimated_tokens:
            drivers.append(
                f"estimated {signals.estimated_tokens} tokens exceeds the fast "
                f"budget {cfg.fast.max_estimated_tokens}"
            )
        if len(signals.files) > cfg.max_files_fast:
            drivers.append(
                f"{len(signals.files)} files named exceeds the fast scope of "
                f"{cfg.max_files_fast}"
            )
        if signals.complexity_hits:
            drivers.append(
                f"complexity markers: {', '.join(signals.complexity_hits[:3])}"
            )
        return deep_decision(f"score {score} >= {threshold}: " + "; ".join(drivers))
    return TierDecision(
        "fast",
        f"bounded slice: ~{signals.estimated_tokens} tokens, "
        f"{len(signals.files)} file(s), score {score} < {threshold}",
        signals,
    )
