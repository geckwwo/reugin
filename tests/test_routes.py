import unittest

import reugin.rhtml as h
from reugin import HTTPError, Request, Reugin, Routes, WebSocket, jsdef
from reugin.browser import alert
from reugin.testing import TestClient


def make_notes() -> Routes:
    notes = Routes(prefix="/notes")
    saved: list[str] = []

    @notes.get("/")
    async def index(req: Request) -> h.Tag:
        return h.Document(h.ul(h.li(note) for note in saved), h.button("Add", onclick=add))

    @notes.get("/{name}")
    async def by_name(req: Request, name: str) -> dict[str, str]:
        return {"route": "name", "name": name}

    @notes.get("/{id:int}")
    async def by_id(req: Request, id: int) -> dict[str, str | int]:
        if id >= len(saved):
            raise HTTPError(404)
        return {"route": "id", "note": saved[id]}

    @notes.rpc
    async def save(text: str) -> int:
        saved.append(text)
        return len(saved)

    @jsdef
    async def add() -> None:
        alert(await save("from the page"))

    @notes.websocket("/live")
    async def live(ws: WebSocket) -> None:
        await ws.send_json({"count": len(saved), "db": ws.app.state.db})

    @notes.on_startup
    async def connect() -> None:
        events.append("notes up")

    @notes.on_shutdown
    async def disconnect() -> None:
        events.append("notes down")

    return notes


events: list[str] = []


def make_app() -> Reugin:
    app = Reugin()

    @app.on_startup
    async def start() -> None:
        app.state.db = "connected"
        events.append("app up")

    @app.on_shutdown
    async def stop() -> None:
        events.append("app down")

    @app.get("/notes/new")
    async def new_note(req: Request) -> dict[str, str]:
        return {"route": "new"}

    @app.post("/notes/{name}")
    async def post_note(req: Request, name: str) -> dict[str, str]:
        return {"posted": name}

    @app.error(404)
    async def not_found(req: Request, error: HTTPError) -> str:
        return "app-wide 404 page"

    app.include(make_notes())
    return app


class RoutesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        events.clear()
        self.app = make_app()

    async def test_one_table_across_groups(self) -> None:
        async with TestClient(self.app) as client:
            self.assertEqual((await client.get("/notes/new")).json(), {"route": "new"})
            self.assertEqual((await client.get("/notes/hello")).json(), {"route": "name", "name": "hello"})
            self.assertEqual((await client.post("/notes/hello")).json(), {"posted": "hello"})
            res = await client.put("/notes/hello")
            self.assertEqual((res.status, res.header("allow")), (405, "GET, HEAD, POST"))

    async def test_app_error_pages_and_state_apply(self) -> None:
        async with TestClient(self.app) as client:
            res = await client.get("/notes/3")
            self.assertEqual((res.status, res.text), (404, "app-wide 404 page"))
            async with client.websocket("/notes/live") as ws:
                self.assertEqual(await ws.recv_json(), {"count": 0, "db": "connected"})

    async def test_rpc_and_page_script(self) -> None:
        async with TestClient(self.app) as client:
            page = (await client.get("/notes")).text
            self.assertIn('"/_reugin/rpc/save"', page)
            self.assertIn("async function add()", page)
            res = await client.rpc(self.app.rpcs["save"], "milk")
            self.assertEqual(res.json(), {"ok": True, "result": 1})
            self.assertEqual((await client.get("/notes/0")).json(), {"route": "id", "note": "milk"})

    async def test_startup_and_shutdown_handlers_join_the_app(self) -> None:
        async with TestClient(self.app):
            self.assertEqual(events, ["app up", "notes up"])
        self.assertEqual(events, ["app up", "notes up", "app down", "notes down"])


class RoutesCheckTest(unittest.TestCase):
    def test_prefix(self) -> None:
        for bad in ("notes", "/notes/"):
            with self.subTest(bad), self.assertRaises(ValueError):
                Routes(prefix=bad)

    def test_handlers_are_checked_when_registered(self) -> None:
        notes = Routes(prefix="/notes")
        with self.assertRaises(TypeError):

            @notes.get("/{id:int}")
            async def note(req: Request) -> str:
                return ""

    def test_handlers_have_to_take_the_request(self) -> None:
        app, notes = Reugin(), Routes(prefix="/notes")
        for registry in (app, notes):
            with (
                self.subTest(registry),
                self.assertRaisesRegex(
                    TypeError, r"take the request first, as in async def root\(req: reugin.Request\)"
                ),
            ):

                @registry.get("/")
                async def root() -> str:
                    return ""

            with (
                self.subTest(registry),
                self.assertRaisesRegex(TypeError, r"take the WebSocket first, .*\(ws: reugin.WebSocket, room\)"),
            ):

                @registry.websocket("/{room}")
                async def live() -> None:
                    pass

        @app.get("/")  # the failed check above left nothing behind
        async def fixed(req: Request) -> str:
            return ""

    def test_paths(self) -> None:
        with self.assertRaisesRegex(ValueError, "must start with /"):
            Routes(prefix="/notes").get("new")
        with self.assertRaisesRegex(ValueError, "must start with /"):
            Reugin().get("new")

    def test_rpc_needs_an_app(self) -> None:
        notes = Routes()

        @notes.rpc
        async def ping() -> str:
            return "pong"

        with self.assertRaises(RuntimeError):
            _ = ping.url
        Reugin().include(notes)
        self.assertEqual(ping.url, "/_reugin/rpc/ping")

    def test_rpc_names_are_app_wide(self) -> None:
        def group() -> Routes:
            notes = Routes(prefix="/notes")

            @notes.rpc
            async def ping() -> str:
                return "notes"

            return notes

        app = Reugin()

        @app.rpc
        async def ping() -> str:
            return "app"

        with self.assertRaises(ValueError):
            app.include(group())


class SharedGroupTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_group_in_two_apps(self) -> None:
        """As when uvicorn's reloader runs main.py as __mp_main__ and then imports it as main: two apps,
        one module-level group."""
        notes = make_notes()
        first, second = Reugin(), Reugin(rpc_path="/api")
        first.include(notes)
        second.include(notes)
        save = first.rpcs["save"]
        self.assertIs(second.rpcs["save"], save)
        for count, (app, url) in enumerate(((first, "/_reugin/rpc/save"), (second, "/api/save")), start=1):
            async with TestClient(app) as client:
                self.assertIn(f'"{url}"', (await client.get("/notes")).text)
                self.assertEqual((await client.post(url, json=["x"])).json(), {"ok": True, "result": count})
        self.assertEqual(save.url, "/_reugin/rpc/save")  # outside a request: the first app


class TrailingSlashTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_trailing_slash_redirects_to_the_route_without_it(self) -> None:
        async with TestClient(make_app()) as client:
            res = await client.get("/notes/?page=2")
            self.assertEqual((res.status, res.header("location")), (307, "/notes?page=2"))
            res = await client.post("/notes/hello/")
            self.assertEqual((res.status, res.header("location")), (307, "/notes/hello"))
            self.assertEqual((await client.get("/nothing/")).status, 404)
            self.assertEqual((await client.get("/notes/hello")).status, 200)


class MountLifespanTest(unittest.IsolatedAsyncioTestCase):
    async def test_mounted_reugin_apps_start_and_stop(self) -> None:
        order: list[str] = []
        app, admin = Reugin(), Reugin()

        @app.on_startup
        async def app_up() -> None:
            order.append("app up")

        @app.on_shutdown
        async def app_down() -> None:
            order.append("app down")

        @admin.on_startup
        async def admin_up() -> None:
            order.append("admin up")

        @admin.on_shutdown
        async def admin_down() -> None:
            order.append("admin down")

        app.mount("/admin", admin)
        app.mount("/again", admin)  # mounted twice: still runs once
        async with TestClient(app):
            pass
        self.assertEqual(order, ["app up", "admin up", "admin down", "app down"])


class GroupPathTest(unittest.IsolatedAsyncioTestCase):
    async def test_slash_is_the_prefix(self) -> None:
        app, notes, root = Reugin(), Routes(prefix="/notes"), Routes()

        @notes.get("/")
        async def index(req: Request) -> str:
            return "notes"

        @notes.get("")
        async def also_index(req: Request) -> str:  # "" means the same path
            return ""

        @notes.post("")
        async def add(req: Request) -> str:
            return "added"

        @root.get("/")
        async def home(req: Request) -> str:
            return "home"

        with self.assertRaisesRegex(ValueError, "GET /notes already has a handler"):
            app.include(notes)

        app, notes = Reugin(), Routes(prefix="/notes")
        notes.get("/")(index)
        notes.post("")(add)
        app.include(notes)
        app.include(root)
        async with TestClient(app) as client:
            self.assertEqual((await client.get("/notes")).text, "notes")
            self.assertEqual((await client.post("/notes")).text, "added")
            self.assertEqual((await client.get("/notes/")).header("location"), "/notes")
            self.assertEqual((await client.get("/")).text, "home")
