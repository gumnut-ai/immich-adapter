"""Sync stream generation — two-phase event streaming with FK integrity.

Orchestrates event fetching, entity hydration, and stream generation.
Delegates to submodules for event construction (events), entity fetching
(entity_fetch), and FK validation (fk_integrity).
"""

import json
import logging
from collections import defaultdict
from collections.abc import AsyncGenerator, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from gumnut import AsyncGumnut, NotFoundError
from gumnut.types.album_asset_response import AlbumAssetResponse
from gumnut.types.album_response import AlbumResponse
from gumnut.types.asset_response import AssetResponse
from gumnut.types.events_response import Data as EventData
from gumnut.types.face_response import FaceResponse
from gumnut.types.user_response import UserResponse

from routers.api.constants import GUMNUT_API_MAX_PAGE_SIZE
from routers.api.sync.converters import (
    gumnut_user_to_sync_auth_user_v1,
    gumnut_user_to_sync_user_metadata_v1,
    gumnut_user_to_sync_user_v1,
)
from routers.api.sync.entity_fetch import (
    fetch_current_album_memberships,
    fetch_entities_map,
    fetch_suppressed_face_ids,
    list_album_memberships,
    list_asset_memberships,
)
from routers.api.sync.events import (
    DELETE_EVENT_ENTITY_TYPES,
    convert_entity_to_sync_event,
    make_delete_sync_event,
    make_sync_event,
    removed_album_asset_pair,
    to_ack_string,
)
from routers.api.sync.fk_integrity import (
    SyncStreamStats,
    apply_payload_fk_overrides,
    check_fk_references,
    extract_payload_fk_refs,
    null_deleted_fk_references,
    payload_override,
)
from routers.api.sync.type_order import SYNC_TYPE_ORDER
from routers.immich_models import (
    SyncAssetDeleteV1,
    SyncAssetFaceDeleteV1,
    SyncEntityType,
    SyncRequestType,
    SyncStreamDto,
)
from routers.utils.concurrency import gather_with_concurrency
from routers.utils.gumnut_id_conversion import (
    safe_uuid_from_asset_id,
    safe_uuid_from_face_id,
    safe_uuid_from_user_id,
)
from services.checkpoint_store import Checkpoint

logger = logging.getLogger(__name__)

# Page size for events API pagination
EVENTS_PAGE_SIZE = GUMNUT_API_MAX_PAGE_SIZE


@dataclass
class SyncBound:
    """The events-feed ``as_of`` every entity type in one sync reads under.

    Each events read stops at the point where every earlier write had finished,
    and returns that point as ``as_of``. Entity types stream one after another,
    parents first, so a later child read would stop at a later point and could
    deliver a row whose parent the earlier read stopped short of; the phone
    enforces those foreign keys. Passing the first read's ``as_of`` to every
    later read gives the whole sync one bound. It also ends the sync: writes
    that land mid-sync wait for the next one.
    """

    as_of: str | None = None


class StackRowReadIncomplete(Exception):
    """A stack upsert event names a row the bulk read did not return, no
    delete event in the sync window explains the absence, and a direct read
    still finds the stack.

    A transiently-invisible row (e.g. read lag between the events endpoint and
    ``list_stacks``), not a deleted stack — surfaced so the sync truncates and
    retries with the cursor preserved. Skipping instead would advance the
    cursor past the stack while the asset pass still stamps ``stackId`` on its
    members, and the mobile timeline hides any asset whose ``stackId`` names no
    stack row — a hidden burst that would not self-heal until some later stack
    event re-emitted the row.

    A lagging row resolves on the retry by becoming visible. A deleted stack
    never reaches here: its delete is in this window, or the direct read
    returns 404 (the feed is not in commit order, so the delete can land in an
    earlier sync than an update to the same stack). A stack that fails
    *persistently* wedges the pass until it recovers — loud in the logs, and
    the same trade-off the member-read failures in ``entity_fetch`` already
    make; never stranding a member is the priority.
    """


# Event types that are intentionally skipped (not converted to sync events).
# Empty for now — kept as a frozenset to preserve the lookup contract in
# _stream_entity_type for future skip rules.
_SKIPPED_EVENT_TYPES: frozenset[str] = frozenset()

# When a client requests a V2 request type, skip its V1 counterpart: both map to
# the same Gumnut entity type, so streaming both would duplicate every event. The
# mobile client version-gates V1-vs-V2 and sends only one, but a non-standard
# client could request both — this keeps the stream single-emission.
_V1_SUPERSEDED_BY_V2: dict[SyncRequestType, SyncRequestType] = {
    SyncRequestType.AssetsV1: SyncRequestType.AssetsV2,
    SyncRequestType.AlbumsV1: SyncRequestType.AlbumsV2,
    SyncRequestType.AssetFacesV1: SyncRequestType.AssetFacesV2,
}

# Sync entity types that are streamed as upserts only — their delete events are
# handled by another sync type's pass, so this pass must skip them. AlbumUserV1
# is derived from "album" events, which it shares with the AlbumsV1/V2 pass; an
# album_deleted event there already emits AlbumDeleteV1, and the client's
# remoteAlbumUserEntity.albumId FK cascades on album deletion (onDelete:
# cascade), removing the owner row automatically. Re-emitting the album delete
# from this pass would duplicate the AlbumDeleteV1 event, so deletes are skipped.
# This assumes an AlbumsV1/V2 pass is co-requested to emit the delete — the v3
# client always requests AlbumsV2 alongside AlbumUsersV1, so that holds.
_DERIVED_UPSERT_ONLY_TYPES: frozenset[SyncEntityType] = frozenset(
    {SyncEntityType.AlbumUserV1}
)

# Entity types whose upsert is built from current state alone, so every event
# for one entity in a sync yields the same row; a pass emits each entity once.
# A type whose upsert takes a value from the event payload must stay out. See
# "Repeated Events for One Entity" in the sync stream architecture doc.
_CURRENT_STATE_ENTITY_TYPES: frozenset[str] = frozenset(
    {"person", "metadata", "album_asset", "stack"}
)

# Delete events whose entity can come back: the pass re-reads the entity and
# upserts it when it is live again. This and the membership pass's album and
# asset events are explained in "Album Trash and Restore" and "Asset Restore"
# in the sync stream architecture doc.
_REREAD_DELETE_EVENT_TYPES: frozenset[str] = frozenset({"album_trashed"})
# A membership pass with no checkpoint leaves asset events out.
_FIRST_MEMBERSHIP_FEED_ENTITY_TYPES = "album_asset,album"
_MEMBERSHIP_FEED_ENTITY_TYPES = f"{_FIRST_MEMBERSHIP_FEED_ENTITY_TYPES},asset"

# Skipped repeats that may go unacked before a page ends with a SyncAckV1
# line. A larger value re-reads more after an interrupted sync; a smaller one
# costs the client more ack requests. The value is a judgment, not a measurement.
_SKIPPED_REPEATS_PER_ACK = 5000

# Order for streaming delete events — reverse of FK dependency order.
# Children are deleted before parents so the client can clean up FK references
# before the referenced entity is removed. This is the inverse of
# SYNC_TYPE_ORDER's upsert ordering.
_DELETE_TYPE_ORDER: list[SyncEntityType] = [
    SyncEntityType.AssetFaceDeleteV1,
    SyncEntityType.AlbumToAssetDeleteV1,
    SyncEntityType.PersonDeleteV1,
    SyncEntityType.AlbumDeleteV1,
    SyncEntityType.AssetDeleteV1,
    # Delete member assets before their stack; dissolve updates ran in phase 1.
    SyncEntityType.StackDeleteV1,
    # A pass's ack held until its deletes are delivered.
    SyncEntityType.SyncAckV1,
]

# Request types that are accepted but have no Gumnut equivalent, so nothing is
# emitted for them (the client tolerates absence). Listing them here prevents an
# "unsupported" warning and logs them as intentional no-ops instead — the v3
# mobile client requests all of these on every sync, so leaving them off this
# list spams a misleading "unsupported types" warning each cycle.
#   - AssetEditsV1:        Gumnut has no asset edit history.
#   - AssetOcrV1:          Gumnut has no OCR text data (new v3 entity type).
#   - AssetMetadataV1:     iCloud/device linking metadata; Gumnut has none, and
#                          own-asset EXIF is delivered via AssetExifsV1 instead.
#   - PartnerAssetsV2:     Gumnut is single-user; there is no partner sharing.
#   - PartnersV1 /
#     PartnerAssetExifsV1 /
#     PartnerStacksV1:     partner-sharing streams — none for a single user.
#   - AlbumAssetsV2:       album assets are the user's own, already streamed via
#                          AssetsV2 + AlbumToAssetsV1 (this stream is for assets
#                          shared into an album by other users, which Gumnut lacks).
#   - AlbumAssetExifsV1:   EXIF for other users' album assets; own-album-photo
#                          EXIF arrives via AssetExifsV1.
#   - MemoriesV1 /
#     MemoryToAssetsV1:    Gumnut has no memories feature; the tab renders empty.
# StacksV1 is event-driven via SYNC_TYPE_ORDER; PartnerStacksV1 remains a no-op.
# UserMetadataV1 is deliberately NOT here — it is emitted (a synthesized
# preferences row); see gumnut_user_to_sync_user_metadata_v1.
_NOOP_REQUEST_TYPES: dict[SyncRequestType, SyncEntityType] = {
    SyncRequestType.AssetEditsV1: SyncEntityType.AssetEditV1,
    SyncRequestType.AssetOcrV1: SyncEntityType.AssetOcrV1,
    SyncRequestType.AssetMetadataV1: SyncEntityType.AssetMetadataV1,
    SyncRequestType.PartnerAssetsV2: SyncEntityType.PartnerAssetV2,
    SyncRequestType.PartnersV1: SyncEntityType.PartnerV1,
    SyncRequestType.PartnerAssetExifsV1: SyncEntityType.PartnerAssetExifV1,
    SyncRequestType.PartnerStacksV1: SyncEntityType.PartnerStackV1,
    SyncRequestType.AlbumAssetsV2: SyncEntityType.AlbumAssetCreateV2,
    SyncRequestType.AlbumAssetExifsV1: SyncEntityType.AlbumAssetExifCreateV1,
    SyncRequestType.MemoriesV1: SyncEntityType.MemoryV1,
    SyncRequestType.MemoryToAssetsV1: SyncEntityType.MemoryToAssetV1,
}

# User types below are handled outside SYNC_TYPE_ORDER.
_SUPPORTED_REQUEST_TYPES: frozenset[SyncRequestType] = frozenset(
    {request_type for request_type, _, _ in SYNC_TYPE_ORDER}
    | {
        SyncRequestType.AuthUsersV1,
        SyncRequestType.UsersV1,
        SyncRequestType.UserMetadataV1,
    }
    | _NOOP_REQUEST_TYPES.keys()
)


async def _stacks_not_found(
    gumnut_client: AsyncGumnut, stack_ids: list[str]
) -> list[str]:
    """Return the stack ids a direct read reports as not found."""

    async def _is_gone(stack_id: str) -> bool:
        try:
            await gumnut_client.stacks.retrieve_stack(stack_id)
        except NotFoundError:
            return True
        return False

    gone = await gather_with_concurrency(
        [_is_gone(stack_id) for stack_id in stack_ids], cancel_on_error=True
    )
    return [
        stack_id for stack_id, is_gone in zip(stack_ids, gone, strict=True) if is_gone
    ]


async def _require_missing_stacks_deleted(
    gumnut_client: AsyncGumnut,
    absent_ids: set[str],
    page_events: Sequence[EventData],
    page_has_more: bool,
    next_cursor: str | None,
    bound: SyncBound,
) -> None:
    """Raise unless every absent stack row is explained by an in-window delete.

    ``absent_ids`` are ids the bulk read did not return at all — distinct from
    ``fetch_entities_map``'s ``missing_ids``, which the read returned but
    deliberately degraded.

    A stack **created and deleted within one sync window** is legitimately
    absent from ``list_stacks`` — its create is an upsert event, but the row is
    already gone — so treating every missing row as retriable would wedge the
    sync forever on a stack that can never be fetched. The absence is excused
    exactly when a ``stack_deleted`` event for the id exists in the window:
    first checked against the current page (free), then by paging the remaining
    stack events forward to the window bound. The events API has no entity-id
    filter, so the look-ahead is a scan — acceptable because it runs only in
    the rare missing-row case and stack events are sparse.
    ``next_cursor`` is the current page's; the scan reads under ``bound``.

    An id still unexplained gets a direct read; a 404 means the stack is gone.
    Any other id raises :class:`StackRowReadIncomplete` (see there for why a
    lagging row self-heals and a persistent failure wedges the pass,
    deliberately).
    """
    unexplained = absent_ids - {
        event.entity_id for event in page_events if event.event_type == "stack_deleted"
    }
    last_cursor = next_cursor
    has_more = page_has_more
    while unexplained and has_more and last_cursor is not None:
        # The dict is deliberate: the SDK types entity_types as a string
        # sequence, but the API also accepts the plain string
        # _stream_entity_type sends — the untyped dict is what lets the same
        # wire shape pass the type checker.
        params: dict[str, Any] = {
            "entity_types": "stack",
            "limit": EVENTS_PAGE_SIZE,
            "after_cursor": last_cursor,
        }
        if bound.as_of is not None:
            params["as_of"] = bound.as_of
        events_response = await gumnut_client.events.get(**params)
        events = events_response.data
        if not events:
            break
        unexplained -= {
            event.entity_id for event in events if event.event_type == "stack_deleted"
        }
        last_cursor = events_response.next_cursor
        has_more = events_response.has_more

    if unexplained:
        # The feed is not in commit order, so a stack's delete can sort ahead of
        # an earlier-starting update and land in a prior sync. A 404 on a direct
        # read confirms the stack is gone.
        unexplained -= set(await _stacks_not_found(gumnut_client, sorted(unexplained)))

    if unexplained:
        raise StackRowReadIncomplete(
            f"{len(unexplained)} stack row(s) missing from the bulk read with "
            f"no delete event in the sync window "
            f"(sample: {sorted(unexplained)[:10]})"
        )


def _album_withheld(row: AlbumAssetResponse, stats: SyncStreamStats) -> bool:
    """Whether this stream's album pass withheld the row's album.

    A membership row for an album the client lacks fails the client's foreign
    key. The restore that makes the album live again is outside this sync, so
    the next sync re-sends the album's memberships.
    """
    return row.album_id in stats.withheld_album_ids


def _membership_line(
    row: AlbumAssetResponse,
    ack_cursor: str,
    fk_cursor: str,
    owner_id: UUID,
    sync_entity_type: SyncEntityType,
    stats: SyncStreamStats,
    checkpoint_map: dict[SyncEntityType, Checkpoint],
) -> str:
    """Record and FK-check a membership row, then convert it to a sync line."""
    stats.streamed_ids["album_asset"].add(row.id)
    check_fk_references("album_asset", row, stats, checkpoint_map, fk_cursor)
    return convert_entity_to_sync_event(
        "album_asset", row, owner_id, ack_cursor, sync_entity_type
    )


def _restored_membership_lines(
    rows: list[AlbumAssetResponse],
    event_cursor: str,
    hold_cursor: str | None,
    emitted_ids: set[str],
    owner_id: UUID,
    sync_entity_type: SyncEntityType,
    stats: SyncStreamStats,
    checkpoint_map: dict[SyncEntityType, Checkpoint],
) -> list[str]:
    """Lines re-sending the memberships a restore brought back.

    Rows already emitted in the pass or whose album was withheld are dropped.
    Only the last row acks the restore; the others hold the position before it.
    """
    rows = [
        row
        for row in rows
        if row.id not in emitted_ids and not _album_withheld(row, stats)
    ]
    lines = []
    for index, row in enumerate(rows):
        ack_cursor = event_cursor if index == len(rows) - 1 else hold_cursor
        emitted_ids.add(row.id)
        lines.append(
            _membership_line(
                row,
                ack_cursor or "",
                event_cursor,
                owner_id,
                sync_entity_type,
                stats,
                checkpoint_map,
            )
        )
    return lines


def _ack_only_line(sync_entity_type: SyncEntityType, cursor: str) -> str:
    """A SyncAckV1 line: it delivers no row and moves the pass's checkpoint."""
    return make_sync_event(
        SyncEntityType.SyncAckV1, {}, cursor, ack_type=sync_entity_type
    )


async def _stream_entity_type(
    gumnut_client: AsyncGumnut,
    gumnut_entity_type: str,
    sync_entity_type: SyncEntityType,
    owner_id: UUID,
    checkpoint: Checkpoint | None,
    bound: SyncBound,
    stats: SyncStreamStats,
    checkpoint_map: dict[SyncEntityType, Checkpoint],
    delete_buffer: list[tuple[str, SyncEntityType]] | None = None,
    emit_deletes: bool = True,
) -> AsyncGenerator[tuple[str, int]]:
    """
    Stream events for a single entity type using the events API.

    Fetches lightweight events, then batch-fetches full entities for
    upsert events. Delete events are either yielded directly or buffered
    for later delivery depending on the ``delete_buffer`` parameter.

    When ``delete_buffer`` is provided, delete events are appended to it
    instead of being yielded. This supports the two-phase streaming
    strategy where all upserts are streamed first (preserving FK parent
    ordering) and deletes are streamed afterward in reverse FK order.

    Args:
        gumnut_client: The Gumnut API client
        gumnut_entity_type: The entity type string for the Gumnut API (e.g., "asset")
        sync_entity_type: The Immich sync entity type (e.g., SyncEntityType.AssetV1)
        owner_id: The owner UUID
        checkpoint: The checkpoint with cursor (None for full sync)
        bound: The events-feed bound shared by every entity type in this sync
        stats: Mutable stats tracker for streamed IDs, skip counts, and FK warnings
        checkpoint_map: All checkpoints for this sync (used for FK reference checks)
        delete_buffer: If provided, delete events are appended here instead of yielded
        emit_deletes: If False, delete events are skipped entirely (the cursor
            still advances). Used for derived upsert-only sync types whose deletes
            are handled by another pass — see _DERIVED_UPSERT_ONLY_TYPES.

    Yields:
        Tuples of (json_line, count) for each upsert event (deletes buffered when delete_buffer is set)
    """
    last_cursor = checkpoint.cursor if checkpoint else None
    count = 0
    # Cursor of the event before the one being processed: an event cursor,
    # never a page's next_cursor, which carries that read's bound.
    prev_cursor = last_cursor
    membership_pass = gumnut_entity_type == "album_asset"
    if not membership_pass:
        feed_entity_types = gumnut_entity_type
    elif last_cursor is None:
        feed_entity_types = _FIRST_MEMBERSHIP_FEED_ENTITY_TYPES
    else:
        feed_entity_types = _MEMBERSHIP_FEED_ENTITY_TYPES
    # Buffered trash deletes by entity ID, dropped if a later upsert in this
    # pass finds the entity live again.
    buffered_trash_deletes: dict[str, list[tuple[str, SyncEntityType]]] = defaultdict(
        list
    )

    # See _CURRENT_STATE_ENTITY_TYPES. absent_ids are entities a read in this
    # pass did not return. The feed holds only committed changes, so such a
    # row is deleted and is not read or reported again. Metadata is the
    # exception: its read also misses an asset that is trashed or outside the
    # session library, either of which can change mid-pass. A membership
    # hidden by a trashed album or asset is absent too; its restore re-sends it.
    skip_repeats = gumnut_entity_type in _CURRENT_STATE_ENTITY_TYPES
    absence_is_final = skip_repeats and gumnut_entity_type != "metadata"
    emitted_ids: set[str] = set()
    absent_ids: set[str] = set()
    reported_absent_ids: set[str] = set()
    # The membership pass resumes only from its own checkpoint, so once it has
    # buffered a delete its ack-only lines wait until after the delete phase:
    # an interrupted stream must not store a checkpoint past an undelivered
    # removal.
    holds_deletes = False
    # Restored assets whose memberships this pass has read.
    read_restored_asset_ids: set[str] = set()
    # Owning assets the face pass has read and found to expose face geometry.
    exposable_asset_ids: set[str] = set()
    # Cursor of the latest skipped repeat since the last emitted row.
    unacked_cursor: str | None = None
    skipped_repeats = 0

    while True:
        # Read under the sync's shared bound (see SyncBound), and continue from
        # next_cursor rather than the last event's cursor: next_cursor keeps
        # this read's bound, while an event's cursor is a bare position.
        params: dict[str, Any] = {
            "entity_types": feed_entity_types,
            "limit": EVENTS_PAGE_SIZE,
        }
        if last_cursor is not None:
            params["after_cursor"] = last_cursor
        if bound.as_of is not None:
            params["as_of"] = bound.as_of

        events_response = await gumnut_client.events.get(**params)
        if bound.as_of is None:
            bound.as_of = events_response.as_of

        events = events_response.data
        if not events:
            break

        # In the membership pass, album and asset events only drive restores;
        # keep them out of every album_asset read below.
        own_events = (
            [event for event in events if event.entity_type == "album_asset"]
            if membership_pass
            else events
        )

        # Collect entity IDs from upsert events (non-delete, non-skipped), and
        # from deletes that a live entity reverses.
        upsert_ids = [
            event.entity_id
            for event in own_events
            if (
                event.event_type not in DELETE_EVENT_ENTITY_TYPES
                or event.event_type in _REREAD_DELETE_EVENT_TYPES
            )
            and event.event_type not in _SKIPPED_EVENT_TYPES
            and event.entity_id not in emitted_ids
            and event.entity_id not in absent_ids
        ]

        # Batch-fetch entities for upserts
        entities_map, missing_ids = await fetch_entities_map(
            gumnut_client, gumnut_entity_type, upsert_ids
        )

        # Resolve face gates in bulk from their owning assets, reading only
        # the owners no earlier page found exposable.
        suppressed_face_ids: set[str] = set()
        if gumnut_entity_type == "face" and entities_map:
            suppressed_face_ids = await fetch_suppressed_face_ids(
                gumnut_client,
                [e for e in entities_map.values() if isinstance(e, FaceResponse)],
                exposable_asset_ids,
            )

        # Track entity IDs that were requested but not returned (deleted/404)
        not_returned = set(upsert_ids) - entities_map.keys()
        if not_returned:
            # A missing stack row is only safely skippable when a delete
            # explains it — see StackRowReadIncomplete. Rows the fetch returned
            # but deliberately degraded (undecodable id, in missing_ids) are
            # excluded: they are not evidence of read lag.
            if gumnut_entity_type == "stack":
                await _require_missing_stacks_deleted(
                    gumnut_client,
                    not_returned - missing_ids,
                    own_events,
                    events_response.has_more,
                    events_response.next_cursor,
                    bound,
                )
            stats.not_found_ids[gumnut_entity_type].update(not_returned)
            if absence_is_final:
                absent_ids.update(not_returned)
        # An asset absent on an earlier page can be back in the library now.
        stats.not_found_ids[gumnut_entity_type].difference_update(entities_map)
        if sync_entity_type in (SyncEntityType.AlbumV1, SyncEntityType.AlbumV2):
            stats.withheld_album_ids.update(not_returned)
            stats.withheld_album_ids.difference_update(entities_map)

        # Verify that IDs referenced in event payloads (e.g. face_updated's
        # person_id, album_updated's album_cover_asset_id) still exist in
        # production. The payload override captures the causally-consistent
        # value at event time, but the referenced entity may have been deleted
        # since. A confirmed 404 adds the ID to stats.not_found_ids so
        # null_deleted_fk_references can strip the reference before the event
        # reaches the client — otherwise the client hits a SQLite FK violation
        # (e.g., asset_face_entity → person) on insert. See the
        # sync-stream-event-ordering design doc, "Fix 5".
        payload_refs = extract_payload_fk_refs(gumnut_entity_type, own_events)
        for ref_type, ref_ids in payload_refs.items():
            unknown_ids = (
                ref_ids
                - stats.streamed_ids.get(ref_type, set())
                - stats.not_found_ids.get(ref_type, set())
            )
            if not unknown_ids:
                continue
            ref_map, _ = await fetch_entities_map(
                gumnut_client, ref_type, list(unknown_ids)
            )
            missing = unknown_ids - ref_map.keys()
            if missing:
                stats.not_found_ids[ref_type].update(missing)
                logger.info(
                    "Payload FK verification found deleted entities",
                    extra={
                        "entity_type": gumnut_entity_type,
                        "referenced_type": ref_type,
                        "missing_count": len(missing),
                        "missing_ids": sorted(missing),
                    },
                )

        # A removal names an (album, asset) pair that a later transaction may
        # have re-added, so re-read whether each pair is a member now.
        current_memberships = (
            await fetch_current_album_memberships(
                gumnut_client,
                {
                    pair
                    for event in own_events
                    if (pair := removed_album_asset_pair(event)) is not None
                },
            )
            if membership_pass
            else {}
        )

        # Re-send a restored album's memberships only while it is live and
        # this stream's album pass did not withhold it.
        restored_album_ids = (
            [
                event.entity_id
                for event in events
                if event.entity_type == "album"
                and event.event_type == "album_restored"
                and event.entity_id not in stats.withheld_album_ids
            ]
            if membership_pass
            else []
        )
        live_restored_albums: set[str] = set()
        if restored_album_ids:
            live_albums, _ = await fetch_entities_map(
                gumnut_client, "album", restored_album_ids
            )
            live_restored_albums = set(live_albums)

        # Re-send a restored asset's memberships, which membership reads hid
        # while it was in trash. Reads are current state, so one per asset
        # per pass is enough; a later restore of the same asset adds nothing.
        restored_asset_ids = (
            list(
                dict.fromkeys(
                    event.entity_id
                    for event in events
                    if event.entity_type == "asset"
                    and event.event_type == "asset_restored"
                    and event.entity_id not in read_restored_asset_ids
                )
            )
            if membership_pass
            else []
        )
        restored_asset_rows: dict[str, list[AlbumAssetResponse]] = {}
        if restored_asset_ids:
            restored_asset_rows = dict(
                zip(
                    restored_asset_ids,
                    await gather_with_concurrency(
                        [
                            list_asset_memberships(gumnut_client, asset_id)
                            for asset_id in restored_asset_ids
                        ],
                        cancel_on_error=True,
                    ),
                    strict=True,
                )
            )
            read_restored_asset_ids.update(restored_asset_ids)

        # Process events in order
        for event in events:
            hold_cursor, prev_cursor = prev_cursor, event.cursor

            if membership_pass and event.entity_type != "album_asset":
                rows: list[AlbumAssetResponse] = []
                if (
                    event.event_type == "album_restored"
                    and event.entity_id in live_restored_albums
                ):
                    rows = await list_album_memberships(gumnut_client, event.entity_id)
                elif event.event_type == "asset_restored":
                    rows = restored_asset_rows.pop(event.entity_id, [])
                lines = _restored_membership_lines(
                    rows,
                    event.cursor,
                    hold_cursor,
                    emitted_ids,
                    owner_id,
                    sync_entity_type,
                    stats,
                    checkpoint_map,
                )
                for line in lines:
                    yield line, 1
                count += len(lines)
                if lines:
                    if event.entity_type == "album":
                        stats.restored_album_memberships += len(lines)
                    else:
                        stats.restored_asset_memberships += len(lines)
                    unacked_cursor = None
                    skipped_repeats = 0
                    continue
                # Nothing to deliver: move the checkpoint past it like a
                # skipped repeat.
                unacked_cursor = event.cursor
                skipped_repeats += 1
                continue

            if event.event_type in _SKIPPED_EVENT_TYPES:
                # Intentionally skipped event type — advance cursor only
                logger.debug(
                    "Skipping unsupported event type",
                    extra={
                        "event_type": event.event_type,
                        "entity_id": event.entity_id,
                        "entity_type": event.entity_type,
                    },
                )
                continue

            revived = (
                event.event_type in _REREAD_DELETE_EVENT_TYPES
                and event.entity_id in entities_map
            )
            if event.event_type in DELETE_EVENT_ENTITY_TYPES and not revived:
                # Delete event — convert and either buffer or yield.
                # Skip entirely for derived upsert-only passes: the delete is
                # emitted by the entity type that owns these events (e.g. the
                # album pass owns album_deleted), and re-emitting here would
                # duplicate it. The cursor still advances past this event below.
                if not emit_deletes:
                    continue
                pair = removed_album_asset_pair(event)
                membership = current_memberships.get(pair) if pair is not None else None
                if membership is not None and not _album_withheld(membership, stats):
                    # Re-added since: upsert the current row instead.
                    if skip_repeats:
                        emitted_ids.add(membership.id)
                        unacked_cursor = None
                        skipped_repeats = 0
                    yield (
                        _membership_line(
                            membership,
                            event.cursor,
                            event.cursor,
                            owner_id,
                            sync_entity_type,
                            stats,
                            checkpoint_map,
                        ),
                        1,
                    )
                    count += 1
                    continue
                result = make_delete_sync_event(event)
                if result:
                    json_line, delete_sync_type = result
                    if delete_buffer is not None:
                        delete_buffer.append((json_line, delete_sync_type))
                        stats.buffered_deletes += 1
                        if membership_pass:
                            # The held ack follows the delete, so it may
                            # cover the removal.
                            holds_deletes = True
                            unacked_cursor = event.cursor
                        if event.event_type in _REREAD_DELETE_EVENT_TYPES:
                            buffered_trash_deletes[event.entity_id].append(
                                (json_line, delete_sync_type)
                            )
                    else:
                        yield json_line, 1
                        count += 1
                else:
                    stats.delete_event_skips += 1
            else:
                if event.entity_id in emitted_ids:
                    unacked_cursor = event.cursor
                    skipped_repeats += 1
                    stats.repeat_event_skips += 1
                    continue
                if event.entity_id in reported_absent_ids:
                    stats.entity_not_found_skips[gumnut_entity_type] += 1
                    continue
                if (
                    sync_entity_type == SyncEntityType.AlbumUserV1
                    and event.entity_id in stats.withheld_album_ids
                ):
                    # The album pass did not emit this album, so an owner row
                    # would fail the client's foreign key.
                    stats.entity_not_found_skips[gumnut_entity_type] += 1
                    continue

                # Do not omit gated rows: existing clients need V2 hidden
                # upserts or V1 retractions.
                suppress_geometry = event.entity_id in suppressed_face_ids
                if suppress_geometry:
                    stats.suppressed_face_geometry += 1
                    if sync_entity_type == SyncEntityType.AssetFaceV1:
                        # Emit inline so a later-page restore upsert wins;
                        # buffering would reverse them.
                        delete_data = SyncAssetFaceDeleteV1(
                            assetFaceId=safe_uuid_from_face_id(event.entity_id)
                        )
                        yield (
                            make_sync_event(
                                SyncEntityType.AssetFaceDeleteV1,
                                delete_data.model_dump(mode="json"),
                                event.cursor,
                            ),
                            1,
                        )
                        count += 1
                        continue

                # Upsert event — look up fetched entity
                entity = entities_map.get(event.entity_id)
                if entity is None and gumnut_entity_type == "asset":
                    # The library read omitted the asset (moved out or
                    # deleted): remove it inline, acked on this pass's own
                    # checkpoint. See sync-stream-architecture.md.
                    logger.info(
                        "Asset absent from the session library; removing it",
                        extra={
                            "entity_id": event.entity_id,
                            "event_type": event.event_type,
                            "cursor": event.cursor,
                        },
                    )
                    stats.absent_asset_deletes += 1
                    delete_data = SyncAssetDeleteV1(
                        assetId=safe_uuid_from_asset_id(event.entity_id)
                    )
                    yield (
                        make_sync_event(
                            SyncEntityType.AssetDeleteV1,
                            delete_data.model_dump(mode="json"),
                            event.cursor,
                            ack_type=sync_entity_type,
                        ),
                        1,
                    )
                    count += 1
                    continue
                if entity is None:
                    if absence_is_final:
                        reported_absent_ids.add(event.entity_id)
                    # Entity was deleted between event and fetch, or
                    # explicitly missing (e.g., asset fetched but no metadata).
                    # For metadata events, event.entity_id == asset_id, which
                    # matches the asset.id stored in missing_ids by
                    # fetch_entities_map when an asset lacks a metadata row.
                    if event.entity_id in missing_ids:
                        logger.warning(
                            "Entity explicitly missing from fetch result",
                            extra={
                                "entity_type": gumnut_entity_type,
                                "entity_id": event.entity_id,
                                "event_type": event.event_type,
                                "cursor": event.cursor,
                            },
                        )
                    else:
                        logger.warning(
                            "Entity not found during sync, likely deleted between "
                            "event fetch and entity fetch",
                            extra={
                                "entity_type": gumnut_entity_type,
                                "entity_id": event.entity_id,
                                "event_type": event.event_type,
                                "cursor": event.cursor,
                            },
                        )
                    stats.entity_not_found_skips[gumnut_entity_type] += 1
                    continue

                if membership_pass and _album_withheld(
                    cast(AlbumAssetResponse, entity), stats
                ):
                    stats.entity_not_found_skips[gumnut_entity_type] += 1
                    continue

                # face_created events should not carry person_id.
                # Face detection always creates faces without a person.
                # The current entity state may include a person_id assigned
                # later by clustering, but the corresponding person_created
                # event may not be in this sync cycle. Null it out — the
                # face_updated event from clustering will deliver the correct
                # person_id in the same or a future sync cycle.
                if (
                    sync_entity_type
                    in (SyncEntityType.AssetFaceV1, SyncEntityType.AssetFaceV2)
                    and event.event_type == "face_created"
                    and isinstance(entity, FaceResponse)
                    and entity.person_id is not None
                ):
                    entity = entity.model_copy(update={"person_id": None})

                # Keep event-time FK values aligned with the declaration used
                # to verify those references still exist.
                if isinstance(entity, (FaceResponse, AlbumResponse)):
                    entity = apply_payload_fk_overrides(
                        gumnut_entity_type,
                        sync_entity_type,
                        entity,
                        event.event_type,
                        event.payload,
                    )

                # Preserve event-time stack membership when hydration observes
                # a later move whose stack event is outside this sync window.
                if (
                    sync_entity_type in (SyncEntityType.AssetV1, SyncEntityType.AssetV2)
                    and event.event_type == "asset_updated"
                    and isinstance(entity, AssetResponse)
                    and isinstance(event.payload, dict)
                ):
                    should_apply, stack_id = payload_override(event.payload, "stack_id")
                    if should_apply and entity.stack_id != stack_id:
                        entity = entity.model_copy(update={"stack_id": stack_id})

                # Null FK fields that reference entities confirmed deleted
                # (returned 404 during fetch or payload-ref verification above).
                # A confirmed 404 is authoritative regardless of the client's
                # checkpoint state — if the entity is gone in prod, any prior
                # client copy has been cleaned up by an earlier person/asset
                # delete event.
                entity = null_deleted_fk_references(
                    gumnut_entity_type,
                    entity,
                    stats,
                    event.event_type,
                    event.cursor,
                )

                # Track streamed entity ID before FK check so the current
                # entity is visible to its own reference validation
                entity_id = getattr(entity, "id", None)
                if entity_id is not None:
                    stats.streamed_ids[gumnut_entity_type].add(entity_id)

                # Check FK references before yielding
                check_fk_references(
                    gumnut_entity_type,
                    entity,
                    stats,
                    checkpoint_map,
                    event.cursor,
                )

                json_line = convert_entity_to_sync_event(
                    gumnut_entity_type,
                    entity,
                    owner_id,
                    event.cursor,
                    sync_entity_type,
                    face_visible=not suppress_geometry,
                )
                yield json_line, 1
                count += 1
                if skip_repeats:
                    emitted_ids.add(event.entity_id)
                    unacked_cursor = None
                    skipped_repeats = 0
                # Read later than any buffered trash, this upsert found the
                # entity live, so those deletes must not follow it.
                for superseded in buffered_trash_deletes.pop(event.entity_id, []):
                    if delete_buffer is not None:
                        delete_buffer.remove(superseded)
                        stats.buffered_deletes -= 1

        # Ack a page that read restored assets, so an interrupted sync does not
        # read them again.
        if (
            unacked_cursor is not None
            and not holds_deletes
            and (skipped_repeats >= _SKIPPED_REPEATS_PER_ACK or restored_asset_ids)
        ):
            yield _ack_only_line(sync_entity_type, unacked_cursor), 0
            unacked_cursor = None
            skipped_repeats = 0

        last_cursor = events_response.next_cursor

        if not events_response.has_more:
            break

    if unacked_cursor is not None:
        ack_line = _ack_only_line(sync_entity_type, unacked_cursor)
        if holds_deletes and delete_buffer is not None:
            delete_buffer.append((ack_line, SyncEntityType.SyncAckV1))
        else:
            yield ack_line, 0

    if count > 0:
        logger.debug(
            f"Streamed {count} {sync_entity_type.value} events",
            extra={"entity_type": sync_entity_type.value, "count": count},
        )


def _yield_buffered_deletes(
    delete_buffer: list[tuple[str, SyncEntityType]],
) -> Iterator[tuple[str, SyncEntityType]]:
    """
    Yield buffered delete events in reverse FK dependency order.

    Groups deletes by SyncEntityType and yields them in ``_DELETE_TYPE_ORDER``
    (children before parents), preserving chronological order within each type.
    Any delete types not in ``_DELETE_TYPE_ORDER`` are yielded at the end.

    Args:
        delete_buffer: List of (json_line, SyncEntityType) tuples

    Yields:
        (json_line, SyncEntityType) tuples in reverse FK dependency order
    """
    if not delete_buffer:
        return

    # Group by SyncEntityType, preserving insertion (chronological) order
    groups: dict[SyncEntityType, list[str]] = defaultdict(list)
    for json_line, delete_type in delete_buffer:
        groups[delete_type].append(json_line)

    # Yield in _DELETE_TYPE_ORDER (reverse FK dependency)
    for delete_type in _DELETE_TYPE_ORDER:
        for json_line in groups.pop(delete_type, []):
            yield json_line, delete_type

    # Defensive: yield any remaining types not in _DELETE_TYPE_ORDER
    for delete_type, lines in groups.items():
        logger.warning(
            "Delete type not in _DELETE_TYPE_ORDER, emitting in arbitrary order",
            extra={"delete_type": delete_type.value, "count": len(lines)},
        )
        for json_line in lines:
            yield json_line, delete_type


async def generate_sync_stream(
    gumnut_client: AsyncGumnut,
    request: SyncStreamDto,
    checkpoint_map: dict[SyncEntityType, Checkpoint],
    current_user: UserResponse,
    completion_state: dict[str, Any] | None = None,
) -> AsyncGenerator[str]:
    """
    Generate sync stream as JSON Lines (newline-delimited JSON).

    Uses the Gumnut API events endpoint to fetch lightweight event records
    in priority order, then batch-fetches full entities for upsert events.

    The stream is split into two phases to maintain FK integrity:
    - Phase 1: All upserts in FK dependency order (parents before children)
    - Phase 2: All deletes in reverse FK order (children before parents)

    This prevents FK constraint violations in the mobile client, which
    batches events by type and enforces FK constraints at insert time.

    Each entity type uses its own checkpoint with an opaque cursor for
    cursor-based pagination.

    Each line is a JSON object with: type, data, and ack (checkpoint cursor).

    Args:
        gumnut_client: Authenticated Gumnut API client for entity fetching.
        request: The sync stream request with entity types and reset flag.
        checkpoint_map: Existing checkpoints keyed by entity type.
        current_user: Pre-fetched current user (resolved in route handler
            before streaming begins, so auth errors return proper HTTP 401
            instead of being silently swallowed inside the generator).
    """
    try:
        owner_uuid = safe_uuid_from_user_id(current_user.id)
        # String form for logging extras — Sentry serializes unknown objects
        # via repr, which would turn a raw UUID into "UUID('...')" and break
        # user_id search/correlation.
        owner_id = str(owner_uuid)

        requested_types = set(request.types)

        # Log unsupported sync types requested by the client
        unsupported_types = requested_types - _SUPPORTED_REQUEST_TYPES
        if unsupported_types:
            logger.info(
                "Client requested unsupported sync types",
                extra={
                    "user_id": owner_id,
                    "unsupported_types": sorted(t.value for t in unsupported_types),
                },
            )

        logger.info(
            f"Starting sync stream with {len(requested_types)} entity types",
            extra={
                "user_id": owner_id,
                "types": [t.value for t in requested_types],
                "reset": request.reset,
                "checkpoints": len(checkpoint_map),
            },
        )

        stats = SyncStreamStats()

        # User/auth-user entities don't go through events API.
        # Use updated_at as the cursor for delta semantics: re-stream
        # when the user record has changed since the last ack.
        user_cursor = (
            current_user.updated_at.isoformat()
            if current_user.updated_at
            else current_user.id
        )

        # Stream auth user if requested
        if SyncRequestType.AuthUsersV1 in requested_types:
            checkpoint = checkpoint_map.get(SyncEntityType.AuthUserV1)
            if checkpoint is None or checkpoint.cursor != user_cursor:
                sync_auth_user = gumnut_user_to_sync_auth_user_v1(current_user)
                yield make_sync_event(
                    SyncEntityType.AuthUserV1,
                    sync_auth_user.model_dump(mode="json"),
                    user_cursor,
                )
                logger.debug("Streamed auth user", extra={"user_id": owner_id})

        # Stream user if requested
        if SyncRequestType.UsersV1 in requested_types:
            checkpoint = checkpoint_map.get(SyncEntityType.UserV1)
            if checkpoint is None or checkpoint.cursor != user_cursor:
                sync_user = gumnut_user_to_sync_user_v1(current_user)
                yield make_sync_event(
                    SyncEntityType.UserV1,
                    sync_user.model_dump(mode="json"),
                    user_cursor,
                )
                logger.debug("Streamed user", extra={"user_id": owner_id})

        # Stream a synthesized user-preferences row if requested. Keyed off the
        # same user_cursor as UserV1 — the payload is derived purely from the user,
        # so it re-syncs exactly when the user record changes. Emitted after UserV1
        # so its userId FK parent exists on the client. See
        # gumnut_user_to_sync_user_metadata_v1 for the why.
        if SyncRequestType.UserMetadataV1 in requested_types:
            checkpoint = checkpoint_map.get(SyncEntityType.UserMetadataV1)
            if checkpoint is None or checkpoint.cursor != user_cursor:
                sync_user_metadata = gumnut_user_to_sync_user_metadata_v1(owner_uuid)
                yield make_sync_event(
                    SyncEntityType.UserMetadataV1,
                    sync_user_metadata.model_dump(mode="json"),
                    user_cursor,
                )
                logger.debug("Streamed user metadata", extra={"user_id": owner_id})

        bound = SyncBound()

        # Counters for logging
        event_counts: dict[str, int] = {}
        total_events = 0

        # Phase 1: Stream upserts for all entity types in FK dependency order,
        # buffering delete events for phase 2.
        delete_buffer: list[tuple[str, SyncEntityType]] = []

        for request_type, gumnut_entity_type, sync_entity_type in SYNC_TYPE_ORDER:
            if request_type not in requested_types:
                continue

            # Skip a V1 request type when its V2 counterpart is also requested —
            # both map to the same gumnut entity type and would stream duplicate
            # events. See _V1_SUPERSEDED_BY_V2.
            superseding_v2 = _V1_SUPERSEDED_BY_V2.get(request_type)
            if superseding_v2 is not None and superseding_v2 in requested_types:
                continue

            # Get checkpoint for this entity type
            checkpoint = checkpoint_map.get(sync_entity_type)

            # Stream upsert events, buffer deletes. Derived upsert-only types
            # (e.g. AlbumUserV1) skip deletes — see _DERIVED_UPSERT_ONLY_TYPES.
            async for event_line, count in _stream_entity_type(
                gumnut_client,
                gumnut_entity_type,
                sync_entity_type,
                owner_uuid,
                checkpoint,
                bound,
                stats,
                checkpoint_map,
                delete_buffer=delete_buffer,
                emit_deletes=sync_entity_type not in _DERIVED_UPSERT_ONLY_TYPES,
            ):
                yield event_line
                event_counts[sync_entity_type.value] = (
                    event_counts.get(sync_entity_type.value, 0) + count
                )
                total_events += count

        # Log no-op types that were requested but intentionally not processed
        noop_requested = requested_types & _NOOP_REQUEST_TYPES.keys()
        if noop_requested:
            logger.info(
                "No-op sync types requested (accepted but not processed)",
                extra={
                    "user_id": owner_id,
                    "noop_types": sorted(t.value for t in noop_requested),
                },
            )

        # Phase 2: Yield buffered deletes in reverse FK dependency order
        # (children before parents) so the client can clean up FK references
        # before the referenced parent entity is removed.
        if delete_buffer:
            logger.info(
                "Emitting buffered deletes — cursors may be lower than "
                "last upsert cursor; deletes could be lost if client resumes from "
                "the upsert checkpoint",
                extra={
                    "user_id": owner_id,
                    "buffered_deletes": stats.buffered_deletes,
                },
            )
        for json_line, delete_entity_type in _yield_buffered_deletes(delete_buffer):
            yield json_line
            if delete_entity_type == SyncEntityType.SyncAckV1:
                continue
            event_counts[delete_entity_type.value] = (
                event_counts.get(delete_entity_type.value, 0) + 1
            )
            total_events += 1

        # Log summary with skip counts
        summary_extra: dict[str, Any] = {
            "user_id": owner_id,
            "total_events": total_events,
            "event_counts": event_counts,
        }
        if stats.entity_not_found_skips:
            summary_extra["entity_not_found_skips"] = dict(stats.entity_not_found_skips)
        if stats.delete_event_skips > 0:
            summary_extra["delete_event_skips"] = stats.delete_event_skips
        if stats.buffered_deletes > 0:
            summary_extra["buffered_deletes"] = stats.buffered_deletes
        if stats.fk_warnings > 0:
            summary_extra["fk_reference_warnings"] = stats.fk_warnings
        if stats.repeat_event_skips > 0:
            summary_extra["repeat_event_skips"] = stats.repeat_event_skips
        if stats.suppressed_face_geometry > 0:
            summary_extra["suppressed_face_geometry"] = stats.suppressed_face_geometry
        if stats.absent_asset_deletes > 0:
            summary_extra["absent_asset_deletes"] = stats.absent_asset_deletes
        if stats.restored_album_memberships > 0:
            summary_extra["restored_album_memberships"] = (
                stats.restored_album_memberships
            )
        if stats.restored_asset_memberships > 0:
            summary_extra["restored_asset_memberships"] = (
                stats.restored_asset_memberships
            )

        logger.info("Sync stream summary", extra=summary_extra)

        # Stream completion event
        if completion_state is not None:
            completion_state["sync_stream_complete"] = True
        yield make_sync_event(SyncEntityType.SyncCompleteV1, {}, "complete")
        logger.info("Sync stream completed", extra={"user_id": owner_id})

    except Exception:
        logger.exception("Error generating sync stream")


async def generate_reset_stream() -> AsyncGenerator[str]:
    """
    Generate a sync stream containing only SyncResetV1, acked with the bound
    sync epoch the client resets to.

    Used when the client's local copy belongs to an earlier sync epoch.
    Matches immich behavior: send SyncResetV1 and end immediately.
    """
    yield (
        json.dumps(
            {
                "type": SyncEntityType.SyncResetV1.value,
                "data": {},
                "ack": to_ack_string(SyncEntityType.SyncResetV1, "reset"),
            }
        )
        + "\n"
    )
