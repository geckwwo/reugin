from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Reugin

root_path: ContextVar[str] = ContextVar("reugin_root_path", default="")
"""The ASGI root_path of the request being handled, for URLs that pages point back to (RPC calls)."""

app: ContextVar[Reugin | None] = ContextVar("reugin_app", default=None)
"""The app handling the request, for URLs that depend on it (RPC calls)."""
