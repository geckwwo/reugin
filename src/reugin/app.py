from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from types import SimpleNamespace
from typing import Any

from . import _context
from ._meta import VERSION
from .errors import HTTPError
from .request import ClientDisconnected, Request, read_body
from .response import Response, error_page, redirect, to_response
from .routes import WEBSOCKET, Handler, Registry, Routes, check_handler, check_prefix
from .routing import Route, Router
from .rpc import RPCFunction, call_rpc
from .types import ASGIApp, LifespanHandler, Receive, Scope, Send
from .websocket import WebSocket, WebSocketHandler

logger = logging.getLogger("reugin")

type ErrorHandler = Callable[[Request, Any], Awaitable[object]]
"""`async def page(req: Request, error: HTTPError) -> ...`, or the exception type it was registered for."""


def route_path(scope: Scope) -> str:
    """The path inside this app: without the root_path it's mounted at, if the server included it."""
    path: str = scope["path"]
    root: str = scope.get("root_path", "")
    if root and (path == root or path.startswith(root + "/")):
        return path[len(root) :] or "/"
    return path


class Reugin(Registry):
    """An ASGI app: routes, WebSocket routes, RPC functions and error pages in one table.

    `max_request_body`: larger request bodies get a 413 (negative for no limit).
    `rpc_path`: where `@app.rpc` functions are served.
    """

    def __init__(self, *, max_request_body: int = 256 * 1024, rpc_path: str = "/_reugin/rpc") -> None:
        self.max_request_body = max_request_body
        self.rpc_path = rpc_path.rstrip("/")
        self.state = SimpleNamespace()
        """Anything the app keeps between requests, such as a database set up `@app.on_startup`."""
        self.router: Router[Handler, WebSocketHandler] = Router()
        self.mounts: list[tuple[str, ASGIApp]] = []
        self.rpcs: dict[str, RPCFunction[..., Any]] = {}
        self.error_handlers: dict[int | type[Exception], ErrorHandler] = {}
        self.startup_handlers: list[LifespanHandler] = []
        self.shutdown_handlers: list[LifespanHandler] = []

    # Registering

    def route[H: Handler](self, path: str, methods: Iterable[str] = ("GET",)) -> Callable[[H], H]:
        methods = list(methods)
        params = Route[object, object].compile(path).params

        def register(handler: H) -> H:
            check_handler(handler, params, f"{'/'.join(methods)} {path}")
            self.router.add_http(path, methods, handler)
            return handler

        return register

    def websocket[W: WebSocketHandler](self, path: str) -> Callable[[W], W]:
        params = Route[object, object].compile(path).params

        def register(handler: W) -> W:
            check_handler(handler, params, f"WebSocket {path}", WEBSOCKET)
            self.router.add_websocket(path, handler)
            return handler

        return register

    def rpc[**P, R](self, fn: Callable[P, Awaitable[R]]) -> RPCFunction[P, R]:
        rpc = RPCFunction(fn)
        self._add_rpc(rpc)
        return rpc

    def _add_rpc(self, rpc: RPCFunction[..., Any]) -> None:
        if rpc.name in self.rpcs:
            raise ValueError(f"an RPC function named {rpc.name!r} is already registered")
        if not self.rpcs:
            self.router.add_http(f"{self.rpc_path}/{{name}}", ["POST"], call_rpc)
        if rpc.app is None:
            rpc.app = self
        self.rpcs[rpc.name] = rpc

    def include(self, routes: Routes) -> None:
        """Add a group of routes made with `reugin.Routes`, usually in another module."""
        for path, methods, handler in routes.http:
            self.route(path, methods)(handler)
        for path, handler in routes.websockets:
            self.websocket(path)(handler)
        for rpc in routes.rpcs:
            self._add_rpc(rpc)
        self.startup_handlers += routes.startup_handlers
        self.shutdown_handlers += routes.shutdown_handlers

    def error[E: ErrorHandler](self, key: int | type[Exception]) -> Callable[[E], E]:
        """The page for an error status (`@app.error(404)`), or for an exception type (`@app.error(KeyError)`).

        It returns what a route does; the status is the error's unless it returns a Response.
        """

        if isinstance(key, type) and issubclass(key, HTTPError):
            raise ValueError("pages for HTTPError go by status: @app.error(404)")

        def register(handler: E) -> E:
            self.error_handlers[key] = handler
            return handler

        return register

    def mount(self, prefix: str, app: ASGIApp) -> None:
        """Hand every request under `prefix` to another ASGI app, with root_path set to the prefix.

        A mounted Reugin app's startup and shutdown handlers run with this app's. Other ASGI apps
        don't get startup and shutdown events.
        """
        self.mounts.append((check_prefix(prefix, "mount"), app))

    def on_startup[F: LifespanHandler](self, fn: F) -> F:
        self.startup_handlers.append(fn)
        return fn

    def on_shutdown[F: LifespanHandler](self, fn: F) -> F:
        self.shutdown_handlers.append(fn)
        return fn

    def lifespan_handlers(self) -> tuple[list[LifespanHandler], list[LifespanHandler]]:
        """Startup and shutdown handlers, with those of mounted Reugin apps: they start after this
        app's and stop before them."""
        startup, shutdown = list(self.startup_handlers), list[LifespanHandler]()
        for _, app in self.mounts:
            if isinstance(app, Reugin):
                mounted_startup, mounted_shutdown = app.lifespan_handlers()
                startup += mounted_startup
                shutdown = mounted_shutdown + shutdown
        shutdown += self.shutdown_handlers
        return list(dict.fromkeys(startup)), list(dict.fromkeys(shutdown))

    # Serving

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        match scope["type"]:
            case "http" | "websocket":
                path = route_path(scope)
                for prefix, app in self.mounts:
                    if path == prefix or path.startswith(prefix + "/"):
                        root = scope.get("root_path", "") + prefix
                        rest = path[len(prefix) :]
                        await app({**scope, "root_path": root, "path": root + rest}, receive, send)
                        return
                root_token = _context.root_path.set(scope.get("root_path", ""))
                app_token = _context.app.set(self)
                try:
                    if scope["type"] == "http":
                        await self._http(scope, path, receive, send)
                    else:
                        await self._websocket(scope, path, receive, send)
                finally:
                    _context.app.reset(app_token)
                    _context.root_path.reset(root_token)
            case "lifespan":
                await self._lifespan(receive, send)
            case other:
                raise ValueError(f"Reugin doesn't handle {other!r} events")

    async def _http(self, scope: Scope, path: str, receive: Receive, send: Send) -> None:
        request = Request(scope, self)
        head = request.method == "HEAD"
        try:
            match = self.router.match_http(path, request.method)
            if match.handler is not None:
                request.path_params = match.params
                request.body = await read_body(receive, self.max_request_body)
                response = to_response(await match.handler(request, **match.params))
            elif match.allowed:
                raise HTTPError(405, headers={"allow": ", ".join(sorted(match.allowed))})
            elif (location := self._without_slash(scope, path, request.method)) is not None:
                response = redirect(location, 307)
            else:
                raise HTTPError(404)
            response.start_message(None)  # header problems become a 500 page, not a broken response
        except ClientDisconnected:
            return
        except Exception as e:
            response = await self._error_response(request, e)
        await response.send(send, head=head, receive=receive)

    def _without_slash(self, scope: Scope, path: str, method: str) -> str | None:
        """For `/notes/` when only `/notes` has a route: where to send the browser instead."""
        trimmed = path.rstrip("/")
        if trimmed == path or not trimmed or self.router.match_http(trimmed, method).handler is None:
            return None
        query: str = scope.get("query_string", b"").decode("latin-1")
        return scope.get("root_path", "") + trimmed + (f"?{query}" if query else "")

    async def _error_response(self, request: Request, exc: Exception) -> Response:
        if isinstance(exc, HTTPError):
            error = exc
        else:
            handler = next((self.error_handlers[c] for c in type(exc).__mro__ if c in self.error_handlers), None)
            if handler is not None:
                try:
                    return to_response(await handler(request, exc), 500)
                except Exception:
                    logger.exception("The error page for %s failed", type(exc).__name__)
            else:
                logger.error("Error while handling %s %s", request.method, request.path, exc_info=exc)
            error = HTTPError(500)
            error.__cause__ = exc

        response: Response | None = None
        if (page := self.error_handlers.get(error.status)) is not None:
            try:
                response = to_response(await page(request, error), error.status)
            except Exception:
                logger.exception("The %d page failed", error.status)
        if response is None:
            response = error_page(error.status, error.detail)
        response.headers += [(name.lower(), value) for name, value in error.headers.items()]
        return response

    async def _websocket(self, scope: Scope, path: str, receive: Receive, send: Send) -> None:
        if (await receive())["type"] != "websocket.connect":
            return
        found = self.router.match_websocket(path)
        if found is None:
            await send({"type": "websocket.close", "code": 1000})  # before accepting: the server answers 403
            return
        handler, params = found
        await WebSocket(scope, self, send, params).run(handler, receive)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        startup, shutdown = self.lifespan_handlers()
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                logger.info("Reugin %s is starting up", VERSION)
                try:
                    for handler in startup:
                        await handler()
                except Exception as e:
                    logger.exception("A startup handler failed")
                    await send({"type": "lifespan.startup.failed", "message": repr(e)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                try:
                    for handler in shutdown:
                        await handler()
                except Exception as e:
                    logger.exception("A shutdown handler failed")
                    await send({"type": "lifespan.shutdown.failed", "message": repr(e)})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return
