"""Live score updates: tell every open game page when its game changes.

How it fits together
--------------------
Each open game page keeps one Server-Sent Events stream
(``GET /games/{id}/events``). When a route changes a game it calls
``GameHub.publish(game_id)``. That only taps every stream for that game on
the shoulder. Each stream then re-reads the game from SQLite, builds a short
"version" fingerprint of what it found, and sends it only if it differs from
the last one it sent. The page compares the version to the one it was drawn
with and decides whether to reload or show a banner (``static/live.js``).

Nothing is stored. The hub is a dictionary in this process, which is enough
because the app runs as one replica (SQLite has one writer).

Why a tap on the shoulder and not the new scores? A tap cannot be stale, and
two taps at once collapse into one re-read. A stream that wakes late still
reports the newest state, and the viewer's own access is checked again on
every wake, so someone whose seat is removed stops receiving updates.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections.abc import AsyncGenerator

from starlette.concurrency import run_in_threadpool

from app.store import Game, GameStore

# A proxy that sees no bytes for a minute or two may close the connection.
# Cloudflare's limit is 100 seconds. The page treats the heartbeat as proof
# the connection is alive and reconnects when it stops arriving.
HEARTBEAT_SECONDS = 15.0
# A stream is ended after this long and the page opens a fresh one. The new
# request is checked against the sign-in cookie again, so a stream cannot
# outlive a sign-out by more than this.
MAX_STREAM_SECONDS = 300.0
MAX_STREAMS = 200
MAX_STREAMS_PER_GAME = 32

STREAM_HEADERS = {
    # no-transform keeps proxies (Cloudflare, Caddy's encode) from compressing
    # and so buffering the stream. X-Accel-Buffering is the nginx spelling.
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}


def game_version(game: Game) -> str:
    """A short fingerprint of everything a game page shows.

    Same game state, same version, for every viewer. It is a hash, so the
    invite token and account ids inside it are not revealed.
    """
    parts: list[object] = [
        game.status,
        game.target_score,
        game.owner_id,
        game.invite_token,
        [(p.id, p.name, p.seat, p.user_id, p.deck_color, p.deck_icon) for p in game.players],
        [
            (r.number, [(e.player_id, e.dutch_cards, e.blitz_left, e.score) for e in r.entries])
            for r in game.rounds
        ],
    ]
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:16]


def sse_message(event: str, data: str = "") -> str:
    """One Server-Sent Events message. ``data`` must not contain newlines."""
    return f"event: {event}\ndata: {data}\n\n"


class Subscription:
    """One open stream. Thread-safe to notify, single-consumer to wait on."""

    def __init__(self, game_id: int, loop: asyncio.AbstractEventLoop) -> None:
        self.game_id = game_id
        self._loop = loop
        self._event = asyncio.Event()

    def notify(self) -> None:
        # Routes that are plain ``def`` run in a worker thread, and an
        # asyncio.Event may only be set from its own loop.
        try:
            self._loop.call_soon_threadsafe(self._event.set)
        except RuntimeError:
            pass  # The loop is already closed. Nothing is listening.

    async def wait(self, timeout: float) -> bool:
        """True when notified, False when ``timeout`` seconds pass first.

        The flag is cleared before returning, so a notify that lands while the
        caller is re-reading the game wakes the next wait right away.
        """
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except TimeoutError:
            return False
        self._event.clear()
        return True


class GameHub:
    """Which streams are open for which game."""

    def __init__(
        self,
        *,
        heartbeat: float = HEARTBEAT_SECONDS,
        max_age: float = MAX_STREAM_SECONDS,
        max_streams: int = MAX_STREAMS,
        max_per_game: int = MAX_STREAMS_PER_GAME,
    ) -> None:
        self.heartbeat = heartbeat
        self.max_age = max_age
        self.max_streams = max_streams
        self.max_per_game = max_per_game
        self.closing = False
        self._lock = threading.Lock()
        self._subs: dict[int, set[Subscription]] = {}

    def subscribe(self, game_id: int) -> Subscription:
        sub = Subscription(game_id, asyncio.get_running_loop())
        with self._lock:
            self._subs.setdefault(game_id, set()).add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            subs = self._subs.get(sub.game_id)
            if subs is not None:
                subs.discard(sub)
                if not subs:
                    del self._subs[sub.game_id]

    def publish(self, game_id: int) -> None:
        """A game changed. Safe to call from any thread."""
        with self._lock:
            targets = list(self._subs.get(game_id, ()))
        for sub in targets:
            sub.notify()

    def count(self, game_id: int | None = None) -> int:
        with self._lock:
            if game_id is not None:
                return len(self._subs.get(game_id, ()))
            return sum(len(subs) for subs in self._subs.values())

    def has_room(self, game_id: int) -> bool:
        return self.count() < self.max_streams and self.count(game_id) < self.max_per_game

    def close(self) -> None:
        """Ask every stream to finish. New streams end as soon as they start."""
        self.closing = True
        with self._lock:
            targets = [sub for subs in self._subs.values() for sub in subs]
        for sub in targets:
            sub.notify()


async def watch_game(
    hub: GameHub, store: GameStore, game_id: int, user_id: str
) -> AsyncGenerator[str]:
    """The body of one stream.

    Messages (all ``event: version`` unless noted, ``data`` is the version):
    * First message: the version right now, so a page that reconnects after a
      dropped connection learns about anything it missed.
    * A new message only when the version changed.
    * A repeat of the current version every ``hub.heartbeat`` seconds. The
      browser never sees SSE comments, and it needs something to notice a
      dead connection by.
    * ``event: gone`` when this account can no longer see the game, then the
      stream ends. ``event: reconnect`` when ``hub.max_age`` has passed.
    """
    loop = asyncio.get_running_loop()
    # Subscribe before the first read, so a change made in between still
    # sets the flag and is caught on the next turn of the loop.
    sub = hub.subscribe(game_id)
    try:
        yield "retry: 3000\n\n"
        ends = loop.time() + hub.max_age
        last: str | None = None
        repeat = True
        while not hub.closing:
            game = await run_in_threadpool(store.get_game, game_id, user_id)
            if game is None:
                yield sse_message("gone")
                return
            version = game_version(game)
            if repeat or version != last:
                yield sse_message("version", version)
                last = version
            remaining = ends - loop.time()
            if remaining <= 0:
                yield sse_message("reconnect")
                return
            woke = await sub.wait(min(hub.heartbeat, remaining))
            repeat = not woke and loop.time() < ends
    finally:
        hub.unsubscribe(sub)
