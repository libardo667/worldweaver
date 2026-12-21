# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Levi Banks

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from src.identity.resident_identity import resident_identity_path
from src.identity.resident_key_seal import SEALED_RESIDENT_IDENTITY_FILENAME
from src.world.resident_signing import (
    ResidentRequestSigner,
    ResidentSigningError,
    signer_from_host_sealed_identity,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data types — matches actual WorldWeaver API response shapes
# ---------------------------------------------------------------------------


@dataclass
class PresentCharacter:
    name: str
    role: str
    last_action: str
    last_seen: str  # ISO-8601
    actor_id: str = ""
    session_id: str = ""


@dataclass
class RecentEvent:
    who: str
    summary: str
    ts: str  # ISO-8601
    event_id: str = ""
    event_type: str = ""


@dataclass
class AmbientPresence:
    kind: str
    label: str
    source: str = ""
    intensity: float = 0.0
    ttl_seconds: int = 0
    pressure_tags: list[str] = field(default_factory=list)
    sensory_note: str = ""


@dataclass
class WorldAffordance:
    source_id: str
    name: str
    description: str
    egress: bool = False
    provenance: str = "unknown"
    freshness: str = "unknown"
    locality: str = "unknown"
    visibility: str = "private"
    selection_mode: str = "query"


@dataclass
class WorldTraceRecord:
    trace_id: str
    source_id: str
    author_session_id: str
    author_name: str
    location: str
    target: str
    body: str
    created_at: str
    expires_at: str
    provenance: str = "physical_trace"
    freshness: str = "active"
    locality: str = ""
    visibility: str = "local"
    selection_mode: str = "embodied_local"


@dataclass
class SceneData:
    session_id: str
    location: str
    role: str
    present: list[PresentCharacter]
    recent_events_here: list[RecentEvent]
    location_graph: dict  # raw, used for navigation only — not surfaced to LLM
    ambient_presence: list[AmbientPresence] = field(default_factory=list)
    affordances: list[WorldAffordance] = field(default_factory=list)
    traces_here: list[WorldTraceRecord] = field(default_factory=list)


@dataclass
class TurnResult:
    narrative: str  # from /api/action: "narrative"; from /api/next: "text"
    choices: list[dict]
    vars: dict
    public_summary: str = ""
    plausible: bool = True
    travel_pending: bool = False


@dataclass
class WorldFact:
    summary: str
    subject: str = ""
    predicate: str = ""
    value: str = ""
    confidence: float = 1.0


@dataclass
class DM:
    filename: str
    body: str


@dataclass(frozen=True, slots=True)
class CorrespondenceMessage:
    """One private message offered to its durable recipient."""

    message_id: int
    sender_actor_id: str
    sender_name: str
    recipient_actor_id: str
    body: str
    sent_at: str


@dataclass
class DMRecipient:
    label: str
    recipient_key: str
    recipient_type: str = "agent"


@dataclass
class ChatMessage:
    id: int
    session_id: str
    display_name: str
    message: str
    ts: str  # ISO-8601
    actor_id: str = ""
    location: str = ""


@dataclass(frozen=True, slots=True)
class LiveSignalCursor:
    shard_id: str
    location: str
    after_id: int


@dataclass(frozen=True, slots=True)
class LiveSignal:
    id: int
    kind: str
    location: str
    session_id: str
    actor_id: str
    display_name: str
    message: str
    occurred_at: str


@dataclass(frozen=True, slots=True)
class LiveSignalBatch:
    cursor: LiveSignalCursor
    cursor_status: str
    retention: str
    events: tuple[LiveSignal, ...]
    has_more: bool


_AGENT_SLUG_RE = re.compile(r"^([a-z][a-z0-9_]*)[-_]\d{8}")


def world_facts_to_prose(facts: list[WorldFact], limit: int = 5) -> str:
    """
    Render retrieved world facts as prose for slow loop context.
    Returns empty string if no facts. Facts are already summaries — just join them.
    """
    if not facts:
        return ""
    lines = [f.summary for f in facts[:limit] if f.summary]
    return "\n".join(lines)


def scene_data_from_payload(data: dict[str, Any], *, session_id: str) -> SceneData:
    """Parse the engine's factual scene shape without requiring HTTP transport."""

    present = [
        PresentCharacter(
            name=str(item.get("name", "") or ""),
            role=str(item.get("role", "") or ""),
            last_action=str(item.get("last_action", "") or ""),
            last_seen=str(item.get("last_seen", "") or ""),
            actor_id=str(item.get("actor_id", "") or ""),
            session_id=str(item.get("session_id", "") or ""),
        )
        for item in data.get("present", [])
        if isinstance(item, dict)
    ]
    ambient_presence = [
        AmbientPresence(
            kind=str(item.get("kind", "") or ""),
            label=str(item.get("label", "") or ""),
            source=str(item.get("source", "") or ""),
            intensity=float(item.get("intensity", 0.0) or 0.0),
            ttl_seconds=int(item.get("ttl_seconds", 0) or 0),
            pressure_tags=[
                str(tag) for tag in list(item.get("pressure_tags") or []) if str(tag)
            ],
            sensory_note=str(item.get("sensory_note", "") or ""),
        )
        for item in data.get("ambient_presence", [])
        if isinstance(item, dict)
    ]
    affordances = [
        WorldAffordance(
            source_id=str(item.get("source_id", "") or ""),
            name=str(item.get("name", "") or ""),
            description=str(item.get("description", "") or ""),
            egress=bool(item.get("egress", False)),
            provenance=str(item.get("provenance", "unknown") or "unknown"),
            freshness=str(item.get("freshness", "unknown") or "unknown"),
            locality=str(item.get("locality", "unknown") or "unknown"),
            visibility=str(item.get("visibility", "private") or "private"),
            selection_mode=str(item.get("selection_mode", "query") or "query"),
        )
        for item in data.get("affordances", [])
        if isinstance(item, dict)
    ]
    events = [
        RecentEvent(
            who=str(item.get("who", "") or ""),
            summary=str(item.get("summary", "") or ""),
            ts=str(item.get("ts", "") or ""),
            event_id=str(item.get("event_id", "") or ""),
            event_type=str(item.get("event_type", "") or ""),
        )
        for item in data.get("recent_events_here", [])
        if isinstance(item, dict)
    ]
    traces_here = [
        WorldTraceRecord(
            trace_id=str(item.get("trace_id", "") or ""),
            source_id=str(item.get("source_id", "") or ""),
            author_session_id=str(item.get("author_session_id", "") or ""),
            author_name=str(item.get("author_name", "") or ""),
            location=str(item.get("location", "") or ""),
            target=str(item.get("target", "") or ""),
            body=str(item.get("body", "") or ""),
            created_at=str(item.get("created_at", "") or ""),
            expires_at=str(item.get("expires_at", "") or ""),
            provenance=str(
                item.get("provenance", "physical_trace") or "physical_trace"
            ),
            freshness=str(item.get("freshness", "active") or "active"),
            locality=str(item.get("locality", "") or ""),
            visibility=str(item.get("visibility", "local") or "local"),
            selection_mode=str(
                item.get("selection_mode", "embodied_local") or "embodied_local"
            ),
        )
        for item in data.get("traces_here", [])
        if isinstance(item, dict) and str(item.get("trace_id") or "").strip()
    ]
    location_graph = data.get("location_graph")
    return SceneData(
        session_id=session_id,
        location=str(data.get("location", "") or ""),
        role=str(data.get("role", "") or ""),
        present=present,
        ambient_presence=ambient_presence,
        affordances=affordances,
        traces_here=traces_here,
        recent_events_here=events,
        location_graph=location_graph if isinstance(location_graph, dict) else {},
    )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class WorldClientError(Exception):
    pass


class WorldWeaverClient:
    """
    Async HTTP client for the WorldWeaver server.
    An unsigned instance may serve public operator/bootstrap reads. Once a resident
    signer is attached, the instance belongs to that resident runtime only.
    """

    def __init__(
        self,
        base_url: str,
        timeout_scene: float = 30.0,
        timeout_action: float = 120.0,
        *,
        resident_signer: ResidentRequestSigner | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._timeout_scene = timeout_scene
        self._timeout_action = timeout_action
        self._resident_signer = resident_signer
        try:
            self._roster_directory_ttl_seconds = max(
                5.0,
                float(os.environ.get("WW_ROSTER_DIRECTORY_CACHE_SECONDS", "15.0")),
            )
        except ValueError:
            self._roster_directory_ttl_seconds = 15.0
        self._roster_directory_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # Single shared connection pool
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Content-Type": "application/json"},
            transport=transport,
        )

    @classmethod
    async def for_resident(
        cls,
        base_url: str,
        resident_dir: Path,
        *,
        host_transport_private_key_path: str | Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "WorldWeaverClient":
        """Create one resident-owned client, retaining legacy unsigned homes."""

        home = Path(resident_dir)
        descriptor_exists = resident_identity_path(home).is_file()
        seal_path = home / "identity" / SEALED_RESIDENT_IDENTITY_FILENAME
        seal_exists = seal_path.is_file()
        if descriptor_exists != seal_exists:
            raise ResidentSigningError(
                "Resident identity card and host-sealed key must either both exist or both be absent."
            )
        if not descriptor_exists:
            return cls(base_url, transport=transport)

        discovery = cls(base_url, transport=transport)
        try:
            audience = await discovery.get_shard_id()
        finally:
            await discovery.close()
        signer = signer_from_host_sealed_identity(
            home,
            audience=audience,
            host_transport_private_key_path=host_transport_private_key_path,
        )
        return cls(base_url, resident_signer=signer, transport=transport)

    @property
    def base_url(self) -> str:
        """The node this transport is currently attached to."""
        return self._base_url

    @property
    def has_resident_signer(self) -> bool:
        return self._resident_signer is not None

    # ------------------------------------------------------------------
    # Health & World ID
    # ------------------------------------------------------------------

    async def health(self) -> bool:
        try:
            resp = await self._client.get("/health", timeout=5.0)
            return resp.status_code == 200
        except Exception:
            return False

    async def wait_for_ready(
        self, timeout_seconds: float = 120.0, poll_interval: float = 2.0
    ) -> None:
        deadline = asyncio.get_event_loop().time() + timeout_seconds
        while asyncio.get_event_loop().time() < deadline:
            if await self.health():
                return
            await asyncio.sleep(poll_interval)
        raise WorldClientError(f"WorldWeaver server not ready after {timeout_seconds}s")

    async def get_world_id(self) -> str | None:
        """Get the shared world ID. Returns None if not yet seeded."""
        resp = await self._get("/api/world/id", timeout=10.0)
        data = resp.json()
        return data.get("world_id") or None

    async def get_shard_id(self) -> str:
        """Read the public audience used by resident runtime certificates."""

        resp = await self._get("/api/settings/readiness", timeout=10.0)
        data = resp.json()
        shard = data.get("shard") if isinstance(data, dict) else None
        shard_id = (
            str(shard.get("shard_id") or "").strip() if isinstance(shard, dict) else ""
        )
        if not shard_id:
            raise WorldClientError("Shard readiness did not name its public shard ID.")
        return shard_id

    async def get_shard_experience(self) -> dict[str, Any]:
        """Read the node's public declaration of optional game rules."""
        resp = await self._get("/api/shard/experience", timeout=10.0)
        return resp.json()

    async def get_city_pack_preview(self) -> dict[str, Any]:
        """Read the node's public, schematic city-pack identity."""
        resp = await self._get("/api/shard/city-pack/preview", timeout=10.0)
        return resp.json()

    async def get_world_objects(self, session_id: str) -> dict[str, Any]:
        """List only objects carried by the resident or visible right here."""
        resp = await self._get(
            "/api/world/objects",
            params={"session_id": session_id},
            timeout=10.0,
        )
        return resp.json()

    async def get_local_making(self, session_id: str) -> dict[str, Any]:
        """Read materials and recipes available at the resident's exact place."""
        resp = await self._get(
            "/api/world/making",
            params={"session_id": session_id},
            timeout=10.0,
        )
        return resp.json()

    async def make_world_object(
        self,
        session_id: str,
        recipe_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Execute one declared recipe through the canonical consequence route."""
        resp = await self._post(
            "/api/world/make",
            {
                "session_id": session_id,
                "recipe_id": recipe_id,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def place_world_object(
        self,
        session_id: str,
        object_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Place one carried object at the resident's exact current location."""
        resp = await self._post(
            f"/api/world/objects/{object_id}/place",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def pick_up_world_object(
        self,
        session_id: str,
        object_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Pick up one object this stable actor ordinarily placed here."""
        resp = await self._post(
            f"/api/world/objects/{object_id}/pick-up",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def give_world_object(
        self,
        session_id: str,
        object_id: str,
        recipient_session_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Give one carried object to a co-present stable actor."""
        resp = await self._post(
            f"/api/world/objects/{object_id}/give",
            {
                "session_id": session_id,
                "recipient_session_id": recipient_session_id,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def get_object_exchanges(self, session_id: str) -> dict[str, Any]:
        """List this actor's exchanges and co-present objects available to request."""
        resp = await self._get(
            "/api/world/exchanges",
            params={"session_id": session_id},
            timeout=10.0,
        )
        return resp.json()

    async def offer_object_exchange(
        self,
        session_id: str,
        recipient_session_id: str,
        offered_object_id: str,
        requested_object_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Offer one held object for one held by a co-present actor."""
        resp = await self._post(
            "/api/world/exchanges",
            {
                "session_id": session_id,
                "recipient_session_id": recipient_session_id,
                "offered_object_id": offered_object_id,
                "requested_object_id": requested_object_id,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def accept_object_exchange(
        self, session_id: str, exchange_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Accept an exact open exchange and its atomic swap."""
        resp = await self._post(
            f"/api/world/exchanges/{exchange_id}/accept",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def decline_object_exchange(
        self, session_id: str, exchange_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Decline an exact open exchange without moving either object."""
        resp = await self._post(
            f"/api/world/exchanges/{exchange_id}/decline",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def cancel_object_exchange(
        self, session_id: str, exchange_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Cancel an exchange this actor proposed."""
        resp = await self._post(
            f"/api/world/exchanges/{exchange_id}/cancel",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def get_space_access_status(
        self, session_id: str, location: str
    ) -> dict[str, Any]:
        """Inspect this actor's access relationship to one exact place."""
        resp = await self._get(
            "/api/world/access",
            params={"session_id": session_id, "location": location},
            timeout=10.0,
        )
        return resp.json()

    async def get_pending_space_access_requests(
        self, session_id: str, location: str
    ) -> dict[str, Any]:
        """Review pending requests for one place controlled by this actor."""
        resp = await self._get(
            "/api/world/access/requests",
            params={"session_id": session_id, "location": location},
            timeout=10.0,
        )
        return resp.json()

    async def request_space_access(
        self, session_id: str, location: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Ask to enter one requestable exact place."""
        resp = await self._post(
            "/api/world/access/requests",
            {
                "session_id": session_id,
                "location": location,
                "idempotency_key": idempotency_key,
                "note": "",
            },
            timeout=30.0,
        )
        return resp.json()

    async def resolve_space_access_request(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Admit or deny one pending request as the place controller."""
        resp = await self._post(
            f"/api/world/access/requests/{request_id}/resolve",
            {
                "session_id": session_id,
                "decision": decision,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def set_space_access_mode(
        self,
        session_id: str,
        location: str,
        mode: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Change the entry mode of one place controlled by this actor."""
        resp = await self._post(
            "/api/world/access/mode",
            {
                "session_id": session_id,
                "location": location,
                "mode": mode,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def invite_to_space(
        self,
        session_id: str,
        recipient_session_id: str,
        location: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Grant one stable actor future entry to a controlled place."""
        resp = await self._post(
            "/api/world/access/invite",
            {
                "session_id": session_id,
                "recipient_session_id": recipient_session_id,
                "location": location,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def revoke_space_access(
        self,
        session_id: str,
        recipient_session_id: str,
        location: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """End one stable actor's future entry without ejecting them."""
        resp = await self._post(
            "/api/world/access/revoke",
            {
                "session_id": session_id,
                "recipient_session_id": recipient_session_id,
                "location": location,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def get_local_stoops(self, session_id: str) -> dict[str, Any]:
        """List stoops at the resident's exact place without opening them."""
        resp = await self._get(
            "/api/world/stoops",
            params={"session_id": session_id},
            timeout=10.0,
        )
        return resp.json()

    async def browse_world_stoop(
        self, session_id: str, stoop_id: str
    ) -> dict[str, Any]:
        """Open one local stoop after the resident elects to inspect it."""
        resp = await self._get(
            f"/api/world/stoops/{stoop_id}",
            params={"session_id": session_id},
            timeout=10.0,
        )
        return resp.json()

    async def leave_object_on_stoop(
        self,
        session_id: str,
        stoop_id: str,
        object_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Leave one carried object under a local stoop's explicit take rules."""
        resp = await self._post(
            f"/api/world/stoops/{stoop_id}/leave",
            {
                "session_id": session_id,
                "object_id": object_id,
                "idempotency_key": idempotency_key,
            },
            timeout=30.0,
        )
        return resp.json()

    async def take_object_from_stoop(
        self,
        session_id: str,
        entry_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Take one available stoop entry while present at the stoop."""
        resp = await self._post(
            f"/api/world/stoops/entries/{entry_id}/take",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def withdraw_object_from_stoop(
        self,
        session_id: str,
        entry_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Reclaim one still-available entry left by this stable actor."""
        resp = await self._post(
            f"/api/world/stoops/entries/{entry_id}/withdraw",
            {"session_id": session_id, "idempotency_key": idempotency_key},
            timeout=30.0,
        )
        return resp.json()

    async def _get_roster_directory(
        self, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        cache_key = session_id or ""
        now_monotonic = time.monotonic()
        cached = self._roster_directory_cache.get(cache_key)
        if cached and cached[0] > now_monotonic:
            return cached[1]

        path = "/api/world/roster-directory"
        if session_id:
            path = f"{path}?session_id={session_id}"
        resp = await self._get(path, timeout=10.0)
        data = resp.json()
        roster = list(data.get("roster", []) or [])
        self._roster_directory_cache[cache_key] = (
            now_monotonic + self._roster_directory_ttl_seconds,
            roster,
        )
        if len(self._roster_directory_cache) > 8:
            expired = [
                key
                for key, value in self._roster_directory_cache.items()
                if value[0] <= now_monotonic
            ]
            for key in expired:
                self._roster_directory_cache.pop(key, None)
        return roster

    async def get_active_session_ids(self) -> list[str]:
        """Return all session IDs currently in the world roster (human + AI)."""
        try:
            roster = await self._get_roster_directory()
            return [entry["session_id"] for entry in roster if entry.get("session_id")]
        except Exception:
            return []

    async def get_human_player_names(self) -> list[str]:
        """Return display/player names for human (non-agent) roster entries."""
        _AGENT_SLUG = re.compile(r"^[a-z][a-z0-9_]*[-_]\d{8}")
        try:
            roster = await self._get_roster_directory()
            names = []
            for entry in roster:
                sid = entry.get("session_id", "")
                if _AGENT_SLUG.match(sid):
                    continue  # skip AI agent sessions
                for name_field in ("player_name", "display_name"):
                    val = entry.get(name_field)
                    if val:
                        names.append(val)
                        break
            return names
        except Exception:
            return []

    async def get_roster_display_names(self) -> list[str]:
        """Return display names for all active roster entries, human and AI."""
        try:
            roster = await self._get_roster_directory()
            names: list[str] = []
            seen: set[str] = set()
            for entry in roster:
                value = str(
                    entry.get("display_name") or entry.get("player_name") or ""
                ).strip()
                if not value:
                    continue
                normalized = value.lower()
                if normalized in seen:
                    continue
                seen.add(normalized)
                names.append(value)
            return names
        except Exception:
            return []

    async def get_roster_recipients(self) -> list[DMRecipient]:
        """Return deliverable DM recipients from the current roster."""
        try:
            roster = await self._get_roster_directory()
        except Exception:
            return []

        recipients: list[DMRecipient] = []
        seen: set[tuple[str, str]] = set()
        for entry in roster:
            session_id = str(entry.get("session_id") or "").strip()
            label = str(
                entry.get("display_name") or entry.get("player_name") or ""
            ).strip()
            recipient_key = str(entry.get("recipient_key") or "").strip()
            recipient_type = str(entry.get("recipient_type") or "").strip() or "agent"
            if not session_id or not label:
                continue
            if not recipient_key:
                session_id = str(entry.get("session_id") or "").strip()
                if not session_id:
                    continue
                agent_key = _agent_key_from_session_id(session_id)
                if agent_key:
                    recipient = DMRecipient(
                        label=label, recipient_key=agent_key, recipient_type="agent"
                    )
                else:
                    recipient = DMRecipient(
                        label=label, recipient_key=session_id, recipient_type="player"
                    )
            else:
                recipient = DMRecipient(
                    label=label,
                    recipient_key=recipient_key,
                    recipient_type=recipient_type,
                )
            dedupe_key = (recipient.recipient_type, recipient.recipient_key)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            recipients.append(recipient)
        return recipients

    async def resolve_dm_recipient(self, recipient: str) -> DMRecipient | None:
        raw = re.sub(r"\s+", " ", str(recipient or "").strip())
        if not raw:
            return None

        lowered = raw.lower()
        compact = lowered.replace("_", " ").replace("-", " ")
        roster = await self.get_roster_recipients()
        if not roster:
            return None

        exact_matches = [
            item for item in roster if item.label.strip().lower() == lowered
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]

        compact_matches = [
            item
            for item in roster
            if item.label.strip().lower().replace("_", " ").replace("-", " ") == compact
            or item.recipient_key.strip().lower().replace("_", " ").replace("-", " ")
            == compact
        ]
        if len(compact_matches) == 1:
            return compact_matches[0]

        first_name_matches = [
            item
            for item in roster
            if item.label.split(" ", 1)[0].strip().lower() == lowered
        ]
        if len(first_name_matches) == 1:
            return first_name_matches[0]

        return None

    # ------------------------------------------------------------------
    # Session Bootstrap
    # ------------------------------------------------------------------

    async def bootstrap_session(
        self,
        session_id: str,
        world_id: str,
        world_theme: str,
        player_role: str,
        *,
        actor_id: str = "",
        tone: str = "grounded, observational",
        description: str = "",
        entry_location: str = "",
    ) -> dict:
        payload: dict[str, Any] = {
            "session_id": session_id,
            "world_id": world_id,
            "world_theme": world_theme,
            "player_role": player_role,
            "tone": tone,
            "bootstrap_source": "worldweaver-agent",
        }
        if actor_id:
            payload["actor_id"] = actor_id
        if description:
            payload["description"] = description
        if entry_location:
            payload["entry_location"] = entry_location

        path = (
            "/api/session/bootstrap/resident"
            if self._resident_signer is not None
            else "/api/session/bootstrap"
        )
        resp = await self._post(path, payload, timeout=60.0)
        return resp.json()

    async def leave_session(
        self, session_id: str, *, transition_id: str
    ) -> dict[str, Any]:
        """Retire one live city incarnation while preserving its public history."""
        resp = await self._post(
            "/api/session/leave",
            {"session_id": session_id, "transition_id": transition_id},
            timeout=15.0,
        )
        return resp.json()

    async def get_travel_destinations(self) -> dict[str, Any]:
        """List routes from this city pack joined to currently reachable destination nodes."""
        resp = await self._get("/api/world/travel/destinations", timeout=10.0)
        return resp.json()

    async def depart_session_for_travel(
        self,
        *,
        session_id: str,
        route_id: str,
        destination_shard: str,
        travel_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Retire the source session through the recoverable federation handoff."""
        payload: dict[str, Any] = {
            "session_id": session_id,
            "route_id": route_id,
            "destination_shard": destination_shard,
            "travel_id": travel_id,
        }
        if reason:
            payload["reason"] = reason
        resp = await self._post("/api/session/travel/depart", payload, timeout=30.0)
        return resp.json()

    async def retry_travel_departure(self, travel_id: str) -> dict[str, Any]:
        resp = await self._post(
            f"/api/session/travel/{travel_id}/retry-departure",
            {},
            timeout=30.0,
        )
        return resp.json()

    async def arrive_session_from_travel(
        self,
        *,
        travel_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Ask this destination node to boot the same actor into a fresh local session."""
        resp = await self._post(
            "/api/session/travel/arrive",
            {"travel_id": travel_id, "session_id": session_id},
            timeout=60.0,
        )
        return resp.json()

    async def retry_travel_arrival(self, travel_id: str) -> dict[str, Any]:
        resp = await self._post(
            f"/api/session/travel/{travel_id}/retry-arrival",
            {},
            timeout=60.0,
        )
        return resp.json()

    # ------------------------------------------------------------------
    # Scene (fast + slow loops)
    # ------------------------------------------------------------------

    async def get_scene(self, session_id: str) -> SceneData:
        resp = await self._get_with_retry(
            f"/api/world/scene/{session_id}", timeout=self._timeout_scene
        )
        data = resp.json()
        if not isinstance(data, dict):
            raise WorldClientError("scene response must be an object")
        return scene_data_from_payload(data, session_id=session_id)

    async def get_new_events(self, session_id: str, since: str) -> list[RecentEvent]:
        """Poll for events at the agent's location since a timestamp. Fast loop trigger."""
        resp = await self._get_with_retry(
            f"/api/world/scene/{session_id}/new-events",
            params={"since": since},
            timeout=self._timeout_scene,
        )
        data = resp.json()
        return [
            RecentEvent(
                who=e.get("who", ""),
                summary=e.get("summary", ""),
                ts=e.get("ts", ""),
                event_id=str(e.get("event_id", "") or ""),
                event_type=str(e.get("event_type", "") or ""),
            )
            for e in data.get("events", [])
        ]

    # ------------------------------------------------------------------
    # Actions (fast + slow loops)
    # ------------------------------------------------------------------

    async def post_action(self, session_id: str, action: str) -> TurnResult:
        """Submit a freeform action. No retries — idempotency not guaranteed."""
        resp = await self._post(
            "/api/action",
            {"session_id": session_id, "action": action},
            timeout=self._timeout_action,
        )
        data = resp.json()
        return TurnResult(
            narrative=data.get("narrative", ""),
            choices=data.get("choices", []),
            vars=data.get("vars", {}),
            public_summary=data.get("public_summary", ""),
            plausible=data.get("plausible", True),
        )

    async def post_world_trace(
        self, session_id: str, body: str, target: str = ""
    ) -> dict[str, Any]:
        """Leave a local physical trace. No action narrator and no retry."""
        resp = await self._post(
            "/api/world/traces",
            {"session_id": session_id, "body": body, "target": target},
            timeout=self._timeout_scene,
        )
        return dict(resp.json() or {})

    # ------------------------------------------------------------------
    # World memory (slow loop context)
    # ------------------------------------------------------------------

    async def get_world_facts(
        self, query: str, session_id: str | None = None, limit: int = 5
    ) -> list[WorldFact]:
        """Semantic search over world event history. Uses server-side embeddings."""
        params: dict[str, Any] = {"query": query, "limit": limit}
        if session_id:
            params["session_id"] = session_id
        resp = await self._get_with_retry(
            "/api/world/facts", params=params, timeout=self._timeout_scene
        )
        data = resp.json()
        return [
            WorldFact(summary=f.get("summary", ""))
            for f in data.get("facts", [])
            if f.get("summary")
        ]

    async def get_graph_facts(
        self, query: str, session_id: str | None = None, limit: int = 5
    ) -> list[WorldFact]:
        """Semantic search over active world fact graph. Uses server-side embeddings."""
        params: dict[str, Any] = {"query": query, "limit": limit}
        if session_id:
            params["session_id"] = session_id
        resp = await self._get_with_retry(
            "/api/world/graph/facts", params=params, timeout=self._timeout_scene
        )
        data = resp.json()
        return [
            WorldFact(
                summary=f.get("summary", ""),
                subject=(
                    f.get("subject_node", {}).get("name", "")
                    if isinstance(f.get("subject_node"), dict)
                    else ""
                ),
                predicate=f.get("predicate", ""),
                value=f.get("value", ""),
                confidence=f.get("confidence", 1.0),
            )
            for f in data.get("facts", [])
            if f.get("summary")
        ]

    # ------------------------------------------------------------------
    # Private correspondence
    # ------------------------------------------------------------------

    async def get_pending_correspondence(
        self, session_id: str, *, limit: int = 10
    ) -> list[CorrespondenceMessage]:
        """Offer private actor-addressed mail without consuming it."""

        resp = await self._get(
            f"/api/world/session/{session_id}/correspondence",
            params={"limit": max(1, min(100, int(limit)))},
            timeout=self._timeout_scene,
        )
        data = resp.json()
        return [
            CorrespondenceMessage(
                message_id=int(message.get("message_id") or 0),
                sender_actor_id=str(message.get("sender_actor_id") or ""),
                sender_name=str(message.get("sender_name") or ""),
                recipient_actor_id=str(message.get("recipient_actor_id") or ""),
                body=str(message.get("body") or ""),
                sent_at=str(message.get("sent_at") or ""),
            )
            for message in list(data.get("messages") or [])
            if isinstance(message, dict) and int(message.get("message_id") or 0) > 0
        ]

    async def acknowledge_correspondence(
        self, session_id: str, message_ids: list[int] | tuple[int, ...]
    ) -> dict[str, Any]:
        """Acknowledge mail only after the resident runtime has processed it."""

        resp = await self._post(
            f"/api/world/session/{session_id}/correspondence/acknowledge",
            {"message_ids": list(message_ids)},
            timeout=30.0,
        )
        return resp.json()

    async def send_correspondence(
        self, session_id: str, recipient_actor_id: str, body: str
    ) -> dict[str, Any]:
        """Send private mail to a known durable actor."""

        resp = await self._post(
            "/api/world/correspondence",
            {
                "session_id": session_id,
                "recipient_actor_id": recipient_actor_id,
                "body": body,
            },
            timeout=30.0,
        )
        return resp.json()

    # Retained only for the disabled comparison runtime. The corresponding
    # name-addressed server routes now return 410 rather than misdeliver mail.

    async def get_inbox(self, agent_name: str) -> list[DM]:
        """Mail loop: poll for unread DMs waiting for this agent. Marks them as read."""
        resp = await self._get_with_retry(
            f"/api/world/dm/inbox/{agent_name}", timeout=self._timeout_scene
        )
        data = resp.json()
        return [
            DM(filename=letter.get("filename", ""), body=letter.get("body", ""))
            for letter in data.get("letters", [])
        ]

    async def get_player_inbox(self, session_id: str) -> list[DM]:
        """Poll for DMs deposited by agents into a player session inbox."""
        resp = await self._get_with_retry(
            f"/api/world/dm/my-inbox/{session_id}", timeout=self._timeout_scene
        )
        data = resp.json()
        return [
            DM(filename=letter.get("filename", ""), body=letter.get("body", ""))
            for letter in data.get("letters", [])
        ]

    async def send_letter(
        self,
        from_name: str,
        to_agent: str,
        body: str,
        session_id: str,
        *,
        recipient_type: str = "agent",
    ) -> dict:
        resp = await self._post(
            "/api/world/dm",
            {
                "from_name": from_name,
                "to_agent": to_agent,
                "recipient": to_agent,
                "recipient_type": recipient_type,
                "body": body,
                "session_id": session_id,
            },
            timeout=30.0,
        )
        return resp.json()

    async def reply_letter(
        self, from_agent: str, to_session_id: str, body: str
    ) -> dict:
        resp = await self._post(
            "/api/world/dm/reply",
            {"from_agent": from_agent, "to_session_id": to_session_id, "body": body},
            timeout=30.0,
        )
        return resp.json()

    # ------------------------------------------------------------------
    # Location chat (co-located async messaging)
    # ------------------------------------------------------------------

    async def get_location_chat(
        self, location: str, since: str | None = None, session_id: str | None = None
    ) -> list[ChatMessage]:
        """Return recent chat messages at a location. Used by fast loop.

        Pass the resident's session_id so the engine includes speaker
        session/actor ids (needed to filter one's own utterances); sessionless
        reads get display names only.
        """
        params: dict[str, Any] = {"limit": "30"}
        if since:
            params["since"] = since
        if session_id:
            params["session_id"] = session_id
        resp = await self._get_with_retry(
            f"/api/world/location/{location}/chat",
            params=params,
            timeout=self._timeout_scene,
        )
        data = resp.json()
        return [
            ChatMessage(
                id=m.get("id", 0),
                session_id=m.get("session_id", ""),
                display_name=m.get("display_name") or m.get("session_id", "")[:12],
                message=m.get("message", ""),
                ts=m.get("ts", ""),
                actor_id=str(m.get("actor_id", "") or ""),
                location=str(data.get("location") or location),
            )
            for m in data.get("messages", [])
        ]

    async def wait_for_live_signals(
        self,
        session_id: str,
        *,
        cursor: LiveSignalCursor | None = None,
        wait_seconds: float = 0.0,
        limit: int = 10,
    ) -> LiveSignalBatch:
        """Establish or advance the durable exact-place signal cursor."""

        bounded_wait = max(0.0, min(25.0, float(wait_seconds)))
        params: dict[str, Any] = {
            "limit": max(1, min(100, int(limit))),
            "wait_seconds": bounded_wait,
        }
        if cursor is not None:
            params.update(
                {
                    "after": cursor.after_id,
                    "cursor_shard": cursor.shard_id,
                    "cursor_location": cursor.location,
                }
            )
        resp = await self._get(
            f"/api/world/session/{session_id}/signals",
            params=params,
            timeout=bounded_wait + 5.0,
        )
        data = resp.json()
        raw_cursor = data.get("cursor") if isinstance(data, dict) else None
        if not isinstance(raw_cursor, dict):
            raise WorldClientError("live signal response omitted its cursor")
        try:
            parsed_cursor = LiveSignalCursor(
                shard_id=str(raw_cursor["shard_id"]),
                location=str(raw_cursor["location"]),
                after_id=int(raw_cursor["after_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise WorldClientError(
                "live signal response had an invalid cursor"
            ) from exc
        events: list[LiveSignal] = []
        for raw in list(data.get("events") or []):
            if not isinstance(raw, dict):
                raise WorldClientError("live signal response had an invalid event")
            try:
                events.append(
                    LiveSignal(
                        id=int(raw["id"]),
                        kind=str(raw["type"]),
                        location=str(raw["location"]),
                        session_id=str(raw.get("session_id") or ""),
                        actor_id=str(raw.get("actor_id") or ""),
                        display_name=str(raw.get("display_name") or ""),
                        message=str(raw.get("message") or ""),
                        occurred_at=str(raw.get("occurred_at") or ""),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise WorldClientError(
                    "live signal response had an invalid event"
                ) from exc
        return LiveSignalBatch(
            cursor=parsed_cursor,
            cursor_status=str(data.get("cursor_status") or ""),
            retention=str(data.get("retention") or ""),
            events=tuple(events),
            has_more=bool(data.get("has_more")),
        )

    async def post_location_chat(
        self,
        location: str,
        session_id: str,
        message: str,
        display_name: str,
    ) -> dict:
        """Post a chat message at a location on behalf of an agent."""
        resp = await self._post(
            f"/api/world/location/{location}/chat",
            {
                "session_id": session_id,
                "message": message,
                "display_name": display_name,
            },
            timeout=30.0,
        )
        return resp.json()

    async def ensure_world_node(
        self,
        name: str,
        node_type: str = "location",
        metadata: dict | None = None,
    ) -> None:
        """Idempotently inject a named entity as a WorldNode. Used by the doula for place injection."""
        await self._post(
            "/api/world/graph/ensure_node",
            {"name": name, "node_type": node_type, "metadata": metadata or {}},
            timeout=30.0,
        )

    # ------------------------------------------------------------------
    # Real-world grounding + map movement
    # ------------------------------------------------------------------

    async def get_place_names(self) -> set[str]:
        """Return all canonical city-pack place names (locations + landmarks).

        Used by the doula to classify candidates as static entities. Returns
        a set of lowercase names for fast fuzzy-matching. Returns empty set
        on failure — callers must handle gracefully.
        """
        try:
            resp = await self._get("/api/world/place-names", timeout=10.0)
            data = resp.json()
            return {entry["name"] for entry in data.get("place_names", [])}
        except Exception as e:
            logger.debug("[place-names] fetch failed: %s", e)
            return set()

    async def get_neighborhood_vitality(self, hours: int = 6) -> dict[str, dict]:
        """Return neighborhood vitality rows keyed by neighborhood name."""
        try:
            resp = await self._get(
                "/api/world/vitality/neighborhoods",
                params={"hours": hours},
                timeout=10.0,
            )
            data = resp.json()
            rows = data.get("neighborhoods", [])
            if not isinstance(rows, list):
                return {}
            result: dict[str, dict] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or "").strip()
                if name:
                    result[name] = row
            return result
        except Exception as e:
            logger.debug("[neighborhood-vitality] fetch failed: %s", e)
            return {}

    async def get_news(self) -> list[str]:
        """
        Fetch recent SF/Bay Area news headlines from the grounding endpoint.
        Returns a list of headline strings (empty list on failure).
        Cached server-side for 1 hour — safe to call every ground loop cycle.
        """
        try:
            resp = await self._get("/api/world/grounding/news", timeout=8.0)
            return [item["title"] for item in resp.json().get("headlines", [])]
        except Exception as e:
            logger.debug("[news] fetch failed: %s", e)
            return []

    # ------------------------------------------------------------------
    # Doula polls — backend-tracked classification votes
    # ------------------------------------------------------------------

    async def create_doula_poll(
        self,
        candidate_name: str,
        context_lines: list[str],
        entry_location: str | None,
        entity_class: str,
        weight: float,
        voters: list[str],
        expires_in_seconds: int = 7200,
    ) -> str:
        """Create a poll on the backend. Returns the poll_id."""
        resp = await self._post(
            "/api/world/doula/polls",
            {
                "candidate_name": candidate_name,
                "context_lines": context_lines,
                "entry_location": entry_location,
                "entity_class": entity_class,
                "weight": weight,
                "voters": voters,
                "expires_in_seconds": expires_in_seconds,
            },
        )
        return resp.json()["poll_id"]

    async def get_doula_polls(self) -> list[dict]:
        """Fetch all open (unresolved, unexpired) polls."""
        try:
            resp = await self._get("/api/world/doula/polls", timeout=10.0)
            return resp.json().get("polls", [])
        except Exception as e:
            logger.debug("[doula-polls] fetch failed: %s", e)
            return []

    async def cast_doula_vote(
        self, poll_id: str, voter_session_id: str, vote: str
    ) -> None:
        """Cast a vote on a poll. vote must be 'AGENT' or 'STATIC'."""
        await self._post(
            f"/api/world/doula/polls/{poll_id}/vote",
            {"voter_session_id": voter_session_id, "vote": vote},
        )

    async def resolve_doula_poll(self, poll_id: str) -> dict:
        """Resolve a poll and return the outcome dict."""
        resp = await self._post(f"/api/world/doula/polls/{poll_id}/resolve", {})
        return resp.json()

    async def get_grounding(self) -> dict:
        """
        Fetch current SF time + weather from the worldweaver grounding endpoint.
        Keys: datetime_str, day_of_week, time_of_day, season, hour, month,
              weather, temperature_f, weather_description
        Returns empty dict on failure — callers must handle gracefully.
        """
        try:
            resp = await self._get("/api/world/grounding", timeout=8.0)
            return resp.json()
        except Exception as e:
            logger.debug("[grounding] fetch failed: %s", e)
            return {}

    async def post_map_move(
        self,
        session_id: str,
        destination: str,
        *,
        allow_sublocation_create: bool = False,
    ) -> dict:
        """
        Move one hop toward destination along the city graph.
        Bypasses NL movement detection — explicit map route.
        Returns: {moved, from_location, to_location, route, route_remaining, narrative}
        """
        resp = await self._post(
            "/api/game/move",
            {
                "session_id": session_id,
                "destination": destination,
                "allow_sublocation_create": bool(allow_sublocation_create),
            },
            timeout=30.0,
        )
        return resp.json()

    # City map — grounded geography for slow loop context
    # ------------------------------------------------------------------

    async def get_location_map_context(self, session_id: str, location: str) -> str:
        """
        Fetch compressed prose geography context for a location.
        Returns a short text block (neighborhood, adjacency, transit, landmarks)
        suitable for injection into the slow loop prompt.
        Returns empty string if no city pack is available.
        """
        try:
            resp = await self._get_with_retry(
                f"/api/world/map/{session_id}/context",
                params={"location": location},
                timeout=10.0,
            )
            data = resp.json()
            return data.get("context", "")
        except Exception as e:
            logger.debug("[map] context fetch failed for %s: %s", location, e)
            return ""

    async def get_nearby_landmarks(
        self, location: str, radius_km: float = 0.75
    ) -> list[str]:
        """Return nearby landmark names for a neighborhood anchor."""
        try:
            resp = await self._get(
                "/api/world/landmarks/nearby",
                params={"location": location, "radius_km": radius_km},
                timeout=10.0,
            )
            data = resp.json()
            rows = data.get("landmarks", [])
            if not isinstance(rows, list):
                return []
            names: list[str] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or "").strip()
                if name:
                    names.append(name)
            return names
        except Exception as e:
            logger.debug("[landmarks] nearby fetch failed for %s: %s", location, e)
            return []

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        payload: dict | None = None,
        timeout: float,
    ) -> httpx.Response:
        """Build once, then sign and send the exact serialized request."""

        request_kwargs: dict[str, Any] = {
            "params": params,
            "timeout": timeout,
        }
        if payload is not None:
            request_kwargs["json"] = payload
        request = self._client.build_request(method, path, **request_kwargs)
        if self._resident_signer is not None:
            target = request.url.raw_path.decode("ascii")
            request.headers.update(
                self._resident_signer.signed_headers(
                    method=method,
                    target=target,
                    body=request.content,
                )
            )
        return await self._client.send(request)

    async def _get(
        self, path: str, *, params: dict | None = None, timeout: float = 30.0
    ) -> httpx.Response:
        try:
            resp = await self._send(
                "GET",
                path,
                params=params,
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError as e:
            raise WorldClientError(
                f"GET {path} returned {e.response.status_code}"
            ) from e

    async def _get_with_retry(
        self,
        path: str,
        *,
        params: dict | None = None,
        timeout: float = 30.0,
        max_retries: int = 2,
    ) -> httpx.Response:
        retryable = {429, 500, 502, 503}
        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                resp = await self._send(
                    "GET",
                    path,
                    params=params,
                    timeout=timeout,
                )
                if resp.status_code in retryable:
                    delay = 2**attempt
                    logger.warning(
                        "world GET %s: HTTP %s, retrying in %ss",
                        path,
                        resp.status_code,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    last_error = WorldClientError(f"HTTP {resp.status_code}")
                    continue
                resp.raise_for_status()
                return resp
            except httpx.TimeoutException:
                last_error = WorldClientError(f"GET {path} timed out")
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)
                    continue

        raise last_error or WorldClientError(f"GET {path} failed")

    async def _post(
        self, path: str, payload: dict, *, timeout: float = 60.0
    ) -> httpx.Response:
        try:
            resp = await self._send(
                "POST",
                path,
                payload=payload,
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError as e:
            raise WorldClientError(
                f"POST {path} returned {e.response.status_code}: {e.response.text[:200]}"
            ) from e

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> WorldWeaverClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()


def _agent_key_from_session_id(session_id: str) -> str | None:
    match = _AGENT_SLUG_RE.match(str(session_id or "").strip())
    if not match:
        return None
    return match.group(1)
