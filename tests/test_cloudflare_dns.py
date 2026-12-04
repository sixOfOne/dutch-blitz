"""Cloudflare DNS switching for game night, with a fake transport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dutch_blitz_host.cloudflare_dns import (
    DEFAULT_TUNNEL_TARGET,
    CloudflareDns,
    CloudflareError,
    game_night_record,
    homelab_record,
    load_token,
)

FQDN = "blitz.example.com"


class FakeApi:
    def __init__(self, records: list[dict[str, Any]] | None = None) -> None:
        self.records = list(records or [])
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, dict[str, Any]]:
        path = url.split("/client/v4", 1)[1]
        self.calls.append((method, path.split("?", 1)[0]))
        if path.startswith("/zones?"):
            return 200, {"success": True, "result": [{"id": "zone123"}]}
        if method == "GET":
            return 200, {"success": True, "result": self.records}
        payload = json.loads(body.decode()) if body else {}
        if method == "POST":
            self.records = [{"id": "new", **payload}]
        elif method == "PUT":
            self.records = [{"id": "old", **payload}]
        elif method == "DELETE":
            self.records = []
        return 200, {"success": True, "result": {}}


def test_game_night_replaces_tunnel_cname_with_dns_only_a_record() -> None:
    api = FakeApi(
        [{"id": "old", "type": "CNAME", "content": DEFAULT_TUNNEL_TARGET, "proxied": True}]
    )
    client = CloudflareDns("t", transport=api)
    action = client.set_record("example.com", game_night_record(FQDN, "203.0.113.10"))
    assert action == "replaced"
    assert api.records[0]["type"] == "A"
    assert api.records[0]["content"] == "203.0.113.10"
    assert api.records[0]["proxied"] is False
    assert ("DELETE", "/zones/zone123/dns_records/old") in api.calls


def test_down_restores_proxied_tunnel_cname() -> None:
    api = FakeApi(
        [{"id": "old", "type": "A", "content": "203.0.113.10", "proxied": False, "ttl": 60}]
    )
    client = CloudflareDns("t", transport=api)
    action = client.set_record("example.com", homelab_record(FQDN))
    assert action == "replaced"
    assert api.records[0]["type"] == "CNAME"
    assert api.records[0]["content"] == DEFAULT_TUNNEL_TARGET
    assert api.records[0]["proxied"] is True


def test_same_record_is_unchanged_and_dry_run_writes_nothing() -> None:
    api = FakeApi(
        [{"id": "old", "type": "CNAME", "content": DEFAULT_TUNNEL_TARGET, "proxied": True}]
    )
    client = CloudflareDns("t", transport=api)
    assert client.set_record("example.com", homelab_record(FQDN)) == "unchanged"
    api2 = FakeApi(
        [{"id": "old", "type": "CNAME", "content": DEFAULT_TUNNEL_TARGET, "proxied": True}]
    )
    client2 = CloudflareDns("t", transport=api2)
    assert (
        client2.set_record("example.com", game_night_record(FQDN, "203.0.113.10"), dry_run=True)
        == "would-replace"
    )
    assert all(m == "GET" for m, _ in api2.calls)


def test_refuses_when_name_has_two_records() -> None:
    api = FakeApi([{"id": "a", "type": "A"}, {"id": "b", "type": "AAAA"}])
    with pytest.raises(CloudflareError):
        CloudflareDns("t", transport=api).set_record("example.com", homelab_record(FQDN))


def test_token_from_file_and_missing_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    token_file = tmp_path / "cf-token"
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_FILE", str(token_file))
    with pytest.raises(CloudflareError):
        load_token()
    token_file.write_text("abc\n", encoding="utf-8")
    assert load_token() == "abc"
