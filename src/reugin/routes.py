"""Route groups, for splitting an app across modules.

    # notes.py
    notes = reugin.Routes(prefix="/notes")

    @notes.get("/{id:int}")         # served at /notes/12
    async def note(req, id): ...

    # main.py
    app = reugin.Reugin()
    app.include(notes.notes)

A group takes the same decorators as an app, except `@error` and `mount`, which stay app-wide.
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from .routing import Route
from .rpc import RPCFunction
from .static import StaticFiles
from .types import LifespanHandler
from .websocket import WebSocketHandler

type Handler = Callable[..., Awaitable[object]]
"""`async def handler(req: Request, **params) -> Response | Tag | str | dict | list`"""


REQUEST = ("the request", "req: reugin.Request")
WEBSOCKET = ("the WebSocket", "ws: reugin.WebSocket")


def check_handler(
    handler: Callable[..., object], params: Iterable[str], where: str, first: tuple[str, str] = REQUEST
) -> None:
    """Fail at import, not on the first request, when a handler can't take the request (or the
    WebSocket) and its route's placeholders."""
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return
    params = list(params)
    name = getattr(handler, "__qualname__", repr(handler))
    try:
        signature.bind_partial(None)
    except TypeError:
        what, parameter = first
        example = f"async def {name.rpartition('.')[2]}({', '.join([parameter, *params])})"
        raise TypeError(f"{name} can't handle {where}: it has to take {what} first, as in {example}") from None
    try:
        signature.bind(None, **dict.fromkeys(params))
    except TypeError as e:
        raise TypeError(f"{name} can't handle {where}: {e}") from None


def join_path(prefix: str, path: str) -> str:
    """A group's path under its prefix. `"/"` and `""` are the prefix itself, so `@notes.get("/")` serves `/notes`."""
    if path and not path.startswith("/"):
        raise ValueError(f"route {path!r} must start with /")
    if path in ("", "/"):
        return prefix or "/"
    return prefix + path


def check_prefix(prefix: str, what: str) -> str:
    if not prefix.startswith("/") or prefix.endswith("/"):
        raise ValueError(f"{what} prefix {prefix!r} must start with / and not end with one")
    return prefix


class Registry(ABC):
    """The decorators that apps and route groups share."""

    @abstractmethod
    def route[H: Handler](self, path: str, methods: Iterable[str] = ("GET",)) -> Callable[[H], H]:
        """Handle `methods` at `path`. Placeholders such as `{id:int}` are passed by name."""

    @abstractmethod
    def websocket[W: WebSocketHandler](self, path: str) -> Callable[[W], W]:
        """Handle WebSocket connections to `path`: `async def chat(ws: WebSocket, **params)`."""

    @abstractmethod
    def rpc[**P, R](self, fn: Callable[P, Awaitable[R]]) -> RPCFunction[P, R]:
        """Let the browser call `fn`. Inside a `@jsdef` function, `await fn(...)` sends the call."""

    @abstractmethod
    def on_startup[F: LifespanHandler](self, fn: F) -> F:
        """Run `fn` when the server starts."""

    @abstractmethod
    def on_shutdown[F: LifespanHandler](self, fn: F) -> F:
        """Run `fn` when the server stops."""

    def get[H: Handler](self, path: str) -> Callable[[H], H]:
        return self.route(path, ["GET"])

    def post[H: Handler](self, path: str) -> Callable[[H], H]:
        return self.route(path, ["POST"])

    def put[H: Handler](self, path: str) -> Callable[[H], H]:
        return self.route(path, ["PUT"])

    def patch[H: Handler](self, path: str) -> Callable[[H], H]:
        return self.route(path, ["PATCH"])

    def delete[H: Handler](self, path: str) -> Callable[[H], H]:
        return self.route(path, ["DELETE"])

    def static(self, prefix: str, directory: str | Path) -> None:
        """Serve the files in `directory` under `prefix`: `app.static("/static", "static")`."""
        self.get(f"{prefix.rstrip('/')}/{{path:path}}")(StaticFiles(directory))


class Routes(Registry):
    """A group of routes, WebSocket routes, RPC functions and startup or shutdown handlers, for
    `app.include()`. Its prefix goes in front of every path: with `Routes(prefix="/notes")`,
    `@notes.get("/{id:int}")` is served at `/notes/12` and `@notes.get("/")` at `/notes`.

    Included routes join the app's one table, so the most specific route still wins across groups,
    and the app's error pages and `app.state` apply to them. RPC names stay app-wide, without the prefix.
    """

    def __init__(self, prefix: str = "") -> None:
        self.prefix = check_prefix(prefix, "Routes") if prefix else ""
        self.http: list[tuple[str, list[str], Handler]] = []
        self.websockets: list[tuple[str, WebSocketHandler]] = []
        self.rpcs: list[RPCFunction[..., Any]] = []
        self.startup_handlers: list[LifespanHandler] = []
        self.shutdown_handlers: list[LifespanHandler] = []

    def route[H: Handler](self, path: str, methods: Iterable[str] = ("GET",)) -> Callable[[H], H]:
        methods = list(methods)
        full = join_path(self.prefix, path)

        def register(handler: H) -> H:
            check_handler(handler, Route[object, object].compile(full).params, f"{'/'.join(methods)} {full}")
            self.http.append((full, methods, handler))
            return handler

        return register

    def websocket[W: WebSocketHandler](self, path: str) -> Callable[[W], W]:
        full = join_path(self.prefix, path)

        def register(handler: W) -> W:
            check_handler(handler, Route[object, object].compile(full).params, f"WebSocket {full}", WEBSOCKET)
            self.websockets.append((full, handler))
            return handler

        return register

    def rpc[**P, R](self, fn: Callable[P, Awaitable[R]]) -> RPCFunction[P, R]:
        rpc = RPCFunction(fn)
        if any(other.name == rpc.name for other in self.rpcs):
            raise ValueError(f"an RPC function named {rpc.name!r} is already registered")
        self.rpcs.append(rpc)
        return rpc

    def on_startup[F: LifespanHandler](self, fn: F) -> F:
        self.startup_handlers.append(fn)
        return fn

    def on_shutdown[F: LifespanHandler](self, fn: F) -> F:
        self.shutdown_handlers.append(fn)
        return fn
