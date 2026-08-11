#!/usr/bin/env python3
"""Deterministic, offline four-strategy cache/compaction economics model.

This file deliberately has no provider client.  It reads the provider-reported
V6 evidence copied from the cache-economics-v6 commit, combines it with dated
official pricing/capability claims, and writes a small JSON matrix, Markdown
report, and SVG chart.
"""

from __future__ import annotations

import argparse
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "benchmarks/agentic/results/cache-expiry-economics-adaptive-addendum-v6-20260810/adaptive-addendum-evidence.json"
OUT_DIR = ROOT / "benchmarks/agentic/results/cache-strategy-model-20260810"
LONG_CONTEXT_MEASUREMENT = ROOT / "benchmarks/agentic/results/cache-strategy-long-context-dataset-20260810/measurement.json"
SOL_LONG_CONTEXT_MEASUREMENT = ROOT / "benchmarks/agentic/results/cache-strategy-long-context-dataset-sol-20260810/measurement.json"
DATE = "2026-08-11"

WINDOWS = (30_000, 100_000, 200_000, 500_000, 1_000_000)
TOTAL_LIFECYCLES = (1_000_000, 10_000_000)
IDLE_SECONDS = (60, 300, 900, 1_800, 3_600, 21_600, 86_400)
TTL_SECONDS = (300, 1_800, 3_600)
HIT_PROBABILITIES = (0.0, 0.25, 0.5, 0.75, 1.0)
READ_FRACTIONS = (0.5, 1.0)
WRITE_ON_MISS_PROBABILITIES = (0.0, 1.0)
RESUMPTIONS = (1, 2, 5, 10, 20)
GROWTH_TOKENS = (0, 5_000, 20_000)
KEEPALIVE_INPUT_FACTORS = (0.25, 0.5, 1.0)
KEEPALIVE_OUTPUT_TOKENS = (0, 256, 1_024)
COMPACTION_OUTPUT_TOKENS = (256, 543, 1_024, 4_096)
SUMMARY_FRACTIONS = (0.1, 0.25, 0.5, 0.75, 0.8885)
COMPACTION_INPUT_FACTORS = (0.5, 1.0, 1.5)

CHECKPOINT_INPUT = 34_884
CHECKPOINT_OUTPUT = 543
BASELINE_RESUME_INPUT = 34_513
ADAPTIVE_RESUME_INPUT = 30_666
MEASURED_REDUCTION = Decimal(3_847) / Decimal(BASELINE_RESUME_INPUT)
DEFAULT_SUMMARY_FRACTION = Decimal(ADAPTIVE_RESUME_INPUT) / Decimal(BASELINE_RESUME_INPUT)
MEASURED_PARTIAL_READ = Decimal(23_296) / Decimal(CHECKPOINT_INPUT)
MODEL_WINDOWS = tuple(sorted(set(WINDOWS + (CHECKPOINT_INPUT,))))

OPENAI_PRICING = "https://developers.openai.com/api/docs/pricing"
OPENAI_MODELS = "https://developers.openai.com/api/docs/models/all"
OPENAI_CACHE = "https://developers.openai.com/api/docs/guides/prompt-caching"
OPENAI_COMPACTION = "https://developers.openai.com/api/docs/guides/compaction"
OPENAI_COMPACTION_API = "https://developers.openai.com/api/reference/resources/responses/methods/compact"
OPENAI_TOKEN_COUNT = "https://developers.openai.com/api/docs/guides/token-counting"
ANTHROPIC_PRICING = "https://platform.claude.com/docs/en/about-claude/pricing"
ANTHROPIC_MODELS = "https://platform.claude.com/docs/en/about-claude/models/overview"
ANTHROPIC_CACHE = "https://platform.claude.com/docs/en/build-with-claude/prompt-caching"
ANTHROPIC_COMPACTION = "https://platform.claude.com/docs/en/build-with-claude/compaction"

STRATEGIES = (
    "do_nothing",
    "keep_original_cache_alive",
    "compact_before_expiry",
    "compact_then_keep_smaller_alive",
)

MEASURED_COMPACTED_REPLAY_SOURCE = "measured_v6_full_resumed_request"
MEASURED_LONGMEMEVAL_REPLAY_SOURCE = "measured_longmemeval_live_full_resumed_request"


def _d(value: int | float | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _micro(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _usd(micros: int | None) -> float | None:
    return None if micros is None else float((Decimal(micros) / Decimal(1_000_000)).quantize(Decimal("0.000001")))


def _rates(input_rate: float | None, read_rate: float | None, write_rate: float | None, output_rate: float | None, *, write_5m: float | None = None, write_1h: float | None = None) -> dict[str, float | None]:
    return {
        "input": input_rate,
        "cache_read": read_rate,
        "cache_write": write_rate,
        "cache_write_5m": write_5m,
        "cache_write_1h": write_1h,
        "output": output_rate,
    }


def _openai(name: str, rates: dict[str, float | None], *, context: int, max_input: int, max_output: int = 128_000, long_rates: dict[str, float | None] | None = None, compaction: bool = False, compaction_status: str = "unsupported", inventory_status: str = "current", inventory_reason: str | None = None) -> dict[str, Any]:
    return {
        "provider": "openai",
        "name": name,
        "rates": rates,
        "long_rates": long_rates,
        "context_tokens": context,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "compaction_support": compaction,
        "compaction_status": compaction_status,
        "ttl_guarantee_seconds": 1_800 if name.startswith("gpt-5.6") else 300,
        "cache_read_refresh_supported": False,
        "cache_read_refresh_status": "not_documented_officially",
        "inventory_status": inventory_status,
        "inventory_reason": inventory_reason,
        "official_model_url": f"https://developers.openai.com/api/docs/models/{name}",
        "source_urls": [OPENAI_PRICING, OPENAI_MODELS, OPENAI_CACHE, OPENAI_COMPACTION, OPENAI_COMPACTION_API],
    }


def _anthropic(name: str, base: float | None, output: float | None, *, compaction: bool = True, inventory_status: str = "current", inventory_reason: str | None = None) -> dict[str, Any]:
    if base is None or output is None:
        rates = _rates(None, None, None, None, write_5m=None, write_1h=None)
    else:
        rates = _rates(base, base * 0.1, None, output, write_5m=base * 1.25, write_1h=base * 2)
    return {
        "provider": "anthropic",
        "name": name,
        "rates": rates,
        "long_rates": None,
        "context_tokens": 1_000_000,
        "max_input_tokens": 999_457,
        "max_output_tokens": 128_000,
        "compaction_support": compaction,
        "compaction_status": "official_beta" if compaction else "unsupported",
        "ttl_guarantee_seconds": 300,
        "cache_read_refresh_supported": True,
        "cache_read_refresh_status": "official_prompt_caching_read_refresh",
        "inventory_status": inventory_status,
        "inventory_reason": inventory_reason,
        "official_model_url": f"https://platform.claude.com/docs/en/about-claude/models/overview",
        "source_urls": [ANTHROPIC_PRICING, ANTHROPIC_MODELS, ANTHROPIC_CACHE, ANTHROPIC_COMPACTION],
    }


def catalog() -> list[dict[str, Any]]:
    def pre(input_rate: float, read_rate: float, output_rate: float, **kwargs: Any) -> dict[str, float | None]:
        return _rates(input_rate, read_rate, input_rate, output_rate, **kwargs)

    models = [
        _openai("gpt-5.6-sol", _rates(5, .5, 6.25, 30), context=1_050_000, max_input=1_050_000, long_rates=_rates(10, 1, 12.5, 45), compaction=True, compaction_status="official_family_modeled"),
        _openai("gpt-5.6-terra", _rates(2, .2, 2.5, 12), context=1_050_000, max_input=1_050_000, long_rates=_rates(4, .4, 5, 18), compaction=True, compaction_status="v6_measured_native"),
        _openai("gpt-5.6-luna", _rates(.2, .02, .25, 1.2), context=1_050_000, max_input=1_050_000, long_rates=_rates(.4, .04, .5, 1.8), compaction=True, compaction_status="official_family_modeled"),
        _openai("gpt-5.5", pre(5, .5, 30), context=1_050_000, max_input=922_000, long_rates=pre(10, 1, 45), compaction=False),
        _openai("gpt-5.5-pro", _rates(30, None, None, 180), context=1_050_000, max_input=922_000, compaction=False, inventory_status="current_hold", inventory_reason="official model page says GPT-5.5 Pro has no cached-input discount; cache-priced strategy cells are HOLD"),
        _openai("gpt-5.4", pre(2.5, .25, 15), context=1_050_000, max_input=922_000, long_rates=pre(5, .5, 22.5), compaction=False),
        _openai("gpt-5.4-pro", _rates(30, None, None, 180), context=1_050_000, max_input=922_000, compaction=False, inventory_status="current_hold", inventory_reason="official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD"),
        _openai("gpt-5.4-mini", pre(.75, .075, 4.5), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5.4-nano", pre(.2, .02, 1.25), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5.3-codex", pre(1.75, .175, 14), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5.2", pre(1.75, .175, 14), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5.2-pro", _rates(21, None, None, 168), context=400_000, max_input=272_000, compaction=False, inventory_status="current_hold", inventory_reason="official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD"),
        _openai("gpt-5.1", pre(1.25, .125, 10), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5", pre(1.25, .125, 10), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5-mini", pre(.25, .025, 2), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5-nano", pre(.05, .005, .4), context=400_000, max_input=272_000, compaction=False),
        _openai("gpt-5-pro", _rates(15, None, None, 120), context=400_000, max_input=272_000, compaction=False, inventory_status="current_hold", inventory_reason="official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD"),
        _openai("gpt-4.1", pre(2, .5, 8), context=1_047_576, max_input=1_014_808, max_output=32_768, compaction=False),
        _openai("gpt-4.1-mini", pre(.4, .1, 1.6), context=1_047_576, max_input=1_014_808, max_output=32_768, compaction=False),
        _openai("gpt-4o-mini", pre(.15, .075, .6), context=128_000, max_input=111_616, max_output=16_384, compaction=False),
        _openai("gpt-5.6-cyber", _rates(12.5, None, None, 75), context=400_000, max_input=272_000, compaction=False, inventory_status="current_hold", inventory_reason="official catalog lists GPT-5.6 Cyber; cache price is not separately documented on the model page"),
        _anthropic("claude-fable-5", 10, 50),
        _anthropic("claude-mythos-5", 10, 50, inventory_status="current_hold", inventory_reason="official model overview says Mythos 5 is limited/invitation-only; no self-serve access"),
        _anthropic("claude-mythos-preview", None, None, inventory_status="current_hold", inventory_reason="official model overview says Mythos Preview is invitation-only; no self-serve cache-priced economics"),
        _anthropic("claude-opus-5", 5, 25),
        _anthropic("claude-opus-4.8", 5, 25),
        _anthropic("claude-opus-4.7", 5, 25),
        _anthropic("claude-opus-4.6", 5, 25),
        _anthropic("claude-opus-4.5", 5, 25, compaction=False, inventory_reason="official compaction guide lists Opus 4.6+; Opus 4.5 compaction is HOLD"),
        _anthropic("claude-sonnet-5", 2, 10),
        _anthropic("claude-sonnet-4.6", 3, 15),
        _anthropic("claude-sonnet-4.5", 3, 15, compaction=False, inventory_reason="official compaction guide lists Sonnet 4.6+; Sonnet 4.5 compaction is HOLD"),
        _anthropic("claude-haiku-4.5", 1, 5, compaction=False),
    ]
    for model in models:
        model["economics_status"] = "calculable" if all(model["rates"].get(k) is not None for k in ("input", "cache_read", "output")) else "price_hold"
    return models


CATALOG = catalog()

RETIRED_OR_DEPRECATED_INVENTORY = [
    {"provider": "openai", "model": name, "reason": "official all-models catalog labels this model deprecated"}
    for name in (
        "gpt-5.1-codex",
        "gpt-5.1-codex-max",
        "gpt-5.1-codex-mini",
        "gpt-5-codex",
        "gpt-5.2-codex",
        "codex-mini-latest",
        "gpt-4.1-nano",
        "gpt-4o",
    )
] + [
    {"provider": "anthropic", "model": "claude-opus-4.1", "reason": "official pricing marks Opus 4.1 retired on Claude API (Bedrock/Google Cloud exception)"},
    {"provider": "anthropic", "model": "claude-sonnet-4", "reason": "official pricing marks Sonnet 4 retired except partner-cloud exceptions"},
]


def load_v6(path: Path = EVIDENCE) -> dict[str, int | float]:
    raw = json.loads(path.read_text())
    checkpoint = raw["adaptive"]["checkpoint_event"]
    resume = raw["adaptive"]["post_idle_resume"]
    baseline = raw["baseline"]["baseline_post_idle_miss"]
    facts = {
        "schema_version": raw["schema_version"],
        "checkpoint_input": checkpoint["input_tokens"],
        "checkpoint_output": checkpoint["output_tokens"],
        "checkpoint_cached": checkpoint["cached_tokens"],
        "checkpoint_cache_read": checkpoint["cache_read_tokens"],
        "checkpoint_cache_write": checkpoint["cache_write_tokens"],
        "checkpoint_cost_nano": checkpoint["checkpoint_cost_nano_usd"],
        "baseline_resume_input": baseline["input_tokens"],
        "adaptive_resume_input": resume["input_tokens"],
        "avoided_input": raw["adaptive"]["avoided_post_idle_uncached_input_tokens"],
        "avoided_cost_nano": raw["adaptive"]["avoided_post_idle_uncached_cost_nano_usd"],
        "measured_break_even": raw["adaptive"]["break_even_resumes"],
    }
    expected = {
        "schema_version": 1,
        "checkpoint_input": CHECKPOINT_INPUT,
        "checkpoint_output": CHECKPOINT_OUTPUT,
        "checkpoint_cached": 0,
        "checkpoint_cache_read": 0,
        "checkpoint_cache_write": 0,
        "checkpoint_cost_nano": 76_284_000,
        "baseline_resume_input": BASELINE_RESUME_INPUT,
        "adaptive_resume_input": ADAPTIVE_RESUME_INPUT,
        "avoided_input": 3_847,
        "avoided_cost_nano": 7_694_000,
        "measured_break_even": 10,
    }
    if facts != expected:
        raise ValueError(f"V6 evidence mismatch: {facts!r}")
    return facts


def load_long_context(path: Path = LONG_CONTEXT_MEASUREMENT) -> dict[str, Any]:
    measurement = json.loads(path.read_text())
    if measurement["source"]["dataset_commit"] != "98d7416c24c778c2fee6e6f3006e7a073259d48f":
        raise ValueError("LongMemEval source commit mismatch")
    if measurement.get("schema_version") != 2 or measurement.get("status") != "COMPLETE":
        raise ValueError("LongMemEval live measurement is incomplete")
    if measurement["record"].get("canonical_record_sha256") != "04996ab40b4dc3ebd13e72f0e793d37486eb5ee2adf9173543fe5a824820f6af":
        raise ValueError("LongMemEval record mismatch")
    checkpoints = measurement.get("checkpoints") or []
    if [row.get("session_boundary") for row in checkpoints] != [121, 241, 362, 482]:
        raise ValueError("LongMemEval native checkpoint boundaries mismatch")
    if any(row.get("provider_status") != "MEASURED_OPENAI_LIVE" for row in checkpoints):
        raise ValueError("LongMemEval provider telemetry is incomplete")
    return measurement


@lru_cache(maxsize=2)
def measured_long_context_pairs(model_name: str) -> frozenset[tuple[int, int, int]]:
    path = {
        "gpt-5.6-sol": SOL_LONG_CONTEXT_MEASUREMENT,
        "gpt-5.6-terra": LONG_CONTEXT_MEASUREMENT,
    }[model_name]
    return frozenset(
        (
            int(row["compact_usage"]["input_tokens"]),
            int(row["compact_usage"]["output_tokens"]),
            int(row["compacted_replay_input_tokens"]),
        )
        for row in load_long_context(path)["checkpoints"]
    )


def _rates_for(model: dict[str, Any], input_tokens: int) -> dict[str, float | None]:
    if model.get("long_rates") is not None and input_tokens > 272_000:
        return model["long_rates"]
    return model["rates"]


def request_fits(model: dict[str, Any], input_tokens: int, output_tokens: int) -> bool:
    return input_tokens >= 0 and output_tokens >= 0 and input_tokens <= model["max_input_tokens"] and input_tokens + output_tokens <= model["context_tokens"] and output_tokens <= model["max_output_tokens"]


def _write_rate(model: dict[str, Any], rates: dict[str, float | None], ttl_seconds: int) -> float | None:
    if model["provider"] == "anthropic":
        return rates.get("cache_write_1h" if ttl_seconds >= 3_600 else "cache_write_5m")
    return rates.get("cache_write")


def token_cost(model: dict[str, Any], input_tokens: int, output_tokens: int = 0, *, cache_read_tokens: int = 0, cache_write_tokens: int = 0, ttl_seconds: int = 300) -> int | None:
    if not request_fits(model, input_tokens, output_tokens) or cache_read_tokens < 0 or cache_write_tokens < 0 or cache_read_tokens + cache_write_tokens > input_tokens:
        return None
    rates = _rates_for(model, input_tokens)
    write_rate = _write_rate(model, rates, ttl_seconds)
    if rates.get("input") is None or rates.get("output") is None or (cache_read_tokens and rates.get("cache_read") is None) or (cache_write_tokens and write_rate is None):
        return None
    total = (
        _d(input_tokens - cache_read_tokens - cache_write_tokens) * _d(rates["input"])
        + _d(cache_read_tokens) * _d(rates.get("cache_read") or 0)
        + _d(cache_write_tokens) * _d(write_rate or 0)
        + _d(output_tokens) * _d(rates["output"])
    )
    return _micro(total)


def compacted_replay_break_even_requirement(model: dict[str, Any], original_input: int, compaction_output: int, resumptions: int) -> dict[str, Any]:
    ordinary = token_cost(model, original_input)
    checkpoint = token_cost(model, original_input, compaction_output)
    if ordinary is None or checkpoint is None or resumptions <= 0:
        return {"resumptions": resumptions, "maximum_compacted_replay_input_tokens": None, "status": "HOLD"}
    budget = ordinary * resumptions - checkpoint
    if budget < 0:
        return {"resumptions": resumptions, "maximum_compacted_replay_input_tokens": None, "status": "NEVER_BREAKS_EVEN"}
    low, high, best = 0, min(original_input, model["max_input_tokens"]), 0
    while low <= high:
        middle = (low + high) // 2
        resume_cost = token_cost(model, middle)
        if resume_cost is not None and resume_cost * resumptions <= budget:
            best, low = middle, middle + 1
        else:
            high = middle - 1
    return {
        "resumptions": resumptions,
        "maximum_compacted_replay_input_tokens": best,
        "minimum_required_input_reduction_percent": round((1 - best / original_input) * 100, 6),
        "status": "MODELED_REQUIREMENT",
    }


def expected_cached_request(model: dict[str, Any], input_tokens: int, output_tokens: int, *, hit_probability: float, read_fraction: float, write_on_miss_probability: float, ttl_seconds: int) -> int | None:
    if not 0 <= hit_probability <= 1 or not 0 <= read_fraction <= 1 or not 0 <= write_on_miss_probability <= 1:
        return None
    read_tokens = int((_d(input_tokens) * _d(read_fraction)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    hit = token_cost(model, input_tokens, output_tokens, cache_read_tokens=read_tokens, ttl_seconds=ttl_seconds)
    miss = token_cost(model, input_tokens, output_tokens, cache_write_tokens=read_tokens, ttl_seconds=ttl_seconds)
    if hit is None or miss is None:
        return None
    expected = _d(hit) * _d(hit_probability) + _d(miss) * _d(1 - hit_probability) * _d(write_on_miss_probability) + _d(token_cost(model, input_tokens, output_tokens, ttl_seconds=ttl_seconds) or 0) * _d(1 - hit_probability) * _d(1 - write_on_miss_probability)
    return _micro(expected)


def _ceil_div(a: int, b: int) -> int:
    return (a + b - 1) // b


def _keepalive_count(idle_seconds: int, ttl_seconds: int, interval_seconds: int) -> int:
    if idle_seconds <= ttl_seconds:
        return 0
    return max(1, _ceil_div(idle_seconds, max(1, interval_seconds)) - 1)


def _result(cost: int | None, reason: str | None = None, *, selection_eligible: bool | None = None, evidence_status: str | None = None, **extra: Any) -> dict[str, Any]:
    value: dict[str, Any] = {"status": "OK" if cost is not None else "HOLD", "cost_micro_usd": cost, "cost_usd": _usd(cost)}
    if reason:
        value["reason"] = reason
    value["selection_eligible"] = cost is not None if selection_eligible is None else bool(selection_eligible and cost is not None)
    if evidence_status:
        value["evidence_status"] = evidence_status
    value.update(extra)
    return value


def compacted_replay_is_measured(model: dict[str, Any], cfg: dict[str, Any]) -> bool:
    v6 = (
        model["name"] == "gpt-5.6-terra"
        and int(cfg["context_tokens"]) == CHECKPOINT_INPUT
        and int(cfg.get("compaction_input_tokens", cfg["context_tokens"])) == CHECKPOINT_INPUT
        and int(cfg["compaction_output_tokens"]) == CHECKPOINT_OUTPUT
        and cfg.get("compacted_replay_input_tokens") == ADAPTIVE_RESUME_INPUT
        and cfg.get("compacted_replay_source") == MEASURED_COMPACTED_REPLAY_SOURCE
    )
    live = (
        model["name"] in {"gpt-5.6-sol", "gpt-5.6-terra"}
        and cfg.get("compacted_replay_source") == MEASURED_LONGMEMEVAL_REPLAY_SOURCE
        and (
            int(cfg.get("compaction_input_tokens", cfg["context_tokens"])),
            int(cfg["compaction_output_tokens"]),
            int(cfg.get("compacted_replay_input_tokens", -1)),
        )
        in measured_long_context_pairs(model["name"])
    )
    return v6 or live


def evaluate_strategy(model: dict[str, Any], cfg: dict[str, Any], strategy: str) -> dict[str, Any]:
    if model.get("inventory_status") != "current":
        return _result(None, model.get("inventory_reason") or "model is not currently available for self-serve economics")
    context = int(cfg["context_tokens"])
    compaction_input = int(cfg.get("compaction_input_tokens", context))
    output = int(cfg["resume_output_tokens"])
    resumes = int(cfg["resumptions"])
    growth = int(cfg["growth_tokens"])
    ttl = int(cfg["ttl_seconds"])
    p = float(cfg["cache_hit_probability"] if strategy != "do_nothing" else cfg.get("natural_cache_hit_probability", 0.0))
    read_fraction = float(cfg["read_fraction"])
    write_probability = float(cfg["write_on_miss_probability"])
    if strategy in {"compact_before_expiry", "compact_then_keep_smaller_alive"} and not model["compaction_support"]:
        return _result(None, f"compaction support is {model['compaction_status']}")
    if strategy in {"do_nothing", "keep_original_cache_alive", "compact_then_keep_smaller_alive"} and model["economics_status"] != "calculable":
        return _result(None, "official input/read/output price is unavailable")
    compacted_replay = cfg.get("compacted_replay_input_tokens")
    compacted_replay = int(compacted_replay) if compacted_replay is not None else int((_d(compaction_input) * _d(cfg["summary_fraction"])).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if strategy == "compact_then_keep_smaller_alive":
        keepalive_context = compacted_replay
    elif strategy == "keep_original_cache_alive":
        keepalive_context = context
    else:
        keepalive_context = 0
    compacts_now = strategy in {"compact_before_expiry", "compact_then_keep_smaller_alive"}
    compacts_on_resume = bool(model["compaction_support"] and resumes > 0 and strategy in {"do_nothing", "keep_original_cache_alive"})
    if compacts_now:
        compact_cost = expected_cached_request(
            model,
            compaction_input,
            int(cfg["compaction_output_tokens"]),
            hit_probability=p,
            read_fraction=read_fraction,
            write_on_miss_probability=write_probability,
            ttl_seconds=ttl,
        )
        compact_timing = "before_expiry"
    elif compacts_on_resume:
        compact_cost = (
            token_cost(model, compaction_input, int(cfg["compaction_output_tokens"]), ttl_seconds=ttl)
            if strategy == "do_nothing"
            else expected_cached_request(
                model,
                compaction_input,
                int(cfg["compaction_output_tokens"]),
                hit_probability=p,
                read_fraction=read_fraction,
                write_on_miss_probability=write_probability,
                ttl_seconds=ttl,
            )
        )
        compact_timing = "on_first_resume"
    else:
        compact_cost = 0
        compact_timing = "none"
    if compacts_now or compacts_on_resume:
        if compact_cost is None:
            return _result(None, "compaction input/output does not fit or price is unavailable")
    keepalive_input = int(cfg["keepalive_input_tokens"] if strategy == "keep_original_cache_alive" else min(cfg["keepalive_input_tokens"], keepalive_context or cfg["keepalive_input_tokens"]))
    interval = int(cfg["keepalive_interval_seconds"] or max(1, ttl // 2))
    keepalives = _keepalive_count(int(cfg["idle_seconds"]), ttl, interval) if strategy in {"keep_original_cache_alive", "compact_then_keep_smaller_alive"} else 0
    keepalive_cost: int | None = 0
    if keepalives:
        if keepalive_input <= 0:
            return _result(None, "keepalive input must be positive")
        one = expected_cached_request(model, keepalive_input, int(cfg["keepalive_output_tokens"]), hit_probability=p, read_fraction=min(read_fraction, 1.0), write_on_miss_probability=write_probability, ttl_seconds=ttl)
        if one is None:
            return _result(None, "keepalive pricing or request limit is unavailable")
        keepalive_cost = one * keepalives
    resume_cost = 0
    for index in range(resumes):
        if compacts_now or compacts_on_resume:
            input_tokens = compacted_replay + growth * index
        else:
            input_tokens = context + growth * index
        if strategy == "compact_then_keep_smaller_alive":
            one = expected_cached_request(model, input_tokens, output, hit_probability=p, read_fraction=read_fraction, write_on_miss_probability=write_probability, ttl_seconds=ttl)
        elif model["compaction_support"]:
            one = token_cost(model, input_tokens, output, ttl_seconds=ttl)
        else:
            one = expected_cached_request(model, input_tokens, output, hit_probability=p, read_fraction=read_fraction, write_on_miss_probability=write_probability, ttl_seconds=ttl)
        if one is None:
            return _result(None, "session growth exceeds the supported context/input ceiling")
        resume_cost += one
    total = compact_cost + (keepalive_cost or 0) + resume_cost
    refresh_hold = bool(keepalives and not model.get("cache_read_refresh_supported", False))
    replay_size_hold = bool((compacts_now or compacts_on_resume) and not compacted_replay_is_measured(model, cfg))
    compaction_hit_hold = bool(
        p > 0
        and strategy != "do_nothing"
        and (compacts_now or compacts_on_resume)
        and cfg.get("cache_hit_probability_source") != "provider_measured_compaction_hit"
    )
    refresh_reason = "cache-read refresh/retention beyond the documented minimum is not guaranteed for this provider; modeled keepalive cost is sensitivity-only"
    replay_reason = "compacted replay input size is unmeasured at this window; the 34K full-replay ratio is not extrapolated"
    compaction_hit_reason = "cache sharing between the original response request and the compaction endpoint is unmeasured; positive compaction-hit probability is sensitivity-only"
    reason = "; ".join(value for value in (refresh_reason if refresh_hold else None, replay_reason if replay_size_hold else None, compaction_hit_reason if compaction_hit_hold else None) if value)
    selection_hold = refresh_hold or replay_size_hold or compaction_hit_hold
    evidence_status = (
        "HOLD_compacted_replay_size_unmeasured"
        if replay_size_hold
        else "HOLD_compaction_cache_hit_unmeasured"
        if compaction_hit_hold
        else "HOLD_cache_refresh_not_documented"
        if refresh_hold
        else "provider_measured_replay"
        if compacted_replay_is_measured(model, cfg)
        else "modeled_cost"
    )
    return _result(
        total,
        reason or None,
        selection_eligible=not selection_hold,
        evidence_status=evidence_status,
        strategy=strategy,
        compact_cost_micro_usd=compact_cost,
        compact_timing=compact_timing,
        keepalive_count=keepalives,
        keepalive_cost_micro_usd=keepalive_cost,
        resume_cost_micro_usd=resume_cost,
        compacted_replay_input_tokens=compacted_replay,
        compacted_replay_source=cfg.get("compacted_replay_source"),
        cache_hit_probability_used=p,
        modeled_non_actionable=selection_hold,
    )


def pairwise_break_even(model: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    for left in STRATEGIES:
        for right in STRATEGIES:
            if left >= right:
                continue
            key = f"{left}_vs_{right}"
            a0 = evaluate_strategy(model, dict(cfg, resumptions=0), left)
            b0 = evaluate_strategy(model, dict(cfg, resumptions=0), right)
            a1 = evaluate_strategy(model, dict(cfg, resumptions=1), left)
            b1 = evaluate_strategy(model, dict(cfg, resumptions=1), right)
            a2 = evaluate_strategy(model, dict(cfg, resumptions=2), left)
            b2 = evaluate_strategy(model, dict(cfg, resumptions=2), right)
            if any(cell["status"] != "OK" for cell in (a0, b0, a1, b1, a2, b2)):
                rows[key] = {"integer_boundary_resumptions": None, "relation": "HOLD", "selection_eligible": False}
                continue
            diff0 = a0["cost_micro_usd"] - b0["cost_micro_usd"]
            diff1 = a1["cost_micro_usd"] - b1["cost_micro_usd"]
            slope_after_first = (a2["cost_micro_usd"] - a1["cost_micro_usd"]) - (b2["cost_micro_usd"] - b1["cost_micro_usd"])
            if diff1 == 0 and slope_after_first == 0:
                boundary, relation = 1, "equal_after_first_resume"
            elif diff1 <= 0:
                boundary, relation = 1, "left_nonworse_after_resume"
            elif slope_after_first < 0:
                boundary, relation = 1 + _ceil_div(diff1, -slope_after_first), "left_nonworse_after_resume"
            else:
                boundary, relation = None, "never"
            rows[key] = {
                "integer_boundary_resumptions": boundary,
                "relation": relation,
                "left_nonworse_at_zero": diff0 <= 0,
                "selection_eligible": all(cell.get("selection_eligible", True) for cell in (a0, b0, a1, b1, a2, b2)),
            }
    return rows


def _optimal_switch(model: dict[str, Any], cfg: dict[str, Any], boundaries: dict[str, Any]) -> list[dict[str, Any]]:
    if model.get("compaction_support") and not compacted_replay_is_measured(model, cfg):
        return [{"start_resumptions": 0, "end_resumptions": 1_000, "strategy": "HOLD"}]
    boundary_source = boundaries
    if cfg.get("cache_hit_probability_source") != "measured_v6_zero_hit" and float(cfg["cache_hit_probability"]) > 0:
        boundary_source = pairwise_break_even(model, dict(cfg, cache_hit_probability=0.0, cache_hit_probability_source="conservative_zero_hit"))
    candidates = {0, 1, 1_001}
    for value in boundary_source.values():
        boundary = value.get("integer_boundary_resumptions") if isinstance(value, dict) else None
        if isinstance(boundary, int) and 0 <= boundary <= 1_000:
            candidates.add(boundary)
    ordered = sorted(candidates)
    intervals: list[dict[str, Any]] = []
    for index, start in enumerate(ordered[:-1]):
        end = ordered[index + 1] - 1
        probe = dict(cfg, resumptions=start)
        values = {name: evaluate_strategy(model, probe, name) for name in STRATEGIES}
        if probe.get("cache_hit_probability_source") != "measured_v6_zero_hit" and float(probe["cache_hit_probability"]) > 0:
            conservative_probe = dict(probe, cache_hit_probability=0.0, cache_hit_probability_source="conservative_zero_hit")
            values = {name: evaluate_strategy(model, conservative_probe, name) for name in ("do_nothing", "compact_before_expiry")}
        valid = {name: cell for name, cell in values.items() if cell["status"] == "OK" and cell.get("selection_eligible", True)}
        winner = min(valid, key=lambda name: (valid[name]["cost_micro_usd"], STRATEGIES.index(name))) if valid else "HOLD"
        if intervals and intervals[-1]["strategy"] == winner and intervals[-1]["end_resumptions"] + 1 == start:
            intervals[-1]["end_resumptions"] = end
        else:
            intervals.append({"start_resumptions": start, "end_resumptions": end, "strategy": winner})
    return intervals


def choose(model: dict[str, Any], cfg: dict[str, Any], *, include_break_even: bool = True) -> dict[str, Any]:
    results = {name: evaluate_strategy(model, cfg, name) for name in STRATEGIES}
    modeled_valid = {name: value for name, value in results.items() if value["status"] == "OK"}
    valid = {name: value for name, value in modeled_valid.items() if value.get("selection_eligible", True)}
    boundaries = pairwise_break_even(model, cfg) if include_break_even else {}
    common = {"strategies": results, "modeled_winner": min(modeled_valid, key=lambda name: (modeled_valid[name]["cost_micro_usd"], STRATEGIES.index(name))) if modeled_valid else "HOLD", "pairwise_break_even": boundaries, "optimal_switch": _optimal_switch(model, cfg, boundaries) if include_break_even else []}
    if model.get("compaction_support") and not compacted_replay_is_measured(model, cfg):
        return {"decision": "HOLD", "reason": "four-way optimum requires a measured compacted replay input size at this window", **common}
    if not valid and float(cfg["cache_hit_probability"]) <= 0:
        return {"decision": "HOLD", "reason": "no strategy is calculable or evidence-eligible", **common}
    uncertain = cfg.get("cache_hit_probability_source") not in {"measured_v6_zero_hit", "provider_measured_compaction_hit"} and float(cfg["cache_hit_probability"]) > 0
    if uncertain:
        # Never let an uncertain positive p remove the conservative zero-hit
        # do-nothing option.  Compare it directly with compact-only; cache
        # dependent expected-p cells remain available as sensitivity only.
        conservative_cfg = dict(cfg, cache_hit_probability=0.0, cache_hit_probability_source="conservative_zero_hit")
        conservative = {
            name: evaluate_strategy(model, conservative_cfg, name)
            for name in ("do_nothing", "compact_before_expiry")
        }
        results["do_nothing"]["conservative_zero_hit_cost_micro_usd"] = conservative["do_nothing"].get("cost_micro_usd")
        results["compact_before_expiry"]["conservative_zero_hit_cost_micro_usd"] = conservative["compact_before_expiry"].get("cost_micro_usd")
        conservative_valid = {name: value for name, value in conservative.items() if value["status"] == "OK" and value.get("selection_eligible", True)}
        if not conservative_valid:
            return {"decision": "HOLD", "reason": "modeled cache-hit probability is not evidence; conservative do-nothing/compact comparison is unavailable", "conservative_zero_hit": conservative, **common}
        winner = min(conservative_valid, key=lambda name: (conservative_valid[name]["cost_micro_usd"], STRATEGIES.index(name)))
        return {"decision": winner, "reason": "modeled cache-hit probability is not evidence; compared conservative zero-hit do-nothing with compact-only", "conservative_zero_hit": conservative, **common}
    winner = min(valid, key=lambda name: (valid[name]["cost_micro_usd"], STRATEGIES.index(name)))
    return {"decision": winner, "reason": "minimum expected micro-dollar cost among evidence-eligible strategies", **common}


def base_config(model: dict[str, Any], context_tokens: int, *, idle_seconds: int | None = None, ttl_seconds: int | None = None, hit_probability: float = 0.0, natural_hit_probability: float = 0.0, hit_source: str = "modeled_zero_hit_conservative_transfer", compacted_replay_source: str = "unmeasured", compacted_replay_input_tokens: int | None = None, resumptions: int = 10, growth_tokens: int = 0, summary_fraction: Decimal = DEFAULT_SUMMARY_FRACTION) -> dict[str, Any]:
    ttl = ttl_seconds if ttl_seconds is not None else model["ttl_guarantee_seconds"]
    return {
        "context_tokens": context_tokens,
        "idle_seconds": idle_seconds if idle_seconds is not None else max(3_600, ttl + 1),
        "ttl_seconds": ttl,
        "cache_hit_probability": hit_probability,
        "natural_cache_hit_probability": natural_hit_probability,
        "cache_hit_probability_source": hit_source,
        "compacted_replay_source": compacted_replay_source,
        "compacted_replay_input_tokens": compacted_replay_input_tokens,
        "read_fraction": 1.0,
        "write_on_miss_probability": 0.0,
        "keepalive_input_tokens": context_tokens,
        "keepalive_output_tokens": 0,
        "keepalive_interval_seconds": max(1, ttl // 2),
        "compaction_output_tokens": CHECKPOINT_OUTPUT,
        "compaction_input_tokens": context_tokens,
        "summary_fraction": summary_fraction,
        "resume_output_tokens": 0,
        "resumptions": resumptions,
        "growth_tokens": growth_tokens,
    }


def supported_windows(model: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    compaction_input_ceiling = min(model["max_input_tokens"], model["context_tokens"] - CHECKPOINT_OUTPUT)
    for requested in MODEL_WINDOWS:
        effective = min(requested, compaction_input_ceiling) if requested == model["context_tokens"] else requested
        if effective > compaction_input_ceiling or not request_fits(model, effective, CHECKPOINT_OUTPUT):
            rows.append({"status": "HOLD", "requested_input_tokens": requested, "reason": f"exceeds supported input/context ceiling ({compaction_input_ceiling:,} with {CHECKPOINT_OUTPUT} compaction output tokens)"})
            continue
        rows.append({"status": "OK", "requested_input_tokens": requested, "effective_input_tokens": effective, "label": "context minus compaction output" if effective != requested else "requested window"})
    if not any(row.get("effective_input_tokens") == compaction_input_ceiling for row in rows):
        rows.append({"status": "OK", "requested_input_tokens": None, "effective_input_tokens": compaction_input_ceiling, "label": "model input ceiling with compaction output reserved"})
    return rows


def lifecycle(model: dict[str, Any], cfg: dict[str, Any], total_tokens: int) -> dict[str, Any]:
    window = int(cfg["context_tokens"])
    full, remainder = divmod(total_tokens, window)
    remainder_cost = None
    probe = choose(model, cfg, include_break_even=False)
    if remainder:
        remainder_cfg = dict(cfg, context_tokens=remainder, keepalive_input_tokens=min(int(cfg["keepalive_input_tokens"]), remainder), compacted_replay_input_tokens=None, compacted_replay_source="unmeasured")
        remainder_cost = choose(model, remainder_cfg, include_break_even=False)
    strategy_rows: dict[str, Any] = {}
    for name in STRATEGIES:
        full_cell = probe["strategies"][name]
        if full_cell["status"] != "OK" or (remainder and (remainder_cost is None or remainder_cost["strategies"][name]["status"] != "OK")):
            strategy_rows[name] = {"status": "HOLD", "reason": "one repeated supported window is not calculable"}
            continue
        total = full * full_cell["cost_micro_usd"] + (remainder_cost["strategies"][name]["cost_micro_usd"] if remainder else 0)
        selection_eligible = full_cell.get("selection_eligible", True) and (not remainder or remainder_cost["strategies"][name].get("selection_eligible", True))
        strategy_rows[name] = {"status": "OK", "cost_micro_usd": total, "cost_usd": _usd(total), "selection_eligible": selection_eligible}
    valid = {name: row for name, row in strategy_rows.items() if row["status"] == "OK" and row.get("selection_eligible", True)}
    incomplete_four_way = model.get("compaction_support") and (not compacted_replay_is_measured(model, cfg) or bool(remainder))
    return {"total_tokens": total_tokens, "cycle_window_tokens": window, "full_cycles": full, "remainder_tokens": remainder, "strategy_costs": strategy_rows, "decision": "HOLD" if incomplete_four_way else (min(valid, key=lambda name: (valid[name]["cost_micro_usd"], STRATEGIES.index(name))) if valid else "HOLD")}


def _sensitivity(model: dict[str, Any], context: int) -> list[dict[str, Any]]:
    exact_v6 = model["name"] == "gpt-5.6-terra" and context == CHECKPOINT_INPUT
    baseline = base_config(model, context, compacted_replay_source=MEASURED_COMPACTED_REPLAY_SOURCE if exact_v6 else "unmeasured", compacted_replay_input_tokens=ADAPTIVE_RESUME_INPUT if exact_v6 else None)
    rows: list[dict[str, Any]] = []
    dimensions: list[tuple[str, list[Any]]] = [
        ("idle_seconds", list(IDLE_SECONDS)),
        ("ttl_seconds", list(TTL_SECONDS)),
        ("cache_hit_probability", list(HIT_PROBABILITIES)),
        ("read_fraction", list(READ_FRACTIONS)),
        ("write_on_miss_probability", list(WRITE_ON_MISS_PROBABILITIES)),
        ("resumptions", list(RESUMPTIONS)),
        ("growth_tokens", list(GROWTH_TOKENS)),
        ("keepalive_input_factor", list(KEEPALIVE_INPUT_FACTORS)),
        ("compaction_input_factor", list(COMPACTION_INPUT_FACTORS)),
        ("keepalive_output_tokens", list(KEEPALIVE_OUTPUT_TOKENS)),
        ("compaction_output_tokens", list(COMPACTION_OUTPUT_TOKENS)),
        ("summary_fraction", list(SUMMARY_FRACTIONS)),
    ]
    for dimension, values in dimensions:
        for value in values:
            cfg = dict(baseline)
            if dimension == "keepalive_input_factor":
                cfg["keepalive_input_tokens"] = max(1, int(context * float(value)))
            elif dimension == "compaction_input_factor":
                cfg["compaction_input_tokens"] = max(1, int(context * float(value)))
            elif dimension == "summary_fraction":
                cfg[dimension] = Decimal(str(value))
                cfg["compacted_replay_input_tokens"] = None
                cfg["compacted_replay_source"] = "modeled_sensitivity"
            else:
                cfg[dimension] = value
            if dimension == "cache_hit_probability" and float(value) > 0:
                cfg["cache_hit_probability_source"] = "modeled_sensitivity"
            elif dimension != "cache_hit_probability":
                cfg["cache_hit_probability_source"] = baseline["cache_hit_probability_source"]
            result = choose(model, cfg, include_break_even=False)
            modeled = {name: cell for name, cell in result["strategies"].items() if cell["status"] == "OK"}
            rows.append({"dimension": dimension, "value": float(value) if isinstance(value, Decimal) else value, "decision": result["decision"], "modeled_winner": min(modeled, key=lambda name: (modeled[name]["cost_micro_usd"], STRATEGIES.index(name))) if modeled else "HOLD", "reason": result["reason"], "strategies": {name: {"status": cell["status"], "cost_micro_usd": cell.get("cost_micro_usd")} for name, cell in result["strategies"].items()}})
    return rows


def _hybrid_cases(model: dict[str, Any], context: int) -> list[dict[str, Any]]:
    """Two-dimensional p/summary cases expose hybrid wins without promoting them."""
    rows: list[dict[str, Any]] = []
    for probability in (0.25, 0.5, 1.0):
        for summary in (0.1, 0.25, 0.5):
            cfg = base_config(model, context, hit_probability=probability, hit_source="modeled_sensitivity", compacted_replay_source="modeled_sensitivity", resumptions=5, summary_fraction=Decimal(str(summary)))
            result = choose(model, cfg, include_break_even=False)
            valid = {name: cell for name, cell in result["strategies"].items() if cell["status"] == "OK"}
            rows.append({
                "cache_hit_probability": probability,
                "summary_fraction": summary,
                "resumptions": cfg["resumptions"],
                "modeled_winner": min(valid, key=lambda name: (valid[name]["cost_micro_usd"], STRATEGIES.index(name))) if valid else "HOLD",
                "evidence_aware_decision": result["decision"],
                "costs_micro_usd": {name: cell.get("cost_micro_usd") for name, cell in result["strategies"].items()},
            })
    return rows


def build_matrix(facts: dict[str, int | float]) -> dict[str, Any]:
    long_context = load_long_context()
    models_out: list[dict[str, Any]] = []
    for model in CATALOG:
        windows_out: list[dict[str, Any]] = []
        for row in supported_windows(model):
            if row["status"] != "OK":
                windows_out.append(row)
                continue
            context = row["effective_input_tokens"]
            exact_v6 = model["name"] == "gpt-5.6-terra" and context == CHECKPOINT_INPUT
            hit_source = "measured_v6_zero_hit" if exact_v6 else "modeled_zero_hit_conservative"
            replay_source = MEASURED_COMPACTED_REPLAY_SOURCE if exact_v6 else "unmeasured_at_this_window"
            cfg = base_config(model, context, hit_source=hit_source, compacted_replay_source=replay_source, compacted_replay_input_tokens=ADAPTIVE_RESUME_INPUT if exact_v6 else None)
            decision = choose(model, cfg)
            lifecycles = [lifecycle(model, cfg, total) for total in TOTAL_LIFECYCLES]
            windows_out.append({**row, "baseline": decision, "lifecycles": lifecycles})
        models_out.append({
            "provider": model["provider"],
            "model": model["name"],
            "economics_status": model["economics_status"],
            "inventory_status": model["inventory_status"],
            "inventory_reason": model["inventory_reason"],
            "zero_hit_assumption_source": "measured only in the exact 34,884-token Terra row; otherwise modeled zero-hit conservative",
            "compacted_replay_assumption_source": "measured only in the exact 34,884-token Terra row; every other window is HOLD",
            "cache_read_refresh_status": model["cache_read_refresh_status"],
            "context_tokens": model["context_tokens"],
            "max_input_tokens": model["max_input_tokens"],
            "max_output_tokens": model["max_output_tokens"],
            "compaction_status": model["compaction_status"],
            "ttl_guarantee_seconds": model["ttl_guarantee_seconds"],
            "rates_per_million_usd": model["rates"],
            "long_rates_per_million_usd": model["long_rates"],
            "source_urls": model["source_urls"],
            "official_model_url": model["official_model_url"],
            "windows": windows_out,
        })
    terra = next(model for model in CATALOG if model["name"] == "gpt-5.6-terra")
    fable = next(model for model in CATALOG if model["name"] == "claude-fable-5")
    current_checkpoint_cost = token_cost(terra, CHECKPOINT_INPUT, CHECKPOINT_OUTPUT)
    current_avoided_cost = (token_cost(terra, BASELINE_RESUME_INPUT) or 0) - (token_cost(terra, ADAPTIVE_RESUME_INPUT) or 0)
    live_rows = []
    for checkpoint in long_context["checkpoints"]:
        compact_usage = checkpoint["compact_usage"]
        compact_input = int(compact_usage["input_tokens"])
        compact_output = int(compact_usage["output_tokens"])
        replay_input = int(checkpoint["compacted_replay_input_tokens"])
        cfg = base_config(
            terra,
            compact_input,
            hit_source="modeled_zero_hit_conservative",
            compacted_replay_source=MEASURED_LONGMEMEVAL_REPLAY_SOURCE,
            compacted_replay_input_tokens=replay_input,
        )
        cfg["compaction_input_tokens"] = compact_input
        cfg["compaction_output_tokens"] = compact_output
        result = choose(terra, cfg)
        live_rows.append(
            {
                "session_boundary": checkpoint["session_boundary"],
                "compact_input_tokens": compact_input,
                "compact_output_tokens": compact_output,
                "compacted_resumed_input_tokens": replay_input,
                "measured_reduction_percent": checkpoint["reduction_vs_compact_input_percent"],
                "observed_compact_api_equivalent_cost_micro_usd": checkpoint["api_equivalent_cost_micro_usd"]["compact"],
                "observed_replay_probe_api_equivalent_cost_micro_usd": checkpoint["api_equivalent_cost_micro_usd"]["replay"],
                "break_even_requirements": [
                    compacted_replay_break_even_requirement(terra, compact_input, compact_output, resumptions)
                    for resumptions in (1, 2, 5, 10, 20)
                ],
                "four_strategy_result_at_10_resumptions": result,
            }
        )
    return {
        "schema_version": 2,
        "generated_date": DATE,
        "mode": "deterministic_expected_costs_plus_live_openai_longmemeval",
        "evidence": {
            "v6_commit": "e8f9c5d",
            "v6_artifact": str(EVIDENCE.relative_to(ROOT)),
            "v6_facts": facts,
            "evidence_class": "provider_reported_telemetry",
            "measured_zero_hit": True,
            "measured_reduction_percent": float(MEASURED_REDUCTION * 100),
            "measured_partial_read_ratio": float(MEASURED_PARTIAL_READ),
            "measured_scope": "gpt-5.6-terra only; no other model/provider has V6 measured zero-hit or reduction evidence",
            "longmemeval_live_scope": "first intact LongMemEval-M record, 482 sessions and 5,057 turns; four chained OpenAI compaction and resumed-context measurements",
        },
        "official_sources": {
            "accessed": DATE,
            "openai": {"pricing": OPENAI_PRICING, "models": OPENAI_MODELS, "prompt_caching": OPENAI_CACHE, "compaction": OPENAI_COMPACTION, "compact_api": OPENAI_COMPACTION_API, "token_count": OPENAI_TOKEN_COUNT, "claims": ["GPT-5.6 cache TTL is a 30-minute minimum, not a maximum; cache_write_tokens are billed at 1.25x and cached_tokens report reads.", "OpenAI docs do not guarantee that a cache read refreshes retention; keepalive/hybrid beyond the documented minimum is therefore HOLD without a model-specific measurement.", "The input-token count endpoint returns the exact model input count including request formatting; its pricing is not documented, so the preregistered cap pessimistically prices it as ordinary input." ]},
            "anthropic": {"pricing": ANTHROPIC_PRICING, "models": ANTHROPIC_MODELS, "prompt_caching": ANTHROPIC_CACHE, "compaction": ANTHROPIC_COMPACTION, "claims": ["5m writes are 1.25x, 1h writes are 2x, reads are 0.1x; cache reads refresh the TTL.", "Server-side compaction is beta and the guide lists Fable/Mythos, Opus 4.6+/5, and Sonnet 4.6/5; Opus/Sonnet 4.5 and Haiku are HOLD." ]},
        },
        "assumptions": {
            "strategy_names": STRATEGIES,
            "idle_seconds": IDLE_SECONDS,
            "ttl_seconds": TTL_SECONDS,
            "hit_probabilities": HIT_PROBABILITIES,
            "read_fractions": READ_FRACTIONS,
            "write_on_miss_probabilities": WRITE_ON_MISS_PROBABILITIES,
            "resumptions": RESUMPTIONS,
            "growth_tokens": GROWTH_TOKENS,
            "keepalive_input_factors": KEEPALIVE_INPUT_FACTORS,
            "compaction_input_factors": COMPACTION_INPUT_FACTORS,
            "keepalive_output_tokens": KEEPALIVE_OUTPUT_TOKENS,
            "compaction_output_tokens": COMPACTION_OUTPUT_TOKENS,
            "summary_fractions": SUMMARY_FRACTIONS,
            "cache_hit_probability_rule": "do-nothing defers the same compaction until the first resume after cache expiry and therefore uses zero compaction-cache probability. The other three strategies may model a cache-priced compaction, but every unmeasured p>0 remains sensitivity-only and selection-ineligible.",
            "uncertain_ttl_rule": "A provider minimum TTL is not treated as a guaranteed maximum retention; idle beyond the guarantee is modeled only as a sensitivity and never promoted to a cache-dependent selection without evidence.",
            "cost_rule": "microdollars = ordinary_input_tokens*input_rate + cache_read_tokens*read_rate + cache_write_tokens*write_rate + output_tokens*output_rate; all rates are USD per million tokens.",
            "keepalive_rule": "keepalive requests occur at ttl/2 while idle exceeds ttl; Anthropic cache reads refresh the documented TTL; OpenAI cache-read refresh is not documented, so OpenAI keepalive/hybrid cells beyond the minimum TTL retain modeled costs but are HOLD for evidence-aware selection.",
            "compaction_rule": "do-nothing means no proactive action: if the session resumes, the ordinary client compacts once after cache expiry at the uncached rate. Compact-before-expiry performs that same operation earlier and differs only in compaction cache pricing and the risk that the user never resumes. After compaction, both paths pay the same provider-reported full compacted replay input.",
            "lifecycle_rule": "1M and 10M totals are repeated supported windows (ceil(total/window)); no single request exceeds a model input/context ceiling.",
            "output_rule": "resume output defaults to zero so V6 input-only savings replay exactly; keepalive and compaction output sensitivity is explicit.",
            "cache_sharing": "cache sharing from an ordinary Responses request into the standalone compaction endpoint is not documented and was not observed in the LongMemEval run; every positive compaction-hit cell is HOLD unless provider telemetry measures it. Cross-organization and cross-provider sharing is unsupported.",
        },
        "measured_replay": {
            "checkpoint_input_tokens": CHECKPOINT_INPUT,
            "checkpoint_output_tokens": CHECKPOINT_OUTPUT,
            "checkpoint_cost_micro_usd": facts["checkpoint_cost_nano"] // 1_000,
            "baseline_resume_input_tokens": BASELINE_RESUME_INPUT,
            "adaptive_resume_input_tokens": ADAPTIVE_RESUME_INPUT,
            "avoided_input_tokens": facts["avoided_input"],
            "avoided_input_cost_micro_usd": facts["avoided_cost_nano"] // 1_000,
            "legacy_never_compacts_baseline_break_even_resumptions": facts["measured_break_even"],
            "current_repriced_checkpoint_cost_micro_usd": current_checkpoint_cost,
            "current_repriced_avoided_input_cost_micro_usd": current_avoided_cost,
            "legacy_never_compacts_baseline_current_repriced_break_even_resumptions": _ceil_div(current_checkpoint_cost or 0, current_avoided_cost) if current_avoided_cost > 0 else None,
            "corrected_zero_hit_decision": "defer_compaction_ties_preexpiry_compaction_if_the_session_resumes_and_is_cheaper_if_it_never_resumes",
            "note": "V6 proves one zero-cache gpt-5.6-terra native checkpoint and a full resumed-request input reduction. Its reported 10-resume break-even compared compaction against a baseline that never compacted, so it is retained only as legacy evidence and is not the Cash Burst decision baseline.",
        },
        "long_context_dataset": {
            **long_context,
            "measured_economics": live_rows,
            "decision": "At every measured LongMemEval checkpoint, both deferred and pre-expiry compaction have the same zero-hit cost once the session resumes. Do-nothing wins if the session never resumes. Cash Burst needs a provider-measured positive cache hit on the compaction request to claim incremental savings.",
        },
        "representative_sensitivity": {
            "gpt-5.6-terra": {"window_tokens": CHECKPOINT_INPUT, "zero_hit_source": "measured_v6_zero_hit", "compacted_replay_source": MEASURED_COMPACTED_REPLAY_SOURCE, "rows": _sensitivity(terra, CHECKPOINT_INPUT)},
            "claude-fable-5": {"window_tokens": CHECKPOINT_INPUT, "zero_hit_source": "modeled_zero_hit_conservative", "compacted_replay_source": "unmeasured", "rows": _sensitivity(fable, CHECKPOINT_INPUT)},
        },
        "hybrid_cases": {
            "gpt-5.6-terra": _hybrid_cases(terra, CHECKPOINT_INPUT),
            "claude-fable-5": _hybrid_cases(fable, CHECKPOINT_INPUT),
        },
        "inventory": {
            "official_catalog_source": OPENAI_MODELS,
            "anthropic_catalog_source": ANTHROPIC_MODELS,
            "included_models": [item["name"] for item in CATALOG if item["inventory_status"] == "current"],
            "current_hold_models": [{"model": item["name"], "provider": item["provider"], "reason": item["inventory_reason"]} for item in CATALOG if item["inventory_status"] == "current_hold"],
            "retired_or_deprecated_excluded": RETIRED_OR_DEPRECATED_INVENTORY,
        },
        "live_cache_ab_hold": {
            "status": "HOLD",
            "why_still_hold": "The completed live compaction calls reported zero cached_tokens and zero cache_write_tokens. They measure size reduction but not the incremental benefit of compacting before expiry.",
            "needed_test_if_later_authorized": "A paired same-prefix A/B must compare compaction before and after the documented cache window and use provider-reported cached_tokens/cache_write_tokens. Without a positive compact-endpoint cache read, offline evidence cannot claim Cash Burst savings.",
        },
        "models": models_out,
    }


def _fmt(value: int | None) -> str:
    return "HOLD" if value is None else f"${value / 1_000_000:,.6f}"


def _cell(result: dict[str, Any]) -> str:
    if result.get("status") != "OK":
        return "HOLD"
    cost = _fmt(result.get("cost_micro_usd"))
    return cost if result.get("selection_eligible", True) else f"HOLD (modeled {cost})"


def render_report(matrix: dict[str, Any]) -> str:
    terra = next(item for item in matrix["models"] if item["model"] == "gpt-5.6-terra")
    fable = next(item for item in matrix["models"] if item["model"] == "claude-fable-5")
    measured = matrix["measured_replay"]
    long_context = matrix["long_context_dataset"]
    included_models = ", ".join(matrix["inventory"]["included_models"])
    current_hold = "; ".join(f"{row['model']}: {row['reason']}" for row in matrix["inventory"]["current_hold_models"])
    retired_excluded = "; ".join(f"{row['model']}: {row['reason']}" for row in matrix["inventory"]["retired_or_deprecated_excluded"])
    lines = [
        "# Cash Burst four-strategy decision model",
        "",
        "**Result:** **do nothing** means defer the ordinary compaction until the user resumes after cache expiry; it does not mean the session never compacts. **Compact before expiry** performs that same compaction earlier. Afterward both paths use the same compacted context, so Cash Burst's incremental value comes only from cache-priced compaction input. Every unmeasured positive compaction hit remains **HOLD**.",
        "",
        "The long-context extension used the existing authenticated OpenAI ChatGPT OAuth route for four chained compactions and four resumed-context probes. It persisted only public-dataset hashes, counts, usage, latency, and API-price-equivalent cost; no provider bodies, credentials, synthetic keepalive traffic, or semantic content inspection were retained.",
        "",
        "## Decision rule and formulas",
        "",
        "For a supported window, each strategy returns integer microdollars. If there is no future resume, deferred compaction costs zero. If there is a resume, do-nothing pays one uncached compaction and then the measured compacted replay. Pre-expiry compaction pays `p_hit * cached_compaction + (1-p_hit) * miss_compaction` immediately, then the same replay cost. Keepalive count is `max(0, ceil(idle/(TTL/2)) - 1)` once idle exceeds TTL. Positive compaction-hit probability is selection-eligible only when provider telemetry measured it.",
        "",
        "`BE = the smallest integer N (0..1000) where left_cost(N) <= right_cost(N)`. Pairwise boundaries, exact optimal winner intervals through N=1000, and the minimum-cost winner are persisted in `strategy.json`; ties use the listed strategy order.",
        "",
        "## V6 measured evidence (provider-reported, not generalized)",
        "",
        f"Exact source: `{matrix['evidence']['v6_artifact']}` at commit `{matrix['evidence']['v6_commit']}`.",
        "",
        "|Fact|Measured value|",
        "|-|-|",
        f"|Checkpoint input/output|{measured['checkpoint_input_tokens']:,} / {measured['checkpoint_output_tokens']:,} tokens|",
        f"|Checkpoint read/write|0 / 0 tokens; cost {_fmt(measured['checkpoint_cost_micro_usd'])}|",
        f"|Baseline → adaptive resume input|{measured['baseline_resume_input_tokens']:,} → {measured['adaptive_resume_input_tokens']:,} ({matrix['evidence']['measured_reduction_percent']:.3f}% reduction)|",
        f"|Legacy artifact break-even|{measured['legacy_never_compacts_baseline_break_even_resumptions']} resumptions against a baseline that never compacted; not the Cash Burst baseline|",
        f"|Correct zero-hit comparison|deferred compaction and pre-expiry compaction cost the same if the user resumes; deferring costs less if they never return|",
        "",
        "The 543 tokens are the compaction call's billed output. They are **not** the next context size. The 30,666 tokens are the later resumed request's complete provider-reported input: canonical compacted window plus retained/native/request-level material and the continuation. This single V6 run proves neither a standalone summary size, a cache hit, nor cross-model/cross-endpoint sharing.",
        "",
        "## Live intact LongMemEval chain (OpenAI provider telemetry)",
        "",
        f"Source: [LongMemEval]({long_context['source']['repository']}) cleaned medium at dataset commit `{long_context['source']['dataset_commit']}` and repository commit `{long_context['source']['repository_commit']}` ([paper]({long_context['source']['paper']}), MIT). The first complete record contains {long_context['record']['sessions']} native sessions and {long_context['record']['turns']:,} original turns. Every role/content turn was passed once in original session order. Session dates and ids were hashed for provenance but not inserted into message content: this measures transcript compaction, not LongMemEval QA-answer quality. The only boundaries are the native quarter-session indices 121, 241, 362, and 482—there are no target-token windows.",
        "",
        "|Session boundary|New turns|Compaction input/output|Cache read/write|Full resumed context|Reduction|Zero-hit decision|",
        "|-|-|-|-|-|-|-|",
    ]
    for source_row, row in zip(long_context["checkpoints"], long_context["measured_economics"]):
        result = row["four_strategy_result_at_10_resumptions"]
        lines.append(
            f"|{row['session_boundary']}|{source_row['new_turns']:,}|{row['compact_input_tokens']:,} / {row['compact_output_tokens']:,}|"
            f"{source_row['compact_usage']['cached_tokens']:,} / {source_row['compact_usage']['cache_write_tokens']:,}|{row['compacted_resumed_input_tokens']:,}|{row['measured_reduction_percent']:.3f}%|{result['decision']} (defer)|"
        )
    lines += [
        "",
        f"Across the completed chain, the four compaction inputs totaled {sum(row['compact_usage']['input_tokens'] for row in long_context['checkpoints']):,} provider tokens. The final full resumed context was {long_context['checkpoints'][-1]['compacted_replay_input_tokens']:,} tokens. The measured run's token-priced API equivalent was ${long_context['api_equivalent_cost_usd']:.6f}; because the route used ChatGPT OAuth, that is not an invoice claim.",
        "",
        "The live runs establish how much compaction shrinks the next context, but every compaction reported zero cached tokens. With zero cache reads, moving the same compaction earlier does not reduce its price and can waste money if the user never returns. The Cash Burst savings claim therefore remains HOLD until a pre-expiry compaction reports a positive cache read.",
        "",
        "## Representative 34,884-token baseline (Terra measured; Fable modeled transfer)",
        "",
        "|Provider/model|Zero-hit source|Do nothing|Keep original alive|Compact|Compact + smaller alive|Decision|",
        "|-|-|-|-|-|-|-|",
    ]
    for item in (terra, fable):
        row = next(row for row in item["windows"] if row.get("effective_input_tokens") == CHECKPOINT_INPUT)
        baseline = row["baseline"]
        cells = baseline["strategies"]
        lines.append("|{}|{}|{}|{}|{}|{}|{}|".format(item["model"], item["zero_hit_assumption_source"], *[_cell(cells[name]) for name in STRATEGIES], baseline["decision"]))
    baseline_cfg = base_config(next(item for item in CATALOG if item["name"] == "gpt-5.6-terra"), CHECKPOINT_INPUT, hit_source="measured_v6_zero_hit", compacted_replay_source=MEASURED_COMPACTED_REPLAY_SOURCE, compacted_replay_input_tokens=ADAPTIVE_RESUME_INPUT)
    lines += [
        "",
        "Baseline inputs are explicit; sensitivity rows vary each field one at a time.",
        "",
        "|Idle|TTL|Hit p/source|Resumptions|Growth|Compaction input/output|Full compacted replay input|Keepalive input/output|",
        "|-|-|-|-|-|-|-|-|",
        f"|{baseline_cfg['idle_seconds']}s|{baseline_cfg['ttl_seconds']}s|0 / measured V6 Terra|{baseline_cfg['resumptions']}|{baseline_cfg['growth_tokens']}|{baseline_cfg['compaction_input_tokens']:,} / {baseline_cfg['compaction_output_tokens']:,}|{ADAPTIVE_RESUME_INPUT:,} ({float(DEFAULT_SUMMARY_FRACTION) * 100:.3f}% of baseline resume)|{baseline_cfg['keepalive_input_tokens']:,} / {baseline_cfg['keepalive_output_tokens']}|",
        "",
        "## Window ceilings and repeated lifecycles",
        "",
        "Each row is a supported single request. 1M and 10M totals are repeated windows, never impossible single prompts.",
        "",
        "|Model|Provider|Documented context / modeled input ceiling|1M cycles|10M cycles|Largest-window decision|",
        "|-|-|-|-|-|-|",
    ]
    for item in matrix["models"]:
        supported = [row for row in item["windows"] if row.get("status") == "OK"]
        if not supported:
            continue
        largest = max(supported, key=lambda row: row["effective_input_tokens"])
        cycle = largest["lifecycles"]
        one = next(row for row in cycle if row["total_tokens"] == 1_000_000)
        ten = next(row for row in cycle if row["total_tokens"] == 10_000_000)
        lines.append(f"|{item['model']}|{item['provider']}|{item['context_tokens']:,} / {largest['effective_input_tokens']:,}|{one['full_cycles'] + bool(one['remainder_tokens'])}|{ten['full_cycles'] + bool(ten['remainder_tokens'])}|{largest.get('baseline', {}).get('decision', 'HOLD')}|")
    lines += [
        "",
        "## Hybrid win/loss and sensitivity",
        "",
        "The machine-readable artifact varies idle duration, TTL, read/write behavior, keepalive input/output, compaction input/output, modeled replay size, expected resumptions, cache-hit probability, and session growth. Terra's 30,666-token V6 replay and the four exact LongMemEval resumed contexts are provider-measured. Fable and every other unmeasured window remain HOLD. Any p>0 row remains modeled sensitivity.",
        "",
        "|Model|Dimension examples|Observed decision behavior|",
        "|-|-|-|",
        "|gpt-5.6-terra|p=.25/.5/.75/1 modeled; resumptions 1/2/5/10/20; replay 10/25/50/75/88.85%|Only the exact 30,666-token V6 replay is eligible; alternative replay fractions are sensitivity-only.|",
        "|claude-fable-5|p=0 conservative; 5m/1h TTL; 1.25x/2x writes; 0.1x reads; growth/output sweeps|Compaction is official beta, but replay size and hit rates remain unmeasured, so the decision is HOLD.|",
        "",
        "The explicit two-dimensional `hybrid_cases` grid retains hypothetical hybrid wins/losses, but none is promoted when either hit probability or full compacted replay size is unmeasured.",
        "",
        "## Current catalog coverage and explicit HOLDs",
        "",
        "The catalog is reconciled against the dated official model/pricing pages and the e8f9c5d V6 catalog. Missing cache prices, unsupported compaction, invitation-only access, and deprecated/retired models are listed as HOLD/exclusions rather than silently omitted.",
        "",
        "|Class|Models/reason|",
        "|-|-|",
        f"|Current calculable|{included_models}|",
        f"|Current HOLD|{current_hold}|",
        f"|Retired/deprecated excluded|{retired_excluded}|",
        "",
        "## Official primary-source claims (accessed 2026-08-10)",
        "",
        "- OpenAI pricing/model catalog: [pricing]({}), [all models]({}).".format(OPENAI_PRICING, OPENAI_MODELS),
        "- OpenAI caching: [prompt caching]({}) documents `cached_tokens`, `cache_write_tokens`, GPT-5.6 1.25x writes, and a 30-minute minimum TTL that may be retained longer.".format(OPENAI_CACHE),
        "- OpenAI compaction: [guide]({}) and [standalone endpoint]({}) require a full supported context and return a canonical compacted window.".format(OPENAI_COMPACTION, OPENAI_COMPACTION_API),
        "- OpenAI token counting: [guide]({}) documents `POST /v1/responses/input_tokens`, which returns the exact model input count including formatting tokens.".format(OPENAI_TOKEN_COUNT),
        "- Anthropic pricing/caching: [pricing]({}) and [prompt caching]({}) document 5m writes 1.25x, 1h writes 2x, reads 0.1x, and TTL refresh on reads.".format(ANTHROPIC_PRICING, ANTHROPIC_CACHE),
        "- Anthropic compaction: [beta guide]({}) lists Fable/Mythos, Opus 4.6+/5, and Sonnet 4.6/5; Opus/Sonnet 4.5 and Haiku remain HOLD for compaction.".format(ANTHROPIC_COMPACTION),
        "",
        "## Evidence boundaries and remaining cache A/B HOLD",
        "",
        "Documented guarantees, provider-reported telemetry, modeled assumptions, and unsupported cross-endpoint cache sharing are separate fields in `strategy.json`. The completed LongMemEval run proves provider input/output usage and full resumed-context size for its four checkpoints. It does not prove semantic-answer quality, cache survival after idle, or cache sharing across endpoints.",
        "",
        "No cache-survival A/B was run and no keepalive traffic was created. If OpenAI keepalive or compact-plus-keepalive must be promoted later, the remaining evidence gap is a separate preregistered idle A/B that observes provider cache telemetry.",
        "",
        "![Strategy cost chart](strategy.svg)",
    ]
    return "\n".join(lines) + "\n"


def render_svg(matrix: dict[str, Any]) -> str:
    terra = next(item for item in matrix["models"] if item["model"] == "gpt-5.6-terra")
    row = next(row for row in terra["windows"] if row.get("effective_input_tokens") == CHECKPOINT_INPUT)
    baseline = row["baseline"]["strategies"]
    values = [(name, baseline[name].get("cost_micro_usd")) for name in STRATEGIES]
    width, height = 980, 460
    left, top, plot_w, plot_h = 100, 80, 620, 290
    valid = [value for _, value in values if value is not None]
    ymax = max(valid or [1]) * 1.15
    bar_w = plot_w / len(values) * 0.65
    bars: list[str] = []
    labels: list[str] = []
    for index, (name, value) in enumerate(values):
        x = left + (index + 0.175) * plot_w / len(values)
        h = 0 if value is None else plot_h * value / ymax
        y = top + plot_h - h
        color = ("#0b6e4f", "#137cbd", "#8246af", "#bc5a1b")[index]
        bars.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" fill="{color}"/>')
        labels.append(f'<text x="{x + bar_w / 2:.1f}" y="{top + plot_h + 26}" text-anchor="middle" font-size="11" fill="#374151">{name.replace("_", " ")[:18]}</text>')
        if value is not None:
            label = f"${value / 1_000_000:.4f}"
            if not baseline[name].get("selection_eligible", True):
                label = f"HOLD {label}"
            labels.append(f'<text x="{x + bar_w / 2:.1f}" y="{y - 7:.1f}" text-anchor="middle" font-size="12" fill="#111827">{label}</text>')
    ticks = []
    for i in range(5):
        value = ymax * i / 4
        y = top + plot_h - plot_h * i / 4
        ticks.append(f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" stroke="#e5e7eb"/><text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="#374151">${value / 1_000_000:.3f}</text>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        '<title>Cash Burst four-strategy expected cost</title><rect width="100%" height="100%" fill="white"/>'
        '<text x="100" y="34" font-size="20" font-weight="bold" fill="#111827">GPT-5.6 Terra — 34,884-token baseline</text>'
        '<text x="100" y="56" font-size="13" fill="#374151">Terra measured V6 p=0; HOLD bars are OpenAI refresh sensitivity only; lower is better</text>'
        + "".join(ticks)
        + f'<line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" stroke="#333"/><line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#333"/>'
        + "".join(bars + labels)
        + '<text x="410" y="420" text-anchor="middle" font-size="13" fill="#111827">Strategy</text><text x="28" y="235" text-anchor="middle" font-size="13" fill="#111827" transform="rotate(-90 28 235)">Expected USD</text></svg>\n'
    )


def readme_cost_rows() -> list[dict[str, Any]]:
    paths = {
        "gpt-5.6-sol": SOL_LONG_CONTEXT_MEASUREMENT,
        "gpt-5.6-terra": LONG_CONTEXT_MEASUREMENT,
    }
    models = {item["name"]: item for item in CATALOG}
    rows = []
    for name, path in paths.items():
        measurement = load_long_context(path)
        if measurement["protocol"]["model"] != name:
            raise ValueError(f"LongMemEval model mismatch for {name}")
        final = measurement["checkpoints"][-1]
        original = int(final["compact_usage"]["input_tokens"])
        compact_output = int(final["compact_usage"]["output_tokens"])
        resumed = int(final["compacted_replay_input_tokens"])
        measured_reads = int(final["compact_usage"]["cached_tokens"])
        measured_writes = int(final["compact_usage"]["cache_write_tokens"])
        uncached = token_cost(models[name], original, compact_output)
        measured = token_cost(models[name], original, compact_output, cache_read_tokens=measured_reads, cache_write_tokens=measured_writes)
        full_hit = token_cost(models[name], original, compact_output, cache_read_tokens=original)
        if None in (uncached, measured, full_hit):
            raise ValueError(f"LongMemEval cost is unavailable for {name}")
        if measured_reads or measured_writes or measured != uncached:
            raise ValueError(f"LongMemEval compaction was expected to report a zero-cache request for {name}")
        rows.append(
            {
                "model": name,
                "label": name.removeprefix("gpt-5.6-").title(),
                "original_input_tokens": original,
                "compacted_input_tokens": resumed,
                "compaction_output_tokens": compact_output,
                "measured_cached_tokens": measured_reads,
                "measured_cache_write_tokens": measured_writes,
                "uncached_compaction_micro_usd": uncached,
                "measured_compaction_micro_usd": measured,
                "full_hit_compaction_micro_usd": full_hit,
                "modeled_full_hit_savings_micro_usd": int(uncached) - int(full_hit),
            }
        )
    return rows


def render_readme_cost_svg() -> str:
    rows = readme_cost_rows()
    width, height = 960, 440
    left, right, top, plot_h = 270, 900, 105, 250
    plot_w = right - left
    axis_max = Decimal("3.5")
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<title>Compaction cost when the user returns and Cash Burst hits the cache</title>',
        '<desc>Both paths perform the same compaction. Without Cash Burst it is uncached; with Cash Burst it receives a full cache hit.</desc>',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="32" y="34" font-family="Arial, sans-serif" font-size="22" font-weight="700" fill="#111827">Cost when the user returns and Cash Burst hits the cache</text>',
        f'<text x="32" y="59" font-family="Arial, sans-serif" font-size="13" fill="#4b5563">Same measured 304K-token compaction · official OpenAI prices on {DATE}</text>',
    ]
    for tick in (0, 1, 2, 3):
        x = left + plot_w * float(_d(tick) / axis_max)
        parts.append(f'<line x1="{x:.1f}" y1="{top - 12}" x2="{x:.1f}" y2="{top + plot_h}" stroke="#e5e7eb"/>')
        parts.append(f'<text x="{x:.1f}" y="{top + plot_h + 24}" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#6b7280">${tick}</text>')
    for index, row in enumerate(rows):
        base_y = top + index * 120
        parts.append(f'<text x="32" y="{base_y + 9}" font-family="Arial, sans-serif" font-size="17" font-weight="700" fill="#111827">{row["label"]}</text>')
        for offset, key, label, fill, stroke in (
            (22, "uncached_compaction_micro_usd", "Without Cash Burst — uncached", "#f3f4f6", "#4b5563"),
            (58, "full_hit_compaction_micro_usd", "With Cash Burst — cache hit", "#2563eb", "#1e3a8a"),
        ):
            value = row[key] / 1_000_000
            bar_w = plot_w * float(_d(value) / axis_max)
            y = base_y + offset
            parts.append(f'<text x="{left - 12}" y="{y + 16}" text-anchor="end" font-family="Arial, sans-serif" font-size="13" fill="#374151">{label}</text>')
            parts.append(f'<rect x="{left}" y="{y}" width="{bar_w:.1f}" height="24" rx="3" fill="{fill}" stroke="{stroke}"/>')
            parts.append(f'<text x="{left + bar_w + 9:.1f}" y="{y + 17}" font-family="ui-monospace, monospace" font-size="13" font-weight="700" fill="#111827">${value:.2f}</text>')
        saved = row["modeled_full_hit_savings_micro_usd"] / 1_000_000
        parts.append(f'<text x="{right}" y="{base_y + 9}" text-anchor="end" font-family="Arial, sans-serif" font-size="14" font-weight="700" fill="#1d4ed8">Cash Burst saves ${saved:.2f}</text>')
    parts.extend(
        [
            f'<line x1="{left}" y1="{top + plot_h}" x2="{right}" y2="{top + plot_h}" stroke="#374151"/>',
            '<text x="480" y="405" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#6b7280">Assumptions: the user returns once and Cash Burst receives a full cache hit.</text>',
            '</svg>\n',
        ]
    )
    return "".join(parts)


def render_readme_walkthrough_svg() -> str:
    sol = next(row for row in readme_cost_rows() if row["model"] == "gpt-5.6-sol")
    uncached = sol["uncached_compaction_micro_usd"] / 1_000_000
    full_hit = sol["full_hit_compaction_micro_usd"] / 1_000_000
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1040" height="520" viewBox="0 0 1040 520">',
        '<title>What happens with and without Cash Burst</title>',
        '<desc>Both paths compact the same context. The user returns in both cases, and Cash Burst receives a full cache hit.</desc>',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="32" y="36" font-family="Arial, sans-serif" font-size="23" font-weight="700" fill="#111827">What happens with and without Cash Burst</text>',
        '<text x="32" y="62" font-family="Arial, sans-serif" font-size="13" fill="#4b5563">GPT-5.6 Sol · assume the user returns and Cash Burst gets a full cache hit</text>',
        '<text x="22" y="142" font-family="Arial, sans-serif" font-size="16" font-weight="700" fill="#374151">Without</text>',
        '<text x="22" y="163" font-family="Arial, sans-serif" font-size="16" font-weight="700" fill="#374151">Cash Burst</text>',
        '<text x="22" y="323" font-family="Arial, sans-serif" font-size="16" font-weight="700" fill="#1d4ed8">With</text>',
        '<text x="22" y="344" font-family="Arial, sans-serif" font-size="16" font-weight="700" fill="#1d4ed8">Cash Burst</text>',
    ]

    def node(x: int, y: int, title: str, detail: str, cost: str, *, active: bool = False, note: str = "") -> None:
        fill, stroke = ("#eff6ff", "#2563eb") if active else ("#f9fafb", "#6b7280")
        parts.extend(
            [
                f'<rect x="{x}" y="{y}" width="190" height="112" rx="8" fill="{fill}" stroke="{stroke}"/>',
                f'<text x="{x + 14}" y="{y + 27}" font-family="Arial, sans-serif" font-size="15" font-weight="700" fill="#111827">{title}</text>',
                f'<text x="{x + 14}" y="{y + 53}" font-family="Arial, sans-serif" font-size="13" fill="#374151">{detail}</text>',
                f'<text x="{x + 14}" y="{y + 78}" font-family="ui-monospace, monospace" font-size="16" font-weight="700" fill="#111827">{cost}</text>',
            ]
        )
        if note:
            parts.append(f'<text x="{x + 14}" y="{y + 99}" font-family="Arial, sans-serif" font-size="12" font-weight="700" fill="{stroke}">{note}</text>')

    xs = (145, 360, 575, 790)
    for y in (105, 285):
        for x in xs[:-1]:
            parts.append(f'<path d="M {x + 194} {y + 56} H {x + 211}" stroke="#9ca3af" stroke-width="2"/>')
            parts.append(f'<path d="M {x + 207} {y + 51} L {x + 214} {y + 56} L {x + 207} {y + 61}" fill="none" stroke="#9ca3af" stroke-width="2"/>')

    node(xs[0], 105, "Session goes idle", "Normal behavior waits", "$0")
    node(xs[1], 105, "Cache expires", "Original cache is gone", "$0")
    node(xs[2], 105, "User returns", "Normal compaction runs", f"Uncached ${uncached:.2f}")
    node(xs[3], 105, "After compaction", "Next context is 53K", "Same result")

    node(xs[0], 285, "Session goes idle", "Cash Burst watches time", "$0", active=True)
    node(xs[1], 285, "Before expiry", "Cash Burst compacts now", "Same 304K input", active=True)
    node(xs[2], 285, "Compaction runs", "Full cache hit", f"Cached ${full_hit:.2f}", active=True, note=f"Save ${uncached - full_hit:.2f}")
    node(xs[3], 285, "After compaction", "Next context is 53K", "Same result", active=True)

    parts.extend(
        [
            '<text x="520" y="444" text-anchor="middle" font-family="Arial, sans-serif" font-size="15" font-weight="700" fill="#1d4ed8">Same compaction. Same 53K result. Cash Burst moves it into the cache window.</text>',
            '<text x="520" y="476" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#6b7280">Under the stated assumptions, Sol compaction falls from $3.06 to $0.32.</text>',
            '</svg>\n',
        ]
    )
    return "".join(parts)


def write_artifacts(matrix: dict[str, Any], out_dir: Path = OUT_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "strategy.json").write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n")
    (out_dir / "report.md").write_text(render_report(matrix))
    (out_dir / "strategy.svg").write_text(render_svg(matrix))
    (out_dir / "readme-how-it-works.svg").write_text(render_readme_walkthrough_svg())
    (out_dir / "readme-cache-hit-cost.svg").write_text(render_readme_cost_svg())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=EVIDENCE)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)
    facts = load_v6(args.evidence)
    write_artifacts(build_matrix(facts), args.out_dir)
    print(args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
