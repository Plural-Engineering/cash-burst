#!/usr/bin/env python3
"""Offline cache economics extrapolation for the completed V6 evidence.

This intentionally has no provider client.  It reads the small numeric V6
evidence file, applies the dated pricing snapshot below, and writes three
reviewable artifacts.
"""

from __future__ import annotations

import argparse
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "benchmarks/agentic/results/cache-expiry-economics-adaptive-addendum-v6-20260810/adaptive-addendum-evidence.json"
OUT_DIR = ROOT / "benchmarks/agentic/results/cache-economics-extrapolation-v6-20260810"

CHECKPOINT_INPUT = 34_884
CHECKPOINT_OUTPUT = 543
WARM_INPUT = 34_912
WARM_READ = 23_296
BASELINE_RESUME_INPUT = 34_513
ADAPTIVE_RESUME_INPUT = 30_666
AVOIDED_INPUT = 3_847
AVOIDED_INPUT_RATIO = AVOIDED_INPUT / BASELINE_RESUME_INPUT
PARTIAL_RATIO = Decimal(WARM_READ) / Decimal(CHECKPOINT_INPUT)
REDUCTIONS = (
    Decimal(AVOIDED_INPUT) / Decimal(BASELINE_RESUME_INPUT),
    Decimal("0.25"),
    Decimal("0.50"),
    Decimal("0.75"),
    Decimal("0.90"),
    Decimal("0.97"),
)
RESUME_COUNTS = (1, 2, 5, 10, 20)
OUTPUT_SENSITIVITY = (256, 543, 1024, 4096)
WINDOWS = (CHECKPOINT_INPUT, 100_000, 200_000, 500_000, 1_000_000)
TEN_MILLION = 10_000_000
DATE = "2026-08-10"

OPENAI_PRICING = "https://developers.openai.com/api/docs/pricing"
OPENAI_MODELS = "https://developers.openai.com/api/docs/models/all"
OPENAI_CACHE = "https://developers.openai.com/api/docs/guides/prompt-caching"
OPENAI_COMPACTION = "https://developers.openai.com/api/docs/guides/compaction"
OPENAI_COMPACTION_API = "https://developers.openai.com/api/reference/resources/responses/methods/compact"
ANTHROPIC_PRICING = "https://platform.claude.com/docs/en/about-claude/pricing"
ANTHROPIC_MODELS = "https://platform.claude.com/docs/en/about-claude/models/overview"
ANTHROPIC_CACHE = "https://platform.claude.com/docs/en/build-with-claude/prompt-caching"
ANTHROPIC_COMPACTION = "https://platform.claude.com/docs/en/build-with-claude/compaction"


def _rates(input_rate: float | None, read_rate: float | None, write_rate: float | None, output_rate: float | None) -> dict[str, float | None]:
    return {
        "input_per_million_usd": input_rate,
        "cache_read_per_million_usd": read_rate,
        "cache_write_per_million_usd": write_rate,
        "output_per_million_usd": output_rate,
    }


def _economics_status(rates: dict[str, float | None]) -> str:
    if rates.get("input_per_million_usd") is None or rates.get("output_per_million_usd") is None:
        return "price_hold"
    if rates.get("cache_read_per_million_usd") is None or rates.get("cache_write_per_million_usd") is None:
        return "partial_price_hold"
    return "calculable"


def _openai(
    name: str,
    rates: dict[str, float | None],
    *,
    context: int,
    max_input: int,
    max_output: int = 128_000,
    long_rates: dict[str, float | None] | None = None,
    support: str = "inferred_hold",
    support_reason: str = "Model-specific standalone prompt-cache support is not V6-proved.",
) -> dict[str, Any]:
    return {
        "provider": "openai",
        "name": name,
        "rates": rates,
        "long_rates": long_rates,
        "context_tokens": context,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "support": support,
        "support_reason": support_reason,
        "capability_claim_status": support,
        "capability_claim_reason": support_reason,
        "economics_status": _economics_status(rates),
        "prompt_cache_semantics": "OpenAI Responses prompt caching",
        "source_urls": [OPENAI_PRICING, OPENAI_MODELS, OPENAI_CACHE, OPENAI_COMPACTION, OPENAI_COMPACTION_API],
    }


def _anthropic(name: str, rates: dict[str, float | None], *, support: str = "official_compaction_modeled", support_reason: str = "Official server-side compaction beta; economics are modeled, not V6-measured.") -> dict[str, Any]:
    rates = dict(rates)
    write_5m = rates.get("cache_write_per_million_usd")
    base_input = rates.get("input_per_million_usd")
    rates["cache_write_5m_per_million_usd"] = write_5m
    rates["cache_write_1h_per_million_usd"] = None if base_input is None else base_input * 2
    return {
        "provider": "anthropic",
        "name": name,
        "rates": rates,
        "long_rates": None,
        "context_tokens": 1_000_000,
        "max_input_tokens": None,
        "max_output_tokens": 128_000,
        "support": support,
        "support_reason": support_reason,
        "capability_claim_status": support,
        "capability_claim_reason": support_reason,
        "economics_status": _economics_status(rates),
        "prompt_cache_semantics": "Anthropic Messages compaction iteration bins",
        "compaction_contract": "server-side Messages response; one billable compaction sampling iteration",
        "source_urls": [ANTHROPIC_PRICING, ANTHROPIC_MODELS, ANTHROPIC_CACHE, ANTHROPIC_COMPACTION],
    }


def _catalog() -> list[dict[str, Any]]:
    # Pre-5.6 cache writes have no additional fee.  A numeric write rate below
    # is therefore derived from the ordinary input rate and labeled as such.
    def pre(input_rate: float | None, read_rate: float | None, output_rate: float | None) -> dict[str, Any]:
        return _rates(input_rate, read_rate, input_rate, output_rate)

    def long(short: dict[str, float | None], input_rate: float, read_rate: float | None, output_rate: float) -> dict[str, float | None]:
        # The no-additional-fee policy follows the tier's ordinary input rate.
        write_rate = input_rate if short["cache_write_per_million_usd"] is not None else None
        return _rates(input_rate, read_rate, write_rate, output_rate)

    models = [
        _openai("gpt-5.6-sol", _rates(5, .5, 6.25, 30), context=1_050_000, max_input=922_000, long_rates=_rates(10, 1, 12.5, 45), support="official_family_modeled", support_reason="Official GPT-5.6 guide documents standalone compaction; model-specific V6 proof is absent."),
        _openai("gpt-5.6-terra", _rates(2, .2, 2.5, 12), context=1_050_000, max_input=922_000, long_rates=_rates(4, .4, 5, 18), support="v6_proved", support_reason="Completed V6 checkpoint and resume numeric evidence."),
        _openai("gpt-5.6-luna", _rates(.2, .02, .25, 1.2), context=1_050_000, max_input=922_000, long_rates=_rates(.4, .04, .5, 1.8), support="official_family_modeled", support_reason="Official GPT-5.6 guide documents standalone compaction; model-specific V6 proof is absent."),
        _openai("gpt-5.5", pre(5, .5, 30), context=1_050_000, max_input=922_000, long_rates=long(pre(5, .5, 30), 10, 1, 45)),
        _openai("gpt-5.5-pro", _rates(30, None, None, 180), context=1_050_000, max_input=922_000, long_rates=_rates(60, None, None, 270)),
        _openai("gpt-5.4", pre(2.5, .25, 15), context=1_050_000, max_input=922_000, long_rates=long(pre(2.5, .25, 15), 5, .5, 22.5)),
        _openai("gpt-5.4-mini", pre(.75, .075, 4.5), context=400_000, max_input=272_000),
        _openai("gpt-5.4-nano", pre(.2, .02, 1.25), context=400_000, max_input=272_000),
        _openai("gpt-5.4-pro", _rates(30, None, None, 180), context=1_050_000, max_input=922_000, long_rates=_rates(60, None, None, 270)),
        _openai("gpt-5.3-codex", _rates(None, None, None, None), context=400_000, max_input=272_000, support_reason="Official price is unavailable; model-specific support is also not V6-proved."),
        _openai("gpt-5.2", pre(1.75, .175, 14), context=400_000, max_input=272_000),
        _openai("gpt-5.2-pro", _rates(21, None, None, 168), context=400_000, max_input=272_000),
        _openai("gpt-5.1", pre(1.25, .125, 10), context=400_000, max_input=272_000),
        _openai("gpt-5", pre(1.25, .125, 10), context=400_000, max_input=272_000),
        _openai("gpt-5-mini", pre(.25, .025, 2), context=400_000, max_input=272_000),
        _openai("gpt-5-nano", pre(.05, .005, .4), context=400_000, max_input=272_000),
        _openai("gpt-5-pro", _rates(15, None, None, 120), context=400_000, max_input=272_000),
        _openai("gpt-4.1", pre(2, .5, 8), context=1_047_576, max_input=1_014_808, max_output=32_768),
        _openai("gpt-4.1-mini", pre(.4, .1, 1.6), context=1_047_576, max_input=1_014_808, max_output=32_768),
        _openai("gpt-4.1-nano", pre(.1, .025, .4), context=1_047_576, max_input=1_014_808, max_output=32_768),
        _openai("gpt-4o", pre(2.5, 1.25, 10), context=128_000, max_input=111_616, max_output=16_384),
        _openai("gpt-4o-mini", pre(.15, .075, .6), context=128_000, max_input=111_616, max_output=16_384),
        _openai("gpt-5.1-codex-max", _rates(None, None, None, None), context=400_000, max_input=272_000, support_reason="Codex model price is unavailable; standalone support is not V6-proved."),
        _openai("gpt-5.6-cyber", _rates(12.5, 1.25, 15.625, 75), context=400_000, max_input=272_000),
        _anthropic("claude-fable-5", _rates(10, 1, 12.5, 50,)),
        _anthropic("claude-mythos-5", _rates(10, 1, 12.5, 50)),
        _anthropic("claude-mythos-5-preview", _rates(None, None, None, None), support="official_compaction_modeled", support_reason="Official compaction support is documented; current official price is unavailable."),
        _anthropic("claude-opus-5", _rates(5, .5, 6.25, 25)),
        _anthropic("claude-opus-4.8", _rates(5, .5, 6.25, 25)),
        _anthropic("claude-opus-4.7", _rates(5, .5, 6.25, 25)),
        _anthropic("claude-opus-4.6", _rates(5, .5, 6.25, 25)),
        _anthropic("claude-sonnet-5", _rates(2, .2, 2.5, 10)),
        _anthropic("claude-sonnet-4.6", _rates(3, .3, 3.75, 15)),
        _anthropic("claude-haiku-4.5", _rates(None, None, None, None), support="excluded", support_reason="Current catalog model, but official compaction beta support is not listed."),
    ]
    for model in models:
        model["write_rate_status"] = "derived_from_policy" if model["provider"] == "openai" and model["name"] not in {"gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.6-cyber"} and model["rates"]["cache_write_per_million_usd"] is not None else "official_or_unavailable"
    return models


CATALOG = _catalog()


def _number(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected numeric {path}")
    return int(value)


def load_evidence(path: Path = EVIDENCE) -> dict[str, int | float]:
    """Read only the numeric completed-evidence fields used by this report."""
    raw = json.loads(path.read_text())
    adaptive = raw.get("adaptive", {})
    checkpoint = adaptive.get("checkpoint_event", {})
    resume = adaptive.get("post_idle_resume", {})
    baseline = raw.get("baseline", {}).get("baseline_post_idle_miss", {})
    facts = {
        "schema_version": _number(raw.get("schema_version"), "schema_version"),
        "checkpoint_input_tokens": _number(checkpoint.get("input_tokens"), "adaptive.checkpoint_event.input_tokens"),
        "checkpoint_output_tokens": _number(checkpoint.get("output_tokens"), "adaptive.checkpoint_event.output_tokens"),
        "checkpoint_cache_read_tokens": _number(checkpoint.get("cache_read_tokens"), "adaptive.checkpoint_event.cache_read_tokens"),
        "checkpoint_cache_write_tokens": _number(checkpoint.get("cache_write_tokens"), "adaptive.checkpoint_event.cache_write_tokens"),
        "checkpoint_cost_nano_usd": _number(checkpoint.get("checkpoint_cost_nano_usd"), "adaptive.checkpoint_event.checkpoint_cost_nano_usd"),
        "resume_input_tokens": _number(resume.get("input_tokens"), "adaptive.post_idle_resume.input_tokens"),
        "baseline_input_tokens": _number(baseline.get("input_tokens"), "baseline.baseline_post_idle_miss.input_tokens"),
        "avoided_input_tokens": _number(adaptive.get("avoided_post_idle_uncached_input_tokens"), "adaptive.avoided_post_idle_uncached_input_tokens"),
        "avoided_cost_nano_usd": _number(adaptive.get("avoided_post_idle_uncached_cost_nano_usd"), "adaptive.avoided_post_idle_uncached_cost_nano_usd"),
        "break_even_resumes": _number(adaptive.get("break_even_resumes"), "adaptive.break_even_resumes"),
    }
    return facts


def validate_evidence(facts: dict[str, int | float]) -> None:
    expected = {
        "schema_version": 1,
        "checkpoint_input_tokens": CHECKPOINT_INPUT,
        "checkpoint_output_tokens": CHECKPOINT_OUTPUT,
        "checkpoint_cache_read_tokens": 0,
        "checkpoint_cache_write_tokens": 0,
        "checkpoint_cost_nano_usd": 76_284_000,
        "resume_input_tokens": ADAPTIVE_RESUME_INPUT,
        "baseline_input_tokens": BASELINE_RESUME_INPUT,
        "avoided_input_tokens": AVOIDED_INPUT,
        "avoided_cost_nano_usd": 7_694_000,
        "break_even_resumes": 10,
    }
    for key, value in expected.items():
        if facts.get(key) != value:
            raise ValueError(f"V6 numeric fact mismatch: {key}={facts.get(key)!r}, expected {value!r}")


def _decimal(value: float | int | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def _micro(value: Decimal) -> int:
    return int((value * Decimal(1_000_000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _rates_for(model: dict[str, Any], input_tokens: int) -> dict[str, float | None]:
    if model.get("long_rates") is not None and input_tokens > 272_000:
        return model["long_rates"]
    return model["rates"]


def request_fits(model: dict[str, Any], input_tokens: int, output_tokens: int) -> bool:
    max_input = model.get("max_input_tokens")
    if max_input is not None and input_tokens > max_input:
        return False
    return input_tokens + output_tokens <= model["context_tokens"] and output_tokens <= model["max_output_tokens"]


def _cost(
    model: dict[str, Any],
    input_tokens: int,
    output_tokens: int,
    *,
    read_tokens: int = 0,
    write_tokens: int = 0,
    ttl: str = "5m",
) -> dict[str, Any]:
    if not request_fits(model, input_tokens, output_tokens):
        reason = f"request exceeds model limit (input={input_tokens}, output={output_tokens})"
        return {"status": "HOLD", "reason": reason, "input_tokens": input_tokens, "output_tokens": output_tokens}
    rates = _rates_for(model, input_tokens)
    if model["provider"] == "anthropic":
        write_rate = rates.get(f"cache_write_{ttl}_per_million_usd")
    else:
        write_rate = rates.get("cache_write_per_million_usd")
    required = (("input", rates.get("input_per_million_usd")), ("output", rates.get("output_per_million_usd")))
    if read_tokens and rates.get("cache_read_per_million_usd") is None:
        return {"status": "HOLD", "reason": "official cache-read price is unavailable"}
    if write_tokens and write_rate is None:
        return {"status": "HOLD", "reason": "official cache-write price is unavailable"}
    if any(rate is None for _, rate in required):
        return {"status": "HOLD", "reason": "official input/output price is unavailable"}
    total = (
        _decimal(input_tokens - read_tokens - write_tokens) * _decimal(rates["input_per_million_usd"])
        + _decimal(read_tokens) * _decimal(rates.get("cache_read_per_million_usd") or 0)
        + _decimal(write_tokens) * _decimal(write_rate or 0)
        + _decimal(output_tokens) * _decimal(rates["output_per_million_usd"])
    ) / Decimal(1_000_000)
    return {
        "status": "OK",
        "cost_usd": _money(total),
        "cost_micro_usd": _micro(total),
        "input_tokens": input_tokens,
        "ordinary_input_tokens": input_tokens - read_tokens - write_tokens,
        "cache_read_tokens": read_tokens,
        "cache_write_tokens": write_tokens,
        "output_tokens": output_tokens,
        "input_tier": "long" if model.get("long_rates") is not None and input_tokens > 272_000 else "short",
        "cache_ttl": ttl if model["provider"] == "anthropic" else None,
    }


def input_cost(model: dict[str, Any], input_tokens: int) -> Decimal | None:
    if not request_fits(model, input_tokens, 0):
        return None
    rate = _rates_for(model, input_tokens).get("input_per_million_usd")
    return None if rate is None else _decimal(input_tokens) * _decimal(rate) / Decimal(1_000_000)


def _partial_tokens(input_tokens: int) -> int:
    return int((_decimal(input_tokens) * PARTIAL_RATIO).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def checkpoint_cases(model: dict[str, Any], input_tokens: int = CHECKPOINT_INPUT, output_tokens: int = CHECKPOINT_OUTPUT, ttl: str = "5m") -> dict[str, Any]:
    partial = _partial_tokens(input_tokens)
    cases = {
        "zero_hit": (0, 0),
        "measured_partial_read": (partial, 0),
        "full_read": (input_tokens, 0),
        "fresh_write": (0, partial),
    }
    out: dict[str, Any] = {}
    for name, (read_tokens, write_tokens) in cases.items():
        result = _cost(model, input_tokens, output_tokens, read_tokens=read_tokens, write_tokens=write_tokens, ttl=ttl)
        result["case"] = name
        result["modeled_partial_ratio"] = float(PARTIAL_RATIO)
        out[name] = result
    return out


def _hold(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "HOLD", "reason": reason, **extra}


def reduction_curve(model: dict[str, Any], checkpoint_cost: Decimal | None, baseline_input: int = BASELINE_RESUME_INPUT) -> list[dict[str, Any]] | dict[str, Any]:
    if checkpoint_cost is None:
        return _hold("checkpoint cost is unavailable")
    rows = []
    for ratio in REDUCTIONS:
        compacted = int((_decimal(baseline_input) * (Decimal(1) - ratio)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        before = input_cost(model, baseline_input)
        after = input_cost(model, compacted)
        if before is None or after is None:
            rows.append(_hold("input price or model limit is unavailable", reduction_ratio=float(ratio), compacted_input_tokens=compacted))
            continue
        savings = before - after
        be = max(0, math.ceil(float(checkpoint_cost / savings))) if savings > 0 else None
        rows.append({
            "status": "OK",
            "reduction_ratio": float(ratio),
            "reduction_percent": round(float(ratio) * 100, 3),
            "baseline_input_tokens": baseline_input,
            "compacted_input_tokens": compacted,
            "savings_per_resume_usd": _money(savings),
            "savings_per_resume_micro_usd": _micro(savings),
            "break_even_resumes": be,
            "net_usd_by_resume_count": {str(n): _money(_decimal(n) * savings - checkpoint_cost) for n in RESUME_COUNTS},
            "baseline_input_tier": "long" if model.get("long_rates") is not None and baseline_input > 272_000 else "short",
            "compacted_input_tier": "long" if model.get("long_rates") is not None and compacted > 272_000 else "short",
        })
    return rows


def _checkpoint_case_economics(
    model: dict[str, Any],
    cases: dict[str, Any],
    baseline_input: int,
) -> dict[str, Any]:
    """Attach the reduction curve to one checkpoint-case cost cell."""
    # This helper is intentionally cell-local: one missing cache rate holds
    # only that case while the other cases remain calculable.
    out: dict[str, Any] = {}
    for case_name, case in cases.items():
        status = case.get("status", "HOLD")
        cost = _decimal(case["cost_usd"]) if status == "OK" else None
        cell: dict[str, Any] = {
            "status": status,
            "cost_usd": case.get("cost_usd") if status == "OK" else None,
            "checkpoint_cost_usd": case.get("cost_usd") if status == "OK" else None,
            "reduction_curve": reduction_curve(model, cost, baseline_input),
        }
        if status != "OK":
            cell["reason"] = case.get("reason", "checkpoint price unavailable")
        out[case_name] = cell
    return out


def _effective_window(model: dict[str, Any], requested: int, output_tokens: int = CHECKPOINT_OUTPUT) -> tuple[int | None, str | None]:
    if model["provider"] == "anthropic" and requested == 1_000_000:
        effective = model["context_tokens"] - output_tokens
        return effective, "1M total context; input=context-output"
    if model.get("max_input_tokens") is not None and requested > model["max_input_tokens"]:
        return None, f"requested input exceeds max input {model['max_input_tokens']:,}"
    if requested + output_tokens > model["context_tokens"]:
        return None, "requested input plus output exceeds context"
    return requested, None


def _ceiling_row(model: dict[str, Any], output_tokens: int = CHECKPOINT_OUTPUT) -> dict[str, Any] | None:
    maximum = model.get("max_input_tokens")
    if maximum is None:
        # The 1M Anthropic row already represents context-output; there is no
        # separate max-input ceiling to add.
        return None
    if maximum in WINDOWS:
        return None
    return {"requested_input_tokens": None, "effective_input_tokens": maximum, "label": "model ceiling"}


def window_matrix(model: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for requested in WINDOWS:
        effective, label = _effective_window(model, requested)
        if effective is None:
            rows.append(_hold(label or "unsupported window", requested_input_tokens=requested))
            continue
        row: dict[str, Any] = {
            "status": "OK",
            "requested_input_tokens": requested,
            "effective_input_tokens": effective,
            "label": label,
            "checkpoint_output_tokens": CHECKPOINT_OUTPUT,
        }
        if model["provider"] == "anthropic":
            row["cache_ttl_cases"] = {ttl: checkpoint_cases(model, effective, CHECKPOINT_OUTPUT, ttl) for ttl in ("5m", "1h")}
            row["economics_by_checkpoint_case"] = {
                ttl: _checkpoint_case_economics(model, cases, BASELINE_RESUME_INPUT if effective == CHECKPOINT_INPUT else effective)
                for ttl, cases in row["cache_ttl_cases"].items()
            }
        else:
            row["cache_cases"] = checkpoint_cases(model, effective)
            row["economics_by_checkpoint_case"] = _checkpoint_case_economics(
                model,
                row["cache_cases"],
                BASELINE_RESUME_INPUT if effective == CHECKPOINT_INPUT else effective,
            )
        zero = row.get("cache_cases", row.get("cache_ttl_cases", {}).get("5m", {})).get("zero_hit")
        checkpoint_cost = _decimal(zero["cost_usd"]) if zero and zero.get("status") == "OK" else None
        # The measured 35k row keeps the separately measured post-idle miss
        # (34,513), while larger windows use their requested input as the
        # uncached baseline.
        resume_baseline = BASELINE_RESUME_INPUT if effective == CHECKPOINT_INPUT else effective
        row["reduction_curve"] = reduction_curve(model, checkpoint_cost, resume_baseline)
        rows.append(row)
    ceiling = _ceiling_row(model)
    if ceiling:
        effective = ceiling["effective_input_tokens"]
        ceiling["status"] = "OK"
        ceiling["checkpoint_output_tokens"] = CHECKPOINT_OUTPUT
        if model["provider"] == "anthropic":
            ceiling["cache_ttl_cases"] = {ttl: checkpoint_cases(model, effective, CHECKPOINT_OUTPUT, ttl) for ttl in ("5m", "1h")}
            ceiling["economics_by_checkpoint_case"] = {
                ttl: _checkpoint_case_economics(model, cases, effective)
                for ttl, cases in ceiling["cache_ttl_cases"].items()
            }
        else:
            ceiling["cache_cases"] = checkpoint_cases(model, effective)
            ceiling["economics_by_checkpoint_case"] = _checkpoint_case_economics(model, ceiling["cache_cases"], effective)
        zero = ceiling.get("cache_cases", ceiling.get("cache_ttl_cases", {}).get("5m", {})).get("zero_hit")
        checkpoint_cost = _decimal(zero["cost_usd"]) if zero and zero.get("status") == "OK" else None
        ceiling["reduction_curve"] = reduction_curve(model, checkpoint_cost, effective)
        rows.append(ceiling)
    return {"status": "OK", "windows": rows}


def output_sensitivity(model: dict[str, Any]) -> dict[str, Any]:
    def one_window(requested: int | None, effective: int | None, label: str | None, output_tokens: int) -> dict[str, Any]:
        if effective is None:
            return _hold(label or "unsupported window", requested_input_tokens=requested, output_tokens=output_tokens)
        result: dict[str, Any] = {
            "status": "OK",
            "requested_input_tokens": requested,
            "effective_input_tokens": effective,
            "label": label,
            "checkpoint_output_tokens": output_tokens,
        }
        if model["provider"] == "anthropic":
            result["cache_ttl_cases"] = {ttl: checkpoint_cases(model, effective, output_tokens, ttl) for ttl in ("5m", "1h")}
        else:
            result["cache_cases"] = checkpoint_cases(model, effective, output_tokens)
        return result

    rows = []
    for requested in WINDOWS:
        outputs = {}
        for output_tokens in OUTPUT_SENSITIVITY:
            effective, label = _effective_window(model, requested, output_tokens)
            outputs[str(output_tokens)] = one_window(requested, effective, label, output_tokens)
        rows.append({"requested_input_tokens": requested, "outputs": outputs})
    ceiling = _ceiling_row(model)
    if ceiling:
        outputs = {}
        for output_tokens in OUTPUT_SENSITIVITY:
            effective, label = _effective_window(model, ceiling["effective_input_tokens"], output_tokens)
            outputs[str(output_tokens)] = one_window(None, effective, "model ceiling", output_tokens)
        rows.append({"requested_input_tokens": None, "outputs": outputs})
    return {"windows": rows, "checkpoint": rows[0]["outputs"]}


def _resume_savings(model: dict[str, Any], baseline_input: int, ratio: Decimal) -> tuple[int, Decimal] | None:
    compacted = int((_decimal(baseline_input) * (Decimal(1) - ratio)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    before = input_cost(model, baseline_input)
    after = input_cost(model, compacted)
    if before is None or after is None:
        return None
    return compacted, before - after


def _cumulative_case_economics(
    model: dict[str, Any],
    effective: int,
    full: int,
    remainder: int,
    case_name: str,
    full_cases: dict[str, Any],
    remainder_cases: dict[str, Any] | None,
    ttl: str | None = None,
) -> dict[str, Any]:
    full_case = full_cases[case_name]
    metadata = {"checkpoint_case": case_name}
    if ttl is not None:
        metadata["cache_ttl"] = ttl

    def held(reason: str) -> dict[str, Any]:
        return {
            **metadata,
            "status": "HOLD",
            "reason": reason,
            "checkpoint_cost_usd_per_cycle": None,
            "aggregate_checkpoint_cost_usd": None,
            "economics_by_reduction": [
                _hold(reason, reduction_ratio=float(ratio), reduction_percent=round(float(ratio) * 100, 3))
                for ratio in REDUCTIONS
            ],
        }

    if full_case.get("status") != "OK":
        return held(full_case.get("reason", "checkpoint price unavailable"))
    remainder_cost = Decimal(0)
    if remainder:
        remainder_case = remainder_cases[case_name] if remainder_cases else None
        if not remainder_case or remainder_case.get("status") != "OK":
            return held((remainder_case or {}).get("reason", "remainder checkpoint price unavailable"))
        remainder_cost = _decimal(remainder_case["cost_usd"])
    aggregate_cost = _decimal(full) * _decimal(full_case["cost_usd"]) + remainder_cost
    aggregate_reductions = []
    for ratio in REDUCTIONS:
        full_savings = _resume_savings(model, effective, ratio)
        remainder_savings = _resume_savings(model, remainder, ratio) if remainder else (0, Decimal(0))
        if full_savings is None or remainder_savings is None:
            aggregate_reductions.append(_hold("input price or model limit is unavailable", reduction_ratio=float(ratio)))
            continue
        full_compacted, full_saved = full_savings
        remainder_compacted, remainder_saved = remainder_savings
        savings_per_resume = _decimal(full) * full_saved + remainder_saved
        be = math.ceil(float(aggregate_cost / savings_per_resume)) if savings_per_resume > 0 else None
        aggregate_reductions.append({
            "status": "OK",
            "reduction_ratio": float(ratio),
            "reduction_percent": round(float(ratio) * 100, 3),
            "full_cycle_compacted_input_tokens": full_compacted,
            "remainder_compacted_input_tokens": remainder_compacted,
            "aggregate_savings_per_resume_usd": _money(savings_per_resume),
            "aggregate_savings_usd_by_resume_count": {str(n): _money(_decimal(n) * savings_per_resume) for n in RESUME_COUNTS},
            "break_even_resumes": be,
            "aggregate_net_usd_by_resume_count": {str(n): _money(_decimal(n) * savings_per_resume - aggregate_cost) for n in RESUME_COUNTS},
        })
    return {
        **metadata,
        "status": "OK",
        "checkpoint_cost_usd_per_cycle": full_case["cost_usd"],
        "aggregate_checkpoint_cost_usd": _money(aggregate_cost),
        "economics_by_reduction": aggregate_reductions,
    }


def cumulative_cycles(model: dict[str, Any]) -> list[dict[str, Any]] | dict[str, Any]:
    rows = []
    requested_windows = list(WINDOWS)
    ceiling = _ceiling_row(model)
    if ceiling:
        requested_windows.append(ceiling["effective_input_tokens"])
    for requested in requested_windows:
        effective, label = _effective_window(model, requested)
        if effective is None:
            continue
        full, remainder = divmod(TEN_MILLION, effective)
        if model["provider"] == "anthropic":
            full_ttl_cases = {ttl: checkpoint_cases(model, effective, CHECKPOINT_OUTPUT, ttl) for ttl in ("5m", "1h")}
            remainder_ttl_cases = (
                {ttl: checkpoint_cases(model, remainder, CHECKPOINT_OUTPUT, ttl) for ttl in ("5m", "1h")}
                if remainder else None
            )
            case_economics = {
                ttl: {
                    case_name: _cumulative_case_economics(
                        model, effective, full, remainder, case_name,
                        full_ttl_cases[ttl], remainder_ttl_cases[ttl] if remainder_ttl_cases else None, ttl,
                    )
                    for case_name in full_ttl_cases[ttl]
                }
                for ttl in full_ttl_cases
            }
            zero = case_economics["5m"]["zero_hit"]
        else:
            full_cases = checkpoint_cases(model, effective)
            remainder_cases = checkpoint_cases(model, remainder) if remainder else None
            case_economics = {
                case_name: _cumulative_case_economics(
                    model, effective, full, remainder, case_name, full_cases, remainder_cases,
                )
                for case_name in full_cases
            }
            zero = case_economics["zero_hit"]
        rows.append({
            "status": zero["status"],
            "cycle_window_tokens": effective,
            "requested_window_tokens": requested,
            "window_label": label,
            "full_cycles": full,
            "remainder_tokens": remainder,
            "aggregate_repeated_input_tokens": TEN_MILLION,
            "max_request_input_tokens": effective,
            "checkpoint_cost_usd_per_cycle": zero["checkpoint_cost_usd_per_cycle"],
            "aggregate_checkpoint_cost_usd": zero["aggregate_checkpoint_cost_usd"],
            "economics_by_reduction": zero["economics_by_reduction"],
            "economics_by_checkpoint_case": case_economics,
            "repeated_cycle_count": full + (1 if remainder else 0),
        })
    return rows


def _catalog_entry(model: dict[str, Any]) -> dict[str, Any]:
    rates = model["rates"]
    return {
        "provider": model["provider"],
        "model": model["name"],
        "support": model["support"],
        "support_reason": model["support_reason"],
        "capability_claim_status": model["capability_claim_status"],
        "capability_claim_reason": model["capability_claim_reason"],
        "economics_status": model["economics_status"],
        "context_tokens": model["context_tokens"],
        "max_input_tokens": model["max_input_tokens"],
        "max_output_tokens": model["max_output_tokens"],
        "rates_per_million_usd": rates,
        "long_rates_per_million_usd": model["long_rates"],
        "cache_write_rate_status": model["write_rate_status"],
        "source_urls": model["source_urls"],
        "compaction_contract": model.get("compaction_contract"),
    }


def build_matrix(facts: dict[str, int | float]) -> dict[str, Any]:
    validate_evidence(facts)
    terra = next(model for model in CATALOG if model["name"] == "gpt-5.6-terra")
    terra_checkpoint = checkpoint_cases(terra)["zero_hit"]
    terra_checkpoint_cost = _decimal(terra_checkpoint["cost_usd"])
    baseline_cost = input_cost(terra, BASELINE_RESUME_INPUT)
    compacted_cost = input_cost(terra, ADAPTIVE_RESUME_INPUT)
    savings = baseline_cost - compacted_cost if baseline_cost is not None and compacted_cost is not None else Decimal(0)
    measured = {
        "checkpoint": terra_checkpoint,
        "warm_request": {
            "input_tokens": WARM_INPUT,
            "cache_read_tokens": WARM_READ,
            "modeled_partial_ratio": float(PARTIAL_RATIO),
            "modeled_partial_ratio_exact": f"{WARM_READ}/{CHECKPOINT_INPUT}",
        },
        "post_idle": {
            "baseline_uncached_input_tokens": BASELINE_RESUME_INPUT,
            "adaptive_uncached_input_tokens": ADAPTIVE_RESUME_INPUT,
            "avoided_input_tokens": AVOIDED_INPUT,
            "reduction_ratio": AVOIDED_INPUT_RATIO,
            "savings_per_resume_usd": _money(savings),
            "break_even_resumes": math.ceil(float(terra_checkpoint_cost / savings)),
        },
        "replay_assertions": {
            "checkpoint_cost_usd": 0.076284,
            "savings_per_resume_usd": 0.007694,
            "break_even_resumes": 10,
        },
    }
    model_matrices: dict[str, Any] = {}
    for model in CATALOG:
        entry: dict[str, Any] = {
            "catalog": _catalog_entry(model),
            "capability_claim_status": model["capability_claim_status"],
            "capability_claim_reason": model["capability_claim_reason"],
            "economics_status": model["economics_status"],
        }
        if model["support"] != "excluded":
            entry["windows"] = window_matrix(model)
            entry["output_sensitivity"] = output_sensitivity(model)
            entry["cumulative_10m"] = cumulative_cycles(model)
        else:
            entry["status"] = "EXCLUDED"
            entry["reason"] = model["support_reason"]
        model_matrices[model["name"]] = entry
    return {
        "schema_version": 1,
        "generated_date": DATE,
        "mode": "offline_numeric_evidence_only",
        "inputs": {
            "evidence_file": str(EVIDENCE.relative_to(ROOT)),
            "measured_v6": measured,
            "official_inputs": {
                "date": DATE,
                "api_route": "Standard/global API only",
                "openai": {"pricing": OPENAI_PRICING, "models": OPENAI_MODELS, "prompt_caching": OPENAI_CACHE, "compaction": OPENAI_COMPACTION, "compact_reference": OPENAI_COMPACTION_API},
                "anthropic": {"pricing": ANTHROPIC_PRICING, "models": ANTHROPIC_MODELS, "prompt_caching": ANTHROPIC_CACHE, "compaction": ANTHROPIC_COMPACTION, "us_only_sensitivity": "1.1x secondary sensitivity; primary matrix uses global routing"},
            },
            "modeled_assumptions": [
                "Checkpoint cases are zero-hit, measured partial read, full read, and fresh write; partial uses exactly 23296/34884.",
                "Savings is baseline uncached input cost minus compacted uncached input cost; output is excluded from resume savings.",
                "Each input size independently selects its pricing tier; no 10M prompt is priced.",
                "Anthropic 5m/1h compaction iteration bins are modeled, not V6-measured; 1h fresh write is 2x base input.",
                "Anthropic compaction is a server-side Messages response and adds a billable compaction sampling iteration; it is not standalone prompt caching.",
                "Anthropic Sonnet 5 rate is the current promotional rate through 2026-08-31.",
                "Anthropic 1M is total context, so input is context minus checkpoint output.",
            ],
        },
        "recommendation": {
            "model": "gpt-5.6-terra",
            "checkpoint_case": "zero_hit",
            "reason": "V6 measured cached_tokens=0, cache_read_tokens=0, and cache_write_tokens=0.",
            "measured_reduction_percent": round(AVOIDED_INPUT_RATIO * 100, 3),
            "measured_break_even_resumes": 10,
        },
        "models": model_matrices,
    }


def _fmt_usd(value: float | None) -> str:
    return "HOLD" if value is None else f"${value:,.6f}"


def _window_row(matrix: dict[str, Any], model_name: str, requested: int = CHECKPOINT_INPUT) -> dict[str, Any] | None:
    rows = matrix["models"].get(model_name, {}).get("windows", {}).get("windows", [])
    return next((row for row in rows if row.get("requested_input_tokens") == requested), None)


def _model_definition(model_name: str) -> dict[str, Any]:
    return next(model for model in CATALOG if model["name"] == model_name)


def _case_for(row: dict[str, Any] | None, model: dict[str, Any], case: str = "zero_hit", ttl: str = "5m") -> dict[str, Any]:
    if not row:
        return {"status": "HOLD"}
    if model["provider"] == "anthropic":
        return row.get("cache_ttl_cases", {}).get(ttl, {}).get(case, {"status": "HOLD"})
    return row.get("cache_cases", {}).get(case, {"status": "HOLD"})


def _break_even_for(row: dict[str, Any] | None) -> int | None:
    if not row:
        return None
    measured = next((item for item in row.get("reduction_curve", []) if item.get("reduction_ratio") == float(REDUCTIONS[0])), None)
    return measured.get("break_even_resumes") if measured else None


def _largest_supported_row(matrix: dict[str, Any], model_name: str) -> dict[str, Any] | None:
    model = next((item for item in CATALOG if item["name"] == model_name), None)
    rows = matrix["models"].get(model_name, {}).get("windows", {}).get("windows", [])
    if not model:
        return None
    valid = []
    for row in rows:
        if row.get("status") != "OK":
            continue
        case = _case_for(row, model)
        if case.get("status") == "OK":
            valid.append(row)
    return max(valid, key=lambda row: row.get("effective_input_tokens", -1), default=None)


def render_report(matrix: dict[str, Any]) -> str:
    measured = matrix["inputs"]["measured_v6"]
    checkpoint = measured["checkpoint"]
    post = measured["post_idle"]
    terra = matrix["models"]["gpt-5.6-terra"]
    terra_windows = terra["windows"]["windows"]
    measured_window = _window_row(matrix, "gpt-5.6-terra")
    cases = measured_window["cache_cases"]
    curve = measured_window["reduction_curve"]
    cross_models = (
        ("GPT-5.6 Sol", "gpt-5.6-sol"),
        ("GPT-5.6 Terra", "gpt-5.6-terra"),
        ("GPT-5.6 Luna", "gpt-5.6-luna"),
        ("Claude Fable/Mythos 5", "claude-fable-5"),
        ("Claude Opus 5/4.8/4.7/4.6", "claude-opus-5"),
        ("Claude Sonnet 5", "claude-sonnet-5"),
        ("Claude Sonnet 4.6", "claude-sonnet-4.6"),
    )
    claim_model_names = {model_name for _, model_name in cross_models} | {"gpt-5.5-pro", "gpt-5.3-codex", "claude-mythos-5-preview", "claude-haiku-4.5"}
    hold_rows = []
    claim_rows = []
    for name, entry in matrix["models"].items():
        catalog = entry["catalog"]
        claim = catalog["capability_claim_status"]
        economics = catalog["economics_status"]
        if claim in {"inferred_hold", "hold"} or economics != "calculable" or entry.get("status") == "EXCLUDED":
            reason = catalog["capability_claim_reason"] if claim in {"inferred_hold", "hold"} else "Official price/rate unavailable for one or more cells."
            hold_rows.append((name, "EXCLUDED" if entry.get("status") == "EXCLUDED" else "HOLD", economics, reason))
        if name in claim_model_names:
            claim_rows.append((name, claim, economics))
    lines = [
        "# Cache economics — V6 offline extrapolation",
        "",
        f"**Recommendation:** use the conservative **zero-hit** checkpoint. V6 measured `cached_tokens=0`; the {CHECKPOINT_INPUT:,}-input checkpoint costs {_fmt_usd(checkpoint['cost_usd'])}, and measured 11.15% input reduction saves {_fmt_usd(post['savings_per_resume_usd'])} per post-expiry resume (integer break-even: **{post['break_even_resumes']} resumes**).",
        "",
        "No provider calls, credentials, transcript/request/message-body reads, or content inspection are used. Prices are a dated Standard/global snapshot.",
        "The machine-readable JSON matrix carries per-case checkpoint economics for every priced window, including Anthropic 5m and 1h variants.",
        "",
        "## Measured V6 replay",
        "",
        "|Fact|Value|",
        "|-|-|",
        f"|Checkpoint input/output|{CHECKPOINT_INPUT:,} / {CHECKPOINT_OUTPUT:,} tokens|",
        "|Checkpoint read/write|0 / 0 tokens|",
        f"|Checkpoint cost|{_fmt_usd(checkpoint['cost_usd'])}|",
        f"|Baseline → adaptive resume input|{BASELINE_RESUME_INPUT:,} → {ADAPTIVE_RESUME_INPUT:,} ({post['reduction_ratio'] * 100:.2f}% reduction)|",
        f"|Immediately prior warm request input/read|{WARM_INPUT:,} / {WARM_READ:,} tokens|",
        f"|Modeled partial ratio|{WARM_READ:,}/{CHECKPOINT_INPUT:,} = {PARTIAL_RATIO:.9f}|",
        "",
        "## Checkpoint case comparison (measured 35k)",
        "",
        "|Case|Ordinary|Read|Write|Cost|",
        "|-|-|-|-|-|",
    ]
    for name in ("zero_hit", "measured_partial_read", "full_read", "fresh_write"):
        case = cases[name]
        lines.append(f"|{name}|{case.get('ordinary_input_tokens', 'HOLD')}|{case.get('cache_read_tokens', 0)}|{case.get('cache_write_tokens', 0)}|{_fmt_usd(case.get('cost_usd'))}|")
    lines += [
        "",
        "## Cross-provider 35k economics",
        "",
        "|Model / price group|Zero-hit cost|Measured reduction BE|Claim|Economics|",
        "|-|-|-|-|-|",
    ]
    for label, model_name in cross_models:
        model = _model_definition(model_name)
        row = _window_row(matrix, model_name)
        case = _case_for(row, model)
        lines.append(f"|{label}|{_fmt_usd(case.get('cost_usd'))}|{_break_even_for(row) or 'HOLD'}|{model['capability_claim_status']}|{model['economics_status']}|")
    lines += [
        "",
        "## Largest supported window",
        "",
        "|Model / price group|Effective input|Zero-hit cost|Measured reduction BE|",
        "|-|-|-|-|",
    ]
    for label, model_name in cross_models:
        model = _model_definition(model_name)
        row = _largest_supported_row(matrix, model_name)
        case = _case_for(row, model)
        lines.append(f"|{label}|{row.get('effective_input_tokens') if row else 'HOLD'}|{_fmt_usd(case.get('cost_usd'))}|{_break_even_for(row) or 'HOLD'}|")
    lines += [
        "",
        "## Anthropic 5m vs 1h fresh write (35k)",
        "",
        "The 1h write rate is 2× base input (not 2× the 5m write rate).",
        "",
        "|Price group|5m fresh write|1h fresh write|",
        "|-|-|-|",
    ]
    for label, model_name in cross_models[3:]:
        model = _model_definition(model_name)
        row = _window_row(matrix, model_name)
        if model["provider"] != "anthropic":
            continue
        five = _case_for(row, model, "fresh_write", "5m")
        one = _case_for(row, model, "fresh_write", "1h")
        lines.append(f"|{label}|{_fmt_usd(five.get('cost_usd'))}|{_fmt_usd(one.get('cost_usd'))}|")
    lines += [
        "",
        "## Reduction and break-even curve (Terra)",
        "",
        "|Reduction|Compacted input|Savings/resume|BE resumes|",
        "|-|-|-|-|",
    ]
    for row in curve:
        if row.get("status") == "OK":
            lines.append(f"|{row['reduction_percent']:.2f}%|{row['compacted_input_tokens']:,}|{_fmt_usd(row['savings_per_resume_usd'])}|{row['break_even_resumes']}|")
    lines += [
        "",
        "![Break-even curve](break_even.svg)",
        "",
        "## Terra window and 10M summary",
        "",
        "GPT-5.6 Terra has a 922,000 max-input ceiling; a requested 1M OpenAI input is HOLD and never priced. Anthropic 1M rows use context minus output.",
        "",
        "|Window|Zero-hit checkpoint|Measured reduction BE|",
        "|-|-|-|",
    ]
    for row in terra_windows:
        if row.get("status") != "OK" or not row.get("cache_cases"):
            continue
        zero = row["cache_cases"]["zero_hit"]
        requested_label = f"{row['requested_input_tokens']:,}" if row.get("requested_input_tokens") is not None else "ceiling"
        lines.append(f"|{requested_label} → {row.get('effective_input_tokens'):,}|{_fmt_usd(zero.get('cost_usd'))}|{_break_even_for(row) or 'HOLD'}|")
    lines += [
        "",
        "|Cycle window|Full cycles|Remainder|10M checkpoint cost|11.15%-ratio net @10|",
        "|-|-|-|-|-|",
    ]
    for row in terra["cumulative_10m"]:
        if row.get("status") != "OK":
            continue
        measured_cycle = next((item for item in row["economics_by_reduction"] if item.get("reduction_ratio") == float(REDUCTIONS[0])), None)
        net10 = measured_cycle["aggregate_net_usd_by_resume_count"].get("10") if measured_cycle else None
        lines.append(f"|{row['cycle_window_tokens']:,}|{row['full_cycles']:,}|{row['remainder_tokens']:,}|{_fmt_usd(row['aggregate_checkpoint_cost_usd'])}|{_fmt_usd(net10)}|")
    lines += [
        "",
        "## Deployment claim vs calculable economics",
        "",
        "|Model|Capability claim|Economics|",
        "|-|-|-|",
    ]
    for name, claim, economics in claim_rows:
        lines.append(f"|{name}|{claim}|{economics}|")
    lines += [
        "",
        "## Deployment claim HOLD / exclusions",
        "",
        "|Model|Claim status|Economics|Reason|",
        "|-|-|-|-|",
    ]
    for name, status, economics, reason in hold_rows:
        lines.append(f"|{name}|{status}|{economics}|{reason}|")
    lines += [
        "",
        "## Formulas and assumptions",
        "",
        "- `checkpoint = ordinary input + cache read/write bins + output`.",
        "- `savings = baseline uncached input cost − compacted uncached input cost`; pricing tier is re-evaluated for each input independently.",
        "- `net(N) = N × savings − checkpoint`; `BE = ceil(checkpoint / savings)` and is the minimum integer with non-negative net.",
        "- Capability/deployment claims are separate from calculable economics; a claim HOLD does not suppress a priced cell, while missing rates or limits produce cell-level HOLD.",
        "- OpenAI GPT-5.6 long tier applies to input/read/write above 272k (2×) and output (1.5×). Anthropic has no long surcharge; its 1M context is total context.",
        "- Anthropic 1h fresh-write rate is 2× base input; 5m/1h compaction iteration bins are modeled, not V6-measured.",
        "- Anthropic US-only 1.1× pricing is a secondary sensitivity; the primary matrix uses global routing.",
        "",
        "## Sources",
        "",
        f"- [OpenAI pricing]({OPENAI_PRICING}), [model catalog]({OPENAI_MODELS}), [prompt caching]({OPENAI_CACHE}), [compaction]({OPENAI_COMPACTION}), [compact API reference]({OPENAI_COMPACTION_API})",
        f"- [Anthropic pricing]({ANTHROPIC_PRICING}), [model overview]({ANTHROPIC_MODELS}), [prompt caching]({ANTHROPIC_CACHE}), [compaction]({ANTHROPIC_COMPACTION})",
    ]
    return "\n".join(lines) + "\n"


def render_svg(matrix: dict[str, Any]) -> str:
    curve = matrix["models"]["gpt-5.6-terra"]["windows"]["windows"][0]["reduction_curve"]
    rows = [row for row in curve if row.get("status") == "OK"]
    width, height = 1000, 540
    left, top, plot_w, plot_h = 100, 80, 620, 350
    checkpoint = float(matrix["models"]["gpt-5.6-terra"]["windows"]["windows"][0]["cache_cases"]["zero_hit"]["cost_usd"])
    values = [-checkpoint]
    values.extend(n * float(row["savings_per_resume_usd"]) - checkpoint for row in rows for n in range(1, 21))
    ymin, ymax = min(0.0, min(values)), max(0.0, max(values))
    padding = max((ymax - ymin) * 0.08, 0.01)
    ymin -= padding
    ymax += padding
    span = ymax - ymin

    def fmt_usd(value: float) -> str:
        return f"${value:,.2f}"

    def point(n: int, value: float) -> str:
        x = left + plot_w * n / 20
        y = top + plot_h * (ymax - value) / span
        return f"{x:.1f},{y:.1f}"
    colors = ("#0b6e4f", "#137cbd", "#8246af", "#bc5a1b", "#ba1b1b", "#444444")
    paths = []
    for index, row in enumerate(rows):
        savings = float(row["savings_per_resume_usd"])
        points = [point(0, -checkpoint)] + [point(n, n * savings - checkpoint) for n in range(1, 21)]
        paths.append(f'<polyline fill="none" stroke="{colors[index]}" stroke-width="2.5" stroke-linejoin="round" points="{" ".join(points)}"/>')

    ticks = tuple(ymin + (ymax - ymin) * index / 4 for index in range(5))
    tick_lines = []
    for value in ticks:
        y = top + plot_h * (ymax - value) / span
        tick_lines.append(f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" stroke="#e5e7eb"/>')
        tick_lines.append(f'<text x="{left - 12}" y="{y + 4:.1f}" text-anchor="end" font-size="12" fill="#374151">{fmt_usd(value)}</text>')
    zero_y = top + plot_h * (ymax / span)
    tick_lines.append(f'<text x="{left - 12}" y="{zero_y + 4:.1f}" text-anchor="end" font-size="12" fill="#111827">{fmt_usd(0.0)}</text>')
    x_ticks = []
    for value in (0, 5, 10, 15, 20):
        x = left + plot_w * value / 20
        x_ticks.append(f'<line x1="{x:.1f}" y1="{top + plot_h}" x2="{x:.1f}" y2="{top + plot_h + 7}" stroke="#333"/>')
        x_ticks.append(f'<text x="{x:.1f}" y="{top + plot_h + 25}" text-anchor="middle" font-size="12" fill="#374151">{value}</text>')
    legend = ['<text x="780" y="92" font-size="14" font-weight="bold" fill="#111827">Reduction</text>']
    for index, (row, color) in enumerate(zip(rows, colors)):
        y = 120 + index * 38
        legend.append(f'<line x1="780" y1="{y - 5}" x2="810" y2="{y - 5}" stroke="{color}" stroke-width="3"/>')
        legend.append(f'<text x="820" y="{y}" font-size="13" fill="#374151">{row["reduction_percent"]:.2f}% reduction</text>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        '<title>GPT-5.6 Terra 35k zero-hit net by future resumes</title>'
        f'<desc>Net dollars after a zero-hit checkpoint for six input-reduction scenarios, from zero through twenty future resumes.</desc>'
        '<rect width="100%" height="100%" fill="white"/>'
        '<text x="100" y="36" font-size="20" font-weight="bold" fill="#111827">GPT-5.6 Terra — 35k zero-hit net by future resumes</text>'
        + "".join(tick_lines)
        + f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#333"/><line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" stroke="#333"/><line x1="{left}" y1="{zero_y:.1f}" x2="{left + plot_w}" y2="{zero_y:.1f}" stroke="#111827" stroke-dasharray="6 4" stroke-width="1.5"/>'
        + "".join(x_ticks)
        + "".join(paths)
        + '<text x="410" y="500" text-anchor="middle" font-size="14" fill="#111827">Future resumes (N)</text>'
        + '<text x="28" y="255" text-anchor="middle" font-size="14" fill="#111827" transform="rotate(-90 28 255)">Net USD</text>'
        + "".join(legend)
        + '</svg>\n'
    )


def write_artifacts(matrix: dict[str, Any], out_dir: Path = OUT_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "economics.json").write_text(json.dumps(matrix, separators=(",", ":"), sort_keys=True) + "\n")
    (out_dir / "report.md").write_text(render_report(matrix))
    (out_dir / "break_even.svg").write_text(render_svg(matrix))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=EVIDENCE)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)
    facts = load_evidence(args.evidence)
    matrix = build_matrix(facts)
    write_artifacts(matrix, args.out_dir)
    print(args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
