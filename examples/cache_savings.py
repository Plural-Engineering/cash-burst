#!/usr/bin/env python3
"""Recalculate one-return Cash Burst savings from measured token usage."""

import argparse
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

MILLION = Decimal("1000000")
CENTS = Decimal("0.01")
DEFAULT_MEASUREMENT = Path(__file__).with_name("long-context-measurements.json")


def costs(checkpoint, input_rate, cached_input_rate, output_rate):
    output = Decimal(checkpoint["output_tokens"]) * output_rate / MILLION
    without = Decimal(checkpoint["input_tokens"]) * input_rate / MILLION + output
    with_cash_burst = (
        Decimal(checkpoint["input_tokens"]) * cached_input_rate / MILLION + output
    )
    return without, with_cash_burst, without - with_cash_burst


def money(value):
    return f"${value.quantize(CENTS, rounding=ROUND_HALF_UP)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("measurement", nargs="?", type=Path, default=DEFAULT_MEASUREMENT)
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--input-rate", type=Decimal, default=Decimal("5"))
    parser.add_argument("--cached-input-rate", type=Decimal, default=Decimal("0.5"))
    parser.add_argument("--output-rate", type=Decimal, default=Decimal("30"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    data = json.loads(args.measurement.read_text(encoding="utf-8"))
    if args.model not in data["models"]:
        parser.error(f"unknown model in fixture: {args.model}")
    checkpoints = data["models"][args.model]["checkpoints"]

    if args.check:
        last = data["models"]["gpt-5.6-sol"]["checkpoints"][-1]
        assert costs(last, Decimal("5"), Decimal("0.5"), Decimal("30")) == (
            Decimal("1.53083"),
            Decimal("0.163235"),
            Decimal("1.367595"),
        )
        assert all(
            row["cached_tokens"] == row["cache_write_tokens"] == 0
            for model in data["models"].values()
            for row in model["checkpoints"]
        )
        print("ok")
        return

    print("|History|Input -> next|Without Cash Burst|With Cash Burst|Saved|")
    print("|-|-:|-:|-:|-:|")
    for checkpoint in checkpoints:
        without, with_cash_burst, saved = costs(
            checkpoint, args.input_rate, args.cached_input_rate, args.output_rate
        )
        print(
            f'|{checkpoint["history_percent"]}% · {checkpoint["sessions"]} sessions · '
            f'{checkpoint["turns"]} turns|{checkpoint["input_tokens"]:,} -> '
            f'{checkpoint["resumed_input_tokens"]:,}|{money(without)}|'
            f'{money(with_cash_burst)}|{money(saved)}|'
        )


if __name__ == "__main__":
    main()
