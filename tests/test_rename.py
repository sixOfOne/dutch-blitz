"""Rename a player after the game has started."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.errors import ForbiddenError, NotFoundError, ScoringError
from app.live import game_version
from app.main import create_app
from app.store import GameStore
from tests.fakes import FakeVerifier

OWNER = "user_owner"
BO = "user_bo"
OUTSIDER = "user_out"


def auth(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer user:{user}"}


def _store(tmp_path: Path) -> GameStore:
    store = GameStore(str(tmp_path / "games.sqlite"))
    store.init()
    return store


def _ids(store: GameStore, game_id: int, owner: str = OWNER) -> dict[str, int]:
    game = store.get_game(game_id, owner)
    assert game is not None
    return {player.name: player.id for player in game.players}


@pytest.fixture
def client(tmp_path):
    application = create_app(str(tmp_path / "rename.sqlite"), verifier=FakeVerifier())
    with TestClient(application) as test_client:
        yield test_client


def start(client: TestClient, user: str = OWNER) -> str:
    response = client.post(
        "/games",
        data={"target_score": "10", "player_name": ["Ada", "Bo"]},
        headers=auth(user),
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response.headers["location"]


def player_ids(html: str) -> list[str]:
    return re.findall(r'name="dutch_(\d+)"', html)


def test_owner_can_rename_a_player_after_a_round_is_saved(tmp_path):
    store = _store(tmp_path)
    game_id = store.create_game(["Ada", "Bo"], 10, owner_id=OWNER)
    ids = _ids(store, game_id)
    store.record_round(game_id, {ids["Ada"]: (4, 0), ids["Bo"]: (1, 0)}, owner_id=OWNER)

    game = store.rename_player(game_id, ids["Ada"], "  Ada   Lovelace  ", owner_id=OWNER)
    assert [player.name for player in game.players] == ["Ada Lovelace", "Bo"]
    assert game.rounds[0].entries[0].player_id == ids["Ada"]
    assert game.rounds[0].entries[0].score == 4

    reopened = GameStore(store.db_path)
    reopened.init()
    saved = reopened.get_game(game_id, OWNER)
    assert saved is not None
    assert [player.name for player in saved.players] == ["Ada Lovelace", "Bo"]


def test_rename_rejects_blank_long_and_duplicate_names(tmp_path):
    store = _store(tmp_path)
    game_id = store.create_game(["Ada", "Bo"], owner_id=OWNER)
    ids = _ids(store, game_id)

    with pytest.raises(ScoringError, match="Enter a player name"):
        store.rename_player(game_id, ids["Ada"], "   ", owner_id=OWNER)
    with pytest.raises(ScoringError, match="40"):
        store.rename_player(game_id, ids["Ada"], "A" * 41, owner_id=OWNER)
    with pytest.raises(ScoringError, match="already in this game"):
        store.rename_player(game_id, ids["Ada"], "bo", owner_id=OWNER)
    game = store.get_game(game_id, OWNER)
    assert game is not None
    assert [player.name for player in game.players] == ["Ada", "Bo"]


def test_rename_can_change_only_the_capitalization_of_the_same_player(tmp_path):
    store = _store(tmp_path)
    game_id = store.create_game(["Ada", "Bo"], owner_id=OWNER)
    ids = _ids(store, game_id)
    game = store.rename_player(game_id, ids["Ada"], "ada", owner_id=OWNER)
    assert [player.name for player in game.players] == ["ada", "Bo"]


def test_a_seated_player_can_rename_themselves_but_not_someone_else(tmp_path):
    store = _store(tmp_path)
    game_id = store.create_game(["Ada", "Bo"], owner_id=OWNER)
    ids = _ids(store, game_id)
    token = store.set_invite(game_id, owner_id=OWNER, mode="create")
    assert token is not None
    store.join_game(token, ids["Bo"], user_id=BO)

    game = store.rename_player(game_id, ids["Bo"], "Bobby", owner_id=BO)
    assert [player.name for player in game.players] == ["Ada", "Bobby"]
    with pytest.raises(ForbiddenError, match="rename yourself"):
        store.rename_player(game_id, ids["Ada"], "Adele", owner_id=BO)
    with pytest.raises(NotFoundError):
        store.rename_player(game_id, ids["Ada"], "Adele", owner_id=OUTSIDER)


def test_rename_updates_the_live_version(tmp_path):
    store = _store(tmp_path)
    game_id = store.create_game(["Ada", "Bo"], owner_id=OWNER)
    ids = _ids(store, game_id)
    before_game = store.get_game(game_id, OWNER)
    assert before_game is not None
    before = game_version(before_game)
    store.rename_player(game_id, ids["Ada"], "Adele", owner_id=OWNER)
    after = store.get_game(game_id, OWNER)
    assert after is not None
    assert game_version(after) != before


def test_game_page_offers_rename_and_touch_steppers(client):
    location = start(client)
    page = client.get(location, headers=auth(OWNER))
    assert page.status_code == 200
    assert page.text.count(">Rename<") == 2
    assert "data-rename-name" in page.text
    assert 'class="stepper"' in page.text
    assert 'data-step="-1"' in page.text
    assert 'data-step="1"' in page.text
    assert 'min="0"' in page.text
    assert 'max="40"' in page.text
    assert 'max="10"' in page.text
    css = client.get("/static/style.css").text
    assert "min-height: 48px" in css
    js = client.get("/static/app.js").text
    assert 'new Event("input"' in js
    live = client.get("/static/live.js").text
    assert "data-rename-name" in live


def test_owner_rename_shows_everywhere_the_name_appears(client):
    location = start(client)
    page = client.get(location, headers=auth(OWNER)).text
    ada_id, bo_id = player_ids(page)
    saved = client.post(
        f"{location}/rounds",
        data={
            f"dutch_{ada_id}": "4",
            f"blitz_{ada_id}": "0",
            f"dutch_{bo_id}": "1",
            f"blitz_{bo_id}": "0",
            "round_count": "0",
        },
        headers=auth(OWNER),
        follow_redirects=False,
    )
    assert saved.status_code == 303

    renamed = client.post(
        f"{location}/players/{ada_id}/rename",
        data={"name": "  Ada  Lovelace "},
        headers=auth(OWNER),
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    page = client.get(location, headers=auth(OWNER)).text
    assert "Ada Lovelace leads with 4" in page
    assert "Ada Lovelace" in page
    assert ">Ada<" not in page
    home = client.get("/", headers=auth(OWNER)).text
    assert "Ada Lovelace, Bo" in home


def test_invalid_rename_keeps_the_typed_name_and_does_not_save(client):
    location = start(client)
    page = client.get(location, headers=auth(OWNER)).text
    ada_id, _bo_id = player_ids(page)
    rejected = client.post(
        f"{location}/players/{ada_id}/rename",
        data={"name": "Bo"},
        headers=auth(OWNER),
    )
    assert rejected.status_code == 400
    assert "already in this game" in rejected.text
    assert 'value="Bo"' in rejected.text
    assert "open" in rejected.text
    fresh = client.get(location, headers=auth(OWNER)).text
    assert "Ada" in fresh
    assert "already in this game" not in fresh


def test_participant_can_rename_own_seat_from_the_page(client):
    location = start(client)
    page = client.get(location, headers=auth(OWNER)).text
    _ada_id, bo_id = player_ids(page)
    client.post(
        f"{location}/invite", data={"mode": "create"}, headers=auth(OWNER), follow_redirects=False
    )
    token = re.search(r"/join/([A-Za-z0-9_-]{20,})", client.get(location, headers=auth(OWNER)).text)
    assert token is not None
    joined = client.post(
        f"/join/{token.group(1)}",
        data={"player_id": bo_id},
        headers=auth(BO),
        follow_redirects=False,
    )
    assert joined.status_code == 303

    playing = client.get(location, headers=auth(BO)).text
    assert playing.count(">Rename<") == 1
    assert f"/players/{bo_id}/rename" in playing
    renamed = client.post(
        f"{location}/players/{bo_id}/rename",
        data={"name": "Bobby"},
        headers=auth(BO),
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    assert "You're playing as Bobby" in client.get(location, headers=auth(BO)).text

    denied = client.post(
        f"{location}/players/{player_ids(playing)[0]}/rename",
        data={"name": "Adele"},
        headers=auth(BO),
    )
    assert denied.status_code == 403
    assert "rename yourself" in denied.text


def test_outsider_cannot_rename_a_player(client):
    location = start(client)
    page = client.get(location, headers=auth(OWNER)).text
    ada_id, _bo_id = player_ids(page)
    hidden = client.post(
        f"{location}/players/{ada_id}/rename",
        data={"name": "Eve"},
        headers=auth(OUTSIDER),
    )
    assert hidden.status_code == 404
    assert "Ada" not in hidden.text
    assert "Eve" not in client.get(location, headers=auth(OWNER)).text


def test_rename_route_announces_the_change_to_the_hub(client):
    location = start(client)
    game_id = int(location.rsplit("/", 1)[1])
    hub = client.app.state.hub
    published: list[int] = []
    hub.publish = published.append
    page = client.get(location, headers=auth(OWNER)).text
    ada_id, _bo_id = player_ids(page)
    renamed = client.post(
        f"{location}/players/{ada_id}/rename",
        data={"name": "Adele"},
        headers=auth(OWNER),
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    assert published == [game_id]

    published.clear()
    rejected = client.post(
        f"{location}/players/{ada_id}/rename",
        data={"name": ""},
        headers=auth(OWNER),
    )
    assert rejected.status_code == 400
    assert published == []
