"""An OrderedDict as a memory with a limit: what was put in last stays longest."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any


def bounded_put(table: OrderedDict, key: Any, value: Any, limit: int) -> None:
    table.pop(key, None)
    table[key] = value
    while len(table) > limit:
        table.popitem(last=False)
