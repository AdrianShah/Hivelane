"""Numeric relay limits read from the environment, for the modules that own them.

Separate from config.py, which refuses to boot on a bad value: these bounds
only fall back to their default, with a warning.
"""

from __future__ import annotations

import logging
import os


def env_number(name: str, default: float) -> float:
    """A relay-core knob from the environment; a bad value keeps the default."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logging.getLogger(__name__).warning("Ignoring %s=%r: not a number", name, raw)
        return default
    return value if value >= 0 else default
