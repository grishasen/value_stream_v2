import inspect
import time
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from valuestream.utils.logger import get_logger

logger = get_logger(__name__)


def timed[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Decorator that logs the execution time of a sync or async function in milliseconds."""

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            """Time an async function call and log the elapsed duration."""
            start = time.time()
            result = await func(*args, **kwargs)
            end = time.time()
            elapsed_ms = (end - start) * 1000
            logger.debug(f"{func.__qualname__} executed in {elapsed_ms:.2f} ms (async)")
            return result

        return cast(Callable[P, R], async_wrapper)

    @wraps(func)
    def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Time a synchronous function call and log the elapsed duration."""
        start = time.time()
        result = func(*args, **kwargs)
        end = time.time()
        elapsed_ms = (end - start) * 1000
        logger.debug(f"{func.__qualname__} executed in {elapsed_ms:.2f} ms")
        return result

    return sync_wrapper
