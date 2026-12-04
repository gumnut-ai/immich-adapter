"""Tests for sync stream generation, endpoint, reset, and pagination."""

import json
import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest

from routers.api.sync import stream as stream_module
from routers.api.sync.converters import (
    gumnut_album_to_sync_album_user_v1,
    gumnut_user_to_sync_auth_user_v1,
    gumnut_user_to_sync_user_v1,
)
from routers.api.sync.fk_integrity import SyncStreamStats
from routers.api.sync.routes import get_sync_stream
from routers.api.sync.stream import (
    EVENTS_PAGE_SIZE,
    SyncBound,
    _stream_entity_type,
    generate_reset_stream,
    generate_sync_stream,
)
from routers.immich_models import (
    AlbumUserRole,
    SyncEntityType,
    SyncRequestType,
    SyncStreamDto,
)
from routers.utils.gumnut_client import (
    LibraryScope,
    bind_library_scope,
    init_request_scope,
)
from routers.utils.gumnut_id_conversion import (
    safe_uuid_from_asset_id,
    safe_uuid_from_face_id,
    uuid_to_gumnut_album_id,
    uuid_to_gumnut_asset_id,
    uuid_to_gumnut_face_id,
    uuid_to_gumnut_person_id,
)
from services.checkpoint_store import Checkpoint, CheckpointStore
from services.session_store import SessionStore
from tests.conftest import make_gumnut_stack_with_members, mock_list_stacks
from tests.unit.api.sync.conftest import (
    MOCK_AS_OF,
    TEST_SESSION_UUID,
    TEST_UUID,
    collect_stream,
    create_mock_album_asset_data,
    create_mock_album_data,
    create_mock_asset_data,
    create_mock_entity_page,
    create_mock_event,
    create_mock_events_response,
    create_mock_face_data,
    create_mock_face_owning_asset_page,
    create_mock_gumnut_client,
    create_mock_metadata_data,
    create_mock_person_data,
    create_mock_session,
    create_mock_user,
)


class TestGenerateSyncStream:
    """Tests for generate_sync_stream function."""

    # -------------------------------------------------------------------------
    # Core behavior tests
    # -------------------------------------------------------------------------

    @pytest.mark.anyio
    async def test_always_streams_sync_complete(self):
        """SyncCompleteV1 is always streamed at the end."""
        mock_user = create_mock_user(datetime.now(UTC))
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 1
        assert events[0]["type"] == "SyncCompleteV1"
        assert events[0]["data"] == {}

    @pytest.mark.anyio
    async def test_event_format_includes_ack_with_cursor(self):
        """Each event includes an ack string with cursor for checkpointing.

        Ack format: "SyncEntityType|cursor|"
        """
        user_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        auth_event = events[0]
        assert "ack" in auth_event

        # Verify ack format: "SyncEntityType|cursor|"
        ack_parts = auth_event["ack"].split("|")
        assert len(ack_parts) == 3, (
            f"Expected 3 parts in ack, got {len(ack_parts)}: {auth_event['ack']}"
        )
        assert ack_parts[0] == "AuthUserV1"
        assert (
            ack_parts[1] == user_updated_at.isoformat()
        )  # cursor is updated_at for user entities
        assert ack_parts[2] == ""  # trailing empty string from trailing pipe

    @pytest.mark.anyio
    async def test_asset_event_ack_includes_cursor(self):
        """Asset events from events API include cursor in ack.

        Ack format: "SyncEntityType|cursor|"
        """
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        # Set up event
        asset_data = create_mock_asset_data(updated_at)
        mock_event = create_mock_event(
            entity_type="asset",
            entity_id=asset_data.id,
            event_type="asset_created",
            created_at=updated_at,
            cursor="event_abc123",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        # Set up entity fetch
        mock_client.assets.list.return_value = create_mock_entity_page([asset_data])

        request = SyncStreamDto(types=[SyncRequestType.AssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        asset_event_output = events[0]
        assert asset_event_output["type"] == "AssetV1"

        # Verify ack format: "SyncEntityType|cursor|"
        ack_parts = asset_event_output["ack"].split("|")
        assert len(ack_parts) == 3, (
            f"Expected 3 parts in ack, got {len(ack_parts)}: {asset_event_output['ack']}"
        )
        assert ack_parts[0] == "AssetV1"
        assert ack_parts[1] == "event_abc123"  # cursor from event
        assert ack_parts[2] == ""  # trailing empty string from trailing pipe

    @pytest.mark.anyio
    async def test_closes_stream_on_exception(self):
        """Stream closes without yielding an error event when an exception occurs."""
        mock_user = create_mock_user(datetime.now(UTC))
        mock_client = create_mock_gumnut_client(mock_user)
        # Simulate an error during event fetching inside the generator
        mock_client.events.get = AsyncMock(side_effect=Exception("API error"))

        request = SyncStreamDto(
            types=[SyncRequestType.AssetsV1],
        )
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 0

    # -------------------------------------------------------------------------
    # User entity tests (special cases - not from events API)
    # -------------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("first_name", "last_name", "email", "expected_name"),
        [
            ("Example", "User", "user@example.com", "Example User"),
            ("Example", None, "user@example.com", "Example"),
            (None, "User", "user@example.com", "User"),
            (None, None, "user@example.com", "user@example.com"),
            (None, None, None, "Unknown User"),
            ("", "", "", "Unknown User"),
        ],
    )
    def test_sync_user_converters_share_name_fallbacks(
        self,
        first_name: str | None,
        last_name: str | None,
        email: str | None,
        expected_name: str,
    ) -> None:
        user = create_mock_user(datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC))
        user.first_name = first_name
        user.last_name = last_name
        user.email = email

        auth_user = gumnut_user_to_sync_auth_user_v1(user)
        sync_user = gumnut_user_to_sync_user_v1(user)

        assert auth_user.name == expected_name
        assert sync_user.name == expected_name

    @pytest.mark.anyio
    async def test_streams_auth_user_when_requested(self):
        """Auth user is streamed when AuthUsersV1 is requested."""
        user_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AuthUserV1"
        assert events[0]["data"]["email"] == "test@example.com"
        # Quota mirrors the user's storage caps (same source as /api/users/me)
        assert events[0]["data"]["quotaSizeInBytes"] == 100 * 1000**3
        assert events[0]["data"]["quotaUsageInBytes"] == 5 * 1000**3
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_auth_user_quota_none_coerces_usage_to_zero(self):
        """A user missing storage values → no cap / 0 usage on the sync auth user.

        quotaUsageInBytes is a required int on SyncAuthUserV1, so a None upstream
        usage (rollout) coerces to 0; quotaSizeInBytes stays None (unlimited).
        """
        user_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        # What the SDK yields when an older Gumnut API omits the storage fields
        mock_user.storage_limit_bytes = None
        mock_user.storage_used_bytes = None
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert events[0]["type"] == "AuthUserV1"
        assert events[0]["data"]["quotaSizeInBytes"] is None
        assert events[0]["data"]["quotaUsageInBytes"] == 0

    @pytest.mark.anyio
    async def test_streams_user_when_requested(self):
        """User is streamed when UsersV1 is requested."""
        user_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.UsersV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "UserV1"
        assert events[0]["data"]["email"] == "test@example.com"
        assert events[1]["type"] == "SyncCompleteV1"

    # -------------------------------------------------------------------------
    # Checkpoint/delta sync tests
    # -------------------------------------------------------------------------

    @pytest.mark.anyio
    async def test_skips_entity_when_checkpoint_matches(self):
        """User entity is skipped when checkpoint cursor matches updated_at."""
        user_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        checkpoint_time = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint = Checkpoint(
            entity_type=SyncEntityType.AuthUserV1,
            updated_at=checkpoint_time,
            cursor=user_updated_at.isoformat(),
        )
        checkpoint_map = {SyncEntityType.AuthUserV1: checkpoint}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 1
        assert events[0]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_entity_when_user_updated_since_checkpoint(self):
        """User entity is re-streamed when updated_at differs from checkpoint cursor."""
        user_updated_at = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)
        old_updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        checkpoint_time = datetime(2025, 1, 16, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint = Checkpoint(
            entity_type=SyncEntityType.AuthUserV1,
            updated_at=checkpoint_time,
            cursor=old_updated_at.isoformat(),
        )
        checkpoint_map = {SyncEntityType.AuthUserV1: checkpoint}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AuthUserV1"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_entity_when_no_checkpoint(self):
        """User entity is streamed when no checkpoint exists."""
        user_updated_at = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(user_updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AuthUserV1"

    # -------------------------------------------------------------------------
    # Events API entity tests (events + entity fetch)
    # -------------------------------------------------------------------------

    @pytest.mark.anyio
    async def test_streams_assets_when_requested(self):
        """Assets are streamed when AssetsV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        # Set up event
        asset_data = create_mock_asset_data(updated_at)
        mock_event = create_mock_event(
            entity_type="asset",
            entity_id=asset_data.id,
            event_type="asset_created",
            created_at=updated_at,
            cursor="cursor_asset_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.assets.list.return_value = create_mock_entity_page([asset_data])

        request = SyncStreamDto(types=[SyncRequestType.AssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AssetV1"
        assert events[0]["data"]["originalFileName"] == "test.jpg"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_albums_when_requested(self):
        """Albums are streamed when AlbumsV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_data = create_mock_album_data(updated_at)
        mock_event = create_mock_event(
            entity_type="album",
            entity_id=album_data.id,
            event_type="album_created",
            created_at=updated_at,
            cursor="cursor_album_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.albums.list.return_value = create_mock_entity_page([album_data])

        request = SyncStreamDto(types=[SyncRequestType.AlbumsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AlbumV1"
        assert events[0]["data"]["name"] == "Test Album"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_owner_album_user_for_albums_v2(self):
        """The v3 client (AlbumsV2 + AlbumUsersV1) gets an owner AlbumUserV1 link.

        SyncAlbumV2 dropped ownerId, so the mobile album-list query inner-joins
        on an owner-role album-user row. Without it, albums sync into the DB but
        never display. The adapter derives that owner link from the same album
        events, streamed after the album itself (FK parent ordering).
        """
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_data = create_mock_album_data(updated_at)
        mock_event = create_mock_event(
            entity_type="album",
            entity_id=album_data.id,
            event_type="album_created",
            created_at=updated_at,
            cursor="cursor_album_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.albums.list.return_value = create_mock_entity_page([album_data])

        request = SyncStreamDto(
            types=[SyncRequestType.AlbumsV2, SyncRequestType.AlbumUsersV1]
        )
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        types = [e["type"] for e in events]
        # Album parent must precede its owner album-user link (FK ordering).
        assert types == ["AlbumV2", "AlbumUserV1", "SyncCompleteV1"]

        album_user = events[1]["data"]
        assert album_user["albumId"] == str(TEST_UUID)
        assert album_user["userId"] == str(TEST_UUID)  # single-user: owner == user
        assert album_user["role"] == "owner"

    @pytest.mark.anyio
    async def test_album_users_v1_skips_album_delete_events(self):
        """The AlbumUserV1 pass must not re-emit album deletes.

        album_deleted is owned by the AlbumsV2 pass (→ AlbumDeleteV1); the
        client's album-user FK cascades on album deletion, so the derived
        album-user pass skips deletes to avoid a duplicate AlbumDeleteV1.
        """
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_id = uuid_to_gumnut_album_id(TEST_UUID)
        delete_event = create_mock_event(
            entity_type="album",
            entity_id=album_id,
            event_type="album_deleted",
            created_at=updated_at,
            cursor="cursor_album_del_1",
        )
        mock_client.events.get.return_value = create_mock_events_response(
            [delete_event]
        )

        request = SyncStreamDto(
            types=[SyncRequestType.AlbumsV2, SyncRequestType.AlbumUsersV1]
        )
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        types = [e["type"] for e in events]
        # Exactly one AlbumDeleteV1 (from the album pass), not two.
        assert types.count("AlbumDeleteV1") == 1
        assert "AlbumUserDeleteV1" not in types
        assert types[-1] == "SyncCompleteV1"

    def test_album_user_converter_maps_album_and_owner_distinctly(self):
        """The converter maps albumId and userId to distinct sources.

        The stream-level test above uses the single-user TEST_UUID for both the
        album id and the owner id, so it can't tell albumId apart from userId —
        a converter that swapped the two fields would still pass it. This pins
        them to distinct sources (album.id vs. owner_id) so a swap is caught.
        """
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        album = create_mock_album_data(updated_at)  # album.id derives from TEST_UUID
        owner_id = UUID("11111111-1111-1111-1111-111111111111")  # distinct from album

        album_user = gumnut_album_to_sync_album_user_v1(album, owner_id)

        assert album_user.albumId == TEST_UUID  # from album.id, not owner_id
        assert album_user.userId == owner_id  # from owner_id, not album.id
        assert album_user.role == AlbumUserRole.owner

    @pytest.mark.anyio
    async def test_streams_metadata_when_requested(self):
        """Metadata is streamed (as AssetExifV1) when AssetExifsV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        metadata_data = create_mock_metadata_data(updated_at)
        # For metadata, we need an asset with metadata attached
        asset_with_metadata = create_mock_asset_data(updated_at)
        asset_with_metadata.id = metadata_data.asset_id
        asset_with_metadata.metadata = metadata_data

        mock_event = create_mock_event(
            entity_type="metadata",
            entity_id=metadata_data.asset_id,
            event_type="metadata_updated",
            created_at=updated_at,
            cursor="cursor_metadata_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.assets.list.return_value = create_mock_entity_page(
            [asset_with_metadata]
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetExifsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AssetExifV1"
        assert events[0]["data"]["city"] == "San Francisco"
        assert events[0]["data"]["exifImageWidth"] == 1920
        assert events[0]["data"]["exifImageHeight"] == 1080
        assert events[0]["data"]["fileSizeInByte"] == 1059218
        assert events[0]["data"]["description"] == ""
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_people_when_requested(self):
        """People are streamed when PeopleV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        person_data = create_mock_person_data(updated_at)
        mock_event = create_mock_event(
            entity_type="person",
            entity_id=person_data.id,
            event_type="person_created",
            created_at=updated_at,
            cursor="cursor_person_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.people.list.return_value = create_mock_entity_page([person_data])

        request = SyncStreamDto(types=[SyncRequestType.PeopleV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "PersonV1"
        assert events[0]["data"]["name"] == "Test Person"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_faces_when_requested(self):
        """Faces are streamed when AssetFacesV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        mock_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_created",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page()

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AssetFaceV1"
        assert "boundingBoxX1" in events[0]["data"]
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_edited_asset_suppresses_face_rows_without_n_plus_one(self, caplog):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face1 = create_mock_face_data(updated_at)
        face2 = face1.model_copy(update={"id": uuid_to_gumnut_face_id(uuid4())})
        events_in = [
            create_mock_event(
                entity_type="face",
                entity_id=face.id,
                event_type="face_created",
                created_at=updated_at,
                cursor=f"cursor_face_{i}",
            )
            for i, face in enumerate([face1, face2])
        ]
        mock_client.events.get.return_value = create_mock_events_response(events_in)
        mock_client.faces.list.return_value = create_mock_entity_page([face1, face2])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="edit"
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        with caplog.at_level(logging.INFO, logger="routers.api.sync.stream"):
            events = await collect_stream(
                generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
            )

        assert [e["type"] for e in events] == [
            "AssetFaceDeleteV1",
            "AssetFaceDeleteV1",
            "SyncCompleteV1",
        ]
        assert {e["data"]["assetFaceId"] for e in events[:2]} == {
            str(safe_uuid_from_face_id(face1.id)),
            str(safe_uuid_from_face_id(face2.id)),
        }
        mock_client.assets.list.assert_called_once()
        kwargs = mock_client.assets.list.call_args.kwargs
        assert kwargs["ids"] == [face1.asset_id]
        assert kwargs["state"] == "all"
        assert "include" not in kwargs
        summary = next(
            r for r in caplog.records if r.getMessage() == "Sync stream summary"
        )
        assert summary.suppressed_face_geometry == 2

    @pytest.mark.anyio
    async def test_mixed_page_suppresses_only_edited_assets_faces(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        original_asset = Mock()
        original_asset.id = uuid_to_gumnut_asset_id(TEST_UUID)
        original_asset.kind = "original"
        edited_asset = Mock()
        edited_asset.id = uuid_to_gumnut_asset_id(uuid4())
        edited_asset.kind = "edit"

        face_on_original = create_mock_face_data(updated_at)
        face_on_edited = face_on_original.model_copy(
            update={
                "id": uuid_to_gumnut_face_id(uuid4()),
                "asset_id": edited_asset.id,
            }
        )
        events_in = [
            create_mock_event(
                entity_type="face",
                entity_id=face.id,
                event_type="face_created",
                created_at=updated_at,
                cursor=f"cursor_face_{i}",
            )
            for i, face in enumerate([face_on_original, face_on_edited])
        ]
        mock_client.events.get.return_value = create_mock_events_response(events_in)
        mock_client.faces.list.return_value = create_mock_entity_page(
            [face_on_original, face_on_edited]
        )
        mock_client.assets.list.return_value = create_mock_entity_page(
            [original_asset, edited_asset]
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == [
            "AssetFaceV1",
            "AssetFaceDeleteV1",
            "SyncCompleteV1",
        ]
        assert events[0]["data"]["assetId"] == str(
            safe_uuid_from_asset_id(original_asset.id)
        )
        assert events[1]["data"]["assetFaceId"] == str(
            safe_uuid_from_face_id(face_on_edited.id)
        )
        mock_client.assets.list.assert_called_once()
        assert sorted(mock_client.assets.list.call_args.kwargs["ids"]) == sorted(
            [original_asset.id, edited_asset.id]
        )

    @pytest.mark.anyio
    async def test_unknown_non_original_kind_suppresses_face_rows(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        mock_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_created",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="restyle"
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceDeleteV1", "SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_missing_owning_asset_suppresses_face_rows(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        mock_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_created",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceDeleteV1", "SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_face_v2_rows_suppressed_for_edited_assets(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        mock_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_created",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="edit"
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV2])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceV2", "SyncCompleteV1"]
        assert events[0]["data"]["isVisible"] is False

    @pytest.mark.anyio
    async def test_face_v2_edit_then_restore_transitions_checkpointed(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV2])

        edit_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_updated",
            created_at=updated_at,
            cursor="cursor_edit",
        )
        mock_client.events.get.return_value = create_mock_events_response([edit_event])
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="edit"
        )

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceV2", "SyncCompleteV1"]
        assert events[0]["data"]["isVisible"] is False
        assert events[0]["ack"] == "AssetFaceV2|cursor_edit|"

        restore_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_updated",
            created_at=updated_at,
            cursor="cursor_restore",
        )
        mock_client.events.get.return_value = create_mock_events_response(
            [restore_event]
        )
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="original"
        )
        checkpoint_map = {
            SyncEntityType.AssetFaceV2: Checkpoint(
                entity_type=SyncEntityType.AssetFaceV2,
                updated_at=updated_at,
                cursor="cursor_edit",
            )
        }

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceV2", "SyncCompleteV1"]
        assert events[0]["data"]["isVisible"] is True
        assert events[0]["ack"] == "AssetFaceV2|cursor_restore|"
        assert mock_client.events.get.call_args.kwargs["after_cursor"] == "cursor_edit"

    @pytest.mark.anyio
    async def test_v1_retraction_emits_inline_before_same_stream_restore_upsert(self):
        """Keep retractions inline so a later-page restore upsert wins."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        page1_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_updated",
            created_at=updated_at,
            cursor="cursor_edit",
        )
        page2_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_updated",
            created_at=updated_at,
            cursor="cursor_restore",
        )
        mock_client.events.get.side_effect = [
            create_mock_events_response([page1_event], has_more=True),
            create_mock_events_response([page2_event]),
        ]
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.assets.list.side_effect = [
            create_mock_face_owning_asset_page(kind="edit"),
            create_mock_face_owning_asset_page(kind="original"),
        ]

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == [
            "AssetFaceDeleteV1",
            "AssetFaceV1",
            "SyncCompleteV1",
        ]
        assert events[0]["data"]["assetFaceId"] == str(
            safe_uuid_from_face_id(face_data.id)
        )

    @pytest.mark.anyio
    async def test_owning_asset_shared_across_pages_is_read_once(self):
        """A later page reads only the owners no earlier page found exposable."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        shared_asset = Mock()
        shared_asset.id = uuid_to_gumnut_asset_id(TEST_UUID)
        shared_asset.kind = "original"
        new_asset = Mock()
        new_asset.id = uuid_to_gumnut_asset_id(uuid4())
        new_asset.kind = "original"
        assets = {asset.id: asset for asset in (shared_asset, new_asset)}

        face1 = create_mock_face_data(updated_at)
        face2 = face1.model_copy(update={"id": uuid_to_gumnut_face_id(uuid4())})
        face3 = face1.model_copy(
            update={"id": uuid_to_gumnut_face_id(uuid4()), "asset_id": new_asset.id}
        )
        faces = {face.id: face for face in (face1, face2, face3)}

        def event(face: Any, cursor: str) -> Mock:
            return create_mock_event(
                entity_type="face",
                entity_id=face.id,
                event_type="face_created",
                created_at=updated_at,
                cursor=cursor,
            )

        mock_client.events.get.side_effect = [
            create_mock_events_response([event(face1, "cursor_1")], has_more=True),
            create_mock_events_response(
                [event(face2, "cursor_2"), event(face3, "cursor_3")], has_more=True
            ),
            create_mock_events_response([event(face1, "cursor_4")]),
        ]
        mock_client.faces.list.side_effect = lambda **kwargs: create_mock_entity_page(
            [faces[id_] for id_ in kwargs["ids"]]
        )
        mock_client.assets.list.side_effect = lambda **kwargs: create_mock_entity_page(
            [assets[id_] for id_ in kwargs["ids"]]
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == ["AssetFaceV1"] * 4 + ["SyncCompleteV1"]
        assert [
            call.kwargs["ids"] for call in mock_client.assets.list.call_args_list
        ] == [[shared_asset.id], [new_asset.id]]

    @pytest.mark.anyio
    async def test_people_still_stream_for_edited_assets(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_data = create_mock_face_data(updated_at)
        person_data = create_mock_person_data(updated_at)
        face_event = create_mock_event(
            entity_type="face",
            entity_id=face_data.id,
            event_type="face_created",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        person_event = create_mock_event(
            entity_type="person",
            entity_id=person_data.id,
            event_type="person_created",
            created_at=updated_at,
            cursor="cursor_person_1",
        )

        def mock_events_get(**kwargs: Any) -> Any:
            entity_types = kwargs.get("entity_types", "")
            if entity_types == "person":
                return create_mock_events_response([person_event])
            if entity_types == "face":
                return create_mock_events_response([face_event])
            return create_mock_events_response([])

        mock_client.events.get.side_effect = mock_events_get
        mock_client.faces.list.return_value = create_mock_entity_page([face_data])
        mock_client.people.list.return_value = create_mock_entity_page([person_data])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="edit"
        )

        request = SyncStreamDto(
            types=[SyncRequestType.PeopleV1, SyncRequestType.AssetFacesV1]
        )

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == [
            "PersonV1",
            "AssetFaceDeleteV1",
            "SyncCompleteV1",
        ]

    @pytest.mark.anyio
    async def test_face_delete_events_still_emitted_for_edited_assets(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_event = create_mock_event(
            entity_type="face",
            entity_id=uuid_to_gumnut_face_id(TEST_UUID),
            event_type="face_deleted",
            created_at=updated_at,
            cursor="cursor_face_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.assets.list.return_value = create_mock_face_owning_asset_page(
            kind="edit"
        )

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])

        events = await collect_stream(
            generate_sync_stream(mock_client, request, {}, mock_user)
        )

        assert [e["type"] for e in events] == [
            "AssetFaceDeleteV1",
            "SyncCompleteV1",
        ]

    @pytest.mark.anyio
    async def test_streams_user_metadata_preferences_with_min_faces(self):
        """UserMetadataV1 emits a synthesized preferences row with minimumFaces=1
        so people with 1-2 faces still appear in the client's People tab."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.UserMetadataV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "UserMetadataV1"
        data = events[0]["data"]
        assert data["key"] == "preferences"
        assert data["userId"] == str(TEST_UUID)  # owner == user, FK parent
        assert data["value"]["people"]["minimumFaces"] == 1
        # Cursor is the user's updated_at, same as UserV1.
        assert events[0]["ack"] == f"UserMetadataV1|{updated_at.isoformat()}|"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_user_metadata_skipped_when_checkpoint_matches(self):
        """The preferences row is not re-emitted once the client has acked the
        current user cursor (unchanged user record)."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.UserMetadataV1])
        checkpoint = Checkpoint(
            entity_type=SyncEntityType.UserMetadataV1,
            updated_at=updated_at,
            cursor=updated_at.isoformat(),
        )
        checkpoint_map = {SyncEntityType.UserMetadataV1: checkpoint}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert [e["type"] for e in events] == ["SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_user_metadata_reemitted_when_user_changed(self):
        """A client acked under an older user cursor gets the preferences row
        re-emitted when the user record changes — same delta semantics as UserV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(types=[SyncRequestType.UserMetadataV1])
        checkpoint = Checkpoint(
            entity_type=SyncEntityType.UserMetadataV1,
            updated_at=updated_at,
            cursor="2020-01-01T00:00:00+00:00",  # acked under an older user cursor
        )
        checkpoint_map = {SyncEntityType.UserMetadataV1: checkpoint}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert [e["type"] for e in events] == ["UserMetadataV1", "SyncCompleteV1"]
        assert events[0]["ack"] == f"UserMetadataV1|{updated_at.isoformat()}|"

    @pytest.mark.anyio
    async def test_streams_user_then_user_metadata_in_fk_order(self):
        """When both are requested, UserV1 is emitted before UserMetadataV1 so the
        userId FK parent exists on the client first; a reorder regression fails here."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(
            types=[SyncRequestType.UsersV1, SyncRequestType.UserMetadataV1]
        )
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        types = [e["type"] for e in events]
        assert types == ["UserV1", "UserMetadataV1", "SyncCompleteV1"]

    @pytest.mark.anyio
    async def test_noop_request_types_emit_nothing_without_unsupported_log(
        self, caplog
    ):
        """Requested-but-no-op v3 types stream nothing (just SyncCompleteV1) and do
        not trip the 'unsupported types' log — the point of _NOOP_REQUEST_TYPES."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        request = SyncStreamDto(
            types=[
                SyncRequestType.MemoriesV1,
                SyncRequestType.PartnerStacksV1,
                SyncRequestType.PartnersV1,
                SyncRequestType.AssetMetadataV1,
            ]
        )
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        with caplog.at_level(logging.INFO, logger="routers.api.sync.stream"):
            events = await collect_stream(
                generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
            )

        assert [e["type"] for e in events] == ["SyncCompleteV1"]
        assert not any(
            "unsupported sync types" in record.message for record in caplog.records
        )

    @pytest.mark.anyio
    async def test_streams_album_assets_when_requested(self):
        """Album-to-asset links are streamed when AlbumToAssetsV1 is requested."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_asset_data = create_mock_album_asset_data(updated_at)
        mock_event = create_mock_event(
            entity_type="album_asset",
            entity_id=album_asset_data.id,
            event_type="album_asset_added",
            created_at=updated_at,
            cursor="cursor_album_asset_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.album_assets.list.return_value = create_mock_entity_page(
            [album_asset_data]
        )

        request = SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AlbumToAssetV1"
        assert "albumId" in events[0]["data"]
        assert "assetId" in events[0]["data"]
        assert events[1]["type"] == "SyncCompleteV1"

        # Verify album_assets.list was called with correct IDs
        mock_client.album_assets.list.assert_called_once_with(
            ids=[album_asset_data.id], limit=1
        )

    @pytest.mark.anyio
    async def test_streams_album_asset_removed_event(self):
        """album_asset_removed events with payload produce AlbumToAssetDeleteV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_id = uuid_to_gumnut_album_id(TEST_UUID)
        asset_id = uuid_to_gumnut_asset_id(UUID("00000000-0000-0000-0000-000000000099"))
        mock_event = create_mock_event(
            entity_type="album_asset",
            entity_id="album_asset_some_id",
            event_type="album_asset_removed",
            created_at=updated_at,
            cursor="cursor_del_aa",
        )
        mock_event.payload = {"album_id": album_id, "asset_id": asset_id}
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 3
        assert events[0]["type"] == "AlbumToAssetDeleteV1"
        assert events[0]["data"]["albumId"] == str(TEST_UUID)
        assert events[0]["data"]["assetId"] == str(
            UUID("00000000-0000-0000-0000-000000000099")
        )
        # Verify cursor is propagated in the ack string
        ack_parts = events[0]["ack"].split("|")
        assert ack_parts[0] == "AlbumToAssetDeleteV1"
        assert ack_parts[1] == "cursor_del_aa"
        # The membership pass's own checkpoint follows the delete.
        assert events[1]["type"] == "SyncAckV1"
        assert events[1]["ack"] == "AlbumToAssetV1|cursor_del_aa|"
        assert events[2]["type"] == "SyncCompleteV1"
        mock_client.album_assets.list.assert_called_once_with(
            album_id=album_id, asset_id=asset_id, limit=1
        )

    @pytest.mark.anyio
    async def test_bulk_removal_from_one_album_reads_the_album_once(self):
        """Several removals from one small album read its members in one call
        instead of one call per pair; a re-added pair still upserts."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_id = uuid_to_gumnut_album_id(TEST_UUID)
        asset_ids = [
            uuid_to_gumnut_asset_id(UUID(f"00000000-0000-0000-0000-0000000000{n}"))
            for n in (91, 92, 93)
        ]
        mock_client.events.get.return_value = create_mock_events_response(
            [
                create_mock_event(
                    entity_type="album_asset",
                    entity_id=f"album_asset_{n}",
                    event_type="album_asset_removed",
                    created_at=updated_at,
                    cursor=f"cursor_{n}",
                    payload={"album_id": album_id, "asset_id": asset_id},
                )
                for n, asset_id in enumerate(asset_ids)
            ]
        )
        mock_client.albums.list.return_value = create_mock_entity_page(
            [create_mock_album_data(updated_at, asset_count=10)]
        )
        readded = create_mock_album_asset_data(updated_at)
        readded.asset_id = asset_ids[1]
        mock_client.album_assets.list.return_value = create_mock_entity_page([readded])

        events = await collect_stream(
            generate_sync_stream(
                mock_client,
                SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1]),
                {},
                mock_user,
            )
        )

        assert sorted(e["type"] for e in events) == [
            "AlbumToAssetDeleteV1",
            "AlbumToAssetDeleteV1",
            "AlbumToAssetV1",
            "SyncAckV1",
            "SyncCompleteV1",
        ]
        mock_client.album_assets.list.assert_called_once_with(
            album_id=album_id, limit=200
        )

    @pytest.mark.anyio
    async def test_removals_from_a_deleted_album_read_no_members(self):
        """A deleted album has no members, so its removals delete without
        reading pairs."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_id = uuid_to_gumnut_album_id(TEST_UUID)
        mock_client.events.get.return_value = create_mock_events_response(
            [
                create_mock_event(
                    entity_type="album_asset",
                    entity_id=f"album_asset_{n}",
                    event_type="album_asset_removed",
                    created_at=updated_at,
                    cursor=f"cursor_{n}",
                    payload={
                        "album_id": album_id,
                        "asset_id": uuid_to_gumnut_asset_id(
                            UUID(f"00000000-0000-0000-0000-0000000000{n}")
                        ),
                    },
                )
                for n in (91, 92)
            ]
        )

        events = await collect_stream(
            generate_sync_stream(
                mock_client,
                SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1]),
                {},
                mock_user,
            )
        )

        assert [e["type"] for e in events] == [
            "AlbumToAssetDeleteV1",
            "AlbumToAssetDeleteV1",
            "SyncAckV1",
            "SyncCompleteV1",
        ]
        mock_client.album_assets.list.assert_not_called()

    @pytest.mark.anyio
    async def test_album_asset_removed_but_readded_streams_the_membership(self):
        """A removal whose pair is a member again (re-added by a transaction
        that sorts ahead of it) upserts the current row instead of deleting."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        membership = create_mock_album_asset_data(updated_at)
        mock_event = create_mock_event(
            entity_type="album_asset",
            entity_id="album_asset_old_row",
            event_type="album_asset_removed",
            created_at=updated_at,
            cursor="cursor_del_aa",
            payload={
                "album_id": membership.album_id,
                "asset_id": membership.asset_id,
            },
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        mock_client.album_assets.list.return_value = create_mock_entity_page(
            [membership]
        )

        events = await collect_stream(
            generate_sync_stream(
                mock_client,
                SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1]),
                {},
                mock_user,
            )
        )

        assert [e["type"] for e in events] == ["AlbumToAssetV1", "SyncCompleteV1"]
        assert events[0]["ack"].split("|")[1] == "cursor_del_aa"
        mock_client.album_assets.list.assert_called_once_with(
            album_id=membership.album_id, asset_id=membership.asset_id, limit=1
        )

    @pytest.mark.anyio
    async def test_skips_album_asset_removed_without_payload(self):
        """album_asset_removed events without payload are gracefully skipped."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_event = create_mock_event(
            entity_type="album_asset",
            entity_id="album_asset_some_id",
            event_type="album_asset_removed",
            created_at=updated_at,
            cursor="cursor_del_aa",
        )
        mock_event.payload = None  # Old event before migration
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.AlbumToAssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        # Only SyncCompleteV1 — album_asset_removed without payload was skipped
        assert len(events) == 1
        assert events[0]["type"] == "SyncCompleteV1"

    # -------------------------------------------------------------------------
    # Delete event tests
    # -------------------------------------------------------------------------

    @pytest.mark.anyio
    async def test_streams_asset_delete_event(self):
        """Asset delete events are converted to Immich AssetDeleteV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        asset_id = uuid_to_gumnut_asset_id(TEST_UUID)
        mock_event = create_mock_event(
            entity_type="asset",
            entity_id=asset_id,
            event_type="asset_deleted",
            created_at=updated_at,
            cursor="cursor_del_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.AssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AssetDeleteV1"
        assert "assetId" in events[0]["data"]
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_streams_album_delete_event(self):
        """Album delete events are converted to Immich AlbumDeleteV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        album_id = uuid_to_gumnut_album_id(TEST_UUID)
        mock_event = create_mock_event(
            entity_type="album",
            entity_id=album_id,
            event_type="album_deleted",
            created_at=updated_at,
            cursor="cursor_del_2",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.AlbumsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AlbumDeleteV1"
        assert "albumId" in events[0]["data"]

    @pytest.mark.anyio
    async def test_streams_person_delete_event(self):
        """Person delete events are converted to Immich PersonDeleteV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        person_id = uuid_to_gumnut_person_id(TEST_UUID)
        mock_event = create_mock_event(
            entity_type="person",
            entity_id=person_id,
            event_type="person_deleted",
            created_at=updated_at,
            cursor="cursor_del_3",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.PeopleV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "PersonDeleteV1"
        assert "personId" in events[0]["data"]

    @pytest.mark.anyio
    async def test_streams_face_delete_event(self):
        """Face delete events are converted to Immich AssetFaceDeleteV1."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        face_id = uuid_to_gumnut_face_id(TEST_UUID)
        mock_event = create_mock_event(
            entity_type="face",
            entity_id=face_id,
            event_type="face_deleted",
            created_at=updated_at,
            cursor="cursor_del_4",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])

        request = SyncStreamDto(types=[SyncRequestType.AssetFacesV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        assert len(events) == 2
        assert events[0]["type"] == "AssetFaceDeleteV1"
        assert "assetFaceId" in events[0]["data"]

    @pytest.mark.anyio
    async def test_skips_missing_entity(self):
        """Entity deleted between event and fetch is silently skipped."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_event = create_mock_event(
            entity_type="album",
            entity_id="nonexistent-album-id",
            event_type="album_created",
            created_at=updated_at,
            cursor="cursor_missing_1",
        )
        mock_client.events.get.return_value = create_mock_events_response([mock_event])
        # Entity not in fetch results — empty page
        mock_client.albums.list.return_value = create_mock_entity_page([])

        request = SyncStreamDto(types=[SyncRequestType.AlbumsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        # Only SyncCompleteV1 — missing entity was skipped
        assert len(events) == 1
        assert events[0]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_mixed_upsert_and_delete_events(self):
        """Upsert and delete events are processed in order."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        asset_data = create_mock_asset_data(updated_at)
        deleted_asset_id = uuid_to_gumnut_asset_id(
            UUID("00000000-0000-0000-0000-000000000099")
        )

        # First event: upsert, second event: delete
        mock_events = [
            create_mock_event(
                entity_type="asset",
                entity_id=asset_data.id,
                event_type="asset_created",
                created_at=updated_at,
                cursor="cursor_1",
            ),
            create_mock_event(
                entity_type="asset",
                entity_id=deleted_asset_id,
                event_type="asset_deleted",
                created_at=updated_at,
                cursor="cursor_2",
            ),
        ]
        mock_client.events.get.return_value = create_mock_events_response(mock_events)
        mock_client.assets.list.return_value = create_mock_entity_page([asset_data])

        request = SyncStreamDto(types=[SyncRequestType.AssetsV1])
        checkpoint_map: dict[SyncEntityType, Checkpoint] = {}

        events = await collect_stream(
            generate_sync_stream(mock_client, request, checkpoint_map, mock_user)
        )

        # AssetV1 (upsert) + AssetDeleteV1 (delete) + SyncCompleteV1
        assert len(events) == 3
        assert events[0]["type"] == "AssetV1"
        assert events[1]["type"] == "AssetDeleteV1"
        assert events[2]["type"] == "SyncCompleteV1"


class TestGetSyncStreamEndpoint:
    """Tests for the get_sync_stream endpoint."""

    @pytest.mark.anyio
    async def test_returns_streaming_response_with_correct_media_type(self):
        """Endpoint returns StreamingResponse with jsonlines media type."""
        from fastapi.responses import StreamingResponse

        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_request = Mock(scope={})
        mock_request.state.session_token = None

        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)
        mock_checkpoint_store.get_all.return_value = []

        mock_session_store = AsyncMock(spec=SessionStore)
        mock_session_store.get_by_token.return_value = None

        request = SyncStreamDto(types=[])

        result = await get_sync_stream(
            request=request,
            http_request=mock_request,
            gumnut_client=mock_client,
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        assert isinstance(result, StreamingResponse)
        assert result.media_type == "application/jsonlines+json"

    @pytest.mark.anyio
    async def test_loads_checkpoints_when_session_token_present(self):
        """Checkpoints are loaded from store when session token is valid."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_request = Mock(scope={})
        mock_request.state.session_token = str(TEST_SESSION_UUID)

        # Create checkpoint with matching updated_at cursor to cause auth user to be skipped
        checkpoint = Checkpoint(
            entity_type=SyncEntityType.AuthUserV1,
            updated_at=datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC),
            cursor=updated_at.isoformat(),
        )
        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)
        mock_checkpoint_store.get_all.return_value = [checkpoint]

        mock_session_store = AsyncMock(spec=SessionStore)
        session = create_mock_session()
        session.sync_epoch = session.client_epoch = 3
        mock_session_store.get_by_token.return_value = session
        init_request_scope()
        bind_library_scope(LibraryScope(library_id="lib-123", forget=AsyncMock()))

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1])

        result = await get_sync_stream(
            request=request,
            http_request=mock_request,
            gumnut_client=mock_client,
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        # Checkpoints of the session's sync epoch
        mock_checkpoint_store.get_all.assert_called_once_with(TEST_SESSION_UUID, 3)

        # Consume stream and verify auth user was skipped due to checkpoint
        events = []
        async for chunk in result.body_iterator:
            line = bytes(chunk).decode() if not isinstance(chunk, str) else chunk
            events.append(json.loads(line.strip()))

        # Only SyncCompleteV1 (auth user skipped because checkpoint exists)
        assert len(events) == 1
        assert events[0]["type"] == "SyncCompleteV1"
        assert events[0]["ack"].endswith("|3")

    @pytest.mark.anyio
    async def test_pending_sync_reset_sends_only_reset_event(self):
        """When session has isPendingSyncReset, only SyncResetV1 is sent."""
        mock_request = Mock(scope={})
        mock_request.state.session_token = str(TEST_SESSION_UUID)

        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)

        mock_session_store = AsyncMock(spec=SessionStore)
        mock_session_store.get_by_token.return_value = create_mock_session(
            is_pending_sync_reset=True
        )

        request = SyncStreamDto(
            types=[SyncRequestType.AuthUsersV1, SyncRequestType.AssetsV1]
        )

        result = await get_sync_stream(
            request=request,
            http_request=mock_request,
            gumnut_client=Mock(),
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        events = []
        async for chunk in result.body_iterator:
            line = bytes(chunk).decode() if not isinstance(chunk, str) else chunk
            events.append(json.loads(line.strip()))

        assert len(events) == 1
        assert events[0]["type"] == "SyncResetV1"
        assert events[0]["data"] == {}
        # Acking it records that the client reset to the session's epoch.
        assert events[0]["ack"] == "SyncResetV1|reset|0"

        mock_checkpoint_store.get_all.assert_not_called()
        mock_checkpoint_store.delete_all.assert_not_called()

    @pytest.mark.anyio
    @pytest.mark.parametrize("bound", ["lib-old", None])
    async def test_session_moved_off_the_bound_library_sends_reset(self, bound):
        """A concurrent change after this request bound its library (or none)
        would pair its events with another library's sync state."""
        mock_request = Mock(scope={})
        mock_request.state.session_token = str(TEST_SESSION_UUID)
        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)
        mock_session_store = AsyncMock(spec=SessionStore)
        mock_session_store.get_by_token.return_value = create_mock_session()
        init_request_scope()
        if bound:
            bind_library_scope(LibraryScope(library_id=bound, forget=AsyncMock()))

        result = await get_sync_stream(
            request=SyncStreamDto(types=[SyncRequestType.AssetsV1]),
            http_request=mock_request,
            gumnut_client=Mock(),
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        events = [
            json.loads(c if isinstance(c, str) else bytes(c).decode())
            async for c in result.body_iterator
        ]
        assert [e["type"] for e in events] == ["SyncResetV1"]
        mock_checkpoint_store.get_all.assert_not_called()

    @pytest.mark.anyio
    async def test_request_reset_clears_checkpoints(self):
        """When request.reset=True, all checkpoints are cleared before streaming."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_request = Mock(scope={})
        mock_request.state.session_token = str(TEST_SESSION_UUID)

        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)

        mock_session_store = AsyncMock(spec=SessionStore)
        mock_session_store.get_by_token.return_value = create_mock_session()
        init_request_scope()
        bind_library_scope(LibraryScope(library_id="lib-123", forget=AsyncMock()))

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1], reset=True)

        result = await get_sync_stream(
            request=request,
            http_request=mock_request,
            gumnut_client=mock_client,
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        mock_checkpoint_store.delete_all.assert_called_once_with(TEST_SESSION_UUID, 0)
        mock_checkpoint_store.get_all.assert_not_called()

        events = []
        async for chunk in result.body_iterator:
            line = bytes(chunk).decode() if not isinstance(chunk, str) else chunk
            events.append(json.loads(line.strip()))

        assert len(events) == 2
        assert events[0]["type"] == "AuthUserV1"
        assert events[1]["type"] == "SyncCompleteV1"

    @pytest.mark.anyio
    async def test_request_reset_without_session_does_not_clear(self):
        """When request.reset=True but no session, checkpoints are not cleared."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_request = Mock(scope={})
        mock_request.state.session_token = None

        mock_checkpoint_store = AsyncMock(spec=CheckpointStore)
        mock_session_store = AsyncMock(spec=SessionStore)

        request = SyncStreamDto(types=[SyncRequestType.AuthUsersV1], reset=True)

        await get_sync_stream(
            request=request,
            http_request=mock_request,
            gumnut_client=mock_client,
            checkpoint_store=mock_checkpoint_store,
            session_store=mock_session_store,
        )

        mock_checkpoint_store.delete_all.assert_not_called()
        mock_checkpoint_store.get_all.assert_not_called()


class TestGenerateResetStream:
    """Tests for generate_reset_stream helper function."""

    @pytest.mark.anyio
    async def test_generates_single_reset_event(self):
        """Reset stream contains only SyncResetV1 with correct format."""
        events = []
        async for line in generate_reset_stream():
            events.append(json.loads(line.strip()))

        assert len(events) == 1
        assert events[0]["type"] == "SyncResetV1"
        assert events[0]["data"] == {}
        assert events[0]["ack"] == "SyncResetV1|reset|"


class TestSyncBound:
    """Every entity type in one sync reads under the first read's as_of."""

    @pytest.mark.anyio
    async def test_later_entity_types_pass_the_first_as_of(self):
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        await collect_stream(
            generate_sync_stream(
                mock_client,
                SyncStreamDto(
                    types=[SyncRequestType.AssetsV1, SyncRequestType.AlbumToAssetsV1]
                ),
                {},
                mock_user,
            )
        )

        first, second = mock_client.events.get.call_args_list
        assert "as_of" not in first.kwargs
        assert first.kwargs["entity_types"] == "asset"
        assert second.kwargs["as_of"] == MOCK_AS_OF
        assert second.kwargs["entity_types"] == "album_asset,album"


class TestStreamEntityTypePagination:
    """Tests for cursor-based pagination in _stream_entity_type function."""

    @pytest.mark.anyio
    async def test_first_call_uses_checkpoint_cursor(self):
        """First API call uses cursor from checkpoint as after_cursor."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)

        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        # Return empty response so we don't loop
        mock_client.events.get.return_value = create_mock_events_response([])

        checkpoint = Checkpoint(
            entity_type=SyncEntityType.AssetV1,
            updated_at=updated_at,
            cursor="event_checkpoint_cursor",
        )

        results = []
        async for item in _stream_entity_type(
            gumnut_client=mock_client,
            gumnut_entity_type="asset",
            sync_entity_type=SyncEntityType.AssetV1,
            owner_id=TEST_UUID,
            checkpoint=checkpoint,
            bound=SyncBound(),
            stats=SyncStreamStats(),
            checkpoint_map={},
        ):
            results.append(item)

        mock_client.events.get.assert_called_once_with(
            entity_types="asset",
            limit=EVENTS_PAGE_SIZE,
            after_cursor="event_checkpoint_cursor",
        )

    @pytest.mark.anyio
    async def test_first_call_without_checkpoint_omits_after_cursor(self):
        """First API call without checkpoint omits after_cursor parameter."""
        sync_started_at = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)

        mock_user = create_mock_user(sync_started_at)
        mock_client = create_mock_gumnut_client(mock_user)

        mock_client.events.get.return_value = create_mock_events_response([])

        results = []
        async for item in _stream_entity_type(
            gumnut_client=mock_client,
            gumnut_entity_type="asset",
            sync_entity_type=SyncEntityType.AssetV1,
            owner_id=TEST_UUID,
            checkpoint=None,
            bound=SyncBound(),
            stats=SyncStreamStats(),
            checkpoint_map={},
        ):
            results.append(item)

        mock_client.events.get.assert_called_once_with(
            entity_types="asset",
            limit=EVENTS_PAGE_SIZE,
        )

    @pytest.mark.anyio
    async def test_pagination_continues_from_next_cursor_under_one_bound(self):
        """Later pages pass the previous page's next_cursor, not its last
        event's cursor, and the first read's as_of."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)

        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        # Create first page with has_more=True
        first_page_events = []
        for i in range(EVENTS_PAGE_SIZE):
            asset_uuid = UUID(f"00000000-0000-0000-0000-{i:012d}")
            asset_id = uuid_to_gumnut_asset_id(asset_uuid)
            first_page_events.append(
                create_mock_event(
                    entity_type="asset",
                    entity_id=asset_id,
                    event_type="asset_created",
                    created_at=updated_at,
                    cursor=f"cursor_{i}",
                )
            )

        # Create matching asset data for first page, keyed by ID
        first_page_assets_by_id: dict[str, Mock] = {}
        for i in range(EVENTS_PAGE_SIZE):
            asset_uuid = UUID(f"00000000-0000-0000-0000-{i:012d}")
            asset_data = create_mock_asset_data(updated_at)
            asset_data.id = uuid_to_gumnut_asset_id(asset_uuid)
            first_page_assets_by_id[asset_data.id] = asset_data

        # Create second page with 1 event
        second_asset_uuid = UUID("00000000-0000-0000-0000-000000000500")
        second_asset_id = uuid_to_gumnut_asset_id(second_asset_uuid)
        second_page_event = create_mock_event(
            entity_type="asset",
            entity_id=second_asset_id,
            event_type="asset_created",
            created_at=updated_at,
            cursor="cursor_500",
        )
        second_asset_data = create_mock_asset_data(updated_at)
        second_asset_data.id = second_asset_id

        # Set up mock responses
        first_response = create_mock_events_response(
            first_page_events, has_more=True, next_cursor="next_cursor_1"
        )
        second_response = create_mock_events_response([second_page_event])

        mock_client.events.get.side_effect = [first_response, second_response]

        # Mock assets.list to return entities matching the requested IDs.
        # Entity hydration is chunked at the shared Gumnut API bulk-ID limit.
        all_assets_by_id = {
            **first_page_assets_by_id,
            second_asset_id: second_asset_data,
        }

        def mock_assets_list(**kwargs: Any) -> Any:
            ids = kwargs.get("ids", [])
            matching = [all_assets_by_id[id_] for id_ in ids if id_ in all_assets_by_id]
            return create_mock_entity_page(matching)

        mock_client.assets.list.side_effect = mock_assets_list

        results = []
        async for item in _stream_entity_type(
            gumnut_client=mock_client,
            gumnut_entity_type="asset",
            sync_entity_type=SyncEntityType.AssetV1,
            owner_id=TEST_UUID,
            checkpoint=None,
            bound=SyncBound(),
            stats=SyncStreamStats(),
            checkpoint_map={},
        ):
            results.append(item)

        assert len(results) == EVENTS_PAGE_SIZE + 1

        calls = mock_client.events.get.call_args_list
        assert len(calls) == 2

        second_call = calls[1]
        assert second_call == call(
            entity_types="asset",
            limit=EVENTS_PAGE_SIZE,
            after_cursor="next_cursor_1",
            as_of=MOCK_AS_OF,
        )
        # Acks stay on each event's own cursor.
        assert json.loads(results[-1][0])["ack"] == "AssetV1|cursor_500|"

    @pytest.mark.anyio
    async def test_stops_when_has_more_is_false(self):
        """Pagination stops when has_more is False, even with full page."""
        updated_at = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)

        mock_user = create_mock_user(updated_at)
        mock_client = create_mock_gumnut_client(mock_user)

        # Create exactly EVENTS_PAGE_SIZE events but has_more=False
        page_events = []
        assets_by_id: dict[str, Mock] = {}
        for i in range(EVENTS_PAGE_SIZE):
            asset_uuid = UUID(f"00000000-0000-0000-0000-{i:012d}")
            asset_id = uuid_to_gumnut_asset_id(asset_uuid)
            page_events.append(
                create_mock_event(
                    entity_type="asset",
                    entity_id=asset_id,
                    event_type="asset_created",
                    created_at=updated_at,
                    cursor=f"cursor_{i}",
                )
            )
            asset_data = create_mock_asset_data(updated_at)
            asset_data.id = asset_id
            assets_by_id[asset_id] = asset_data

        # has_more=False — should not make a second call
        mock_client.events.get.return_value = create_mock_events_response(
            page_events, has_more=False
        )

        # Mock assets.list to return entities matching the requested IDs
        def mock_assets_list(**kwargs: Any) -> Any:
            ids = kwargs.get("ids", [])
            matching = [assets_by_id[id_] for id_ in ids if id_ in assets_by_id]
            return create_mock_entity_page(matching)

        mock_client.assets.list.side_effect = mock_assets_list

        results = []
        async for item in _stream_entity_type(
            gumnut_client=mock_client,
            gumnut_entity_type="asset",
            sync_entity_type=SyncEntityType.AssetV1,
            owner_id=TEST_UUID,
            checkpoint=None,
            bound=SyncBound(),
            stats=SyncStreamStats(),
            checkpoint_map={},
        ):
            results.append(item)

        assert len(results) == EVENTS_PAGE_SIZE
        # Only one API call — no second page fetch
        mock_client.events.get.assert_called_once()


class TestRepeatedEntityEvents:
    """A pass over a current-state entity type emits each entity once."""

    UPDATED_AT = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)

    def _person(self, n: int) -> Mock:
        person = create_mock_person_data(self.UPDATED_AT)
        person.id = uuid_to_gumnut_person_id(UUID(int=n))
        return person

    def _event(
        self, entity_id: str, cursor: str, event_type: str, payload: Any = None
    ) -> Mock:
        return create_mock_event(
            entity_type=event_type.rsplit("_", 1)[0],
            entity_id=entity_id,
            event_type=event_type,
            created_at=self.UPDATED_AT,
            cursor=cursor,
            payload=payload,
        )

    def _client(self, pages: list[list[Mock]]) -> Mock:
        client = create_mock_gumnut_client(create_mock_user(self.UPDATED_AT))
        client.events.get.side_effect = [
            create_mock_events_response(
                page, has_more=i < len(pages) - 1, next_cursor=f"next_{i}"
            )
            for i, page in enumerate(pages)
        ]
        return client

    def _people_client(self, pages: list[list[Mock]], people: list[Mock]) -> Mock:
        client = self._client(pages)
        by_id = {person.id: person for person in people}
        client.people.list.side_effect = lambda **kwargs: create_mock_entity_page(
            [by_id[id_] for id_ in kwargs["ids"] if id_ in by_id]
        )
        return client

    async def _stream(
        self,
        client: Mock,
        entity_type: str = "person",
        sync_type: SyncEntityType = SyncEntityType.PersonV1,
        delete_buffer: list[tuple[str, SyncEntityType]] | None = None,
        stats: SyncStreamStats | None = None,
    ) -> list[tuple[str, str]]:
        """Return each streamed line's (type, ack)."""
        lines = [
            json.loads(line)
            async for line, _ in _stream_entity_type(
                gumnut_client=client,
                gumnut_entity_type=entity_type,
                sync_entity_type=sync_type,
                owner_id=TEST_UUID,
                checkpoint=None,
                bound=SyncBound(),
                stats=stats or SyncStreamStats(),
                checkpoint_map={},
                delete_buffer=delete_buffer,
            )
        ]
        return [(line["type"], line["ack"]) for line in lines]

    @pytest.mark.anyio
    async def test_repeats_are_skipped_and_acked_at_the_end(self):
        """Later events for an emitted person emit nothing, are not read
        again, and the pass ends by checkpointing past them."""
        a, b = self._person(1), self._person(2)
        client = self._people_client(
            [
                [
                    self._event(a.id, "c1", "person_created"),
                    self._event(a.id, "c2", "person_updated"),
                    self._event(b.id, "c3", "person_created"),
                ],
                [
                    self._event(a.id, "c4", "person_updated"),
                    self._event(b.id, "c5", "person_updated"),
                ],
            ],
            [a, b],
        )
        stats = SyncStreamStats()

        lines = await self._stream(client, stats=stats)

        assert lines == [
            ("PersonV1", "PersonV1|c1|"),
            ("PersonV1", "PersonV1|c3|"),
            ("SyncAckV1", "PersonV1|c5|"),
        ]
        assert stats.repeat_event_skips == 3
        # The second page holds only repeats, so it reads no people.
        assert [c.kwargs["ids"] for c in client.people.list.call_args_list] == [
            [a.id, b.id]
        ]

    @pytest.mark.anyio
    async def test_no_ack_line_when_the_last_event_is_emitted(self):
        """An emitted row already carries the latest cursor."""
        a, b = self._person(1), self._person(2)
        client = self._people_client(
            [
                [
                    self._event(a.id, "c1", "person_created"),
                    self._event(a.id, "c2", "person_updated"),
                    self._event(b.id, "c3", "person_created"),
                ]
            ],
            [a, b],
        )

        assert await self._stream(client) == [
            ("PersonV1", "PersonV1|c1|"),
            ("PersonV1", "PersonV1|c3|"),
        ]

    @pytest.mark.anyio
    async def test_long_run_of_repeats_is_acked_between_pages(self, monkeypatch):
        """A run of repeats at least the interval long is checkpointed at the
        page boundary instead of waiting for the end of the pass."""
        monkeypatch.setattr(stream_module, "_SKIPPED_REPEATS_PER_ACK", 2)
        a, b = self._person(1), self._person(2)
        client = self._people_client(
            [
                [
                    self._event(a.id, "c1", "person_created"),
                    self._event(a.id, "c2", "person_updated"),
                    self._event(a.id, "c3", "person_updated"),
                ],
                [self._event(b.id, "c4", "person_created")],
            ],
            [a, b],
        )

        assert await self._stream(client) == [
            ("PersonV1", "PersonV1|c1|"),
            ("SyncAckV1", "PersonV1|c3|"),
            ("PersonV1", "PersonV1|c4|"),
        ]

    @pytest.mark.anyio
    async def test_absent_entity_is_read_once_and_never_acked(self, caplog):
        """A person the read did not return is not read or reported again, and
        its events do not move the checkpoint: they emitted nothing before."""
        a, gone = self._person(1), self._person(2)
        client = self._people_client(
            [
                [
                    self._event(a.id, "c1", "person_created"),
                    self._event(gone.id, "c2", "person_created"),
                    self._event(gone.id, "c3", "person_updated"),
                ],
                [self._event(gone.id, "c4", "person_updated")],
            ],
            [a],
        )
        stats = SyncStreamStats()

        with caplog.at_level(logging.WARNING):
            lines = await self._stream(client, stats=stats)

        assert lines == [("PersonV1", "PersonV1|c1|")]
        assert client.people.list.call_count == 1
        assert stats.entity_not_found_skips["person"] == 3
        assert len(caplog.records) == 1

    @pytest.mark.anyio
    async def test_absent_metadata_is_read_again(self):
        """A metadata read also misses a trashed or moved-out asset, which can
        come back mid-pass, so a miss is not final."""
        metadata = create_mock_metadata_data(self.UPDATED_AT)
        asset = create_mock_asset_data(self.UPDATED_AT)
        asset.id = metadata.asset_id
        asset.metadata = metadata
        client = self._client(
            [
                [self._event(asset.id, "c1", "metadata_updated")],
                [self._event(asset.id, "c2", "metadata_updated")],
            ]
        )
        client.assets.list.side_effect = [
            create_mock_entity_page([]),
            create_mock_entity_page([asset]),
        ]

        assert await self._stream(client, "metadata", SyncEntityType.AssetExifV1) == [
            ("AssetExifV1", "AssetExifV1|c2|"),
        ]

    @pytest.mark.anyio
    async def test_delete_after_a_skipped_repeat_is_still_buffered(self):
        """Skipping repeats leaves the person's delete event in place."""
        a = self._person(1)
        client = self._people_client(
            [
                [
                    self._event(a.id, "c1", "person_created"),
                    self._event(a.id, "c2", "person_updated"),
                    self._event(a.id, "c3", "person_deleted"),
                ]
            ],
            [a],
        )
        delete_buffer: list[tuple[str, SyncEntityType]] = []

        lines = await self._stream(client, delete_buffer=delete_buffer)

        assert lines == [
            ("PersonV1", "PersonV1|c1|"),
            ("SyncAckV1", "PersonV1|c2|"),
        ]
        assert [kind for _, kind in delete_buffer] == [SyncEntityType.PersonDeleteV1]

    @pytest.mark.anyio
    async def test_metadata_repeats_are_skipped(self):
        metadata = create_mock_metadata_data(self.UPDATED_AT)
        asset = create_mock_asset_data(self.UPDATED_AT)
        asset.id = metadata.asset_id
        asset.metadata = metadata
        client = self._client(
            [
                [
                    self._event(asset.id, "c1", "metadata_updated"),
                    self._event(asset.id, "c2", "metadata_updated"),
                ]
            ]
        )
        client.assets.list.return_value = create_mock_entity_page([asset])

        assert await self._stream(client, "metadata", SyncEntityType.AssetExifV1) == [
            ("AssetExifV1", "AssetExifV1|c1|"),
            ("SyncAckV1", "AssetExifV1|c2|"),
        ]

    @pytest.mark.anyio
    async def test_stack_repeats_are_skipped(self):
        stack, _ = make_gumnut_stack_with_members(count=2)
        client = self._client(
            [
                [
                    self._event(stack.id, "c1", "stack_created"),
                    self._event(stack.id, "c2", "stack_updated"),
                ]
            ]
        )
        client.stacks.list_stacks = mock_list_stacks([stack])

        assert await self._stream(client, "stack", SyncEntityType.StackV1) == [
            ("StackV1", "StackV1|c1|"),
            ("SyncAckV1", "StackV1|c2|"),
        ]

    def _readd_client(self, row: Mock, before: list[Mock], after: list[Mock]) -> Mock:
        """A removal at c3 whose pair is a member again as ``row``."""
        removal = self._event(
            "album_asset_old_row",
            "c3",
            "album_asset_removed",
            payload={"album_id": row.album_id, "asset_id": row.asset_id},
        )
        client = self._client([[*before, removal, *after]])
        client.album_assets.list.return_value = create_mock_entity_page([row])
        return client

    @pytest.mark.anyio
    async def test_readded_membership_supersedes_an_earlier_skipped_repeat(self):
        """A removal that upserts the re-added row carries the latest cursor,
        so no ack line follows it for the older skipped repeat."""
        row = create_mock_album_asset_data(self.UPDATED_AT)
        client = self._readd_client(
            row,
            before=[
                self._event(row.id, "c1", "album_asset_added"),
                self._event(row.id, "c2", "album_asset_added"),
            ],
            after=[],
        )

        lines = await self._stream(
            client, "album_asset", SyncEntityType.AlbumToAssetV1, delete_buffer=[]
        )

        assert lines == [
            ("AlbumToAssetV1", "AlbumToAssetV1|c1|"),
            ("AlbumToAssetV1", "AlbumToAssetV1|c3|"),
        ]

    @pytest.mark.anyio
    async def test_event_after_a_readded_membership_is_a_repeat(self):
        row = create_mock_album_asset_data(self.UPDATED_AT)
        client = self._readd_client(
            row, before=[], after=[self._event(row.id, "c4", "album_asset_added")]
        )

        lines = await self._stream(
            client, "album_asset", SyncEntityType.AlbumToAssetV1, delete_buffer=[]
        )

        assert lines == [
            ("AlbumToAssetV1", "AlbumToAssetV1|c3|"),
            ("SyncAckV1", "AlbumToAssetV1|c4|"),
        ]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("entity_type", "sync_type"),
        [("asset", SyncEntityType.AssetV1), ("album", SyncEntityType.AlbumV2)],
    )
    async def test_payload_carrying_types_still_emit_every_event(
        self, entity_type: str, sync_type: SyncEntityType
    ):
        """Asset and album upserts take event-time values, so repeats stay."""
        entity = (
            create_mock_asset_data(self.UPDATED_AT)
            if entity_type == "asset"
            else create_mock_album_data(self.UPDATED_AT)
        )
        client = self._client(
            [
                [
                    self._event(entity.id, "c1", f"{entity_type}_created"),
                    self._event(entity.id, "c2", f"{entity_type}_updated"),
                ]
            ]
        )
        client.assets.list.return_value = create_mock_entity_page([entity])
        client.albums.list.return_value = create_mock_entity_page([entity])

        assert await self._stream(client, entity_type, sync_type) == [
            (sync_type.value, f"{sync_type.value}|c1|"),
            (sync_type.value, f"{sync_type.value}|c2|"),
        ]
