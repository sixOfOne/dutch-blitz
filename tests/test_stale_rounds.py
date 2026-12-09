"""A form drawn before someone else's change must not double-record or misfire."""

import re
import threading
from pathlib import Path

import pytest

from app.errors import StaleRoundError
from app.store import GameStore
from tests.test_web import player_ids, start_game

OWNER = "user_owner"


def _store(tmp_path: Path) -> tuple[GameStore, int, dict[str, int]]:
    store = GameStore(str(tmp_path / "stale.sqlite"))
    store.init()
    game_id = store.create_game(["Ada", "Bo"], 75, owner_id=OWNER)
    game = store.get_game(game_id, OWNER)
    assert game is not None
    return store, game_id, {player.name: player.id for player in game.players}


def _round(
    ids: dict[str, int], ada: tuple[int, int], bo: tuple[int, int]
) -> dict[int, tuple[int, int]]:
    return {ids["Ada"]: ada, ids["Bo"]: bo}


def _rounds(store: GameStore, game_id: int) -> int:
    game = store.get_game(game_id, OWNER)
    assert game is not None
    return len(game.rounds)


def test_a_form_without_a_round_count_behaves_as_before(tmp_path):
    store, game_id, ids = _store(tmp_path)
    store.record_round(game_id, _round(ids, (5, 0), (3, 1)), owner_id=OWNER)
    store.record_round(game_id, _round(ids, (6, 0), (2, 1)), owner_id=OWNER)
    assert _rounds(store, game_id) == 2


def test_a_second_save_from_the_same_page_is_turned_away(tmp_path):
    store, game_id, ids = _store(tmp_path)
    store.record_round(game_id, _round(ids, (5, 0), (3, 1)), owner_id=OWNER, expected_rounds=0)
    with pytest.raises(StaleRoundError):
        store.record_round(game_id, _round(ids, (9, 0), (1, 0)), owner_id=OWNER, expected_rounds=0)
    assert _rounds(store, game_id) == 1


def test_the_same_numbers_saved_twice_are_recorded_once_without_an_error(tmp_path):
    store, game_id, ids = _store(tmp_path)
    counts = _round(ids, (5, 0), (3, 1))
    store.record_round(game_id, counts, owner_id=OWNER, expected_rounds=0)
    again = store.record_round(game_id, counts, owner_id=OWNER, expected_rounds=0)
    assert len(again.rounds) == 1
    # One round later the same page is no longer a repeat of the newest round.
    store.record_round(game_id, _round(ids, (1, 0), (1, 0)), owner_id=OWNER, expected_rounds=1)
    with pytest.raises(StaleRoundError):
        store.record_round(game_id, counts, owner_id=OWNER, expected_rounds=0)
    assert _rounds(store, game_id) == 2


def test_two_people_saving_at_the_same_moment_record_exactly_one_round(tmp_path):
    store, game_id, ids = _store(tmp_path)
    barrier = threading.Barrier(2)
    results: list[str] = []

    def save(ada: tuple[int, int]) -> None:
        barrier.wait()
        try:
            store.record_round(game_id, _round(ids, ada, (0, 0)), owner_id=OWNER, expected_rounds=0)
            results.append("saved")
        except StaleRoundError:
            results.append("stale")

    threads = [threading.Thread(target=save, args=(counts,)) for counts in [(5, 0), (6, 0)]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["saved", "stale"]
    assert _rounds(store, game_id) == 1


def test_undo_and_fix_refuse_a_page_that_is_out_of_date(tmp_path):
    store, game_id, ids = _store(tmp_path)
    store.record_round(game_id, _round(ids, (5, 0), (3, 1)), owner_id=OWNER, expected_rounds=0)
    store.record_round(game_id, _round(ids, (6, 0), (2, 1)), owner_id=OWNER, expected_rounds=1)
    # A page drawn after round 1 asks to fix or undo "the last round".
    with pytest.raises(StaleRoundError):
        store.replace_last_round(
            game_id, _round(ids, (0, 0), (0, 0)), owner_id=OWNER, expected_rounds=1
        )
    with pytest.raises(StaleRoundError):
        store.undo_last_round(game_id, owner_id=OWNER, expected_rounds=1)
    assert _rounds(store, game_id) == 2
    # Pressing Undo twice from a page that showed two rounds removes one.
    store.undo_last_round(game_id, owner_id=OWNER, expected_rounds=2)
    with pytest.raises(StaleRoundError):
        store.undo_last_round(game_id, owner_id=OWNER, expected_rounds=2)
    assert _rounds(store, game_id) == 1


def test_game_page_forms_carry_the_round_count(client):
    location = start_game(client, ["Ada", "Bo"])
    page = client.get(location)
    assert re.search(r'name="round_count" value="0"', page.text)
    ada, bo = player_ids(page.text)
    client.post(
        f"{location}/rounds",
        data={f"dutch_{ada}": "5", f"blitz_{ada}": "0", f"dutch_{bo}": "3", f"blitz_{bo}": "1"},
    )
    assert re.search(r'name="round_count" value="1"', client.get(location).text)


def test_a_stale_web_save_keeps_the_typed_numbers_and_explains(client):
    location = start_game(client, ["Ada", "Bo"])
    ada, bo = player_ids(client.get(location).text)

    def form(dutch_ada: str, count: str) -> dict[str, str]:
        return {
            "round_count": count,
            f"dutch_{ada}": dutch_ada,
            f"blitz_{ada}": "0",
            f"dutch_{bo}": "1",
            f"blitz_{bo}": "0",
        }

    first = client.post(f"{location}/rounds", data=form("5", "0"), follow_redirects=False)
    assert first.status_code == 303
    late = client.post(f"{location}/rounds", data=form("9", "0"))
    assert late.status_code == 409
    assert "Someone saved or changed a round" in late.text
    assert 'value="9"' in late.text
    # The fresh form now knows about round 1, so saving again on purpose works.
    assert 'name="round_count" value="1"' in late.text
    assert "Round 2" in late.text
    retry = client.post(f"{location}/rounds", data=form("9", "1"), follow_redirects=False)
    assert retry.status_code == 303
    assert client.get(location).text.count('<th scope="row">') == 2


def test_a_double_tapped_web_save_records_once_and_redirects(client):
    location = start_game(client, ["Ada", "Bo"])
    ada, bo = player_ids(client.get(location).text)
    data = {
        "round_count": "0",
        f"dutch_{ada}": "5",
        f"blitz_{ada}": "0",
        f"dutch_{bo}": "3",
        f"blitz_{bo}": "1",
    }
    first = client.post(f"{location}/rounds", data=data, follow_redirects=False)
    second = client.post(f"{location}/rounds", data=data, follow_redirects=False)
    assert first.status_code == second.status_code == 303
    sheet = client.get(location).text
    assert sheet.count('<th scope="row">') == 1


def test_a_stale_fix_does_not_turn_into_a_new_round_form(client):
    location = start_game(client, ["Ada", "Bo"])
    ada, bo = player_ids(client.get(location).text)

    def form(count: str, dutch_ada: str) -> dict[str, str]:
        return {
            "round_count": count,
            f"dutch_{ada}": dutch_ada,
            f"blitz_{ada}": "0",
            f"dutch_{bo}": "1",
            f"blitz_{bo}": "0",
        }

    client.post(f"{location}/rounds", data=form("0", "5"))
    client.post(f"{location}/rounds", data=form("1", "6"))
    stale_fix = client.post(f"{location}/rounds/last", data=form("1", "7"))
    assert stale_fix.status_code == 409
    assert "fixing round 1" in stale_fix.text
    assert 'value="7"' not in stale_fix.text
    assert "Round 3" in stale_fix.text


def test_a_stale_web_undo_is_refused(client):
    location = start_game(client, ["Ada", "Bo"])
    ada, bo = player_ids(client.get(location).text)
    data = {f"dutch_{ada}": "5", f"blitz_{ada}": "0", f"dutch_{bo}": "3", f"blitz_{bo}": "1"}
    client.post(f"{location}/rounds", data={**data, "round_count": "0"})
    client.post(f"{location}/rounds", data={**data, f"dutch_{ada}": "6", "round_count": "1"})
    first = client.post(f"{location}/undo", data={"round_count": "2"}, follow_redirects=False)
    second = client.post(f"{location}/undo", data={"round_count": "2"})
    assert first.status_code == 303
    assert second.status_code == 409
    assert client.get(location).text.count('<th scope="row">') == 1
