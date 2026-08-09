#!/usr/bin/env python3
"""Fail-closed validator for schema-14 canonical provider-bin accounting."""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import oauth_standalone_schema12_validate as _implementation

_implementation.PLAN_PATH = HERE / "preregistration.oauth.schema14.json"
_implementation.SCHEMA = 14


def main(argv: list[str] | None = None) -> int:
    return _implementation.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
