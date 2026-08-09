#!/usr/bin/env python3
"""Fail-closed validator for the schema-13 OAuth empirical-expiry attempt."""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import oauth_standalone_schema12_validate as _implementation

_implementation.PLAN_PATH = HERE / "preregistration.oauth.schema13.json"
_implementation.SCHEMA = 13


def main(argv: list[str] | None = None) -> int:
    return _implementation.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
