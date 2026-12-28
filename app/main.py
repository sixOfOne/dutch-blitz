"""Phone-friendly Dutch Blitz score pages."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

from fastapi import FastAPI, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from app.activity import is_event_stream_path, note_activity
from app.auth import (
    SESSION_COOKIE,
    AuthError,
    CurrentUser,
    DevBypassVerifier,
    SessionVerifier,
    verifier_from_env,
)
from app.config import clerk_browser_config
from app.config import db_path as configured_db_path
from app.decks import COLORS, ICONS, deck_face
from app.errors import ForbiddenError, NotFoundError, ScoringError, StaleRoundError
from app.live import STREAM_HEADERS, GameHub, game_version, watch_game
from app.scoring import (
    DEFAULT_TARGET,
    MAX_BLITZ_LEFT,
    MAX_DUTCH_CARDS,
    MAX_NAME_LENGTH,
    MAX_PLAYERS,
    MAX_TARGET,
    MIN_PLAYERS,
    MIN_TARGET,
    parse_count,
    parse_target,
)
from app.static_urls import static_url
from app.store import Game, GameStore
from app.views import present, summarize

PACKAGE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
templates.env.globals.update(
    DEFAULT_TARGET=DEFAULT_TARGET,
    MIN_PLAYERS=MIN_PLAYERS,
    MAX_PLAYERS=MAX_PLAYERS,
    MIN_TARGET=MIN_TARGET,
    MAX_TARGET=MAX_TARGET,
    MAX_DUTCH_CARDS=MAX_DUTCH_CARDS,
    MAX_BLITZ_LEFT=MAX_BLITZ_LEFT,
    MAX_NAME_LENGTH=MAX_NAME_LENGTH,
    DECK_COLORS=COLORS,
    DECK_ICONS=ICONS,
    deck_face=deck_face,
    static_url=static_url,
)


def create_app(db_path: str | None = None, verifier: SessionVerifier | None = None) -> FastAPI:
    selected = db_path
    selected_verifier = verifier

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = GameStore(selected if selected is not None else configured_db_path())
        store.init()
        app.state.store = store
        app.state.verifier = (
            selected_verifier if selected_verifier is not None else verifier_from_env()
        )
        try:
            yield
        finally:
            app.state.hub.close()

    app = FastAPI(
        title="Dutch Blitz",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.hub = GameHub()
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")
    _register_routes(app)

    @app.middleware("http")
    async def require_user(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Any request, including a signed-out visit or a static file, means
        # someone has the site open. The idle timer reads the stamp. This
        # does not snooze the uptime limit and it is not a shutdown switch.
        # The live-score stream is the one exception. A page that is only
        # open, not used, must not hold off idle shutdown, and each reconnect
        # is a new request.
        if not is_event_stream_path(request.url.path):
            store = getattr(request.app.state, "store", None)
            note_activity(getattr(store, "db_path", None) if store is not None else None)
        if request.url.path.startswith("/static"):
            return await call_next(request)
        verifier_impl = getattr(request.app.state, "verifier", None)
        if verifier_impl is None:
            return _unauthenticated(request)
        try:
            request.state.user = verifier_impl.verify(_token_from_request(request))
        except AuthError:
            return _unauthenticated(request)
        return await call_next(request)

    return app


def _register_routes(app: FastAPI) -> None:
    @app.get("/")
    def home(request: Request) -> Response:
        return _home(
            request, error=None, names=[], colors=None, icons=None, target=str(DEFAULT_TARGET)
        )

    @app.post("/games")
    async def create_game(request: Request) -> Response:
        form = await request.form()
        names, colors, icons = _posted_players(form)
        target_raw = form.get("target_score")
        target_text = (
            str(DEFAULT_TARGET)
            if target_raw is None or str(target_raw).strip() == ""
            else str(target_raw)
        )
        try:
            game_id = _store(request).create_game(
                names,
                parse_target(target_text),
                owner_id=_user(request),
                colors=colors,
                icons=icons,
            )
        except ScoringError as exc:
            return _home(
                request,
                error=exc.message,
                names=names,
                colors=colors,
                icons=icons,
                target=target_text,
                status_code=400,
            )
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.get("/games/{game_id}")
    def show_game(request: Request, game_id: int, edit: int = 0) -> Response:
        user = _user(request)
        game = _store(request).get_game(game_id, user)
        if game is None:
            return _missing(request)
        editing = _is_owner(game, user) and edit == 1 and bool(game.rounds)
        draft = _draft_from_last(game) if editing else {}
        return _game_page(request, game, draft=draft, editing=editing)

    @app.get("/games/{game_id}/events")
    async def game_events(request: Request, game_id: int) -> Response:
        """Server-Sent Events: a note each time this game changes.

        The same rule as the page decides who may listen: you started the game
        or you hold a seat. Anyone else gets the same 404 as the page.
        """
        user = _user(request)
        store = _store(request)
        hub = _hub(request)
        if await run_in_threadpool(store.get_game, game_id, user) is None:
            return _missing(request)
        if not hub.has_room(game_id):
            return PlainTextResponse(
                "Too many live score streams are open. Try again soon.",
                status_code=503,
                headers={"Retry-After": "30"},
            )
        return StreamingResponse(
            watch_game(hub, store, game_id, user),
            media_type="text/event-stream",
            headers=STREAM_HEADERS,
        )

    @app.post("/games/{game_id}/invite")
    async def update_invite(request: Request, game_id: int) -> Response:
        form = await request.form()
        mode = str(form.get("mode") or "")
        if mode not in {"create", "rotate", "disable"}:
            return _missing(request)
        user = _user(request)
        try:
            _store(request).set_invite(game_id, owner_id=user, mode=mode)
            _hub(request).publish(game_id)
        except NotFoundError:
            return _missing(request)
        except ForbiddenError as exc:
            return _forbidden(request, game_id, exc.message)
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.post("/games/{game_id}/players/{player_id}/rename")
    async def rename_player(request: Request, game_id: int, player_id: int) -> Response:
        form = await request.form()
        raw_name = form.get("name")
        name_text = raw_name if isinstance(raw_name, str) else ""
        user = _user(request)
        try:
            _store(request).rename_player(game_id, player_id, name_text, owner_id=user)
            _hub(request).publish(game_id)
        except NotFoundError:
            return _missing(request)
        except ForbiddenError as exc:
            return _forbidden(request, game_id, exc.message)
        except ScoringError as exc:
            return _game_or_missing(
                request,
                game_id,
                error=exc.message,
                status_code=400,
                rename_draft={str(player_id): name_text},
            )
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.post("/games/{game_id}/seats/{player_id}/claim")
    def claim_seat(request: Request, game_id: int, player_id: int) -> Response:
        user = _user(request)
        try:
            _store(request).claim_own_seat(game_id, player_id, owner_id=user)
            _hub(request).publish(game_id)
        except NotFoundError:
            return _missing(request)
        except ForbiddenError as exc:
            return _forbidden(request, game_id, exc.message)
        except ScoringError as exc:
            return _game_or_missing(request, game_id, error=exc.message, status_code=400)
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.post("/games/{game_id}/seats/{player_id}/revoke")
    def revoke_seat(request: Request, game_id: int, player_id: int) -> Response:
        user = _user(request)
        try:
            _store(request).revoke_seat(game_id, player_id, owner_id=user)
            _hub(request).publish(game_id)
        except NotFoundError:
            return _missing(request)
        except ForbiddenError as exc:
            return _forbidden(request, game_id, exc.message)
        except ScoringError as exc:
            return _game_or_missing(request, game_id, error=exc.message, status_code=400)
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.get("/join/{token}")
    def show_invite(request: Request, token: str) -> Response:
        return _invite_page(request, token, error=None)

    @app.post("/join/{token}")
    async def accept_invite(request: Request, token: str) -> Response:
        form = await request.form()
        raw_seat = form.get("player_id")
        seat_text = raw_seat if isinstance(raw_seat, str) else None
        user = _user(request)
        store = _store(request)
        if seat_text is None or not seat_text.isdigit():
            return _invite_page(request, token, error="Pick an open seat.", status_code=400)
        try:
            game_id = store.join_game(token, int(seat_text), user_id=user)
            _hub(request).publish(game_id)
        except NotFoundError:
            return _invite_missing(request)
        except ScoringError as exc:
            return _invite_page(request, token, error=exc.message, status_code=400)
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)

    @app.post("/games/{game_id}/rounds")
    async def save_round(request: Request, game_id: int) -> Response:
        return await _save_counts(request, game_id, replace=False)

    @app.post("/games/{game_id}/rounds/last")
    async def replace_round(request: Request, game_id: int) -> Response:
        return await _save_counts(request, game_id, replace=True)

    @app.post("/games/{game_id}/undo")
    async def undo_round(request: Request, game_id: int) -> Response:
        store = _store(request)
        user = _user(request)
        form = await request.form()
        try:
            store.undo_last_round(game_id, owner_id=user, expected_rounds=_expected_rounds(form))
            _hub(request).publish(game_id)
        except NotFoundError:
            return _missing(request)
        except ForbiddenError as exc:
            return _forbidden(request, game_id, exc.message)
        except ScoringError as exc:
            game = store.get_game(game_id, user)
            if game is None:
                return _missing(request)
            status = 409 if isinstance(exc, StaleRoundError) else 400
            return _game_page(request, game, error=exc.message, status_code=status)
        return RedirectResponse(url=f"/games/{game_id}", status_code=303)


def _store(request: Request) -> GameStore:
    return cast(GameStore, request.app.state.store)


def _hub(request: Request) -> GameHub:
    return cast(GameHub, request.app.state.hub)


def _user(request: Request) -> str:
    return cast(CurrentUser, request.state.user).user_id


def _is_owner(game: Game, user_id: str) -> bool:
    return game.owner_id == user_id


def _token_from_request(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        token = header[7:].strip()
        if token:
            return token
    return request.cookies.get(SESSION_COOKIE, "")


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def _auth_context(request: Request) -> dict[str, object]:
    user = getattr(request.state, "user", None)
    verifier = getattr(request.app.state, "verifier", None)
    bypass = isinstance(verifier, DevBypassVerifier) and user is not None
    return {
        "signed_in": user is not None,
        "dev_bypass": bypass,
        "clerk": {"ready": False} if bypass else clerk_browser_config(),
    }


def _render(
    request: Request, name: str, context: dict[str, object], status_code: int = 200
) -> Response:
    payload = _auth_context(request)
    payload.update(context)
    return templates.TemplateResponse(request, name, payload, status_code=status_code)


def _unauthenticated(request: Request) -> Response:
    if _wants_json(request):
        return JSONResponse({"detail": "Sign in to continue."}, status_code=401)
    return _render(request, "sign_in.html", {}, status_code=401)


def _posted_players(form: FormData) -> tuple[list[str], list[str], list[str]]:
    names = [str(value) for value in form.getlist("player_name")]
    colors = [str(form.get(f"player_color_{index}") or "") for index in range(1, len(names) + 1)]
    icons = [str(form.get(f"player_icon_{index}") or "") for index in range(1, len(names) + 1)]
    return names, colors, icons


def _pad_form(values: list[str]) -> list[str]:
    padded = [str(value) for value in values[:MAX_PLAYERS]]
    padded.extend([""] * (MAX_PLAYERS - len(padded)))
    return padded


def _home(
    request: Request,
    *,
    error: str | None,
    names: list[str],
    colors: list[str] | None,
    icons: list[str] | None,
    target: str,
    status_code: int = 200,
) -> Response:
    user = _user(request)
    games = [summarize(game, viewer_id=user) for game in _store(request).list_games(user)]
    if colors is None:
        form_colors = [color.id for color in COLORS]
        form_icons = [color.icon_id for color in COLORS]
    else:
        form_colors = _pad_form(colors)
        form_icons = _pad_form(icons or [])
    return _render(
        request,
        "index.html",
        {
            "error": error,
            "form_names": _pad_form(names),
            "form_colors": _pad_form(form_colors),
            "form_icons": _pad_form(form_icons),
            "form_target": target,
            "active_games": [game for game in games if game.active],
            "past_games": [game for game in games if not game.active],
        },
        status_code=status_code,
    )


def _game_page(
    request: Request,
    game: Game,
    *,
    error: str | None = None,
    draft: dict | None = None,
    editing: bool = False,
    rename_draft: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    user = _user(request)
    is_owner = _is_owner(game, user)
    you = next((player for player in game.players if player.user_id == user), None)
    view = present(game)
    for player in view.players:
        stored = next((row for row in game.players if row.id == player.id), None)
        player.can_rename = is_owner or (stored is not None and stored.user_id == user)
    return _render(
        request,
        "game.html",
        {
            "game": view,
            "error": error,
            "draft": draft or {},
            "editing": editing,
            "rename_draft": rename_draft or {},
            "live_version": game_version(game),
            "is_owner": is_owner,
            "your_name": None if you is None else you.name,
            "your_deck": None if you is None else deck_face(you.deck_color, you.deck_icon),
            "share": _share_context(request, game) if is_owner else None,
        },
        status_code=status_code,
    )


def _share_context(request: Request, game: Game) -> dict[str, object]:
    user = _user(request)
    url = None
    if game.invite_token:
        url = f"{str(request.base_url).rstrip('/')}/join/{game.invite_token}"
    seats = []
    for player in game.players:
        if player.user_id is None:
            state = "open"
        elif player.user_id == user:
            state = "you"
        else:
            state = "taken"
        seats.append(
            {
                "id": player.id,
                "name": player.name,
                "state": state,
                "deck_color": player.deck_color,
                "deck_icon": player.deck_icon,
            }
        )
    return {"url": url, "seats": seats}


def _forbidden(request: Request, game_id: int, message: str) -> Response:
    game = _store(request).get_game(game_id, _user(request))
    if game is None:
        return _missing(request)
    return _game_page(request, game, error=message, status_code=403)


def _game_or_missing(
    request: Request,
    game_id: int,
    *,
    error: str,
    status_code: int,
    rename_draft: dict[str, str] | None = None,
) -> Response:
    game = _store(request).get_game(game_id, _user(request))
    if game is None:
        return _missing(request)
    return _game_page(
        request, game, error=error, rename_draft=rename_draft, status_code=status_code
    )


def _invite_page(
    request: Request, token: str, *, error: str | None, status_code: int = 200
) -> Response:
    preview = _store(request).describe_invite(token, user_id=_user(request))
    if preview is None:
        return _invite_missing(request)
    if request.method == "GET" and preview.already_joined and error is None:
        return RedirectResponse(url=f"/games/{preview.game_id}", status_code=303)
    return _render(
        request,
        "invite.html",
        {"invite": preview, "token": token, "error": error},
        status_code=status_code,
    )


def _invite_missing(request: Request) -> Response:
    return _render(request, "invite_missing.html", {}, status_code=404)


def _missing(request: Request) -> Response:
    return _render(request, "not_found.html", {}, status_code=404)


def _draft_from_last(game: Game) -> dict[str, dict[str, str]]:
    if not game.rounds:
        return {}
    return {
        str(entry.player_id): {
            "dutch": str(entry.dutch_cards),
            "blitz": str(entry.blitz_left),
        }
        for entry in game.rounds[-1].entries
    }


def _expected_rounds(form: FormData) -> int | None:
    """How many rounds the page the form came from showed. None when absent."""
    raw = form.get("round_count")
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 6:
        return int(raw)
    return None


def _raw_draft(game: Game, form: FormData) -> dict[str, dict[str, str]]:
    draft = {}
    for player in game.players:
        dutch = form.get(f"dutch_{player.id}")
        blitz = form.get(f"blitz_{player.id}")
        draft[str(player.id)] = {
            "dutch": "" if dutch is None else str(dutch),
            "blitz": "" if blitz is None else str(blitz),
        }
    return draft


def _parsed_counts(game: Game, form: FormData) -> dict[int, tuple[int, int]]:
    counts = {}
    for player in game.players:
        dutch_raw = form.get(f"dutch_{player.id}")
        blitz_raw = form.get(f"blitz_{player.id}")
        if dutch_raw is None or blitz_raw is None:
            raise ScoringError("Enter Dutch and Blitz counts for every player.")
        counts[player.id] = (
            parse_count(
                str(dutch_raw), label=f"Dutch cards for {player.name}", maximum=MAX_DUTCH_CARDS
            ),
            parse_count(
                str(blitz_raw), label=f"Blitz cards left for {player.name}", maximum=MAX_BLITZ_LEFT
            ),
        )
    return counts


async def _save_counts(request: Request, game_id: int, *, replace: bool) -> Response:
    store = _store(request)
    user = _user(request)
    game = store.get_game(game_id, user)
    if game is None:
        return _missing(request)
    if replace and not _is_owner(game, user):
        return _game_page(
            request,
            game,
            error="Only the person who started this game can do that.",
            status_code=403,
        )
    form = await request.form()
    draft = _raw_draft(game, form)
    try:
        counts = _parsed_counts(game, form)
        expected = _expected_rounds(form)
        if replace:
            store.replace_last_round(game_id, counts, owner_id=user, expected_rounds=expected)
        else:
            store.record_round(game_id, counts, owner_id=user, expected_rounds=expected)
        _hub(request).publish(game_id)
    except NotFoundError:
        return _missing(request)
    except ForbiddenError as exc:
        return _game_page(request, game, error=exc.message, draft=draft, status_code=403)
    except ScoringError as exc:
        fresh = store.get_game(game_id, user)
        if fresh is None:
            return _missing(request)
        stale = isinstance(exc, StaleRoundError)
        # A stale fix must not leave its numbers in the new-round form, where
        # one tap would save them as a brand-new round.
        keep_draft = not (stale and replace)
        return _game_page(
            request,
            fresh,
            error=exc.message,
            draft=draft if keep_draft else {},
            editing=replace and _is_owner(fresh, user) and not stale,
            status_code=409 if stale else 400,
        )
    return RedirectResponse(url=f"/games/{game_id}", status_code=303)


app = create_app()
