"""Live score updates: the hub, the stream, who may listen, and the idle clock."""

import asyncio
import http.client
import re
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from pathlib import Path
from typing import Self

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import __main__ as app_main
from app.activity import is_event_stream_path
from app.live import GameHub, game_version, sse_message, watch_game
from app.main import create_app
from app.store import GameStore
from dutch_blitz_host.idle import last_request_epoch_in_log
from tests.fakes import FakeVerifier

OWNER = "user_owner"
BO = "user_bo"
OUTSIDER = "user_out"


def auth(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer user:{user}"}


def make_store(tmp_path: Path) -> tuple[GameStore, int, dict[str, int]]:
    store = GameStore(str(tmp_path / "live.sqlite"))
    store.init()
    game_id = store.create_game(["Ada", "Bo"], 75, owner_id=OWNER)
    game = store.get_game(game_id, OWNER)
    assert game is not None
    return store, game_id, {player.name: player.id for player in game.players}


def save_round(store: GameStore, game_id: int, ids: dict[str, int], ada: int = 5) -> None:
    store.record_round(game_id, {ids["Ada"]: (ada, 0), ids["Bo"]: (3, 1)}, owner_id=OWNER)


def version_of(store: GameStore, game_id: int, user: str = OWNER) -> str:
    game = store.get_game(game_id, user)
    assert game is not None
    return game_version(game)


# --- the version fingerprint -------------------------------------------------


def test_version_changes_with_everything_the_page_shows(tmp_path):
    store, game_id, ids = make_store(tmp_path)
    seen = {version_of(store, game_id)}
    assert version_of(store, game_id) in seen  # stable while nothing changes

    save_round(store, game_id, ids)
    seen.add(version_of(store, game_id))
    store.replace_last_round(game_id, {ids["Ada"]: (9, 0), ids["Bo"]: (3, 1)}, owner_id=OWNER)
    seen.add(version_of(store, game_id))
    store.set_invite(game_id, owner_id=OWNER, mode="create")
    seen.add(version_of(store, game_id))
    token = store.set_invite(game_id, owner_id=OWNER, mode="rotate")
    seen.add(version_of(store, game_id))
    assert token is not None
    store.join_game(token, ids["Bo"], user_id=BO)
    seen.add(version_of(store, game_id))
    store.revoke_seat(game_id, ids["Bo"], owner_id=OWNER)
    # Removing the seat puts the game back exactly as it was before Bo joined.
    assert version_of(store, game_id) in seen
    store.rename_player(game_id, ids["Ada"], "Adele", owner_id=OWNER)
    seen.add(version_of(store, game_id))
    assert len(seen) == 7

    # Undoing a round returns to a state this page has already shown.
    before = version_of(store, game_id)
    save_round(store, game_id, ids, ada=1)
    store.undo_last_round(game_id, owner_id=OWNER)
    assert version_of(store, game_id) == before


def test_version_is_the_same_for_every_viewer_and_hides_secrets(tmp_path):
    store, game_id, ids = make_store(tmp_path)
    token = store.set_invite(game_id, owner_id=OWNER, mode="create")
    assert token is not None
    store.join_game(token, ids["Bo"], user_id=BO)
    assert version_of(store, game_id, OWNER) == version_of(store, game_id, BO)
    version = version_of(store, game_id)
    assert re.fullmatch(r"[0-9a-f]{16}", version)
    assert token not in version and OWNER not in version


# --- the hub -----------------------------------------------------------------


def test_publish_from_a_worker_thread_wakes_only_that_games_streams():
    async def scenario() -> tuple[bool, bool]:
        hub = GameHub()
        mine = hub.subscribe(1)
        other = hub.subscribe(2)
        threading.Thread(target=hub.publish, args=(1,)).start()
        return await mine.wait(2), await other.wait(0.05)

    assert asyncio.run(scenario()) == (True, False)


def test_two_publishes_before_a_wait_make_one_wakeup_and_none_are_lost():
    async def scenario() -> list[bool]:
        hub = GameHub()
        sub = hub.subscribe(1)
        hub.publish(1)
        hub.publish(1)
        await asyncio.sleep(0.01)
        first = await sub.wait(0.2)
        second = await sub.wait(0.05)
        hub.publish(1)
        await asyncio.sleep(0.01)
        third = await sub.wait(0.2)
        return [first, second, third]

    assert asyncio.run(scenario()) == [True, False, True]


def test_the_hub_counts_streams_and_enforces_its_limits():
    async def scenario() -> None:
        hub = GameHub(max_streams=3, max_per_game=2)
        a = hub.subscribe(1)
        b = hub.subscribe(1)
        assert hub.count() == 2 and hub.count(1) == 2
        assert not hub.has_room(1)
        assert hub.has_room(2)
        c = hub.subscribe(2)
        assert not hub.has_room(2)
        for sub in (a, b, c):
            hub.unsubscribe(sub)
        hub.unsubscribe(a)  # twice is harmless
        assert hub.count() == 0 and hub.has_room(1)

    asyncio.run(scenario())


# --- the stream body ---------------------------------------------------------


async def collect(stream: AsyncGenerator[str], count: int, timeout: float = 3.0) -> list[str]:
    seen: list[str] = []

    async def pull() -> None:
        async for chunk in stream:
            seen.append(chunk)
            if len(seen) == count:
                return

    await asyncio.wait_for(pull(), timeout)
    return seen


def test_a_stream_reports_the_version_then_only_real_changes(tmp_path):
    store, game_id, ids = make_store(tmp_path)

    async def scenario() -> list[str]:
        hub = GameHub(heartbeat=30)
        stream = watch_game(hub, store, game_id, OWNER)
        out = await collect(stream, 2)  # retry hint, then the first version
        hub.publish(game_id)  # nothing changed: no message
        await asyncio.sleep(0.1)
        await asyncio.to_thread(save_round, store, game_id, ids)
        hub.publish(game_id)
        out += await collect(stream, 1)
        await stream.aclose()
        assert hub.count() == 0
        return out

    out = asyncio.run(scenario())
    first = version_of(store, game_id)
    assert out[0] == "retry: 3000\n\n"
    assert out[1] == sse_message("version", out[1].split("data: ")[1].strip())
    assert out[1] != out[2]
    assert out[2] == sse_message("version", first)


def test_a_change_made_while_the_stream_is_reading_is_still_reported(tmp_path):
    store, game_id, ids = make_store(tmp_path)

    async def scenario() -> str:
        hub = GameHub(heartbeat=30)
        stream = watch_game(hub, store, game_id, OWNER)
        await collect(stream, 2)
        # Saved and announced while nobody is waiting on the stream yet.
        save_round(store, game_id, ids)
        hub.publish(game_id)
        (message,) = await collect(stream, 1)
        await stream.aclose()
        return message

    assert asyncio.run(scenario()) == sse_message("version", version_of(store, game_id))


def test_an_idle_stream_repeats_its_version_as_a_heartbeat(tmp_path):
    store, game_id, _ids = make_store(tmp_path)

    async def scenario() -> list[str]:
        hub = GameHub(heartbeat=0.05)
        stream = watch_game(hub, store, game_id, OWNER)
        out = await collect(stream, 4)
        await stream.aclose()
        return out

    out = asyncio.run(scenario())
    assert out[1] == out[2] == out[3] == sse_message("version", version_of(store, game_id))


def test_a_stream_tells_a_removed_viewer_and_stops(tmp_path):
    store, game_id, ids = make_store(tmp_path)
    token = store.set_invite(game_id, owner_id=OWNER, mode="create")
    assert token is not None
    store.join_game(token, ids["Bo"], user_id=BO)

    async def scenario() -> list[str]:
        hub = GameHub(heartbeat=30)
        stream = watch_game(hub, store, game_id, BO)
        out = await collect(stream, 2)
        store.revoke_seat(game_id, ids["Bo"], owner_id=OWNER)
        hub.publish(game_id)
        out += await collect(stream, 1)
        with pytest.raises(StopAsyncIteration):
            await stream.__anext__()
        assert hub.count() == 0
        return out

    assert asyncio.run(scenario())[-1] == sse_message("gone")


def test_a_stream_ends_itself_after_its_maximum_age_and_on_hub_close(tmp_path):
    store, game_id, _ids = make_store(tmp_path)

    async def scenario() -> tuple[list[str], list[str]]:
        aged = GameHub(heartbeat=30, max_age=0.1)
        out = [chunk async for chunk in watch_game(aged, store, game_id, OWNER)]

        closing = GameHub(heartbeat=30)
        stream = watch_game(closing, store, game_id, OWNER)
        await collect(stream, 2)
        closing.close()
        rest = [chunk async for chunk in stream]
        assert closing.count() == 0
        return out, rest

    out, rest = asyncio.run(scenario())
    assert out[-1] == sse_message("reconnect")
    assert rest == []


# --- who may listen (no streaming needed) ------------------------------------


@pytest.fixture
def client(tmp_path):
    application = create_app(str(tmp_path / "web.sqlite"), verifier=FakeVerifier())
    with TestClient(application) as test_client:
        yield test_client


def start_game(client: TestClient, user: str = OWNER) -> str:
    response = client.post(
        "/games",
        data={"target_score": "75", "player_name": ["Ada", "Bo"]},
        headers=auth(user),
        follow_redirects=False,
    )
    assert response.status_code == 303
    return response.headers["location"]


def test_the_stream_needs_a_sign_in(client):
    location = start_game(client)
    response = client.get(f"{location}/events", headers={"Accept": "text/event-stream"})
    assert response.status_code == 401
    assert "text/event-stream" not in response.headers["content-type"]


def test_the_stream_is_hidden_from_people_who_cannot_see_the_game(client):
    location = start_game(client)
    assert client.get(location, headers=auth(OUTSIDER)).status_code == 404
    assert client.get(f"{location}/events", headers=auth(OUTSIDER)).status_code == 404
    assert client.get("/games/999/events", headers=auth(OWNER)).status_code == 404
    assert client.get("/games/not-a-number/events", headers=auth(OWNER)).status_code == 422


def test_a_full_hub_answers_503_and_asks_to_retry(client):
    location = start_game(client)
    client.app.state.hub.max_streams = 0
    response = client.get(f"{location}/events", headers=auth(OWNER))
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"


def test_the_game_page_carries_the_version_the_stream_will_report(client):
    location = start_game(client)
    page = client.get(location, headers=auth(OWNER)).text
    store = client.app.state.store
    game = store.get_game(int(location.rsplit("/", 1)[1]), OWNER)
    assert f'data-version="{game_version(game)}"' in page
    assert 'role="status"' in page and "data-live-status" in page
    # The link carries a content hash (?v=...) so Cloudflare does not serve a stale copy.
    assert re.search(r'<script src="/static/live\.js\?v=[0-9a-f]{10}"></script>', page)
    assert "data-editing" not in page
    assert client.get("/static/live.js").status_code == 200
    # The home page does not open a stream.
    assert "live.js" not in client.get("/", headers=auth(OWNER)).text


def test_routes_announce_changes_to_the_hub(client):
    location = start_game(client)
    game_id = int(location.rsplit("/", 1)[1])
    hub = client.app.state.hub
    published: list[int] = []
    hub.publish = published.append
    page = client.get(location, headers=auth(OWNER)).text
    ada, bo = re.findall(r'name="dutch_(\d+)"', page)
    counts = {f"dutch_{ada}": "5", f"blitz_{ada}": "0", f"dutch_{bo}": "3", f"blitz_{bo}": "1"}

    def post(path: str, data: dict[str, str] | None = None) -> int:
        reply = client.post(
            f"{location}{path}", data=data or {}, headers=auth(OWNER), follow_redirects=False
        )
        return int(reply.status_code)

    assert post("/rounds", {**counts, "round_count": "0"}) == 303
    assert post("/rounds/last", {**counts, f"dutch_{ada}": "6", "round_count": "1"}) == 303
    assert post("/invite", {"mode": "create"}) == 303
    assert post(f"/seats/{ada}/claim") == 303
    assert post(f"/seats/{ada}/revoke") == 303
    assert post("/undo", {"round_count": "1"}) == 303
    assert post(f"/players/{ada}/rename", {"name": "Adele"}) == 303
    assert published == [game_id] * 7

    # A refused change announces nothing.
    published.clear()
    assert post("/rounds", {**counts, "round_count": "7"}) == 409
    assert post("/undo", {"round_count": "7"}) == 409
    assert published == []


# --- a real server, a real stream --------------------------------------------


class LiveServer:
    """The app on a real socket. TestClient cannot hold a stream open."""

    def __init__(self, tmp_path: Path, graceful: int = 1) -> None:
        self.db = tmp_path / "server.sqlite"
        self.app = create_app(str(self.db), verifier=FakeVerifier())
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            timeout_graceful_shutdown=graceful,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        deadline = time.time() + 5
        while not self.server.started and time.time() < deadline:
            time.sleep(0.01)
        assert self.server.started
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.app.state.hub.heartbeat = 0.3
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    def request(
        self, method: str, path: str, user: str, body: str | None = None
    ) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = auth(user)
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=headers)
        reply = conn.getresponse()
        text = reply.read().decode("utf-8")
        result = (reply.status, {k.lower(): v for k, v in reply.getheaders()}, text)
        conn.close()
        return result

    def stream(self, path: str, user: str) -> "Stream":
        return Stream(self.port, path, user)


class Stream:
    def __init__(self, port: int, path: str, user: str) -> None:
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.conn.request("GET", path, headers={**auth(user), "Accept": "text/event-stream"})
        self.reply = self.conn.getresponse()

    def next_message(self) -> tuple[str, str]:
        event, data = "message", ""
        while True:
            line = self.reply.readline().decode("utf-8")
            if line == "":
                return "closed", ""
            line = line.rstrip("\r\n")
            if line == "":
                if event != "message" or data:
                    return event, data
                continue
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = line.split(":", 1)[1].strip()

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def live(tmp_path: Path) -> Iterator[LiveServer]:
    with LiveServer(tmp_path) as server:
        yield server


def new_game(live: LiveServer) -> tuple[int, dict[str, int]]:
    store = GameStore(str(live.db))
    game_id = store.create_game(["Ada", "Bo"], 75, owner_id=OWNER)
    game = store.get_game(game_id, OWNER)
    assert game is not None
    return game_id, {player.name: player.id for player in game.players}


def wait_for(condition: Callable[[], bool], seconds: float = 3.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_a_live_stream_delivers_headers_then_a_new_version_when_a_round_is_saved(live):
    game_id, ids = new_game(live)
    stream = live.stream(f"/games/{game_id}/events", OWNER)
    assert stream.reply.status == 200
    headers = {k.lower(): v for k, v in stream.reply.getheaders()}
    assert headers["content-type"].startswith("text/event-stream")
    assert "no-transform" in headers["cache-control"]
    assert headers["x-accel-buffering"] == "no"

    event, first = stream.next_message()
    assert event == "version" and re.fullmatch(r"[0-9a-f]{16}", first)
    # The game page drawn at this moment shows that same version.
    page = live.request("GET", f"/games/{game_id}", OWNER)[2]
    assert f'data-version="{first}"' in page

    # Bo's phone saves a round. The owner's stream hears about it.
    body = f"round_count=0&dutch_{ids['Ada']}=5&blitz_{ids['Ada']}=0&dutch_{ids['Bo']}=3&blitz_{ids['Bo']}=1"
    status, _headers, _text = live.request("POST", f"/games/{game_id}/rounds", OWNER, body)
    assert status == 200 or status == 303
    event, second = stream.next_message()
    assert event == "version" and second != first
    page = live.request("GET", f"/games/{game_id}", OWNER)[2]
    assert f'data-version="{second}"' in page
    stream.close()


def test_a_fresh_stream_reports_what_happened_while_the_page_was_disconnected(live):
    game_id, ids = new_game(live)
    store = GameStore(str(live.db))
    page_version = version_of(store, game_id)
    save_round(store, game_id, ids)  # saved while this viewer's connection was down
    stream = live.stream(f"/games/{game_id}/events", OWNER)
    event, data = stream.next_message()
    assert event == "version"
    assert data != page_version and data == version_of(store, game_id)
    stream.close()


def test_the_heartbeat_keeps_arriving_on_an_idle_stream(live):
    game_id, _ids = new_game(live)
    stream = live.stream(f"/games/{game_id}/events", OWNER)
    versions = [stream.next_message() for _ in range(3)]
    assert {message for message in versions} == {("version", versions[0][1])}
    stream.close()


def test_a_stranger_cannot_open_a_live_stream(live):
    game_id, _ids = new_game(live)
    status, headers, _text = live.request("GET", f"/games/{game_id}/events", OUTSIDER)
    assert status == 404
    assert "text/event-stream" not in headers["content-type"]


def test_a_closed_connection_is_forgotten(live):
    game_id, _ids = new_game(live)
    stream = live.stream(f"/games/{game_id}/events", OWNER)
    stream.next_message()
    assert wait_for(lambda: live.app.state.hub.count(game_id) == 1)
    stream.close()
    assert wait_for(lambda: live.app.state.hub.count(game_id) == 0)


def test_open_streams_do_not_count_as_activity(live, tmp_path):
    game_id, _ids = new_game(live)
    stamp = tmp_path / "last-activity"
    assert live.request("GET", f"/games/{game_id}", OWNER)[0] == 200
    assert stamp.exists()
    before = stamp.read_text()
    time.sleep(0.05)
    for _ in range(3):  # open, hear a heartbeat, and drop, like a reconnecting phone
        stream = live.stream(f"/games/{game_id}/events", OWNER)
        stream.next_message()
        stream.close()
    stream = live.stream(f"/games/{game_id}/events", OWNER)
    stream.next_message()
    stream.next_message()
    assert stamp.read_text() == before
    # Real use still does.
    time.sleep(0.05)
    live.request("GET", "/", OWNER)
    assert stamp.read_text() != before
    stream.close()


def test_a_deploy_is_not_held_up_by_open_streams(tmp_path):
    started = time.time()
    with LiveServer(tmp_path, graceful=1) as server:
        game_id, _ids = new_game(server)
        streams = [server.stream(f"/games/{game_id}/events", OWNER) for _ in range(3)]
        for stream in streams:
            stream.next_message()
        stopping = time.time()
        server.server.should_exit = True
        server.thread.join(10)
        assert not server.thread.is_alive()
        assert time.time() - stopping < 5
    assert time.time() - started < 15


def test_the_launcher_limits_how_long_it_waits_for_open_streams(monkeypatch):
    calls: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.update(kwargs))
    app_main.main()
    assert calls["timeout_graceful_shutdown"] == app_main.GRACEFUL_SHUTDOWN_SECONDS


# --- the idle clock ----------------------------------------------------------


def test_only_the_stream_path_is_exempt_from_activity():
    assert is_event_stream_path("/games/12/events")
    for other in ["/games/12", "/games/12/events/", "/games/x/events", "/games/12/rounds", "/"]:
        assert not is_event_stream_path(other)


def test_the_host_ignores_stream_requests_in_the_caddy_log():
    text = (
        '{"ts": 100, "request": {"uri": "/games/1"}}\n'
        '{"ts": 500, "request": {"uri": "/games/1/events"}}\n'
        '{"ts": 600, "request": {"uri": "/games/42/events?x=1"}}\n'
    )
    assert last_request_epoch_in_log(text) == pytest.approx(100)
    only_streams = '{"ts": 500, "request": {"uri": "/games/1/events"}}\n'
    assert last_request_epoch_in_log(only_streams) is None
