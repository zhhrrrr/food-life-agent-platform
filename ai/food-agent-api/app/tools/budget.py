"""Request-local tool budgets; credentials and mutable budgets are never persisted."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from threading import Lock
from time import monotonic


class ToolBudgetExceeded(RuntimeError):
    pass


class ToolBudget:
    def __init__(self, timeout_seconds: float, max_invocations: int):
        self.timeout_seconds = timeout_seconds
        self.max_invocations = max_invocations
        self.invocations = 0
        self._deadline: float | None = None
        self._lock = Lock()

    def remaining(self) -> float:
        now = monotonic()
        with self._lock:
            if self._deadline is None:
                self._deadline = now + self.timeout_seconds
            deadline = self._deadline
        inherited = CURRENT_TOOL_DEADLINE.get()
        if inherited is not None:
            deadline = min(deadline, inherited)
        return max(0.0, deadline - now)

    def claim(self) -> None:
        if self.remaining() <= 0:
            raise ToolBudgetExceeded("tool time budget exhausted")
        with self._lock:
            if self.invocations >= self.max_invocations:
                raise ToolBudgetExceeded("tool attempt budget exhausted")
            self.invocations += 1


CURRENT_TOOL_BUDGET: ContextVar[ToolBudget | None] = ContextVar("tool_budget", default=None)
CURRENT_TOOL_DEADLINE: ContextVar[float | None] = ContextVar("tool_deadline", default=None)


@contextmanager
def tool_deadline(deadline: float):
    inherited = CURRENT_TOOL_DEADLINE.get()
    token = CURRENT_TOOL_DEADLINE.set(min(deadline, inherited) if inherited is not None else deadline)
    try:
        yield
    finally:
        CURRENT_TOOL_DEADLINE.reset(token)


def bounded_http_timeout(configured: float) -> float:
    """Propagate the tool deadline into the actual HTTP transport."""
    deadline = CURRENT_TOOL_DEADLINE.get()
    if deadline is None:
        return configured
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ToolBudgetExceeded("tool deadline expired before HTTP submission")
    return min(configured, remaining)


def tool_budgeted(function):
    """Share one budget across all tools in a chain/transaction/MCP request."""
    if iscoroutinefunction(function):
        @wraps(function)
        async def async_wrapped(self, *args, **kwargs):
            with _budget_scope(self.settings):
                return await function(self, *args, **kwargs)
        return async_wrapped

    @wraps(function)
    def wrapped(self, *args, **kwargs):
        with _budget_scope(self.settings):
            return function(self, *args, **kwargs)
    return wrapped


@contextmanager
def _budget_scope(settings):
    if CURRENT_TOOL_BUDGET.get() is not None:
        yield
        return
    budget = ToolBudget(settings.tool_budget_seconds, settings.tool_max_invocations)
    token = CURRENT_TOOL_BUDGET.set(budget)
    try:
        yield
    finally:
        CURRENT_TOOL_BUDGET.reset(token)
