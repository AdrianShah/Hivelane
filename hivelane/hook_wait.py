"""Work done for a hook that may be gone before it is finished.

An end-of-turn hook can wait most of a minute for its answer. When the person
presses Esc meanwhile, the agent kills the hook, but nothing tells the daemon:
it would go on waiting and then claim a task for an agent that has stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Optional

POLL_SECONDS = 0.25


async def while_connected(
    gone: Callable[[], Awaitable[bool]], work: Coroutine[Any, Any, Any], poll: float = POLL_SECONDS
) -> Optional[Any]:
    """The result of `work`, which is cancelled (and None returned) once
    `gone()` says that whoever asked has hung up."""
    task = asyncio.ensure_future(work)
    try:
        while not (await asyncio.wait({task}, timeout=poll))[0]:
            if await gone():
                return None
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
