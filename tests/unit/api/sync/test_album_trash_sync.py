"""Album trash and restore in the sync stream.

Trashing an album must remove it from Immich clients, which drop its
memberships with it, so a restore must send the album and its memberships
again. The fake feed below is cursor-aware so tests can resume a stream from
the acks a client would have stored. It also hides memberships of assets in
trash unless a read asks for them, as the Gumnut API does.
"""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest
from gumnut.types.album_response import AlbumResponse

from routers.api.constants import GUMNUT_API_MAX_BULK_IDS
from routers.api.sync.stream import generate_sync_stream
from routers.immich_models import SyncEntityType, SyncRequestType, SyncStreamDto
from routers.utils.gumnut_id_conversion import (
    uuid_to_gumnut_album_id,
    uuid_to_gumnut_asset_id,
)
from services.checkpoint_store import Checkpoint
from tests.conftest import MockPaginatedListing
from tests.unit.api.sync.conftest import (
    MOCK_AS_OF,
    collect_stream,
    create_mock_entity_page,
    create_mock_event,
    create_mock_gumnut_client,
    create_mock_user,
)

NOW = datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC)
ALBUM_ID = uuid_to_gumnut_album_id(UUID(int=1))
OTHER_ALBUM_ID = uuid_to_gumnut_album_id(UUID(int=2))
PAGE_SIZE = GUMNUT_API_MAX_BULK_IDS

ALBUM_TYPES = [SyncRequestType.AlbumsV2, SyncRequestType.AlbumUsersV1]
ALL_TYPES = [*ALBUM_TYPES, SyncRequestType.AlbumToAssetsV1]


def _album(album_id: str = ALBUM_ID) -> AlbumResponse:
    return AlbumResponse(
        role="owner",
        id=album_id,
        name="Example Album",
        description="",
        asset_count=1,
        created_at=NOW,
        updated_at=NOW,
        album_cover_asset_id=None,
    )


def _membership(n: int, album_id: str = ALBUM_ID) -> Mock:
    row = Mock()
    row.id = f"album_asset_{album_id[-4:]}_{n}"
    row.album_id = album_id
    row.asset_id = uuid_to_gumnut_asset_id(UUID(int=1000 + n))
    row.created_at = NOW
    row.updated_at = NOW
    return row


def _album_event(event_type: str, cursor: str, album_id: str = ALBUM_ID) -> Mock:
    return create_mock_event("album", album_id, event_type, NOW, cursor)


def _added(row: Mock, cursor: str) -> Mock:
    return create_mock_event("album_asset", row.id, "album_asset_added", NOW, cursor)


def _removed(row: Mock, cursor: str) -> Mock:
    return create_mock_event(
        "album_asset",
        f"{row.id}_removed",
        "album_asset_removed",
        NOW,
        cursor,
        payload={"album_id": row.album_id, "asset_id": row.asset_id},
    )


class FakeLibrary:
    """A library's events feed, live albums and memberships."""

    def __init__(
        self,
        feed: list[Mock],
        live_albums: list[AlbumResponse] | None = None,
        members: list[Mock] | None = None,
        events_page_size: int = 1000,
        trashed_assets: set[str] | None = None,
    ):
        self.feed = feed
        self.live = {album.id: album for album in live_albums or []}
        self.members = members or []
        self.events_page_size = events_page_size
        self.trashed_assets = trashed_assets or set()
        self.listings: list[MockPaginatedListing] = []
        self.client = create_mock_gumnut_client(create_mock_user(NOW))
        self.client.events.get.side_effect = self._events
        self.client.albums.list.side_effect = self._albums
        self.client.album_assets.list.side_effect = self._album_assets

    def _events(self, **kwargs: Any) -> Mock:
        types = set(kwargs["entity_types"].split(","))
        start = 0
        if (after := kwargs.get("after_cursor")) is not None:
            start = next(i for i, e in enumerate(self.feed) if e.cursor == after) + 1
        matching = [e for e in self.feed[start:] if e.entity_type in types]
        page = matching[: self.events_page_size]
        response = Mock()
        response.data = page
        response.has_more = len(matching) > len(page)
        response.next_cursor = page[-1].cursor if page else after
        response.as_of = MOCK_AS_OF
        return response

    def _albums(self, **kwargs: Any):
        return create_mock_entity_page(
            [self.live[i] for i in kwargs["ids"] if i in self.live]
        )

    def _album_assets(self, **kwargs: Any):
        visible = [
            row
            for row in self.members
            if kwargs.get("asset_state") == "all"
            or row.asset_id not in self.trashed_assets
        ]
        if "ids" in kwargs:
            return create_mock_entity_page(
                [row for row in visible if row.id in kwargs["ids"]]
            )
        rows = [row for row in visible if row.album_id == kwargs["album_id"]]
        if "asset_id" in kwargs:
            return create_mock_entity_page(
                [row for row in rows if row.asset_id == kwargs["asset_id"]]
            )
        assert kwargs["limit"] == PAGE_SIZE
        listing = MockPaginatedListing(rows, PAGE_SIZE)
        self.listings.append(listing)
        return listing

    def membership_reads(self) -> list[str]:
        """Album IDs whose whole membership was listed."""
        return [
            call.kwargs["album_id"]
            for call in self.client.album_assets.list.call_args_list
            if "ids" not in call.kwargs and "asset_id" not in call.kwargs
        ]

    def pair_reads(self) -> list[str]:
        """Asset IDs whose membership of one album was read."""
        return [
            call.kwargs["asset_id"]
            for call in self.client.album_assets.list.call_args_list
            if "asset_id" in call.kwargs
        ]

    async def sync(
        self,
        types: list[SyncRequestType],
        checkpoints: dict[SyncEntityType, str] | None = None,
    ) -> list[dict]:
        checkpoint_map = {
            entity_type: Checkpoint(entity_type, NOW, cursor)
            for entity_type, cursor in (checkpoints or {}).items()
        }
        return await collect_stream(
            generate_sync_stream(
                self.client,
                SyncStreamDto(types=types),
                checkpoint_map,
                create_mock_user(NOW),
            )
        )


def _lines(lines: list[dict]) -> list[tuple[str, str]]:
    return [(line["type"], line["ack"]) for line in lines]


def _types(lines: list[dict]) -> list[str]:
    return [line["type"] for line in lines]


def _stored_checkpoints(lines: list[dict]) -> dict[SyncEntityType, str]:
    """The checkpoints a client stores after applying every line."""
    stored: dict[SyncEntityType, str] = {}
    for line in lines:
        entity_type, cursor, _ = line["ack"].split("|")
        if cursor and cursor != "complete":
            stored[SyncEntityType(entity_type)] = cursor
    return stored


class TestAlbumTrash:
    @pytest.mark.anyio
    async def test_trash_emits_album_delete(self):
        library = FakeLibrary([_album_event("album_trashed", "t1")])

        lines = await library.sync(ALL_TYPES)

        # Deletes follow every upsert pass, so the membership pass's ack for
        # the album event it ignores comes first.
        assert _lines(lines) == [
            ("SyncAckV1", "AlbumToAssetV1|t1|"),
            ("AlbumDeleteV1", "AlbumDeleteV1|t1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]

    @pytest.mark.anyio
    async def test_trash_and_restore_in_one_window_keep_the_album(self):
        """Trash then Undo: the trash's delete must not follow the restore's
        upsert, or the client drops a live album and its memberships."""
        members = [_membership(1), _membership(2)]
        library = FakeLibrary(
            [_album_event("album_trashed", "t1"), _album_event("album_restored", "r1")],
            live_albums=[_album()],
            members=members,
        )

        lines = await library.sync(ALL_TYPES)

        assert _types(lines) == [
            "AlbumV2",
            "AlbumV2",
            "AlbumUserV1",
            "AlbumUserV1",
            "AlbumToAssetV1",
            "AlbumToAssetV1",
            "SyncCompleteV1",
        ]

    @pytest.mark.anyio
    async def test_trash_of_an_album_live_again_upserts_it(self):
        """A restore outside this sync's window still wins over the trash."""
        library = FakeLibrary(
            [_album_event("album_trashed", "t1")], live_albums=[_album()]
        )

        lines = await library.sync(ALBUM_TYPES)

        assert _lines(lines) == [
            ("AlbumV2", "AlbumV2|t1|"),
            ("AlbumUserV1", "AlbumUserV1|t1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]

    @pytest.mark.anyio
    async def test_a_later_live_read_drops_a_buffered_trash_delete(self):
        """The trash's page read the album trashed, a later page read it live
        again: the newer read wins over the buffered delete."""
        library = FakeLibrary(
            [_album_event("album_trashed", "t1"), _album_event("album_updated", "u1")],
            events_page_size=1,
        )
        reads = iter([[], [_album()]])
        library.client.albums.list.side_effect = lambda **kwargs: (
            create_mock_entity_page(next(reads))
        )

        lines = await library.sync([SyncRequestType.AlbumsV2])

        assert _lines(lines) == [
            ("AlbumV2", "AlbumV2|u1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]

    @pytest.mark.anyio
    async def test_a_later_live_read_drops_every_buffered_trash_delete(self):
        library = FakeLibrary(
            [
                _album_event("album_trashed", "t1"),
                _album_event("album_trashed", "t2"),
                _album_event("album_updated", "u1"),
            ],
            events_page_size=1,
        )
        reads = iter([[], [], [_album()]])
        library.client.albums.list.side_effect = lambda **kwargs: (
            create_mock_entity_page(next(reads))
        )

        lines = await library.sync([SyncRequestType.AlbumsV2])

        assert _types(lines) == ["AlbumV2", "SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_restore_then_trash_deletes_the_album(self):
        library = FakeLibrary(
            [_album_event("album_restored", "r1"), _album_event("album_trashed", "t1")],
            members=[_membership(1)],
        )

        lines = await library.sync(ALL_TYPES)

        assert _types(lines) == ["SyncAckV1", "AlbumDeleteV1", "SyncCompleteV1"]
        assert library.membership_reads() == []


class TestAlbumRestore:
    @pytest.mark.anyio
    async def test_restore_resends_album_owner_and_memberships(self):
        library = FakeLibrary(
            [_album_event("album_restored", "r1")],
            live_albums=[_album()],
            members=[_membership(1), _membership(2), _membership(3, OTHER_ALBUM_ID)],
        )

        lines = await library.sync(ALL_TYPES)

        # With no earlier position, held rows carry an empty cursor, which the
        # ack endpoint does not store.
        assert _lines(lines) == [
            ("AlbumV2", "AlbumV2|r1|"),
            ("AlbumUserV1", "AlbumUserV1|r1|"),
            ("AlbumToAssetV1", "AlbumToAssetV1||"),
            ("AlbumToAssetV1", "AlbumToAssetV1|r1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]
        assert {line["data"]["assetId"] for line in lines[2:4]} == {
            str(UUID(int=1001)),
            str(UUID(int=1002)),
        }
        assert library.membership_reads() == [ALBUM_ID]

    @pytest.mark.anyio
    async def test_rows_hold_the_ack_before_the_restore_across_pages(self):
        """Every row but the last acks the event before the restore, so a
        client batch boundary inside the album cannot store the restore."""
        other = _membership(0, OTHER_ALBUM_ID)
        members = [_membership(n) for n in range(1, 251)]
        library = FakeLibrary(
            [
                _album_event("album_created", "c0", OTHER_ALBUM_ID),
                _added(other, "a1"),
                _album_event("album_restored", "r1"),
            ],
            live_albums=[_album()],
            members=[other, *members],
        )

        lines = await library.sync(
            [SyncRequestType.AlbumToAssetsV1],
            {SyncEntityType.AlbumToAssetV1: "c0"},
        )

        acks = [line["ack"] for line in lines]
        assert acks[0] == "AlbumToAssetV1|a1|"
        assert acks[1:250] == ["AlbumToAssetV1|a1|"] * 249
        assert acks[250] == "AlbumToAssetV1|r1|"
        assert acks[251:] == ["SyncCompleteV1|complete|"]
        assert library.listings[0].pages_fetched == 2

    @pytest.mark.anyio
    async def test_first_restore_holds_the_stored_checkpoint(self):
        library = FakeLibrary(
            [_album_event("album_created", "c0"), _album_event("album_restored", "r1")],
            live_albums=[_album()],
            members=[_membership(1), _membership(2)],
        )

        lines = await library.sync(
            [SyncRequestType.AlbumToAssetsV1],
            {SyncEntityType.AlbumToAssetV1: "c0"},
        )

        assert _lines(lines)[:2] == [
            ("AlbumToAssetV1", "AlbumToAssetV1|c0|"),
            ("AlbumToAssetV1", "AlbumToAssetV1|r1|"),
        ]

    @pytest.mark.anyio
    async def test_resuming_from_a_held_ack_resends_the_album(self):
        members = [_membership(n) for n in range(1, 4)]
        feed = [
            _album_event("album_created", "c0"),
            _album_event("album_restored", "r1"),
        ]
        library = FakeLibrary(feed, live_albums=[_album()], members=members)
        first = await library.sync(
            [SyncRequestType.AlbumToAssetsV1],
            {SyncEntityType.AlbumToAssetV1: "c0"},
        )

        # The stream broke after the client applied and acked the first row.
        interrupted = await library.sync(
            [SyncRequestType.AlbumToAssetsV1], _stored_checkpoints(first[:1])
        )
        completed = await library.sync(
            [SyncRequestType.AlbumToAssetsV1], _stored_checkpoints(first)
        )

        assert _types(interrupted) == ["AlbumToAssetV1"] * 3 + ["SyncCompleteV1"]
        assert _types(completed) == ["SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_restore_spanning_syncs_resends_memberships_later(self):
        """The album pass delivered the restore in an earlier sync, then the
        stream ended before the membership pass: its own checkpoint is still
        before the restore, so the next sync sends the memberships."""
        library = FakeLibrary(
            [_album_event("album_created", "c0"), _album_event("album_restored", "r1")],
            live_albums=[_album()],
            members=[_membership(1), _membership(2)],
        )
        start = {
            SyncEntityType.AlbumV2: "c0",
            SyncEntityType.AlbumUserV1: "c0",
            SyncEntityType.AlbumToAssetV1: "c0",
        }
        first = await library.sync(ALBUM_TYPES, start)
        assert _types(first) == ["AlbumV2", "AlbumUserV1", "SyncCompleteV1"]

        second = await library.sync(ALL_TYPES, {**start, **_stored_checkpoints(first)})

        assert _lines(second) == [
            ("AlbumToAssetV1", "AlbumToAssetV1|c0|"),
            ("AlbumToAssetV1", "AlbumToAssetV1|r1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]

    @pytest.mark.anyio
    async def test_removal_after_restore_deletes_the_pair(self):
        kept, removed = _membership(1), _membership(2)
        library = FakeLibrary(
            [_album_event("album_restored", "r1"), _removed(removed, "x1")],
            live_albums=[_album()],
            members=[kept],
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert _lines(lines) == [
            ("AlbumToAssetV1", "AlbumToAssetV1|r1|"),
            ("AlbumToAssetDeleteV1", "AlbumToAssetDeleteV1|x1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]
        assert lines[0]["data"]["assetId"] == str(UUID(int=1001))
        assert lines[1]["data"]["assetId"] == str(UUID(int=1002))

    @pytest.mark.anyio
    async def test_add_after_restore_is_a_repeat(self):
        row = _membership(1)
        library = FakeLibrary(
            [_album_event("album_restored", "r1"), _added(row, "a1")],
            live_albums=[_album()],
            members=[row],
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert _lines(lines) == [
            ("AlbumToAssetV1", "AlbumToAssetV1|r1|"),
            ("SyncAckV1", "AlbumToAssetV1|a1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]

    @pytest.mark.anyio
    async def test_restore_of_an_album_not_live_sends_no_memberships(self):
        library = FakeLibrary(
            [_album_event("album_restored", "r1")], members=[_membership(1)]
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert _lines(lines) == [
            ("SyncAckV1", "AlbumToAssetV1|r1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]
        assert library.membership_reads() == []

    @pytest.mark.anyio
    async def test_restore_skipped_when_the_album_pass_found_it_not_live(self):
        """The album pass did not emit the album, so its memberships would
        fail the client's foreign key even if the album is live again now."""
        library = FakeLibrary(
            [_album_event("album_restored", "r1")], members=[_membership(1)]
        )
        # The album pass reads it trashed; it is restored again before the
        # album-user and membership passes read it.
        calls: list[int] = []

        def read(**kwargs: Any):
            calls.append(1)
            return create_mock_entity_page([] if len(calls) == 1 else [_album()])

        library.client.albums.list.side_effect = read

        lines = await library.sync(ALL_TYPES)

        assert _types(lines) == ["SyncAckV1", "SyncCompleteV1"]
        assert library.membership_reads() == []

    @pytest.mark.anyio
    async def test_memberships_of_a_withheld_album_are_not_sent(self):
        """The album pass read the album in trash; it is restored before the
        membership pass reads its rows. The restore is outside this sync, so
        the next sync re-sends the memberships."""
        row = _membership(1)
        library = FakeLibrary(
            [
                _album_event("album_created", "c1"),
                _added(row, "a1"),
                _removed(row, "x1"),
                _album_event("album_trashed", "t1"),
            ],
            members=[row],
        )
        calls: list[int] = []

        def read(**kwargs: Any):
            calls.append(1)
            return create_mock_entity_page([] if len(calls) == 1 else [_album()])

        library.client.albums.list.side_effect = read

        lines = await library.sync(ALL_TYPES)

        assert "AlbumToAssetV1" not in _types(lines)
        assert "AlbumUserV1" not in _types(lines)

    @pytest.mark.anyio
    async def test_failed_membership_listing_leaves_the_restore_for_retry(
        self, sdk_not_found_error: Exception
    ):
        """A 404 mid-walk (a page's starting row was removed) must not ack the
        restore, or the album's remaining memberships are never sent."""
        library = FakeLibrary(
            [_album_event("album_restored", "r1")], live_albums=[_album()]
        )
        library.client.album_assets.list.side_effect = sdk_not_found_error

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert lines == []


class TestMembershipFeedAlbumEvents:
    @pytest.mark.anyio
    async def test_other_album_events_emit_only_an_ack(self):
        library = FakeLibrary(
            [
                _album_event("album_created", "c1"),
                _album_event("album_updated", "u1"),
                _album_event("album_trashed", "t1"),
                _album_event("album_deleted", "d1"),
            ]
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert _lines(lines) == [
            ("SyncAckV1", "AlbumToAssetV1|d1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]
        library.client.album_assets.list.assert_not_called()
        library.client.albums.list.assert_not_called()

    @pytest.mark.anyio
    async def test_membership_pass_reads_album_events_from_its_checkpoint(self):
        library = FakeLibrary([_album_event("album_created", "c0")])

        await library.sync(
            [SyncRequestType.AlbumToAssetsV1],
            {SyncEntityType.AlbumToAssetV1: "c0"},
        )

        kwargs = library.client.events.get.call_args.kwargs
        assert kwargs["entity_types"] == "album_asset,album"
        assert kwargs["after_cursor"] == "c0"


class TestMembershipsOfAssetsInTrash:
    """Trashing an asset keeps its memberships, and the client hides them
    until the asset is restored. A read that hid them would lose them."""

    @pytest.mark.anyio
    async def test_album_restored_while_the_asset_is_in_trash(self):
        live, trashed = _membership(1), _membership(2)
        library = FakeLibrary(
            [_album_event("album_restored", "r1")],
            live_albums=[_album()],
            members=[live, trashed],
            trashed_assets={trashed.asset_id},
        )

        lines = await library.sync(ALL_TYPES)

        assert {
            line["data"]["assetId"]
            for line in lines
            if line["type"] == "AlbumToAssetV1"
        } == {str(UUID(int=1001)), str(UUID(int=1002))}

    @pytest.mark.anyio
    async def test_first_sync_sends_a_membership_of_an_asset_in_trash(self):
        row = _membership(1)
        library = FakeLibrary(
            [_album_event("album_created", "c1"), _added(row, "a1")],
            live_albums=[_album()],
            members=[row],
            trashed_assets={row.asset_id},
        )

        lines = await library.sync(ALL_TYPES)

        assert ("AlbumToAssetV1", "AlbumToAssetV1|a1|") in _lines(lines)

    @pytest.mark.anyio
    async def test_add_read_while_the_asset_is_in_trash(self):
        """Added, then trashed before the next sync reads the add."""
        row = _membership(1)
        library = FakeLibrary(
            [_album_event("album_created", "c0"), _added(row, "a1")],
            members=[row],
            trashed_assets={row.asset_id},
        )

        lines = await library.sync(
            [SyncRequestType.AlbumToAssetsV1],
            {SyncEntityType.AlbumToAssetV1: "c0"},
        )

        assert _lines(lines) == [
            ("AlbumToAssetV1", "AlbumToAssetV1|a1|"),
            ("SyncCompleteV1", "SyncCompleteV1|complete|"),
        ]
        assert lines[0]["data"]["assetId"] == str(UUID(int=1001))

    @pytest.mark.anyio
    async def test_trash_and_restore_of_an_asset_reads_no_memberships(self):
        """Asset trash and restore record no membership events, and the
        client kept the row, so the membership pass sends and reads nothing."""
        asset_id = uuid_to_gumnut_asset_id(UUID(int=1001))
        library = FakeLibrary(
            [
                create_mock_event("asset", asset_id, "asset_trashed", NOW, "t1"),
                create_mock_event("asset", asset_id, "asset_restored", NOW, "r1"),
            ],
            members=[_membership(1)],
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert _types(lines) == ["SyncCompleteV1"]
        library.client.album_assets.list.assert_not_called()

    @pytest.mark.anyio
    async def test_removal_of_a_pair_readded_while_the_asset_is_in_trash(self):
        """The album read returns the re-added pair, so it is upserted rather
        than deleted, with one read for the whole album."""
        readded = _membership(1)
        gone = [_membership(2), _membership(3)]
        library = FakeLibrary(
            [
                _removed(readded, "x1"),
                _removed(gone[0], "x2"),
                _removed(gone[1], "x3"),
            ],
            live_albums=[_album()],
            members=[readded],
            trashed_assets={readded.asset_id},
        )

        lines = await library.sync([SyncRequestType.AlbumToAssetsV1])

        assert sorted(_lines(lines)) == sorted(
            [
                ("AlbumToAssetV1", "AlbumToAssetV1|x1|"),
                ("AlbumToAssetDeleteV1", "AlbumToAssetDeleteV1|x2|"),
                ("AlbumToAssetDeleteV1", "AlbumToAssetDeleteV1|x3|"),
                ("SyncCompleteV1", "SyncCompleteV1|complete|"),
            ]
        )
        assert library.membership_reads() == [ALBUM_ID]
        assert library.pair_reads() == []
