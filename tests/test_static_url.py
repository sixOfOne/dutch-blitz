"""Static CSS and JS links carry a content hash so Cloudflare serves fresh files."""

import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import static_urls
from app.static_urls import static_url

ASSETS = ("favicon.svg", "style.css", "auth.js", "app.js", "live.js")


@pytest.fixture(autouse=True)
def _fresh_hash_cache():
    static_urls._file_version.cache_clear()
    yield
    static_urls._file_version.cache_clear()


def versioned_links(html: str) -> dict[str, str]:
    """Map each /static file named in the page to the ?v= value on its link."""
    return dict(re.findall(r'"/static/([^"?]+)\?v=([0-9a-f]+)"', html))


def start_game(client: TestClient) -> str:
    response = client.post(
        "/games",
        data={"target_score": "75", "player_name": ["Ada", "Grace"]},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response.headers["location"]


def test_static_url_uses_the_first_ten_hex_digits_of_the_sha256():
    expected = hashlib.sha256((static_urls.STATIC_DIR / "style.css").read_bytes()).hexdigest()
    assert static_url("style.css") == f"/static/style.css?v={expected[:10]}"


def test_home_page_links_are_versioned(client):
    html = client.get("/").text
    links = versioned_links(html)
    for name in ("favicon.svg", "style.css", "auth.js", "app.js"):
        assert name in links, html
        assert static_url(name) == f"/static/{name}?v={links[name]}"
    # No plain, unversioned link is left behind.
    assert not re.search(r'"/static/[^"?]+"', html)


def test_game_page_live_script_is_versioned(client):
    html = client.get(start_game(client)).text
    links = versioned_links(html)
    assert "live.js" in links
    assert static_url("live.js") == f"/static/live.js?v={links['live.js']}"
    assert not re.search(r'"/static/[^"?]+"', html)


def test_hash_changes_when_the_content_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(static_urls, "STATIC_DIR", tmp_path)
    css = tmp_path / "style.css"
    css.write_text("body { color: black; }\n")
    before = static_url("style.css")
    assert static_url("style.css") == before  # cached, and stable

    css.write_text("body { color: navy; }\n")
    static_urls._file_version.cache_clear()  # a new deploy starts a new process
    assert static_url("style.css") != before


def test_missing_file_falls_back_to_the_plain_path(tmp_path, monkeypatch):
    monkeypatch.setattr(static_urls, "STATIC_DIR", tmp_path)
    assert static_url("missing.css") == "/static/missing.css"


def test_names_outside_the_static_directory_get_no_version():
    assert static_url("../main.py") == "/static/../main.py"


@pytest.mark.parametrize("name", ASSETS)
def test_versioned_url_still_serves_the_file(client: TestClient, name: str) -> None:
    plain = client.get(f"/static/{name}")
    versioned = client.get(static_url(name))
    assert plain.status_code == 200
    assert versioned.status_code == 200
    assert versioned.content == plain.content == Path(static_urls.STATIC_DIR / name).read_bytes()
