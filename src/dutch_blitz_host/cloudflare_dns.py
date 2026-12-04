"""Point ``blitz.<zone>`` at a game-night host, or back at the homelab tunnel.

Cloudflare is authoritative for ``sixofonedev.com``. The Route 53 hosted
zone still exists but nothing resolves through it, so the game-night
controller manages the ``blitz`` record here instead of in Terraform.

Two states:

* Game night up: a DNS-only (grey cloud) ``A`` record with the instance's
  public IPv4. DNS-only matters: Caddy on the instance gets its own Let's
  Encrypt certificate, and the boot script waits until public DNS returns
  the instance IP. A proxied record would answer with Cloudflare addresses.
* Game night down: the proxied (orange cloud) ``CNAME`` to the homelab
  Cloudflare Tunnel, which is the normal state.

The API token is read from ``CLOUDFLARE_API_TOKEN`` or from the file named
by ``CLOUDFLARE_API_TOKEN_FILE`` (default
``~/.config/dutch-blitz/cloudflare-api-token``, mode 0600). It needs
Zone > DNS > Edit on this one zone only. The token is never printed.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_TOKEN_FILE = Path.home() / ".config" / "dutch-blitz" / "cloudflare-api-token"
# Public tunnel hostname, not a secret. Override with DUTCH_BLITZ_TUNNEL_TARGET.
DEFAULT_TUNNEL_TARGET = "157e07e9-e1a1-4fbf-822f-2b78d6b73b16.cfargotunnel.com"
GAME_NIGHT_TTL = 60
REQUEST_TIMEOUT_SECONDS = 20

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, Any]]]


class CloudflareError(RuntimeError):
    """The Cloudflare API refused a call or the token is missing."""


@dataclass(frozen=True)
class DesiredRecord:
    type: str
    name: str
    content: str
    proxied: bool
    ttl: int

    def describe(self) -> str:
        cloud = "proxied" if self.proxied else "DNS only"
        return f"{self.name} {self.type} {self.content} ({cloud}, ttl {self.ttl})"


def game_night_record(fqdn: str, public_ip: str) -> DesiredRecord:
    return DesiredRecord("A", fqdn, public_ip, proxied=False, ttl=GAME_NIGHT_TTL)


def homelab_record(fqdn: str, tunnel_target: str | None = None) -> DesiredRecord:
    target = (tunnel_target or os.environ.get("DUTCH_BLITZ_TUNNEL_TARGET", "")).strip()
    return DesiredRecord("CNAME", fqdn, target or DEFAULT_TUNNEL_TARGET, proxied=True, ttl=1)


def load_token() -> str:
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if token:
        return token
    path = Path(os.environ.get("CLOUDFLARE_API_TOKEN_FILE", "") or DEFAULT_TOKEN_FILE)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if not token:
        raise CloudflareError(
            "No Cloudflare API token. Set CLOUDFLARE_API_TOKEN or put a token with "
            f"Zone DNS Edit on this zone in {path} (mode 0600)."
        )
    return token


def _urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    return status, payload if isinstance(payload, dict) else {}


class CloudflareDns:
    def __init__(self, token: str, *, transport: Transport | None = None) -> None:
        self._token = token
        self._transport = transport or _urllib_transport
        self._zone_ids: dict[str, str] = {}

    def _call(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = API_BASE + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        status, payload = self._transport(method, url, headers, data)
        if status >= 400 or payload.get("success") is False:
            errors = payload.get("errors") or []
            detail = "; ".join(str(e.get("message", e)) for e in errors if isinstance(e, dict))
            raise CloudflareError(f"Cloudflare {method} {path} failed (HTTP {status}). {detail}")
        return payload

    def zone_id(self, zone: str) -> str:
        key = zone.strip().rstrip(".").lower()
        if key not in self._zone_ids:
            payload = self._call("GET", "/zones", query={"name": key})
            zones = [z for z in payload.get("result") or [] if isinstance(z, dict)]
            if len(zones) != 1:
                raise CloudflareError(
                    f"Expected one Cloudflare zone named {key}, found {len(zones)}."
                )
            self._zone_ids[key] = str(zones[0]["id"])
        return self._zone_ids[key]

    def records(self, zone_id: str, fqdn: str) -> list[dict[str, Any]]:
        payload = self._call("GET", f"/zones/{zone_id}/dns_records", query={"name": fqdn})
        return [r for r in payload.get("result") or [] if isinstance(r, dict)]

    def set_record(self, zone: str, desired: DesiredRecord, *, dry_run: bool = False) -> str:
        """Make ``fqdn`` exactly the desired record. Returns a short action word.

        Refuses to touch a name that has more than one record, so a mistake
        cannot delete something unexpected.
        """
        zone_id = self.zone_id(zone)
        existing = self.records(zone_id, desired.name)
        if len(existing) > 1:
            kinds = ", ".join(sorted(str(r.get("type")) for r in existing))
            raise CloudflareError(
                f"{desired.name} has {len(existing)} records ({kinds}). Fix that by hand first."
            )
        body = {
            "type": desired.type,
            "name": desired.name,
            "content": desired.content,
            "proxied": desired.proxied,
            "ttl": desired.ttl,
        }
        if not existing:
            if dry_run:
                return "would-create"
            self._call("POST", f"/zones/{zone_id}/dns_records", body=body)
            return "created"
        current = existing[0]
        same = (
            current.get("type") == desired.type
            and str(current.get("content", "")).rstrip(".") == desired.content.rstrip(".")
            and bool(current.get("proxied")) == desired.proxied
            and (desired.ttl == 1 or current.get("ttl") == desired.ttl)
        )
        if same:
            return "unchanged"
        if dry_run:
            return "would-replace" if current.get("type") != desired.type else "would-update"
        record_id = str(current["id"])
        if current.get("type") != desired.type:
            # A CNAME cannot be edited into an A record in place reliably;
            # delete, then create.
            self._call("DELETE", f"/zones/{zone_id}/dns_records/{record_id}")
            self._call("POST", f"/zones/{zone_id}/dns_records", body=body)
            return "replaced"
        self._call("PUT", f"/zones/{zone_id}/dns_records/{record_id}", body=body)
        return "updated"
