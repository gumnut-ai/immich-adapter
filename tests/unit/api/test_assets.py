"""Tests for assets.py endpoints."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from io import BytesIO
from typing import Any, ClassVar
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from socketio.exceptions import SocketIOError

from routers.api.assets import (
    _extract_upload_fields,
    _immich_checksum_to_base64,
    _parse_datetime,
    bulk_upload_check,
    copy_asset,
    delete_asset_metadata,
    delete_assets,
    download_asset,
    get_asset_info,
    get_asset_metadata,
    get_asset_metadata_by_key,
    get_asset_ocr,
    get_asset_statistics,
    play_asset_video,
    run_asset_jobs,
    update_asset,
    update_asset_metadata,
    update_assets,
    upload_asset,
    view_asset,
)
from routers.api.assets import (
    router as assets_router,
)
from routers.api.constants import GUMNUT_API_MAX_BULK_IDS, GUMNUT_API_MAX_PAGE_SIZE
from routers.immich_models import (
    AssetBulkDeleteDto,
    AssetBulkUpdateDto,
    AssetBulkUploadCheckDto,
    AssetBulkUploadCheckItem,
    AssetCopyDto,
    AssetJobName,
    AssetJobsDto,
    AssetMediaResponseDto,
    AssetMediaSize,
    AssetMediaStatus,
    AssetMetadataUpsertDto,
    AssetMetadataUpsertItemDto,
    AssetUploadAction,
    AssetVisibility,
    UpdateAssetDto,
)
from routers.utils.cdn_client import CDNAssetNotFound
from routers.utils.current_user import get_current_user
from routers.utils.gumnut_client import get_authenticated_gumnut_client
from routers.utils.gumnut_id_conversion import (
    safe_uuid_from_asset_id,
    safe_uuid_from_stack_id,
    uuid_to_gumnut_asset_id,
)
from services.upload_announcer import close_upload_announcer, get_upload_announcer
from services.websockets import WebSocketEvent
from tests.conftest import (
    MockSyncCursorPage,
    make_gumnut_asset,
    make_gumnut_stack_with_members,
    make_sdk_status_error,
)


class TestBulkUploadCheck:
    """Test the bulk_upload_check endpoint."""

    @pytest.mark.anyio
    async def test_bulk_upload_check_all_new(self):
        """Test bulk upload check when all assets are new."""
        # Valid SHA-1 checksums (40 hex characters)
        checksum1 = "a" * 40
        checksum2 = "b" * 40

        request = AssetBulkUploadCheckDto(
            assets=[
                AssetBulkUploadCheckItem(id="asset1", checksum=checksum1),
                AssetBulkUploadCheckItem(id="asset2", checksum=checksum2),
            ]
        )

        # Mock the Gumnut client - no existing assets
        mock_client = Mock()
        mock_response = Mock()
        mock_response.assets = []
        mock_client.assets.check_existence = AsyncMock(return_value=mock_response)

        # Execute
        result = await bulk_upload_check(request, client=mock_client)

        # Assert
        assert len(result.results) == 2
        assert all(item.action == AssetUploadAction.accept for item in result.results)
        assert result.results[0].id == "asset1"
        assert result.results[1].id == "asset2"
        mock_client.assets.check_existence.assert_awaited_once_with(
            checksum_sha1s=[
                base64.b64encode(bytes.fromhex(value)).decode("ascii")
                for value in (checksum1, checksum2)
            ]
        )

    @pytest.mark.anyio
    async def test_bulk_upload_check_with_duplicates(self, sample_uuid):
        """Test bulk upload check when some assets already exist."""
        # Valid SHA-1 checksums (40 hex characters)
        checksum1 = "a" * 40
        checksum2 = "b" * 40

        request = AssetBulkUploadCheckDto(
            assets=[
                AssetBulkUploadCheckItem(id="asset1", checksum=checksum1),
                AssetBulkUploadCheckItem(id="asset2", checksum=checksum2),
            ]
        )

        # Mock the Gumnut client - first asset exists
        mock_client = Mock()
        mock_existing_asset = Mock()
        mock_existing_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        # The checksum is stored as base64 in Gumnut
        mock_existing_asset.checksum_sha1 = base64.b64encode(
            bytes.fromhex(checksum1)
        ).decode("ascii")

        mock_response = Mock()
        mock_response.assets = [mock_existing_asset]
        mock_client.assets.check_existence = AsyncMock(return_value=mock_response)

        # Execute
        result = await bulk_upload_check(request, client=mock_client)

        # Assert
        assert len(result.results) == 2
        # First asset should be rejected as duplicate
        assert result.results[0].id == "asset1"
        assert result.results[0].action == AssetUploadAction.reject
        assert result.results[0].assetId == sample_uuid
        # Second asset should be accepted
        assert result.results[1].id == "asset2"
        assert result.results[1].action == AssetUploadAction.accept

    @pytest.mark.anyio
    async def test_bulk_upload_check_with_base64_checksum(self, sample_uuid):
        """Test bulk upload check with base64-encoded checksums (mobile client format)."""
        # SHA-1 is 20 bytes, which encodes to 28 base64 characters
        # Create a valid 20-byte value and encode it
        sha1_bytes = b"\xaa" * 20  # 20 bytes of 0xaa
        checksum_b64 = base64.b64encode(sha1_bytes).decode("ascii")  # 28 chars
        assert len(checksum_b64) == 28  # Verify it's the expected length

        request = AssetBulkUploadCheckDto(
            assets=[
                AssetBulkUploadCheckItem(id="mobile-asset-1", checksum=checksum_b64),
            ]
        )

        # Mock the Gumnut client - asset exists with matching base64 checksum
        mock_client = Mock()
        mock_existing_asset = Mock()
        mock_existing_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        # Gumnut stores checksums as base64, should match exactly
        mock_existing_asset.checksum_sha1 = checksum_b64

        mock_response = Mock()
        mock_response.assets = [mock_existing_asset]
        mock_client.assets.check_existence = AsyncMock(return_value=mock_response)

        # Execute
        result = await bulk_upload_check(request, client=mock_client)

        # Assert - should detect as duplicate
        assert len(result.results) == 1
        assert result.results[0].id == "mobile-asset-1"
        assert result.results[0].action == AssetUploadAction.reject
        assert result.results[0].assetId == sample_uuid

        # Verify the base64 checksum was passed to Gumnut as-is
        mock_client.assets.check_existence.assert_called_once()
        call_args = mock_client.assets.check_existence.call_args
        assert checksum_b64 in call_args.kwargs["checksum_sha1s"]

    @pytest.mark.anyio
    async def test_bulk_upload_check_with_malformed_checksum(self):
        """Test bulk upload check with malformed hex checksum.

        Matches Immich server behavior: invalid checksums produce empty buffers
        silently, causing duplicate detection to fail (false negative) rather
        than throwing an error.
        """
        # Mix of valid and invalid checksums
        valid_checksum = "a" * 40  # Valid hex
        invalid_checksum = "invalidhex!!!"  # Invalid hex characters

        request = AssetBulkUploadCheckDto(
            assets=[
                AssetBulkUploadCheckItem(id="valid-asset", checksum=valid_checksum),
                AssetBulkUploadCheckItem(id="invalid-asset", checksum=invalid_checksum),
            ]
        )

        # Mock the Gumnut client - no existing assets
        mock_client = Mock()
        mock_response = Mock()
        mock_response.assets = []
        mock_client.assets.check_existence = AsyncMock(return_value=mock_response)

        # Execute - should NOT raise an exception
        result = await bulk_upload_check(request, client=mock_client)

        # Assert - both assets should be accepted (invalid one has false negative)
        assert len(result.results) == 2
        assert all(item.action == AssetUploadAction.accept for item in result.results)


class TestImmichChecksumToBase64:
    """Test the _immich_checksum_to_base64 helper function.

    These tests verify that the function matches Immich server behavior:
    - Valid hex checksums are converted to base64
    - Valid base64 checksums (28 chars) are passed through unchanged
    - Invalid hex checksums produce empty base64 strings (silent failure)
    """

    def test_valid_hex_checksum(self):
        """Test conversion of valid 40-character hex checksum."""
        hex_checksum = "aabbccdd11223344556677889900aabbccddeeff"
        result = _immich_checksum_to_base64(hex_checksum)

        # Verify it's valid base64 that decodes to the original bytes
        decoded = base64.b64decode(result)
        assert decoded == bytes.fromhex(hex_checksum)

    def test_valid_base64_checksum(self):
        """Test that 28-character base64 checksums are passed through unchanged."""
        # SHA-1 is 20 bytes, which encodes to 28 base64 characters
        sha1_bytes = b"\xaa" * 20
        checksum_b64 = base64.b64encode(sha1_bytes).decode("ascii")
        assert len(checksum_b64) == 28

        result = _immich_checksum_to_base64(checksum_b64)
        assert result == checksum_b64

    def test_invalid_hex_characters(self):
        """Test that invalid hex characters produce empty base64 (matches Immich)."""
        result = _immich_checksum_to_base64("invalidhex!!!")

        # Should return empty base64 (base64 encoding of empty bytes)
        assert result == ""
        assert base64.b64decode(result) == b""

    def test_mixed_valid_invalid_hex(self):
        """Test hex string with valid prefix but invalid characters."""
        result = _immich_checksum_to_base64("aabb!!ccdd")

        # Should return empty base64 (matches Immich's silent failure)
        assert result == ""

    def test_odd_length_hex(self):
        """Test odd-length hex string (invalid)."""
        result = _immich_checksum_to_base64("aabbccdde")  # 9 chars, odd

        # Should return empty base64
        assert result == ""

    def test_empty_string(self):
        """Test empty string input."""
        result = _immich_checksum_to_base64("")

        # Empty hex produces empty base64
        assert result == ""

    def test_short_valid_hex(self):
        """Test short but valid hex string."""
        result = _immich_checksum_to_base64("aabbccdd")

        # Should convert successfully
        decoded = base64.b64decode(result)
        assert decoded == bytes.fromhex("aabbccdd")


def _make_mock_request(
    content_length: int = 1024,
    form_data: dict | None = None,
    mock_file: Mock | None = None,
) -> Mock:
    """Create a mock Request for upload_asset tests.

    The request has a small content-length (below default threshold) to trigger
    the buffered path, with form() returning the given form data + file.
    """
    request = Mock()
    request.headers = {
        "content-length": str(content_length),
        "content-type": "multipart/form-data; boundary=---abc123",
    }

    class _State:
        jwt_token = "test-jwt-token"

    request.state = _State()

    # Build form dict from form_data + file. Immich v3 no longer sends device
    # fields; fileCreatedAt/fileModifiedAt are the timestamps the path reads.
    if form_data is None:
        form_data = {
            "fileCreatedAt": "2023-01-01T12:00:00Z",
            "fileModifiedAt": "2023-01-01T12:00:00Z",
        }
    if mock_file is None:
        mock_file = Mock()
        mock_file.filename = "test.jpg"
        mock_file.content_type = "image/jpeg"
        mock_file.file = BytesIO(b"fake image data")
        mock_file.seek = AsyncMock()

    merged = {**form_data, "assetData": mock_file}

    # request.form() is an async context manager
    form_ctx = AsyncMock()
    form_ctx.__aenter__ = AsyncMock(return_value=merged)
    form_ctx.__aexit__ = AsyncMock(return_value=False)
    request.form = Mock(return_value=form_ctx)

    return request


def _make_mock_settings(threshold: int = 200 * 1024 * 1024) -> Mock:
    """Create a mock Settings with a given streaming threshold."""
    settings = Mock()
    settings.streaming_upload_threshold_bytes = threshold
    settings.gumnut_api_base_url = "http://localhost:8000"
    return settings


class TestUploadAsset:
    """Test the upload_asset endpoint."""

    @pytest.mark.anyio
    async def test_upload_asset_success(self, sample_uuid, mock_current_user):
        """Test successful asset upload via buffered path."""
        mock_gumnut_asset = Mock()
        mock_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_gumnut_asset.file_data.checksum = "abc123"
        mock_gumnut_asset.file_data.checksum_sha1 = "PaDX6+c+Lhjpm5/ciXUROL1ryaU="
        mock_gumnut_asset.thumbhash = None
        mock_gumnut_asset.original_file_name = "test.jpg"
        mock_gumnut_asset.created_at = datetime.now(UTC)
        mock_gumnut_asset.updated_at = datetime.now(UTC)
        mock_gumnut_asset.mime_type = "image/jpeg"
        mock_gumnut_asset.width = 1920
        mock_gumnut_asset.height = 1080
        mock_gumnut_asset.duration = None
        mock_gumnut_asset.file_data.file_size_bytes = 1024
        mock_gumnut_asset.metadata = None
        mock_gumnut_asset.people = []
        mock_gumnut_asset.trashed_at = None

        mock_raw_response = Mock()
        mock_raw_response.status_code = 201
        mock_raw_response.parse = AsyncMock(return_value=mock_gumnut_asset)

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=mock_raw_response
        )

        mock_file = Mock()
        mock_file.filename = "test.jpg"
        mock_file.content_type = "image/jpeg"
        mock_file.file = BytesIO(b"fake image data")
        mock_file.seek = AsyncMock()

        request = _make_mock_request(mock_file=mock_file)
        settings = _make_mock_settings()

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, AssetMediaResponseDto)
        assert result.id == sample_uuid
        assert result.status == AssetMediaStatus.created
        mock_client.assets.with_raw_response.create.assert_called_once()
        call_kwargs = mock_client.assets.with_raw_response.create.call_args
        assert call_kwargs.kwargs["asset_data"][1] is mock_file.file
        # Immich v3 sends no device fields; the adapter synthesizes the values
        # the Gumnut API requires — a unique per-upload device_asset_id and a
        # placeholder device_id.
        UUID(call_kwargs.kwargs["device_asset_id"])  # raises if not a valid UUID
        assert call_kwargs.kwargs["device_id"] == "gumnut-device"

    @pytest.mark.anyio
    async def test_upload_asset_duplicate_returns_real_id(
        self, sample_uuid, mock_current_user
    ):
        """Test that duplicate upload (HTTP 200 from the Gumnut API) returns the real asset ID."""
        mock_gumnut_asset = Mock()
        mock_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)

        mock_raw_response = Mock()
        mock_raw_response.status_code = 200
        mock_raw_response.parse = AsyncMock(return_value=mock_gumnut_asset)

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=mock_raw_response
        )

        request = _make_mock_request()
        settings = _make_mock_settings()

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, JSONResponse)
        assert result.status_code == 200
        assert json.loads(bytes(result.body)) == {
            "id": str(sample_uuid),
            "status": "duplicate",
        }

    @pytest.mark.anyio
    async def test_upload_asset_api_error(self, mock_current_user):
        """An auth error during upload is mapped to 401 via map_gumnut_error."""
        from gumnut import AuthenticationError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            side_effect=make_sdk_status_error(
                401, "Invalid API key", cls=AuthenticationError
            )
        )

        request = _make_mock_request()
        settings = _make_mock_settings()

        with (
            pytest.raises(HTTPException) as exc_info,
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
        ):
            await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        assert exc_info.value.status_code == 401

    @pytest.mark.anyio
    async def test_upload_asset_buffered_client_disconnect(self, mock_current_user):
        """A mid-upload client disconnect on the buffered path returns 499 instead
        of escaping as an unhandled 500."""
        from starlette.requests import ClientDisconnect

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock()

        request = _make_mock_request()
        # Starlette raises ClientDisconnect from request.form() when the client
        # hangs up while the multipart body is still being parsed.
        form_ctx = AsyncMock()
        form_ctx.__aenter__ = AsyncMock(side_effect=ClientDisconnect())
        request.form = Mock(return_value=form_ctx)
        settings = _make_mock_settings()

        result = await upload_asset(
            request=request,
            client=mock_client,
            current_user=mock_current_user,
            settings=settings,
        )

        assert isinstance(result, JSONResponse)
        assert result.status_code == 499
        mock_client.assets.with_raw_response.create.assert_not_called()

    @pytest.mark.anyio
    async def test_upload_asset_emits_websocket_events(
        self, sample_uuid, mock_current_user
    ):
        """Test that upload_asset emits on_upload_success and AssetUploadReadyV1 events."""
        mock_gumnut_asset = Mock()
        mock_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_gumnut_asset.file_data.checksum = "abc123"
        mock_gumnut_asset.file_data.checksum_sha1 = "PaDX6+c+Lhjpm5/ciXUROL1ryaU="
        mock_gumnut_asset.thumbhash = None
        mock_gumnut_asset.original_file_name = "test.jpg"
        mock_gumnut_asset.created_at = datetime.now(UTC)
        mock_gumnut_asset.updated_at = datetime.now(UTC)
        mock_gumnut_asset.local_datetime = mock_gumnut_asset.created_at
        mock_gumnut_asset.file_data.file_created_at = mock_gumnut_asset.created_at
        mock_gumnut_asset.file_data.file_modified_at = mock_gumnut_asset.updated_at
        mock_gumnut_asset.mime_type = "image/jpeg"
        mock_gumnut_asset.width = 1920
        mock_gumnut_asset.height = 1080
        mock_gumnut_asset.duration = None
        mock_gumnut_asset.file_data.file_size_bytes = 1024
        mock_gumnut_asset.metadata = None
        mock_gumnut_asset.people = []
        mock_gumnut_asset.trashed_at = None
        mock_gumnut_asset.stack_id = None
        mock_raw_response = Mock()
        mock_raw_response.status_code = 201
        mock_raw_response.parse = AsyncMock(return_value=mock_gumnut_asset)

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=mock_raw_response
        )

        request = _make_mock_request()
        settings = _make_mock_settings()

        mock_gumnut_asset.asset_urls = None
        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

            await close_upload_announcer()

            assert mock_emit.call_count == 2
            assert {call.args[:2] for call in mock_emit.call_args_list} == {
                (WebSocketEvent.UPLOAD_SUCCESS, mock_current_user.id),
                (WebSocketEvent.ASSET_UPLOAD_READY_V1, mock_current_user.id),
            }

    @pytest.mark.anyio
    async def test_upload_live_photo_mov_is_dropped(self, mock_current_user):
        """Test that iOS live photo .MOV files are silently dropped."""
        mock_client = Mock()

        mock_file = Mock()
        mock_file.filename = "IMG_1234.MOV"
        mock_file.content_type = "application/octet-stream"
        mock_file.file = BytesIO(b"fake live photo data")
        mock_file.seek = AsyncMock()

        request = _make_mock_request(mock_file=mock_file)
        settings = _make_mock_settings()

        with patch("routers.api.assets.is_live_photo_video", return_value=True):
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, AssetMediaResponseDto)
        assert isinstance(result.id, UUID)
        assert result.status == AssetMediaStatus.created
        mock_client.assets.with_raw_response.create.assert_not_called()

    @pytest.mark.anyio
    async def test_upload_live_photo_mov_with_video_content_type_is_dropped(
        self, mock_current_user
    ):
        """Test that live photo .MOV with video/* content type is also dropped."""
        mock_client = Mock()

        mock_file = Mock()
        mock_file.filename = "IMG_1234.MOV"
        mock_file.content_type = "video/quicktime"
        mock_file.file = BytesIO(b"fake live photo data")
        mock_file.seek = AsyncMock()

        request = _make_mock_request(mock_file=mock_file)
        settings = _make_mock_settings()

        with patch("routers.api.assets.is_live_photo_video", return_value=True):
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, AssetMediaResponseDto)
        assert isinstance(result.id, UUID)
        assert result.status == AssetMediaStatus.created
        mock_client.assets.with_raw_response.create.assert_not_called()

    @pytest.mark.anyio
    async def test_upload_regular_video_proceeds(self, sample_uuid, mock_current_user):
        """Test that regular video uploads are not dropped."""
        mock_gumnut_asset = Mock()
        mock_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_gumnut_asset.file_data.checksum = "abc123"
        mock_gumnut_asset.file_data.checksum_sha1 = "PaDX6+c+Lhjpm5/ciXUROL1ryaU="
        mock_gumnut_asset.thumbhash = None
        mock_gumnut_asset.original_file_name = "video.mp4"
        mock_gumnut_asset.created_at = datetime.now(UTC)
        mock_gumnut_asset.updated_at = datetime.now(UTC)
        mock_gumnut_asset.mime_type = "video/mp4"
        mock_gumnut_asset.width = 1920
        mock_gumnut_asset.height = 1080
        mock_gumnut_asset.duration = None
        mock_gumnut_asset.file_data.file_size_bytes = 10240
        mock_gumnut_asset.metadata = None
        mock_gumnut_asset.people = []
        mock_gumnut_asset.trashed_at = None
        mock_gumnut_asset.stack_id = None
        mock_raw_response = Mock()
        mock_raw_response.status_code = 201
        mock_raw_response.parse = AsyncMock(return_value=mock_gumnut_asset)

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=mock_raw_response
        )

        mock_file = Mock()
        mock_file.filename = "video.mp4"
        mock_file.content_type = "video/mp4"
        mock_file.file = BytesIO(b"fake video data")
        mock_file.seek = AsyncMock()

        request = _make_mock_request(mock_file=mock_file)
        settings = _make_mock_settings()

        mock_gumnut_asset.asset_urls = None
        with (
            patch("routers.api.assets.is_live_photo_video", return_value=False),
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
        ):
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

            assert isinstance(result, AssetMediaResponseDto)
            assert result.id == sample_uuid
            assert result.status == AssetMediaStatus.created
            mock_client.assets.with_raw_response.create.assert_called_once()

            await close_upload_announcer()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "mime_type,checked",
        [("image/heic", "thumbnail"), ("video/mp4", "thumbnail_image")],
    )
    async def test_only_the_web_event_waits_for_the_thumbnail(
        self, mock_current_user, mime_type, checked
    ):
        asset = make_gumnut_asset()
        asset.mime_type = mime_type
        asset.asset_urls = {
            rung: Mock(url=f"https://cdn.example.com/{rung}")
            for rung in ["original", checked]
        }
        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=Mock(status_code=201, parse=AsyncMock(return_value=asset))
        )
        ready = asyncio.Event()

        async def probe(url: str) -> int:
            assert url == f"https://cdn.example.com/{checked}"
            await ready.wait()
            return 200

        emitted = asyncio.Queue[WebSocketEvent]()

        async def emit(event: WebSocketEvent, *_: Any) -> None:
            emitted.put_nowait(event)

        with (
            patch("services.upload_announcer.probe_cdn_image", probe),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            async with asyncio.timeout(5):
                result = await upload_asset(
                    request=_make_mock_request(),
                    client=mock_client,
                    current_user=mock_current_user,
                    settings=_make_mock_settings(),
                )
                assert isinstance(result, AssetMediaResponseDto)
                assert await emitted.get() == WebSocketEvent.ASSET_UPLOAD_READY_V1
                await asyncio.sleep(0.01)
                assert emitted.empty()

                ready.set()
                assert await emitted.get() == WebSocketEvent.UPLOAD_SUCCESS

    @pytest.mark.anyio
    async def test_upload_asset_websocket_error_does_not_fail_upload(
        self, sample_uuid, mock_current_user
    ):
        """Test that WebSocket emission errors don't fail the upload."""
        mock_gumnut_asset = make_gumnut_asset(
            asset_id=uuid_to_gumnut_asset_id(sample_uuid)
        )
        mock_raw_response = Mock()
        mock_raw_response.status_code = 201
        mock_raw_response.parse = AsyncMock(return_value=mock_gumnut_asset)

        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=mock_raw_response
        )

        request = _make_mock_request()
        settings = _make_mock_settings()

        mock_gumnut_asset.asset_urls = None
        with patch(
            "routers.api.assets.emit_user_event",
            new_callable=AsyncMock,
            side_effect=SocketIOError("WebSocket error"),
        ) as mock_emit:
            result = await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

            assert isinstance(result, AssetMediaResponseDto)
            assert result.id == sample_uuid
            assert result.status == AssetMediaStatus.created
            await close_upload_announcer()
            assert mock_emit.await_count == 2

    @pytest.mark.anyio
    async def test_upload_succeeds_when_scheduling_the_announcement_fails(
        self, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            return_value=Mock(
                status_code=201, parse=AsyncMock(return_value=make_gumnut_asset())
            )
        )
        with patch(
            "routers.api.assets.get_upload_announcer", side_effect=RuntimeError
        ) as announcer:
            result = await upload_asset(
                request=_make_mock_request(),
                client=mock_client,
                current_user=mock_current_user,
                settings=_make_mock_settings(),
            )
        announcer.assert_called_once()
        assert isinstance(result, AssetMediaResponseDto)

    @pytest.mark.anyio
    async def test_upload_strategy_selection_buffered(self, mock_current_user):
        """Test that small content-length selects buffered strategy."""
        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            side_effect=Exception("test error")
        )

        # Content-Length 1024 < threshold 100MB → buffered
        request = _make_mock_request(content_length=1024)
        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        with (
            pytest.raises(HTTPException),
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
        ):
            await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        # Buffered path was used (form() was called)
        request.form.assert_called_once()

    @pytest.mark.anyio
    async def test_upload_strategy_selection_streaming(self, mock_current_user):
        """Test that large content-length selects streaming strategy."""
        request = Mock()
        request.headers = {
            "content-length": str(200 * 1024 * 1024),  # 200MB > threshold
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        # Streaming path calls request.stream(), not request.form()
        with patch(
            "routers.api.assets._upload_streaming", new_callable=AsyncMock
        ) as mock_streaming:
            mock_streaming.return_value = AssetMediaResponseDto(
                id=uuid4(), status=AssetMediaStatus.created
            )
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        mock_streaming.assert_called_once()

    @pytest.mark.anyio
    async def test_upload_strategy_threshold_boundary_uses_buffered(
        self, mock_current_user
    ):
        """Content-Length exactly at threshold uses buffered (strict > comparison)."""
        threshold = 100 * 1024 * 1024
        mock_client = Mock()
        mock_client.assets.with_raw_response.create = AsyncMock(
            side_effect=Exception("test error")
        )

        request = _make_mock_request(content_length=threshold)
        settings = _make_mock_settings(threshold=threshold)

        with (
            pytest.raises(HTTPException),
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
        ):
            await upload_asset(
                request=request,
                client=mock_client,
                current_user=mock_current_user,
                settings=settings,
            )

        # At boundary → buffered path (form() called)
        request.form.assert_called_once()

    @pytest.mark.anyio
    async def test_upload_strategy_missing_content_length_uses_buffered(
        self, mock_current_user
    ):
        """Missing Content-Length header falls through to buffered path."""
        request = _make_mock_request(content_length=1024)
        # Remove content-length header to simulate missing
        del request.headers["content-length"]
        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        with (
            patch(
                "routers.api.assets._limit_body", side_effect=lambda r, _limit: r
            ) as mock_limit,
            patch(
                "routers.api.assets._upload_buffered", new_callable=AsyncMock
            ) as mock_buffered,
        ):
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        # No usable length, so the buffered body gets the byte limit.
        mock_limit.assert_called_once()
        mock_buffered.assert_awaited_once()

    @pytest.mark.anyio
    async def test_upload_strategy_invalid_content_length_uses_buffered(
        self, mock_current_user
    ):
        """Non-numeric Content-Length falls through to buffered path."""
        request = _make_mock_request(content_length=1024)
        request.headers["content-length"] = "not-a-number"
        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        with (
            patch(
                "routers.api.assets._limit_body", side_effect=lambda r, _limit: r
            ) as mock_limit,
            patch(
                "routers.api.assets._upload_buffered", new_callable=AsyncMock
            ) as mock_buffered,
        ):
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        # No usable length, so the buffered body gets the byte limit.
        mock_limit.assert_called_once()
        mock_buffered.assert_awaited_once()

    @pytest.mark.anyio
    async def test_upload_strategy_threshold_zero_forces_streaming(
        self, mock_current_user
    ):
        """threshold=0 forces all uploads to streaming regardless of size."""
        request = Mock()
        request.headers = {
            "content-length": "1024",  # Small file
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()
        settings = _make_mock_settings(threshold=0)

        with patch(
            "routers.api.assets._upload_streaming", new_callable=AsyncMock
        ) as mock_streaming:
            mock_streaming.return_value = AssetMediaResponseDto(
                id=uuid4(), status=AssetMediaStatus.created
            )
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        mock_streaming.assert_called_once()

    @pytest.mark.anyio
    async def test_streaming_upload_duplicate_returns_real_id(
        self, sample_uuid, mock_current_user
    ):
        """Test that streaming path returns real asset ID for duplicates (HTTP 200)."""
        gumnut_id = uuid_to_gumnut_asset_id(sample_uuid)

        request = Mock()
        request.headers = {
            "content-length": str(300 * 1024 * 1024),
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        mock_pipeline_instance = Mock()
        mock_pipeline_instance.execute = AsyncMock(return_value={"id": gumnut_id})
        mock_pipeline_instance.last_status_code = 200

        with patch(
            "routers.api.assets.StreamingUploadPipeline",
            return_value=mock_pipeline_instance,
        ):
            result = await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, JSONResponse)
        assert result.status_code == 200
        assert json.loads(bytes(result.body)) == {
            "id": str(sample_uuid),
            "status": "duplicate",
        }

    @pytest.mark.anyio
    async def test_streaming_upload_duplicate_missing_id_raises(
        self, mock_current_user
    ):
        """Test that streaming duplicate with no asset ID raises 502."""
        request = Mock()
        request.headers = {
            "content-length": str(300 * 1024 * 1024),
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        mock_pipeline_instance = Mock()
        mock_pipeline_instance.execute = AsyncMock(return_value={})
        mock_pipeline_instance.last_status_code = 200

        with (
            patch(
                "routers.api.assets.StreamingUploadPipeline",
                return_value=mock_pipeline_instance,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        assert exc_info.value.status_code == 502

    @pytest.mark.anyio
    async def test_streaming_upload_missing_status_code_raises(self, mock_current_user):
        """Test that missing pipeline.last_status_code raises 502."""
        request = Mock()
        request.headers = {
            "content-length": str(300 * 1024 * 1024),
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        mock_pipeline_instance = Mock()
        mock_pipeline_instance.execute = AsyncMock(return_value={"id": "asset_123"})
        mock_pipeline_instance.last_status_code = None

        with (
            patch(
                "routers.api.assets.StreamingUploadPipeline",
                return_value=mock_pipeline_instance,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        assert exc_info.value.status_code == 502

    @pytest.mark.anyio
    async def test_streaming_upload_forwards_library_gone(self, mock_current_user):
        """The pipeline's own HTTP client bypasses the shared response hook, so
        a 404 naming the bound library is forwarded from the upload path."""
        request = Mock()
        request.headers = {
            "content-length": str(300 * 1024 * 1024),
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        mock_pipeline_instance = Mock()
        mock_pipeline_instance.execute = AsyncMock(
            side_effect=HTTPException(status_code=404, detail="Upload failed")
        )
        mock_pipeline_instance.last_status_code = 404
        mock_pipeline_instance.last_error_detail = "Library lib_x not found"

        with (
            patch(
                "routers.api.assets.StreamingUploadPipeline",
                return_value=mock_pipeline_instance,
            ),
            patch(
                "routers.api.assets.forget_bound_library_if_gone",
                new_callable=AsyncMock,
            ) as forget,
            pytest.raises(HTTPException) as exc_info,
        ):
            await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
                library_id="lib_x",
            )

        assert exc_info.value.status_code == 404
        forget.assert_awaited_once_with(404, "Library lib_x not found")

    @pytest.mark.anyio
    async def test_streaming_upload_client_disconnect(self, mock_current_user):
        """A client disconnect on the streaming path returns 499 rather than being
        mapped to a 500/502 by the pipeline's broad error handler."""
        from starlette.requests import ClientDisconnect

        request = Mock()
        request.headers = {
            "content-length": str(300 * 1024 * 1024),
            "content-type": "multipart/form-data; boundary=---abc123",
        }

        class _State:
            jwt_token = "test-jwt-token"

        request.state = _State()

        settings = _make_mock_settings(threshold=100 * 1024 * 1024)

        mock_pipeline_instance = Mock()
        mock_pipeline_instance.execute = AsyncMock(side_effect=ClientDisconnect())

        with patch(
            "routers.api.assets.StreamingUploadPipeline",
            return_value=mock_pipeline_instance,
        ):
            result = await upload_asset(
                request=request,
                client=Mock(),
                current_user=mock_current_user,
                settings=settings,
            )

        assert isinstance(result, JSONResponse)
        assert result.status_code == 499


class TestUpdateAssets:
    """Test the bulk asset-metadata edit endpoint.

    `PUT /api/assets` forwards a subset of `AssetBulkUpdateDto` to the
    Gumnut API `bulk_update_assets` call. In-scope fields: `description`,
    favorite/rating, paired `latitude` + `longitude`, and the capture time via one of three
    mutually exclusive datetime modes — absolute `dateTimeOriginal` (with
    optional `timeZone`), per-asset `dateTimeRelative` shift, or standalone
    `timeZone` reinterpret. The two per-asset modes read each asset's current
    `original_datetime` first (`client.assets.list(ids=...)`), then write a
    heterogeneous per-item change. Out-of-scope fields (`visibility`,
    `duplicateId`) are silently ignored. Conflicting
    datetime modes are rejected with 422.
    """

    @staticmethod
    def _assert_calls_homogeneous_change(
        mock_call: AsyncMock,
        expected_ids: list[UUID],
        expected_change: dict[str, Any],
    ) -> None:
        """Assert bulk_update_assets was called once with the expected updates."""
        mock_call.assert_awaited_once()
        call = mock_call.await_args
        assert call is not None
        updates = call.kwargs["updates"]
        assert [item["id"] for item in updates] == [
            uuid_to_gumnut_asset_id(uid) for uid in expected_ids
        ]
        for item in updates:
            assert item["change"] == expected_change

    @staticmethod
    def _change_by_id(mock_call: AsyncMock) -> dict[str, Any]:
        """Map gumnut id → change from a single bulk_update_assets call."""
        mock_call.assert_awaited_once()
        call = mock_call.await_args
        assert call is not None
        return {item["id"]: item["change"] for item in call.kwargs["updates"]}

    @staticmethod
    def _mock_read(assets_by_uuid: dict[UUID, datetime | None]) -> Mock:
        """Build a `client.assets.list` mock returning the given current
        `original_datetime` per asset.

        A `None` value models an asset whose metadata carries no capture time
        (skipped for the per-asset datetime rewrite). Returns a `Mock` whose
        `return_value` is a `MockSyncCursorPage` so a single call is replayed;
        callers wanting per-chunk pages set `side_effect` themselves.
        """
        from tests.conftest import MockSyncCursorPage

        page_assets = []
        for uid, dt in assets_by_uuid.items():
            asset = Mock()
            asset.id = uuid_to_gumnut_asset_id(uid)
            asset.metadata = Mock(original_datetime=dt)
            page_assets.append(asset)
        return Mock(return_value=MockSyncCursorPage(page_assets))

    @pytest.mark.anyio
    async def test_update_assets_description_round_trips(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4(), uuid4()]
        request = AssetBulkUpdateDto(ids=ids, description="hello")

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets, ids, {"description": "hello"}
        )

    @pytest.mark.anyio
    async def test_update_assets_description_null_clears(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {"ids": [str(uid) for uid in ids], "description": None}
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets, ids, {"description": None}
        )

    @pytest.mark.anyio
    async def test_update_assets_lat_lon_round_trips(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(ids=ids, latitude=37.7749, longitude=-122.4194)

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {"latitude": 37.7749, "longitude": -122.4194},
        )

    @pytest.mark.anyio
    async def test_update_assets_lat_lon_both_null_clears(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {
                "ids": [str(uid) for uid in ids],
                "latitude": None,
                "longitude": None,
            }
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {"latitude": None, "longitude": None},
        )

    @pytest.mark.anyio
    async def test_update_assets_only_latitude_is_422(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(ids=[uuid4()], latitude=37.7749)

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "payload_extras",
        [
            {"latitude": None, "longitude": 1.0},
            {"latitude": 1.0, "longitude": None},
        ],
    )
    async def test_update_assets_half_cleared_coords_is_422(self, payload_extras):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {"ids": [str(uid) for uid in ids], **payload_extras}
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_datetime_with_offset_round_trips(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(
            ids=ids, dateTimeOriginal="2024-06-15T14:30:00-07:00"
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {
                "original_datetime": datetime(
                    2024, 6, 15, 14, 30, 0, tzinfo=timezone(-timedelta(hours=7))
                )
            },
        )

    @pytest.mark.anyio
    async def test_update_assets_datetime_naive_round_trips(self):
        # Naive datetime (no offset, no Z). The backend accepts naive; the
        # adapter does not synthesise an offset.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(ids=ids, dateTimeOriginal="2024-06-15T14:30:00")

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {"original_datetime": datetime(2024, 6, 15, 14, 30, 0)},
        )

    @pytest.mark.anyio
    async def test_update_assets_datetime_null_clears(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {"ids": [str(uid) for uid in ids], "dateTimeOriginal": None}
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {"original_datetime": None},
        )

    @pytest.mark.anyio
    async def test_update_assets_invalid_datetime_is_422(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(ids=[uuid4()], dateTimeOriginal="not-a-datetime")

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_datetime_with_timezone_combines(self):
        # Web modal sends naive `dateTimeOriginal` + IANA `timeZone`; we
        # localize wall-clock to that zone before forwarding.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(
            ids=ids,
            dateTimeOriginal="2024-06-15T14:30:00",
            timeZone="America/Los_Angeles",
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {
                "original_datetime": datetime(
                    2024, 6, 15, 14, 30, 0, tzinfo=ZoneInfo("America/Los_Angeles")
                )
            },
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "tz_name",
        [
            "Mars/Olympus_Mons",  # ZoneInfoNotFoundError: valid-format but unknown
            "",  # ValueError: empty
            "/Etc/UTC",  # ValueError: absolute path
            "../etc/passwd",  # ValueError: non-normalized path
        ],
    )
    async def test_update_assets_invalid_timezone_is_422(self, tz_name: str):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(
            ids=[uuid4()],
            dateTimeOriginal="2024-06-15T14:30:00",
            timeZone=tz_name,
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_timezone_alone_reinterprets_per_asset(self):
        # Standalone `timeZone` re-anchors each asset's existing wall-clock in
        # the given zone: read current `original_datetime`, swap the tzinfo
        # (preserve the clock digits), write per-asset.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        a, b = uuid4(), uuid4()
        mock_client.assets.list = self._mock_read(
            {
                a: datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC),
                b: datetime(2020, 1, 2, 9, 0, 0, tzinfo=UTC),
            }
        )
        request = AssetBulkUpdateDto(ids=[a, b], timeZone="America/Los_Angeles")

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        la = ZoneInfo("America/Los_Angeles")
        by_id = self._change_by_id(mock_client.assets.bulk_update_assets)
        assert by_id[uuid_to_gumnut_asset_id(a)] == {
            "original_datetime": datetime(2024, 6, 15, 14, 30, 0, tzinfo=la)
        }
        assert by_id[uuid_to_gumnut_asset_id(b)] == {
            "original_datetime": datetime(2020, 1, 2, 9, 0, 0, tzinfo=la)
        }

    @pytest.mark.anyio
    async def test_update_assets_relative_datetime_shifts_per_asset(self):
        # `dateTimeRelative` shifts each asset's existing datetime by N
        # minutes (matching Immich): read current values, add the delta,
        # write per-asset.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        a, b = uuid4(), uuid4()
        base_a = datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)
        base_b = datetime(2020, 1, 2, 9, 0, 0)
        mock_client.assets.list = self._mock_read({a: base_a, b: base_b})
        request = AssetBulkUpdateDto(ids=[a, b], dateTimeRelative=3600)

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        by_id = self._change_by_id(mock_client.assets.bulk_update_assets)
        assert by_id[uuid_to_gumnut_asset_id(a)] == {
            "original_datetime": base_a + timedelta(minutes=3600)
        }
        assert by_id[uuid_to_gumnut_asset_id(b)] == {
            "original_datetime": base_b + timedelta(minutes=3600)
        }

    @pytest.mark.anyio
    async def test_update_assets_per_asset_skips_null_datetime(self):
        # An asset with no existing `original_datetime` (and one absent from
        # the read entirely) is skipped for the datetime rewrite; with no
        # other in-scope field it drops out of the write. The asset with a
        # base datetime is still updated.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        has_dt, no_dt, missing = uuid4(), uuid4(), uuid4()
        base = datetime(2024, 6, 15, 14, 30, 0)
        # `missing` is omitted from the read entirely; `no_dt` has null metadata dt.
        mock_client.assets.list = self._mock_read({has_dt: base, no_dt: None})
        request = AssetBulkUpdateDto(ids=[has_dt, no_dt, missing], dateTimeRelative=60)

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            [has_dt],
            {"original_datetime": base + timedelta(minutes=60)},
        )

    @pytest.mark.anyio
    async def test_update_assets_per_asset_keeps_homogeneous_fields_when_skipping(
        self,
    ):
        # When a per-asset datetime mode is mixed with a homogeneous field,
        # an asset skipped for the datetime rewrite still receives the
        # homogeneous field rather than dropping out.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        has_dt, no_dt = uuid4(), uuid4()
        base = datetime(2024, 6, 15, 14, 30, 0)
        mock_client.assets.list = self._mock_read({has_dt: base, no_dt: None})
        request = AssetBulkUpdateDto(
            ids=[has_dt, no_dt], dateTimeRelative=60, description="caption"
        )

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        by_id = self._change_by_id(mock_client.assets.bulk_update_assets)
        assert by_id[uuid_to_gumnut_asset_id(has_dt)] == {
            "description": "caption",
            "original_datetime": base + timedelta(minutes=60),
        }
        assert by_id[uuid_to_gumnut_asset_id(no_dt)] == {"description": "caption"}

    @pytest.mark.anyio
    async def test_update_assets_per_asset_reads_all_states_incl_trashed(self):
        # The per-asset read must use state="all" so a trashed (non-live) asset
        # is still rewritten, matching the homogeneous path which forwards every
        # id regardless of trash state. The default live-only filter would drop
        # trashed ids from the read and silently skip them.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        trashed = uuid4()
        base = datetime(2024, 6, 15, 14, 30, 0)
        mock_client.assets.list = self._mock_read({trashed: base})
        request = AssetBulkUpdateDto(ids=[trashed], dateTimeRelative=3600)

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        mock_client.assets.list.assert_called_once_with(
            state="all",
            ids=[uuid_to_gumnut_asset_id(trashed)],
            limit=1,
            # The rewrite reads only `metadata.original_datetime`.
            include=["metadata"],
        )
        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            [trashed],
            {"original_datetime": base + timedelta(minutes=3600)},
        )

    @pytest.mark.anyio
    async def test_update_assets_per_asset_zero_writable_chunk_skips_write(self):
        # A chunk where every asset is non-writable in a per-asset datetime mode
        # (no current `original_datetime`) and no homogeneous field is present
        # produces zero updates, so `bulk_update_assets` is never awaited — pins
        # the `if not updates: continue` branch.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        a, b = uuid4(), uuid4()
        mock_client.assets.list = self._mock_read({a: None, b: None})
        request = AssetBulkUpdateDto(ids=[a, b], dateTimeRelative=60)

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_relative_with_absolute_is_422(self):
        # The three datetime modes are mutually exclusive — relative + absolute
        # is ambiguous and rejected before any network call.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        mock_client.assets.list = AsyncMock()
        request = AssetBulkUpdateDto(
            ids=[uuid4()],
            dateTimeRelative=3600,
            dateTimeOriginal="2024-06-15T14:30:00",
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()
        mock_client.assets.list.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_relative_with_timezone_is_422(self):
        # relative + standalone timeZone is ambiguous and rejected.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        mock_client.assets.list = AsyncMock()
        request = AssetBulkUpdateDto(
            ids=[uuid4()], dateTimeRelative=3600, timeZone="America/Los_Angeles"
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.bulk_update_assets.assert_not_awaited()
        mock_client.assets.list.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_standalone_invalid_timezone_is_422(self):
        # A bad standalone-timeZone name 422s before any read, not after.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        mock_client.assets.list = AsyncMock()
        request = AssetBulkUpdateDto(ids=[uuid4()], timeZone="Mars/Olympus_Mons")

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        mock_client.assets.list.assert_not_awaited()
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_relative_datetime_null_is_ignored(self):
        # Explicit null for dateTimeRelative is "field not set", not a 422 —
        # some Immich client SDKs emit null for fields they don't intend to
        # change, and the rejection only triggers when non-null.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {
                "ids": [str(uid) for uid in ids],
                "dateTimeRelative": None,
                "description": "x",
            }
        )

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets, ids, {"description": "x"}
        )

    @pytest.mark.anyio
    async def test_update_assets_timezone_null_is_ignored(self):
        # Explicit null for timeZone (without dateTimeOriginal) is "field not
        # set", not the standalone-timeZone 422 — clients send null for
        # untouched fields and the adapter must not surface that as an error.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate(
            {
                "ids": [str(uid) for uid in ids],
                "timeZone": None,
                "description": "x",
            }
        )

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets, ids, {"description": "x"}
        )

    @pytest.mark.anyio
    async def test_update_assets_empty_ids_no_call(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(ids=[], description="hello")

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_no_in_scope_fields_no_call(self):
        # Only out-of-scope fields → adapter returns 204 without calling the
        # backend; client UIs don't show errors for unsupported edits.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(
            ids=[uuid4()],
            visibility=AssetVisibility.archive,
            duplicateId=str(uuid4()),
        )

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_assets_rating_wins_when_mixed(self):
        # Rating is the finer-grained signal, so it wins over isFavorite.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(
            ids=ids,
            description="caption",
            isFavorite=True,
            rating=4,
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {"description": "caption", "rating": 4},
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"isFavorite": True}, 5),
            ({"isFavorite": False}, 0),
            ({"rating": 3}, 3),
            ({"rating": 0}, 0),
            ({"rating": None}, 0),
            ({"isFavorite": True, "rating": None}, 0),
        ],
    )
    async def test_update_assets_maps_favorite_and_rating(self, payload, expected):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto.model_validate({"ids": [str(ids[0])], **payload})

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets, ids, {"rating": expected}
        )

    @pytest.mark.anyio
    async def test_update_assets_rejects_negative_rating(self):
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock()
        request = AssetBulkUpdateDto(ids=[uuid4()], rating=-1)

        with pytest.raises(HTTPException) as exc_info:
            await update_assets(request, client=mock_client)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == "rating must be between 0 and 5"
        mock_client.assets.bulk_update_assets.assert_not_awaited()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "total, expected_chunks",
        [
            # Exact-boundary cases per docs/references/pagination-bulk-and-concurrency.md to
            # catch off-by-one regressions a hand-rolled `if len > N` split
            # would introduce. The third case verifies
            # the "second chunk is a single element" edge.
            (GUMNUT_API_MAX_BULK_IDS, [GUMNUT_API_MAX_BULK_IDS]),
            (
                GUMNUT_API_MAX_BULK_IDS + 1,
                [GUMNUT_API_MAX_BULK_IDS, 1],
            ),
            (
                GUMNUT_API_MAX_BULK_IDS * 2 + 5,
                [GUMNUT_API_MAX_BULK_IDS, GUMNUT_API_MAX_BULK_IDS, 5],
            ),
        ],
    )
    async def test_update_assets_chunks_when_over_cap(
        self, total: int, expected_chunks: list[int]
    ):
        """Request larger than the per-call cap is split into chunks."""
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)

        ids = [uuid4() for _ in range(total)]
        request = AssetBulkUpdateDto(ids=ids, description="caption")

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        chunk_sizes = [
            len(call.kwargs["updates"])
            for call in mock_client.assets.bulk_update_assets.await_args_list
        ]
        assert chunk_sizes == expected_chunks
        # Ids land in the chunks in input order; homogeneous change replicates per item.
        flat_ids = [
            item["id"]
            for call in mock_client.assets.bulk_update_assets.await_args_list
            for item in call.kwargs["updates"]
        ]
        assert flat_ids == [uuid_to_gumnut_asset_id(uid) for uid in ids]
        for call in mock_client.assets.bulk_update_assets.await_args_list:
            for item in call.kwargs["updates"]:
                assert item["change"] == {"description": "caption"}

    @pytest.mark.anyio
    async def test_update_assets_per_asset_chunks_read_and_write(self):
        """Per-asset datetime mode reads and writes once per chunk.

        The bulk GET (`assets.list`) is chunked alongside the bulk PATCH, so a
        limit-plus-one relative shift is two reads + two writes — not a
        per-asset GET fan-out — with ids preserved in input order across chunks.
        """
        from tests.conftest import MockSyncCursorPage

        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)

        ids = [uuid4() for _ in range(GUMNUT_API_MAX_BULK_IDS + 1)]
        base = datetime(2024, 6, 15, 14, 30, 0)

        def _page_for(*_args, **kwargs):
            assets = []
            for gid in kwargs["ids"]:
                asset = Mock()
                asset.id = gid
                asset.metadata = Mock(original_datetime=base)
                assets.append(asset)
            return MockSyncCursorPage(assets)

        mock_client.assets.list = Mock(side_effect=_page_for)
        request = AssetBulkUpdateDto(ids=ids, dateTimeRelative=60)

        result = await update_assets(request, client=mock_client)

        assert result.status_code == 204
        read_sizes = [
            len(call.kwargs["ids"]) for call in mock_client.assets.list.call_args_list
        ]
        assert read_sizes == [GUMNUT_API_MAX_BULK_IDS, 1]
        write_sizes = [
            len(call.kwargs["updates"])
            for call in mock_client.assets.bulk_update_assets.await_args_list
        ]
        assert write_sizes == [GUMNUT_API_MAX_BULK_IDS, 1]
        flat_ids = [
            item["id"]
            for call in mock_client.assets.bulk_update_assets.await_args_list
            for item in call.kwargs["updates"]
        ]
        assert flat_ids == [uuid_to_gumnut_asset_id(uid) for uid in ids]
        for call in mock_client.assets.bulk_update_assets.await_args_list:
            for item in call.kwargs["updates"]:
                assert item["change"] == {
                    "original_datetime": base + timedelta(minutes=60)
                }

    @pytest.mark.anyio
    async def test_update_assets_aware_datetime_with_timezone_re_anchors(self):
        # Pins the docstring claim that aware inputs are re-anchored:
        # wall-clock digits preserved, tz replaced. Without this, a future
        # switch to astimezone would silently convert the moment in time
        # instead.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(
            ids=ids,
            dateTimeOriginal="2024-06-15T14:30:00-07:00",
            timeZone="America/New_York",
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {
                "original_datetime": datetime(
                    2024, 6, 15, 14, 30, 0, tzinfo=ZoneInfo("America/New_York")
                )
            },
        )

    @pytest.mark.anyio
    async def test_update_assets_combined_in_scope_fields(self):
        # All in-scope fields in one request — guards against a future
        # refactor of `_build_bulk_metadata_change` that handles each field
        # in isolation but breaks when they're composed.
        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(return_value=None)
        ids = [uuid4()]
        request = AssetBulkUpdateDto(
            ids=ids,
            description="caption",
            latitude=37.7749,
            longitude=-122.4194,
            dateTimeOriginal="2024-06-15T14:30:00",
            timeZone="America/Los_Angeles",
        )

        await update_assets(request, client=mock_client)

        self._assert_calls_homogeneous_change(
            mock_client.assets.bulk_update_assets,
            ids,
            {
                "description": "caption",
                "latitude": 37.7749,
                "longitude": -122.4194,
                "original_datetime": datetime(
                    2024, 6, 15, 14, 30, 0, tzinfo=ZoneInfo("America/Los_Angeles")
                ),
            },
        )

    @pytest.mark.anyio
    async def test_update_assets_propagates_sdk_error(self):
        """SDK errors on bulk-update bubble to the global GumnutError handler.

        Pins the no-swallow contract: a future refactor that wraps the SDK
        call in try/except (e.g. to skip a failing chunk mid-batch) must
        break this test.
        """
        from gumnut import APIStatusError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.bulk_update_assets = AsyncMock(
            side_effect=make_sdk_status_error(500, "boom")
        )

        request = AssetBulkUpdateDto(ids=[uuid4()], description="caption")

        with pytest.raises(APIStatusError):
            await update_assets(request, client=mock_client)

    @pytest.mark.anyio
    async def test_update_assets_multi_chunk_failure_leaves_prior_chunks_committed(
        self,
    ):
        """Pin the no-rollback contract for cross-chunk failures.

        The handler docstring (and `docs/references/pagination-bulk-and-concurrency.md`) call
        out that SDK atomicity holds per call but not across chunks: chunk N
        (N≥2) raising leaves chunks 1..N-1 already committed and the error
        propagates as one 5xx. A future refactor that wraps the per-chunk
        await in try/except (skip-on-failure) or switches to `asyncio.gather`
        with `return_exceptions` would change failure semantics and must break
        this test.
        """
        from gumnut import APIStatusError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        # Chunk 1 succeeds, chunk 2 raises — exercises the partial-commit shape.
        mock_client.assets.bulk_update_assets = AsyncMock(
            side_effect=[None, make_sdk_status_error(500, "boom")]
        )

        ids = [uuid4() for _ in range(GUMNUT_API_MAX_BULK_IDS + 1)]
        request = AssetBulkUpdateDto(ids=ids, description="caption")

        with pytest.raises(APIStatusError):
            await update_assets(request, client=mock_client)

        # Awaited exactly twice: chunk 1 (committed) + chunk 2 (raised).
        # No rollback attempt — the handler does not re-call chunk 1 to undo.
        assert mock_client.assets.bulk_update_assets.await_count == 2


class TestUpdateAsset:
    """Test the single-asset metadata edit endpoint.

    `PUT /api/assets/{id}` forwards a subset of `UpdateAssetDto` to the Gumnut
    API `update_asset` PATCH: `description`, favorite/rating, paired `latitude`
    + `longitude`, and `dateTimeOriginal`. Out-of-scope fields (`visibility`,
    `livePhotoVideoId`) are silently ignored — the request
    succeeds, the adapter just doesn't act on parts the Gumnut API doesn't
    model. An empty payload returns the asset unchanged without an SDK call.
    """

    @pytest.mark.anyio
    async def test_update_asset_description_round_trips(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(description="hello")

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), description="hello"
        )
        assert result.id == sample_uuid

    @pytest.mark.anyio
    async def test_update_asset_description_null_clears(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto.model_validate({"description": None})

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), description=None
        )

    @pytest.mark.anyio
    async def test_update_asset_empty_description_lets_backend_reject(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        # Empty string is forwarded; the backend rejects it with 422 via the
        # global GumnutError handler. The adapter doesn't pre-validate length.
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(description="")

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), description=""
        )

    @pytest.mark.anyio
    async def test_update_asset_lat_lon_round_trips(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(latitude=37.7749, longitude=-122.4194)

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            latitude=37.7749,
            longitude=-122.4194,
        )

    @pytest.mark.anyio
    async def test_update_asset_lat_lon_both_null_clears(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto.model_validate({"latitude": None, "longitude": None})

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            latitude=None,
            longitude=None,
        )

    @pytest.mark.anyio
    async def test_update_asset_only_latitude_is_422(
        self, sample_uuid, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()

        request = UpdateAssetDto(latitude=37.7749)

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(HTTPException) as exc_info,
        ):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        assert exc_info.value.status_code == 422
        mock_client.assets.update_asset.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_only_longitude_is_422(
        self, sample_uuid, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()

        request = UpdateAssetDto(longitude=-122.4194)

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(HTTPException) as exc_info,
        ):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        assert exc_info.value.status_code == 422
        mock_client.assets.update_asset.assert_not_awaited()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "payload",
        [
            {"latitude": None, "longitude": 1.0},
            {"latitude": 1.0, "longitude": None},
        ],
    )
    async def test_update_asset_half_cleared_coords_is_422(
        self, sample_uuid, mock_current_user, payload
    ):
        # XOR-style check is symmetric in latitude/longitude — cover both
        # directions so a typo that broke one side wouldn't pass.
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()

        request = UpdateAssetDto.model_validate(payload)

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(HTTPException) as exc_info,
        ):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        assert exc_info.value.status_code == 422
        mock_client.assets.update_asset.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_datetime_with_offset_round_trips(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(dateTimeOriginal="2024-06-15T14:30:00-07:00")

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            original_datetime=datetime(
                2024, 6, 15, 14, 30, 0, tzinfo=timezone(-timedelta(hours=7))
            ),
        )

    @pytest.mark.anyio
    async def test_update_asset_datetime_naive_round_trips(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        # Naive datetime (no offset, no Z). The backend accepts naive; the
        # adapter does not synthesise an offset.
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(dateTimeOriginal="2024-06-15T14:30:00")

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            original_datetime=datetime(2024, 6, 15, 14, 30, 0),
        )

    @pytest.mark.anyio
    async def test_update_asset_datetime_z_suffix_round_trips(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(dateTimeOriginal="2024-06-15T14:30:00Z")

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            original_datetime=datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC),
        )

    @pytest.mark.anyio
    async def test_update_asset_datetime_null_clears(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto.model_validate({"dateTimeOriginal": None})

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), original_datetime=None
        )

    @pytest.mark.anyio
    async def test_update_asset_invalid_datetime_is_422(
        self, sample_uuid, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()

        request = UpdateAssetDto(dateTimeOriginal="not-a-datetime")

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(HTTPException) as exc_info,
        ):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        assert exc_info.value.status_code == 422
        mock_client.assets.update_asset.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_empty_payload_no_sdk_call(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        # Empty DTO + retrieve path: asset is returned without GET-only stack
        # enrichment, no PATCH is sent, and no websocket fires.
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        sample_gumnut_asset.stack_id = "asset_stack_example"
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()
        mock_client.assets.retrieve = AsyncMock(return_value=sample_gumnut_asset)
        mock_client.stacks.retrieve_stack = AsyncMock()

        request = UpdateAssetDto()

        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            result = await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_not_awaited()
        mock_client.assets.retrieve.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid),
            include=["metadata", "people", "file_data"],
        )
        mock_emit.assert_not_awaited()
        assert result.id == sample_uuid
        assert result.stack is None
        mock_client.stacks.retrieve_stack.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_out_of_scope_fields_no_sdk_call(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        # Out-of-scope fields (visibility/livePhotoVideoId)
        # by themselves don't trigger a PATCH — the request still succeeds
        # via the retrieve path so client UIs don't show errors.
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()
        mock_client.assets.retrieve = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(
            visibility=AssetVisibility.archive,
            livePhotoVideoId=uuid4(),
        )

        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_not_awaited()
        mock_emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_rating_wins_when_mixed(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        # Rating is the finer-grained signal, so it wins over isFavorite.
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(
            description="caption",
            isFavorite=True,
            rating=4,
        )

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), description="caption", rating=4
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"isFavorite": True}, 5),
            ({"isFavorite": False}, 0),
            ({"rating": 3}, 3),
            ({"rating": 0}, 0),
            ({"rating": None}, 0),
            ({"isFavorite": True, "rating": None}, 0),
        ],
    )
    async def test_update_asset_maps_favorite_and_rating(
        self,
        sample_uuid,
        sample_gumnut_asset,
        mock_current_user,
        payload,
        expected,
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)
        request = UpdateAssetDto.model_validate(payload)

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        mock_client.assets.update_asset.assert_awaited_once_with(
            uuid_to_gumnut_asset_id(sample_uuid), rating=expected
        )

    @pytest.mark.anyio
    async def test_update_asset_rejects_negative_rating(
        self, sample_uuid, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock()
        request = UpdateAssetDto(rating=-1)

        with pytest.raises(HTTPException) as exc_info:
            await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == "rating must be between 0 and 5"
        mock_client.assets.update_asset.assert_not_awaited()

    @pytest.mark.anyio
    async def test_update_asset_emits_websocket_event(
        self, sample_uuid, sample_gumnut_asset, mock_current_user
    ):
        sample_gumnut_asset.id = uuid_to_gumnut_asset_id(sample_uuid)
        mock_client = Mock()
        mock_client.assets.update_asset = AsyncMock(return_value=sample_gumnut_asset)

        request = UpdateAssetDto(description="new caption")

        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            result = await update_asset(
                sample_uuid,
                request,
                client=mock_client,
                current_user=mock_current_user,
            )

        # Payload is the converted AssetResponseDto, not a bare ID string —
        # matches upstream Immich + the web client signature.
        mock_emit.assert_awaited_once_with(
            WebSocketEvent.ASSET_UPDATE, mock_current_user.id, result
        )


class TestDeleteAssets:
    """Test the delete_assets endpoint.

    The handler branches on ``force``: ``True`` → bulk hard-delete via
    ``client.assets.delete_list(ids=...)`` with one ``on_asset_delete`` per id.
    ``False``/absent → bulk soft-delete via ``client.assets.trash(ids=...)``
    with one batched ``on_asset_trash`` per chunk.
    """

    @pytest.mark.anyio
    @pytest.mark.parametrize("force", [True, False])
    async def test_deleted_asset_is_not_announced_afterward(self, force):
        """A late upload event would put it back in the web timeline."""
        asset_id = uuid4()
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)
        mock_client.assets.delete_list = AsyncMock(return_value=None)
        announce = AsyncMock()
        with (
            patch("services.upload_announcer.probe_cdn_image", return_value=404),
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
        ):
            get_upload_announcer().announce_when_ready(
                uuid_to_gumnut_asset_id(asset_id), "https://cdn.example.com/t", announce
            )
            await delete_assets(
                AssetBulkDeleteDto(ids=[asset_id], force=force),
                client=mock_client,
                current_user_id=uuid4(),
            )
            await close_upload_announcer()
        announce.assert_not_called()

    @pytest.mark.anyio
    async def test_delete_assets_force_false_calls_trash_endpoint(self):
        """force=False routes to the bulk trash method with the full id list."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)

        asset_ids = [uuid4(), uuid4()]
        request = AssetBulkDeleteDto(ids=asset_ids, force=False)
        current_user_id = uuid4()

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204
        mock_client.assets.trash.assert_awaited_once()
        call = mock_client.assets.trash.await_args_list[0]
        assert set(call.kwargs["ids"]) == {
            uuid_to_gumnut_asset_id(uid) for uid in asset_ids
        }

    @pytest.mark.anyio
    async def test_delete_assets_force_absent_treated_as_soft_delete(self):
        """force omitted (Immich's native default) routes to trash, not hard-delete."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)
        mock_client.assets.delete_list = AsyncMock(return_value=None)

        asset_ids = [uuid4()]
        request = AssetBulkDeleteDto(ids=asset_ids)
        current_user_id = uuid4()

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204
        mock_client.assets.trash.assert_awaited_once()
        mock_client.assets.delete_list.assert_not_awaited()

    @pytest.mark.anyio
    async def test_delete_assets_force_true_calls_bulk_delete_endpoint(self):
        """force=True routes to the bulk permanent-delete method."""
        mock_client = Mock()
        mock_client.assets.delete_list = AsyncMock(return_value=None)

        asset_ids = [uuid4(), uuid4()]
        request = AssetBulkDeleteDto(ids=asset_ids, force=True)
        current_user_id = uuid4()

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204
        mock_client.assets.delete_list.assert_awaited_once()
        call = mock_client.assets.delete_list.await_args_list[0]
        assert set(call.kwargs["ids"]) == {
            uuid_to_gumnut_asset_id(uid) for uid in asset_ids
        }

    @pytest.mark.anyio
    async def test_delete_assets_force_false_emits_single_batched_trash_event(self):
        """A single bulk soft-delete fires one on_asset_trash with the full id array."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)

        asset_ids = [uuid4(), uuid4(), uuid4()]
        request = AssetBulkDeleteDto(ids=asset_ids, force=False)
        current_user_id = uuid4()

        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert mock_emit.await_count == 1
        event, user_id, payload = mock_emit.await_args_list[0].args
        assert event == WebSocketEvent.ASSET_TRASH
        assert user_id == str(current_user_id)
        assert payload == [str(uid) for uid in asset_ids]

    @pytest.mark.anyio
    async def test_delete_assets_force_true_emits_one_delete_event_per_id(self):
        """A bulk hard-delete fires one on_asset_delete per id (single-id wire shape)."""
        mock_client = Mock()
        mock_client.assets.delete_list = AsyncMock(return_value=None)

        asset_ids = [uuid4(), uuid4(), uuid4()]
        request = AssetBulkDeleteDto(ids=asset_ids, force=True)
        current_user_id = uuid4()

        # `_bulk_permanent_delete` calls `emit_user_event_per_id`, which fans
        # out `emit_user_event` once per id. Patch at the websockets module
        # so the per-id call count is observable.
        with patch(
            "services.websockets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert mock_emit.await_count == 3
        for i, call in enumerate(mock_emit.await_args_list):
            event, user_id, payload = call.args
            assert event == WebSocketEvent.ASSET_DELETE
            assert user_id == str(current_user_id)
            assert payload == str(asset_ids[i])

    @pytest.mark.anyio
    async def test_delete_assets_chunks_when_over_cap(self):
        """Request larger than the per-call cap is split into chunks."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)

        asset_ids = [uuid4() for _ in range(GUMNUT_API_MAX_BULK_IDS + 50)]
        request = AssetBulkDeleteDto(ids=asset_ids, force=False)
        current_user_id = uuid4()

        with patch(
            "routers.api.assets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204
        assert mock_client.assets.trash.await_count == 2
        chunk_sizes = [
            len(call.kwargs["ids"]) for call in mock_client.assets.trash.await_args_list
        ]
        assert chunk_sizes == [GUMNUT_API_MAX_BULK_IDS, 50]
        # One batched on_asset_trash per chunk.
        assert mock_emit.await_count == 2

    @pytest.mark.anyio
    async def test_delete_assets_force_true_chunks_and_emits_per_id(self):
        """force=True over the cap chunks the permanent-delete call, one event per id."""
        mock_client = Mock()
        mock_client.assets.delete_list = AsyncMock(return_value=None)

        asset_ids = [uuid4() for _ in range(GUMNUT_API_MAX_BULK_IDS + 50)]
        request = AssetBulkDeleteDto(ids=asset_ids, force=True)
        current_user_id = uuid4()

        # `_bulk_permanent_delete` calls `emit_user_event_per_id`, which fans
        # out `emit_user_event` once per id. Patch at the websockets module
        # so the per-id call count is observable.
        with patch(
            "services.websockets.emit_user_event", new_callable=AsyncMock
        ) as mock_emit:
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204
        assert mock_client.assets.delete_list.await_count == 2
        chunk_sizes = [
            len(call.kwargs["ids"])
            for call in mock_client.assets.delete_list.await_args_list
        ]
        assert chunk_sizes == [GUMNUT_API_MAX_BULK_IDS, 50]
        assert mock_emit.await_count == len(asset_ids)

    @pytest.mark.anyio
    async def test_delete_assets_websocket_error_does_not_fail_deletion(self):
        """WebSocket emission errors must not fail the deletion."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)

        request = AssetBulkDeleteDto(ids=[uuid4()], force=False)
        current_user_id = uuid4()

        # Patch the underlying emit so the SocketIOError originates *inside*
        # emit_user_event (which now swallows it centrally).
        with patch(
            "services.websockets._emit_event",
            new_callable=AsyncMock,
            side_effect=SocketIOError("WebSocket error"),
        ):
            result = await delete_assets(
                request, client=mock_client, current_user_id=current_user_id
            )

        assert result.status_code == 204

    @pytest.mark.anyio
    async def test_delete_assets_empty_id_list_is_noop(self):
        """An empty ids list returns 204 without calling the backend."""
        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(return_value=None)
        mock_client.assets.delete_list = AsyncMock(return_value=None)

        request = AssetBulkDeleteDto(ids=[], force=False)

        with patch("routers.api.assets.emit_user_event", new_callable=AsyncMock):
            result = await delete_assets(
                request, client=mock_client, current_user_id=uuid4()
            )

        assert result.status_code == 204
        mock_client.assets.trash.assert_not_awaited()
        mock_client.assets.delete_list.assert_not_awaited()

    @pytest.mark.anyio
    async def test_delete_assets_force_false_propagates_sdk_error(self):
        """SDK errors on bulk-trash bubble to the global GumnutError handler.

        Pins the no-swallow contract: a future refactor that wraps the bulk
        trash call in try/except (e.g. to ignore per-id 404s the way the legacy
        per-id loop did) must break this test.
        """
        from gumnut import APIStatusError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.trash = AsyncMock(
            side_effect=make_sdk_status_error(500, "boom")
        )

        request = AssetBulkDeleteDto(ids=[uuid4()], force=False)

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(APIStatusError),
        ):
            await delete_assets(request, client=mock_client, current_user_id=uuid4())

    @pytest.mark.anyio
    async def test_delete_assets_force_true_propagates_sdk_error(self):
        """SDK errors on bulk hard-delete bubble to the global GumnutError handler."""
        from gumnut import APIStatusError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.delete_list = AsyncMock(
            side_effect=make_sdk_status_error(500, "boom")
        )

        request = AssetBulkDeleteDto(ids=[uuid4()], force=True)

        with (
            patch("routers.api.assets.emit_user_event", new_callable=AsyncMock),
            pytest.raises(APIStatusError),
        ):
            await delete_assets(request, client=mock_client, current_user_id=uuid4())


class TestGetAssetStatistics:
    """Test the get_asset_statistics endpoint."""

    @pytest.mark.anyio
    async def test_get_asset_statistics_success(
        self, multiple_gumnut_assets, mock_sync_cursor_page
    ):
        """Test successful retrieval of asset statistics."""
        # Setup - create mock client
        mock_client = Mock()

        # Modify assets to have different mime types
        assets = multiple_gumnut_assets
        assets[0].mime_type = "image/jpeg"
        assets[1].mime_type = "video/mp4"
        assets[2].mime_type = "image/png"

        mock_client.assets.list.return_value = mock_sync_cursor_page(assets)

        # Execute
        result = await get_asset_statistics(client=mock_client)

        # Assert
        assert result.total == 3
        assert result.images == 2  # Two image assets
        assert result.videos == 1  # One video asset
        mock_client.assets.list.assert_called_once()

    @pytest.mark.anyio
    async def test_get_asset_statistics_empty(self, mock_sync_cursor_page):
        """Test asset statistics with no assets."""
        # Setup - create mock client
        mock_client = Mock()
        mock_client.assets.list.return_value = mock_sync_cursor_page([])

        # Execute
        result = await get_asset_statistics(client=mock_client)

        # Assert
        assert result.total == 0
        assert result.images == 0
        assert result.videos == 0

    @pytest.mark.anyio
    async def test_get_asset_statistics_propagates_sdk_error(self):
        """SDK errors bubble up to the global GumnutError handler."""
        from gumnut import APIStatusError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.list.side_effect = make_sdk_status_error(500, "boom")

        with pytest.raises(APIStatusError):
            await get_asset_statistics(client=mock_client)

    @pytest.mark.anyio
    async def test_get_asset_statistics_is_trashed_passes_state(
        self, multiple_gumnut_assets, mock_sync_cursor_page
    ):
        """isTrashed=True routes to assets.list(state='trashed')."""
        mock_client = Mock()

        assets = multiple_gumnut_assets
        assets[0].mime_type = "image/jpeg"
        assets[1].mime_type = "video/mp4"
        assets[2].mime_type = "image/png"

        mock_client.assets.list.return_value = mock_sync_cursor_page(assets)

        result = await get_asset_statistics(isTrashed=True, client=mock_client)

        assert result.total == 3
        assert result.images == 2
        assert result.videos == 1
        mock_client.assets.list.assert_called_once_with(
            state="trashed", limit=GUMNUT_API_MAX_PAGE_SIZE
        )

    @pytest.mark.anyio
    async def test_get_asset_statistics_is_trashed_false_omits_state(
        self, multiple_gumnut_assets, mock_sync_cursor_page
    ):
        """isTrashed=False (or absent) calls assets.list() with no state — backend default (live) applies."""
        mock_client = Mock()
        mock_client.assets.list.return_value = mock_sync_cursor_page(
            multiple_gumnut_assets
        )

        await get_asset_statistics(isTrashed=False, client=mock_client)

        mock_client.assets.list.assert_called_once_with(limit=GUMNUT_API_MAX_PAGE_SIZE)

    @pytest.mark.anyio
    async def test_get_asset_statistics_favorite_forwards_rating_filter(
        self, multiple_gumnut_assets, mock_sync_cursor_page
    ):
        mock_client = Mock()
        mock_client.assets.list.return_value = mock_sync_cursor_page(
            multiple_gumnut_assets
        )

        await get_asset_statistics(isFavorite=True, isTrashed=False, client=mock_client)

        mock_client.assets.list.assert_called_once_with(
            limit=GUMNUT_API_MAX_PAGE_SIZE,
            extra_query={"ratings": "5"},
        )

    @pytest.mark.anyio
    async def test_get_asset_statistics_false_favorite_filters_non_favorites(
        self, multiple_gumnut_assets, mock_sync_cursor_page
    ):
        mock_client = Mock()
        mock_client.assets.list.return_value = mock_sync_cursor_page(
            multiple_gumnut_assets
        )

        await get_asset_statistics(
            isFavorite=False, isTrashed=False, client=mock_client
        )

        mock_client.assets.list.assert_called_once_with(
            limit=GUMNUT_API_MAX_PAGE_SIZE,
            extra_query={"ratings": "0,1,2,3,4"},
        )


class TestRunAssetJobs:
    """Test the run_asset_jobs endpoint."""

    @pytest.mark.anyio
    async def test_run_asset_jobs_success(self):
        """Test successful asset jobs run (stub implementation)."""
        # Setup
        request = AssetJobsDto(
            assetIds=[uuid4()], name=AssetJobName.regenerate_thumbnail
        )

        # Execute
        result = await run_asset_jobs(request)

        # Assert
        assert result.status_code == 204


class TestGetAssetInfo:
    """Test the get_asset_info endpoint."""

    @pytest.mark.anyio
    async def test_get_asset_info_success(
        self, sample_gumnut_asset, sample_uuid, mock_current_user
    ):
        """Test successful retrieval of asset info."""
        # Setup - create mock client
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(return_value=sample_gumnut_asset)

        # Execute
        result = await get_asset_info(
            sample_uuid, client=mock_client, current_user=mock_current_user
        )

        # Assert
        # Result should be a real AssetResponseDto from conversion
        assert hasattr(result, "id")
        # Immich v3 dropped these from AssetResponseDto.
        assert not hasattr(result, "deviceAssetId")
        assert not hasattr(result, "deviceId")
        assert not hasattr(result, "unassignedFaces")
        mock_client.assets.retrieve.assert_called_once()

    @pytest.mark.anyio
    async def test_get_asset_info_not_found_propagates(
        self, sample_uuid, mock_current_user
    ):
        """A NotFoundError on retrieve bubbles up to the global handler."""
        from gumnut import NotFoundError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            side_effect=make_sdk_status_error(404, "Not found", cls=NotFoundError)
        )

        with pytest.raises(NotFoundError):
            await get_asset_info(
                sample_uuid, client=mock_client, current_user=mock_current_user
            )

    @pytest.mark.anyio
    async def test_get_asset_info_carries_stack_summary(
        self, sample_uuid, mock_current_user
    ):
        stack, members = make_gumnut_stack_with_members(count=3, primary_asset_id=None)
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(return_value=members[0])
        mock_client.stacks.retrieve_stack = AsyncMock(return_value=stack)
        mock_client.assets.list = Mock(return_value=MockSyncCursorPage(members))

        result = await get_asset_info(
            sample_uuid, client=mock_client, current_user=mock_current_user
        )

        assert result.stack is not None
        assert result.stack.id == safe_uuid_from_stack_id(stack.id)
        assert result.stack.primaryAssetId == safe_uuid_from_asset_id(members[0].id)
        assert result.stack.assetCount == 3

    @pytest.mark.anyio
    async def test_get_asset_info_loose_asset_has_no_stack(
        self, sample_gumnut_asset, sample_uuid, mock_current_user
    ):
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(return_value=sample_gumnut_asset)
        mock_client.stacks.retrieve_stack = AsyncMock()

        result = await get_asset_info(
            sample_uuid, client=mock_client, current_user=mock_current_user
        )

        assert result.stack is None
        mock_client.stacks.retrieve_stack.assert_not_called()

    @pytest.mark.anyio
    async def test_get_asset_info_survives_a_failed_stack_read(
        self, sample_uuid, mock_current_user
    ):
        from gumnut import NotFoundError

        _, members = make_gumnut_stack_with_members(count=2)
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(return_value=members[0])
        mock_client.stacks.retrieve_stack = AsyncMock(
            side_effect=make_sdk_status_error(404, "Stack not found", cls=NotFoundError)
        )

        result = await get_asset_info(
            sample_uuid, client=mock_client, current_user=mock_current_user
        )

        assert result.stack is None
        assert result.id == safe_uuid_from_asset_id(members[0].id)

    @pytest.mark.anyio
    async def test_get_asset_info_omits_a_stack_with_no_members_in_the_bound_library(
        self, sample_uuid, mock_current_user
    ):
        # An asset that moved to another library can join a stack there; the
        # library-scoped member list then returns nothing for that stack.
        stack, members = make_gumnut_stack_with_members(count=2)
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(return_value=members[0])
        mock_client.stacks.retrieve_stack = AsyncMock(return_value=stack)
        mock_client.assets.list = Mock(return_value=MockSyncCursorPage([]))

        result = await get_asset_info(
            sample_uuid, client=mock_client, current_user=mock_current_user
        )

        assert result.stack is None
        assert result.id == safe_uuid_from_asset_id(members[0].id)


def _make_mock_asset_with_urls(
    variant_map: dict[str, dict[str, str]],
    mime_type: str = "image/jpeg",
    width: int | None = None,
    height: int | None = None,
):
    """Create a mock asset with asset_urls (Mock objects with .url/.mimetype attrs).

    `width`/`height` default to None so the aspect-ratio variant upgrade
    (`_upgrade_variant_for_aspect`) falls back to the requested variant — set
    them explicitly to exercise the wide-landscape upgrade path.
    """
    asset = Mock()
    asset.mime_type = mime_type
    asset.width = width
    asset.height = height
    mock_urls = {}
    for key, val in variant_map.items():
        variant = Mock()
        variant.url = val["url"]
        variant.mimetype = val["mimetype"]
        mock_urls[key] = variant
    asset.asset_urls = mock_urls
    return asset


class TestViewAsset:
    """Test the view_asset endpoint."""

    @pytest.mark.anyio
    async def test_view_asset_success(self, sample_uuid):
        """Test successful asset thumbnail view via CDN."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail": {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    }
                }
            )
        )
        mock_streaming_response = Mock()

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = mock_streaming_response
            result = await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        assert result is mock_streaming_response
        mock_client.assets.retrieve.assert_called_once()
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/thumb.webp",
            "image/webp",
        )

    @pytest.mark.anyio
    async def test_view_asset_retrieve_requests_variants(self, sample_uuid):
        """The serving retrieve() opts into the non-thumbnail asset_urls rungs.

        Without include=["variants"], an API default that trims asset_urls to
        the thumbnail rung would leave small/preview/fullsize/original absent
        and every non-thumbnail size served here would 404 (including some
        thumbnail requests, via the wide-landscape aspect upgrade to 'small').
        """
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail": {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    }
                }
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        await_args = mock_client.assets.retrieve.await_args
        assert await_args is not None
        assert await_args.kwargs["include"] == ["variants"]

    @pytest.mark.anyio
    async def test_view_asset_fullsize_maps_to_fullsize_variant(self, sample_uuid):
        """Test that ?size=fullsize maps to the 'fullsize' asset_urls variant."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "fullsize": {
                        "url": "https://cdn.example.com/full.webp",
                        "mimetype": "image/webp",
                    }
                }
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.fullsize,
                edited=True,
                client=mock_client,
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/full.webp",
            "image/webp",
        )

    @pytest.mark.anyio
    async def test_view_asset_not_found_propagates(self, sample_uuid):
        """A NotFoundError on retrieve bubbles up to the global handler."""
        from gumnut import NotFoundError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            side_effect=make_sdk_status_error(404, "Not found", cls=NotFoundError)
        )

        with pytest.raises(NotFoundError):
            await view_asset(sample_uuid, edited=True, client=mock_client)

    @pytest.mark.anyio
    async def test_view_asset_missing_variant(self, sample_uuid):
        """Test 404 when requested variant is not in asset_urls."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/orig.jpg",
                        "mimetype": "image/jpeg",
                    }
                }
            )
        )

        with pytest.raises(HTTPException) as exc_info:
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        assert exc_info.value.status_code == 404

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("requested_size", "expected_key"),
        [
            (AssetMediaSize.thumbnail, "thumbnail_image"),
            (AssetMediaSize.preview, "preview_image"),
            (AssetMediaSize.fullsize, "fullsize_image"),
        ],
    )
    async def test_view_asset_video_resolves_image_suffixed_variant(
        self, sample_uuid, requested_size, expected_key
    ):
        """Video assets resolve still-image variants to `_image`-suffixed keys."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    expected_key: {
                        "url": f"https://cdn.example.com/{expected_key}.webp",
                        "mimetype": "image/webp",
                    }
                },
                mime_type="video/mp4",
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid, size=requested_size, edited=True, client=mock_client
            )

        mock_cdn.assert_called_once_with(
            f"https://cdn.example.com/{expected_key}.webp",
            "image/webp",
        )

    @pytest.mark.anyio
    async def test_view_asset_video_thumbnail_image_missing_returns_404(
        self, sample_uuid
    ):
        """Pre-extraction videos (no `_image` variants) return 404."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/clip.mp4",
                        "mimetype": "video/mp4",
                    }
                },
                mime_type="video/mp4",
            )
        )

        with pytest.raises(HTTPException) as exc_info:
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        assert exc_info.value.status_code == 404
        assert "thumbnail_image" in exc_info.value.detail

    @pytest.mark.anyio
    async def test_view_asset_wide_landscape_thumbnail_upgrades_to_small(
        self, sample_uuid
    ):
        """A wide-landscape (wider than 2:1) image thumbnail request streams the
        small variant."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail": {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    },
                    "small": {
                        "url": "https://cdn.example.com/small.jpg",
                        "mimetype": "image/jpeg",
                    },
                    "preview": {
                        "url": "https://cdn.example.com/preview.jpg",
                        "mimetype": "image/jpeg",
                    },
                },
                width=2400,  # ratio 2.4 (> 2)
                height=1000,
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        # The 720px small (JPEG) is streamed in place of the 360px thumbnail —
        # not the heavier 1440px preview, even though it is also available.
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/small.jpg",
            "image/jpeg",
        )

    @pytest.mark.anyio
    async def test_view_asset_wide_landscape_video_upgrades_to_small_image(
        self, sample_uuid
    ):
        """A wide-landscape video thumbnail request streams the small_image."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail_image": {
                        "url": "https://cdn.example.com/thumb_image.webp",
                        "mimetype": "image/webp",
                    },
                    "small_image": {
                        "url": "https://cdn.example.com/small_image.jpg",
                        "mimetype": "image/jpeg",
                    },
                    "preview_image": {
                        "url": "https://cdn.example.com/preview_image.jpg",
                        "mimetype": "image/jpeg",
                    },
                },
                mime_type="video/mp4",
                width=2400,  # ratio 2.4 (> 2)
                height=1000,
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/small_image.jpg",
            "image/jpeg",
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("mime_type", "present_key", "expected_missing_key"),
        [
            ("image/jpeg", "thumbnail", "small"),
            ("video/mp4", "thumbnail_image", "small_image"),
        ],
    )
    async def test_view_asset_wide_landscape_missing_small_returns_404(
        self, sample_uuid, mime_type, present_key, expected_missing_key
    ):
        """The aspect upgrade rewrites the variant *before* the asset_urls
        existence check, so a wide-landscape thumbnail request 404s on the
        upgraded key (`small` / `small_image`) — not the present `thumbnail` —
        rather than falling back, if the backend ever stops emitting it."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    present_key: {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    },
                },
                mime_type=mime_type,
                width=2400,  # ratio 2.4 (> 2)
                height=1000,
            )
        )

        with pytest.raises(HTTPException) as exc_info:
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        assert exc_info.value.status_code == 404
        assert expected_missing_key in exc_info.value.detail

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("width", "height"),
        [
            (1080, 1920),  # portrait 9:16 — tall, width <= height
            (1000, 1000),  # square
            (1200, 1000),  # landscape 6:5, ratio 1.2 (<= 2)
            (1500, 1000),  # landscape 3:2, ratio 1.5 (<= 2)
            (1920, 1080),  # landscape 16:9, ratio ~1.78 (<= 2) — mild upscale is fine
            (2000, 1000),  # landscape 2:1, ratio 2.0 (boundary, not > 2)
            (None, None),  # dimensions unknown
            (0, 0),  # the Gumnut API "unknown" sentinel
        ],
    )
    async def test_view_asset_non_wide_landscape_thumbnail_stays_thumbnail(
        self, sample_uuid, width, height
    ):
        """Portrait, square, 16:9, the 2:1 boundary, and unknown-dim assets keep
        the cheap 360px thumbnail."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail": {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    },
                    "small": {
                        "url": "https://cdn.example.com/small.jpg",
                        "mimetype": "image/jpeg",
                    },
                },
                width=width,
                height=height,
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.thumbnail,
                edited=True,
                client=mock_client,
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/thumb.webp",
            "image/webp",
        )

    @pytest.mark.anyio
    async def test_view_asset_wide_landscape_preview_request_unaffected(
        self, sample_uuid
    ):
        """A `preview`-size request on a wide-landscape asset is not re-upgraded
        (only `thumbnail` requests get the aspect-based upgrade)."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "preview": {
                        "url": "https://cdn.example.com/preview.jpg",
                        "mimetype": "image/jpeg",
                    },
                },
                width=2400,  # ratio 2.4 (> 2) — would upgrade if this were a thumbnail request
                height=1000,
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid,
                size=AssetMediaSize.preview,
                edited=True,
                client=mock_client,
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/preview.jpg",
            "image/jpeg",
        )


def _make_mock_version(
    position: int,
    *,
    mime_type: str = "image/jpeg",
    original_url: str | None = "https://cdn.example.com/v0-original.jpg",
    kind: str | None = None,
    width: int = 1000,
    height: int = 1500,
    variant_map: dict[str, dict[str, str]] | None = None,
):
    """Build a mock asset-version row.

    ``variant_map`` adds display rungs (key -> {url, mimetype}) alongside the
    ``original`` rung. Width/height are real ints (portrait by default) because
    the base-variant path runs them through the aspect-upgrade comparison.
    """
    version = Mock()
    version.id = f"asset_version_pos{position}"
    version.position = position
    version.kind = (
        kind if kind is not None else ("original" if position == 0 else "edit")
    )
    version.mime_type = mime_type
    version.width = width
    version.height = height
    version_urls = {}
    if original_url is not None:
        variant = Mock()
        variant.url = original_url
        variant.mimetype = mime_type
        version_urls["original"] = variant
    for rung, val in (variant_map or {}).items():
        variant = Mock()
        variant.url = val["url"]
        variant.mimetype = val["mimetype"]
        version_urls[rung] = variant
    version.version_urls = version_urls
    return version


_NEW_THUMBNAIL = {
    "thumbnail": {"url": "https://cdn.example.com/t.webp", "mimetype": "image/webp"}
}


class TestViewAssetWaitsForNewThumbnail:
    """A new upload's thumbnail gets a short wait; every other 404 stays fast."""

    async def _view(self, asset_id, asset, answers) -> tuple[Any, list[float]]:
        """Return the route's result (or error) and the waits it made."""
        client = Mock()
        client.assets.retrieve = AsyncMock(return_value=asset)
        sleep = AsyncMock()
        with (
            patch("routers.api.assets.stream_from_cdn", AsyncMock(side_effect=answers)),
            patch("routers.api.assets.asyncio.sleep", sleep),
        ):
            try:
                result = await view_asset(asset_id, edited=True, client=client)
            except HTTPException as exc:
                result = exc
        return result, [call.args[0] for call in sleep.await_args_list]

    @staticmethod
    def _asset(age: timedelta) -> Mock:
        asset = _make_mock_asset_with_urls(_NEW_THUMBNAIL)
        asset.created_at = datetime.now(UTC) - age
        return asset

    @pytest.mark.anyio
    async def test_serves_thumbnail_that_becomes_ready(self, sample_uuid):
        ready = Mock()
        result, waits = await self._view(
            sample_uuid,
            self._asset(timedelta(seconds=5)),
            [CDNAssetNotFound(404), CDNAssetNotFound(404), ready],
        )
        assert result is ready
        assert waits == [0.5, 1.0]

    @pytest.mark.anyio
    async def test_gives_the_same_404_after_three_seconds(self, sample_uuid):
        result, waits = await self._view(
            sample_uuid,
            self._asset(timedelta(seconds=5)),
            [CDNAssetNotFound(404) for _ in range(4)],
        )
        assert isinstance(result, CDNAssetNotFound)
        assert (result.status_code, result.detail) == (404, "Asset not found")
        assert sum(waits) == 3.0

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "age,answer",
        [
            (timedelta(minutes=6), CDNAssetNotFound(404)),
            (timedelta(seconds=5), CDNAssetNotFound(403)),
            (timedelta(seconds=5), HTTPException(502)),
        ],
        ids=["old-asset", "forbidden", "cdn-error"],
    )
    async def test_other_failures_do_not_wait(self, sample_uuid, age, answer):
        result, waits = await self._view(sample_uuid, self._asset(age), [answer])
        assert result is answer
        assert waits == []

    @pytest.mark.anyio
    async def test_does_not_wait_when_all_slots_are_taken(self, sample_uuid):
        with patch("routers.api.assets._thumbnail_wait_slots", asyncio.Semaphore(0)):
            result, waits = await self._view(
                sample_uuid,
                self._asset(timedelta(seconds=5)),
                [CDNAssetNotFound(404)],
            )
        assert isinstance(result, CDNAssetNotFound)
        assert waits == []


class TestViewAssetEditBase:
    """The default edited=false thumbnail path streams the edit-base variant."""

    @pytest.mark.anyio
    async def test_default_streams_edit_base_variant(self, sample_uuid):
        """Omitting ``edited`` serves the base rendering the recipe was
        authored against — not the current edit — so the editor's client-side
        recipe replay doesn't double-apply."""
        root = _make_mock_version(
            0,
            variant_map={
                "preview": {
                    "url": "https://cdn.example.com/v0-preview.webp",
                    "mimetype": "image/webp",
                }
            },
        )
        edit = _make_mock_version(
            1,
            variant_map={
                "preview": {
                    "url": "https://cdn.example.com/v1-preview.webp",
                    "mimetype": "image/webp",
                }
            },
        )
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(return_value=[root, edit])

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await view_asset(
                sample_uuid, size=AssetMediaSize.preview, client=mock_client
            )

        mock_client.assets.retrieve.assert_not_called()
        list_await_args = mock_client.assets.versions.list.await_args
        assert list_await_args is not None
        assert list_await_args.kwargs["include"] == ["variants"]
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/v0-preview.webp", "image/webp"
        )

    @pytest.mark.anyio
    async def test_base_variant_missing_returns_404(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0)]  # only the original rung
        )

        with pytest.raises(HTTPException) as exc_info:
            await view_asset(
                sample_uuid, size=AssetMediaSize.preview, client=mock_client
            )

        assert exc_info.value.status_code == 404
        assert "preview" in exc_info.value.detail

    @pytest.mark.anyio
    async def test_invalid_chain_returns_502(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(return_value=[])

        with pytest.raises(HTTPException) as exc_info:
            await view_asset(
                sample_uuid, size=AssetMediaSize.thumbnail, client=mock_client
            )

        assert exc_info.value.status_code == 502


_DOWNLOAD_FORWARDED_HEADERS = (
    "content-length",
    "etag",
    "last-modified",
    "cache-control",
    "content-disposition",
)


def _mock_request(range_header: str | None = None) -> Mock:
    request = Mock()
    request.headers = {"range": range_header} if range_header else {}
    return request


class TestDownloadAsset:
    @pytest.mark.anyio
    async def test_omitted_edited_selector_streams_exact_original(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0)]
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            # Omit edited to exercise the handler's actual default.
            await download_asset(sample_uuid, _mock_request(), client=mock_client)

        mock_client.assets.versions.list.assert_awaited_once()
        mock_client.assets.retrieve.assert_not_called()

    @pytest.mark.anyio
    async def test_edited_true_streams_current_rendering(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/current.jpg",
                        "mimetype": "image/jpeg",
                    }
                }
            )
        )
        mock_streaming_response = Mock()

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = mock_streaming_response
            result = await download_asset(
                sample_uuid, _mock_request(), edited=True, client=mock_client
            )

        assert result is mock_streaming_response
        mock_client.assets.retrieve.assert_called_once()
        mock_client.assets.versions.list.assert_not_called()
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/current.jpg",
            "image/jpeg",
            range_header=None,
            forwarded_headers=_DOWNLOAD_FORWARDED_HEADERS,
        )

    @pytest.mark.anyio
    async def test_edited_true_preserves_heic_format(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/IMG_1234.heic",
                        "mimetype": "image/heic",
                    }
                }
            )
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await download_asset(
                sample_uuid, _mock_request(), edited=True, client=mock_client
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/IMG_1234.heic",
            "image/heic",
            range_header=None,
            forwarded_headers=_DOWNLOAD_FORWARDED_HEADERS,
        )

    @pytest.mark.anyio
    async def test_edited_false_streams_position_zero_bytes(self, sample_uuid):
        root = _make_mock_version(
            0, mime_type="image/heic", original_url="https://cdn.example.com/root.heic"
        )
        edit = _make_mock_version(
            1,
            mime_type="image/jpeg",
            original_url="https://cdn.example.com/edit.jpg",
        )
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(return_value=[edit, root])
        mock_streaming_response = Mock()

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = mock_streaming_response
            result = await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )

        assert result is mock_streaming_response
        mock_client.assets.retrieve.assert_not_called()
        mock_client.assets.versions.list.assert_awaited_once()
        list_await_args = mock_client.assets.versions.list.await_args
        assert list_await_args is not None
        assert list_await_args.kwargs["include"] == ["variants"]
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/root.heic",
            "image/heic",
            range_header=None,
            forwarded_headers=_DOWNLOAD_FORWARDED_HEADERS,
        )

    @pytest.mark.anyio
    async def test_range_header_forwarded_on_both_selectors(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/current.jpg",
                        "mimetype": "image/jpeg",
                    }
                }
            )
        )
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0)]
        )

        for edited in (True, False):
            with patch(
                "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
            ) as mock_cdn:
                mock_cdn.return_value = Mock()
                await download_asset(
                    sample_uuid,
                    _mock_request("bytes=1000-2000"),
                    edited=edited,
                    client=mock_client,
                )
            assert mock_cdn.call_args.kwargs["range_header"] == "bytes=1000-2000", (
                f"edited={edited}"
            )
            assert (
                mock_cdn.call_args.kwargs["forwarded_headers"]
                == _DOWNLOAD_FORWARDED_HEADERS
            ), f"edited={edited}"

    @pytest.mark.anyio
    async def test_root_only_asset_same_bytes_for_both_selectors(self, sample_uuid):
        url = "https://cdn.example.com/only.jpg"
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {"original": {"url": url, "mimetype": "image/jpeg"}}
            )
        )
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0, original_url=url)]
        )

        streamed_urls = []
        for edited in (True, False):
            with patch(
                "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
            ) as mock_cdn:
                mock_cdn.return_value = Mock()
                await download_asset(
                    sample_uuid, _mock_request(), edited=edited, client=mock_client
                )
            streamed_urls.append(mock_cdn.call_args.args[0])

        assert streamed_urls == [url, url]

    @pytest.mark.anyio
    async def test_edited_false_ignores_external_rendering(self, sample_uuid):
        # Download original must return the upload even when an external
        # rendering (which the edit renderer would base on) exists.
        root = _make_mock_version(0, original_url="https://cdn.example.com/root.jpg")
        external = _make_mock_version(
            1,
            original_url="https://cdn.example.com/external.jpg",
            kind="external:enhancer",
        )
        edit = _make_mock_version(2, original_url="https://cdn.example.com/edit.jpg")
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[edit, root, external]
        )

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )

        assert mock_cdn.call_args.args[0] == "https://cdn.example.com/root.jpg"

    @pytest.mark.anyio
    async def test_edited_false_missing_root_fails_closed(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(1)]
        )

        with pytest.raises(HTTPException) as exc_info:
            await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )
        assert exc_info.value.status_code == 502

    @pytest.mark.anyio
    async def test_edited_false_duplicate_root_fails_closed(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0), _make_mock_version(0)]
        )

        with pytest.raises(HTTPException) as exc_info:
            await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )
        assert exc_info.value.status_code == 502

    @pytest.mark.anyio
    async def test_edited_false_missing_original_rung_is_404(self, sample_uuid):
        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            return_value=[_make_mock_version(0, original_url=None)]
        )

        with pytest.raises(HTTPException) as exc_info:
            await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )
        assert exc_info.value.status_code == 404

    @pytest.mark.anyio
    async def test_edited_false_not_found_propagates(self, sample_uuid):
        from gumnut import NotFoundError

        from tests.conftest import make_sdk_status_error

        mock_client = Mock()
        mock_client.assets.versions.list = AsyncMock(
            side_effect=make_sdk_status_error(404, "Not found", cls=NotFoundError)
        )

        with pytest.raises(NotFoundError):
            await download_asset(
                sample_uuid, _mock_request(), edited=False, client=mock_client
            )


class TestGetAssetMetadata:
    """Test the get_asset_metadata endpoint."""

    @pytest.mark.anyio
    async def test_get_asset_metadata_returns_empty(self, sample_uuid):
        """Test that get_asset_metadata returns empty list."""
        # Execute
        result = await get_asset_metadata(sample_uuid)

        # Assert
        assert result == []


class TestUpdateAssetMetadata:
    """Test the update_asset_metadata endpoint."""

    @pytest.mark.anyio
    async def test_update_asset_metadata_returns_empty(self, sample_uuid):
        """Test that update_asset_metadata returns empty list."""
        # Setup
        request = AssetMetadataUpsertDto(
            items=[
                AssetMetadataUpsertItemDto(key="mobile_app", value={"test": "value"})
            ]
        )

        # Execute
        result = await update_asset_metadata(sample_uuid, request)

        # Assert
        assert result == []


class TestDeleteAssetMetadata:
    """Test the delete_asset_metadata endpoint."""

    @pytest.mark.anyio
    async def test_delete_asset_metadata_returns_none(self, sample_uuid):
        """Test delete asset metadata (stub implementation)."""
        # Execute
        result = await delete_asset_metadata(sample_uuid, "mobile_app")

        # Assert
        assert result is None


class TestGetAssetMetadataByKey:
    """Test the get_asset_metadata_by_key endpoint."""

    @pytest.mark.anyio
    async def test_get_asset_metadata_by_key_returns_none(self, sample_uuid):
        """Test that get_asset_metadata_by_key returns None."""
        # Execute
        result = await get_asset_metadata_by_key(sample_uuid, "mobile_app")

        # Assert
        assert result is None


class TestCopyAsset:
    """Test the copy_asset endpoint."""

    @pytest.mark.anyio
    async def test_copy_asset_returns_204(self, sample_uuid):
        """Test that copy_asset returns 204 No Content."""
        request = AssetCopyDto(sourceId=sample_uuid, targetId=uuid4())

        result = await copy_asset(request)

        assert result.status_code == 204


class TestGetAssetOcr:
    """Test the get_asset_ocr endpoint."""

    @pytest.mark.anyio
    async def test_get_asset_ocr_returns_empty_list(self, sample_uuid):
        """Test that get_asset_ocr returns an empty list."""
        result = await get_asset_ocr(sample_uuid)

        assert result == []


class TestPlayAssetVideo:
    """Test the play_asset_video endpoint."""

    @pytest.mark.anyio
    async def test_play_asset_video_success(self, sample_uuid):
        """Streams the original variant from CDN with no Range header."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/video.mp4",
                        "mimetype": "video/mp4",
                    }
                },
                mime_type="video/mp4",
            )
        )
        mock_streaming_response = Mock()
        mock_request = Mock()
        mock_request.headers = {}

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = mock_streaming_response
            result = await play_asset_video(
                sample_uuid, request=mock_request, client=mock_client
            )

        assert result is mock_streaming_response
        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/video.mp4",
            "video/mp4",
            range_header=None,
        )

    @pytest.mark.anyio
    async def test_play_asset_video_forwards_range_header(self, sample_uuid):
        """The client's Range header is forwarded to stream_from_cdn for seeking."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/video.mp4",
                        "mimetype": "video/mp4",
                    }
                },
                mime_type="video/mp4",
            )
        )
        mock_request = Mock()
        mock_request.headers = {"range": "bytes=1000-2000"}

        with patch(
            "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
        ) as mock_cdn:
            mock_cdn.return_value = Mock()
            await play_asset_video(
                sample_uuid, request=mock_request, client=mock_client
            )

        mock_cdn.assert_called_once_with(
            "https://cdn.example.com/video.mp4",
            "video/mp4",
            range_header="bytes=1000-2000",
        )

    @pytest.mark.anyio
    async def test_play_asset_video_missing_original_variant(self, sample_uuid):
        """A 404 is raised when the asset has no `original` variant URL."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "thumbnail": {
                        "url": "https://cdn.example.com/thumb.webp",
                        "mimetype": "image/webp",
                    }
                }
            )
        )
        mock_request = Mock()
        mock_request.headers = {}

        with pytest.raises(HTTPException) as exc_info:
            await play_asset_video(
                sample_uuid, request=mock_request, client=mock_client
            )

        assert exc_info.value.status_code == 404

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "mimetype", ["image/svg+xml", "image/jpeg", "application/octet-stream"]
    )
    async def test_play_asset_video_rejects_non_video_original(
        self, sample_uuid, mimetype
    ):
        """A non-video original is a 404, like upstream, and is never streamed."""
        mock_client = Mock()
        mock_client.assets.retrieve = AsyncMock(
            return_value=_make_mock_asset_with_urls(
                {
                    "original": {
                        "url": "https://cdn.example.com/original",
                        "mimetype": mimetype,
                    }
                },
                mime_type=mimetype,
            )
        )
        mock_request = Mock()
        mock_request.headers = {"range": "bytes=0-"}

        with (
            patch(
                "routers.api.assets.stream_from_cdn", new_callable=AsyncMock
            ) as mock_cdn,
            pytest.raises(HTTPException) as exc_info,
        ):
            await play_asset_video(
                sample_uuid, request=mock_request, client=mock_client
            )

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Asset not found or asset is not a video"
        mock_cdn.assert_not_awaited()


class TestParseDateTime:
    """Tests for _parse_datetime helper."""

    def test_valid_iso_with_z_suffix(self):
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        result = _parse_datetime("2023-06-15T10:30:00Z", fallback)
        assert result.year == 2023
        assert result.month == 6
        assert result.tzinfo is not None

    def test_naive_datetime_gets_fallback_tz(self):
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        result = _parse_datetime("2023-06-15T10:30:00", fallback)
        assert result.year == 2023
        assert result.tzinfo == UTC

    def test_invalid_string_returns_fallback(self):
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        assert _parse_datetime("not-a-date", fallback) == fallback

    def test_empty_string_returns_fallback(self):
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        assert _parse_datetime("", fallback) == fallback

    def test_none_returns_fallback(self):
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        assert _parse_datetime(None, fallback) == fallback


class TestExtractUploadFields:
    """Tests for _extract_upload_fields helper."""

    def test_valid_fields(self):
        # Immich v3 no longer sends device fields; only the timestamps remain.
        fields = {
            "fileCreatedAt": "2023-06-15T10:30:00Z",
            "fileModifiedAt": "2023-06-15T11:00:00Z",
        }
        result = _extract_upload_fields(fields)
        assert result.file_created_at.year == 2023
        assert result.file_modified_at.hour == 11

    def test_missing_required_field_raises(self):
        # fileCreatedAt is now the only required field.
        with pytest.raises(ValueError, match="Missing required field: fileCreatedAt"):
            _extract_upload_fields({})

    def test_file_modified_at_defaults_to_created(self):
        fields = {
            "fileCreatedAt": "2023-06-15T10:30:00Z",
        }
        result = _extract_upload_fields(fields)
        assert result.file_modified_at == result.file_created_at


class TestAssetEdits:
    """Tests for the GET/PUT/DELETE /api/assets/{id}/edits routes."""

    @pytest.fixture(autouse=True)
    def _no_artifact_wait(self, monkeypatch):
        """Zero the thumbhash-rotation deadline.

        The shared mock client returns the same asset (same thumbhash) on
        every retrieve, so a live deadline would make every edit test poll to
        timeout. Tests for the wait itself restore a real deadline locally.
        """
        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_DEADLINE_SECONDS", 0.0)
        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_ARTIFACT_POLL_SECONDS", 0.0)

    @staticmethod
    def _version(
        position: int = 0,
        kind: str | None = None,
        version_id: str | None = None,
        params: object | None = None,
        width: int = 1920,
        height: int = 1080,
    ):
        from types import SimpleNamespace

        if kind is None:
            kind = "original" if position == 0 else "edit"
        return SimpleNamespace(
            id=version_id or f"asset_version_{position}",
            position=position,
            kind=kind,
            params=params,
            width=width,
            height=height,
            mime_type="image/jpeg",
        )

    @staticmethod
    def _raw_version(status_code: int = 201, version_id: str = "asset_version_new"):
        """A `with_raw_response` result: status plus an awaitable `parse()`."""
        from types import SimpleNamespace

        return SimpleNamespace(
            status_code=status_code,
            parse=AsyncMock(return_value=SimpleNamespace(id=version_id)),
        )

    @classmethod
    def _client(cls, versions, asset=None):
        from tests.conftest import make_gumnut_asset

        client = Mock()
        client.assets.versions.list = AsyncMock(return_value=versions)
        # append/replace go through the raw-response wrapper so the route can
        # read 201 (stored) vs 200 (exact duplicate, nothing stored).
        client.assets.versions.with_raw_response.append = AsyncMock(
            return_value=cls._raw_version()
        )
        client.assets.versions.with_raw_response.replace = AsyncMock(
            return_value=cls._raw_version()
        )
        client.assets.versions.delete = AsyncMock(return_value=Mock())
        # The default retrieve result matches the id append/replace return, so
        # the superseded-write guard sees this request's commit as current.
        client.assets.retrieve = AsyncMock(
            return_value=asset
            if asset is not None
            else make_gumnut_asset(kind="edit", current_version_id="asset_version_new")
        )
        return client

    @staticmethod
    def _fake_render(error: Exception | None = None, delay: float = 0.0):
        """A render_asset_edit stand-in recording its calls."""
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        calls: list[tuple] = []

        @asynccontextmanager
        async def fake(client, gumnut_asset_id, recipe, versions=None):
            calls.append((client, gumnut_asset_id, recipe, versions))
            if error is not None:
                raise error
            if delay:
                await asyncio.sleep(delay)
            yield SimpleNamespace(
                body=BytesIO(b"rendered-bytes"),
                mime_type="image/jpeg",
                width=100,
                height=50,
                size_bytes=14,
            )

        return fake, calls

    @staticmethod
    def _crop_edits(x=10, y=20, width=100, height=50):
        from routers.immich_models import (
            AssetEditAction,
            AssetEditActionItemDto,
            CropParameters,
        )

        return [
            AssetEditActionItemDto(
                action=AssetEditAction.crop,
                parameters=CropParameters(x=x, y=y, width=width, height=height),
            )
        ]

    RECIPE_PARAMS: ClassVar = {"version": 1, "angle": 90, "mirror": False}

    @pytest.fixture
    def edit_http_app(self, mock_current_user):
        app = FastAPI()
        app.include_router(assets_router)
        client = self._client([self._version(position=0)])
        app.dependency_overrides[get_authenticated_gumnut_client] = lambda: client
        app.dependency_overrides[get_current_user] = lambda: mock_current_user
        return app, client

    @pytest.mark.anyio
    @pytest.mark.parametrize("angle", [90, 180, 270])
    async def test_http_rotation_response_is_integer(
        self, edit_http_app, sample_uuid, angle
    ):
        app, client = edit_http_app
        fake_render, _ = self._fake_render()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", AsyncMock()),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                response = await http.put(
                    f"/api/assets/{sample_uuid}/edits",
                    json={
                        "edits": [{"action": "rotate", "parameters": {"angle": angle}}]
                    },
                )
        assert response.status_code == 200
        wire_angle = response.json()["edits"][0]["parameters"]["angle"]
        assert type(wire_angle) is int
        assert wire_angle == angle
        client.assets.versions.with_raw_response.append.assert_awaited_once()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "angle,status_code",
        [(45, 400), (91, 400), (-90, 422), (360, 422), (450, 422), (90.5, 422)],
    )
    async def test_http_rejects_invalid_rotation_before_render_or_write(
        self, edit_http_app, sample_uuid, angle, status_code
    ):
        app, client = edit_http_app
        fake_render, render_calls = self._fake_render()
        with patch("routers.api.assets.render_asset_edit", fake_render):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                response = await http.put(
                    f"/api/assets/{sample_uuid}/edits",
                    json={
                        "edits": [{"action": "rotate", "parameters": {"angle": angle}}]
                    },
                )
        assert response.status_code == status_code
        assert render_calls == []
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        client.assets.versions.with_raw_response.replace.assert_not_awaited()

    # --- GET ---------------------------------------------------------------

    @pytest.mark.anyio
    async def test_get_edits_root_only_returns_empty(self, sample_uuid):
        from routers.api.assets import get_asset_edits

        client = self._client([self._version(position=0)])
        result = await get_asset_edits(id=sample_uuid, client=client)
        assert result.assetId == sample_uuid
        assert result.edits == []

    @pytest.mark.anyio
    async def test_get_edits_decodes_current_edit_with_stable_ids(self, sample_uuid):
        from routers.api.assets import get_asset_edits
        from routers.immich_models import AssetEditAction, RotateParameters

        versions = [
            self._version(position=0),
            self._version(position=1, kind="edit", params=self.RECIPE_PARAMS),
        ]
        client = self._client(versions)
        first = await get_asset_edits(id=sample_uuid, client=client)
        second = await get_asset_edits(id=sample_uuid, client=client)
        assert [row.action for row in first.edits] == [AssetEditAction.rotate]
        rotate_parameters = first.edits[0].parameters
        assert isinstance(rotate_parameters, RotateParameters)
        assert rotate_parameters.angle == 90
        wire_angle = json.loads(first.model_dump_json())["edits"][0]["parameters"][
            "angle"
        ]
        assert type(wire_angle) is int
        # Synthesized row IDs are stable for the same asset/version/action.
        assert [row.id for row in first.edits] == [row.id for row in second.edits]

    @pytest.mark.anyio
    async def test_get_edits_malformed_recipe_reads_as_no_edits(self, sample_uuid):
        from routers.api.assets import get_asset_edits

        versions = [
            self._version(position=0),
            self._version(position=1, kind="edit", params={"version": 999}),
        ]
        result = await get_asset_edits(id=sample_uuid, client=self._client(versions))
        assert result.edits == []

    @pytest.mark.anyio
    async def test_get_edits_opaque_tip_reads_as_no_edits(self, sample_uuid):
        from routers.api.assets import get_asset_edits

        versions = [
            self._version(position=0),
            self._version(position=1, kind="external:acme", params={"model": "x"}),
        ]
        result = await get_asset_edits(id=sample_uuid, client=self._client(versions))
        assert result.edits == []

    @pytest.mark.anyio
    async def test_get_edits_invalid_chain_returns_502(self, sample_uuid):
        from routers.api.assets import get_asset_edits

        client = self._client([self._version(position=1, kind="edit")])
        with pytest.raises(HTTPException) as exc_info:
            await get_asset_edits(id=sample_uuid, client=client)
        assert exc_info.value.status_code == 502

    # --- PUT ---------------------------------------------------------------

    @pytest.mark.anyio
    async def test_put_first_edit_appends_and_emits(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from services.websockets import AssetEditReadyV2Payload, WebSocketEvent

        client = self._client([self._version(position=0)])
        fake_render, render_calls = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        # One list call, one render from the snapshotted chain, one append.
        client.assets.versions.list.assert_awaited_once()
        assert len(render_calls) == 1
        client.assets.versions.with_raw_response.append.assert_awaited_once()
        client.assets.versions.with_raw_response.replace.assert_not_awaited()
        append_kwargs = client.assets.versions.with_raw_response.append.call_args.kwargs
        assert append_kwargs["kind"] == "edit"
        assert json.loads(append_kwargs["params"]) == {
            "version": 1,
            "crop": {"x": 10, "y": 20, "width": 100, "height": 50},
            "angle": 0,
            "mirror": False,
        }

        assert result.assetId == sample_uuid
        assert [row.action.value for row in result.edits] == ["crop"]

        # Exactly one AssetEditReadyV2 followed by the asset refresh.
        events = [call.args[0] for call in emit.await_args_list]
        assert events == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]
        ready_payload = emit.await_args_list[0].args[2]
        assert isinstance(ready_payload, AssetEditReadyV2Payload)
        retrieved = client.assets.retrieve.return_value
        assert ready_payload.asset.id == safe_uuid_from_asset_id(retrieved.id)
        assert ready_payload.asset.isEdited is True
        assert [edit.sequence for edit in ready_payload.edit] == [0]
        assert ready_payload.edit[0].assetId == safe_uuid_from_asset_id(retrieved.id)

    @pytest.mark.anyio
    async def test_put_waits_for_thumbhash_rotation_before_emitting(
        self, sample_uuid, mock_current_user, monkeypatch
    ):
        """The committed events wait for the refreshed cache key.

        Immich web re-reads the asset when AssetEditReadyV2 arrives and keys
        its image URLs on ``thumbhash``; emitting before the Gumnut API's
        background task rotates it would hand the client its pre-edit cache
        key and leave the viewer on the browser-cached old rendering.
        """
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from tests.conftest import make_gumnut_asset

        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_DEADLINE_SECONDS", 5.0)

        def asset_with_thumbhash(value):
            asset = make_gumnut_asset(
                kind="edit", current_version_id="asset_version_new"
            )
            asset.thumbhash = value
            return asset

        client = self._client([self._version(position=0)])
        client.assets.retrieve = AsyncMock(
            side_effect=[
                asset_with_thumbhash("stale"),  # pre-commit capture
                asset_with_thumbhash("stale"),  # artifact not refreshed yet
                asset_with_thumbhash("fresh"),  # refreshed; emit with this
            ]
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        assert client.assets.retrieve.await_count == 3
        ready_payload = emit.await_args_list[0].args[2]
        assert ready_payload.asset.thumbhash == "fresh"

    @pytest.mark.anyio
    async def test_put_emits_with_stale_thumbhash_at_deadline(
        self, sample_uuid, mock_current_user
    ):
        """A never-rotating thumbhash still emits at the deadline (bounded,
        best-effort — the commit is durable and a later read heals the
        display). The class fixture zeroes the deadline, so the default
        client's constant thumbhash exercises exactly this path."""
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from services.websockets import WebSocketEvent

        client = self._client([self._version(position=0)])
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        # Pre-commit capture plus the single deadline-bounded poll.
        assert client.assets.retrieve.await_count == 2
        events = [call.args[0] for call in emit.await_args_list]
        assert events == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]

    @pytest.mark.anyio
    async def test_put_slow_render_spends_the_event_deadline(
        self, sample_uuid, mock_current_user, monkeypatch
    ):
        """Immich web arms its 10-second wait before sending, so the poll
        deadline is measured from route entry: a render that outlives it
        still gets one post-commit read, then emits with whatever thumbhash
        that read returns instead of starting a fresh wait."""
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from services.websockets import WebSocketEvent

        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_DEADLINE_SECONDS", 0.05)
        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_ARTIFACT_POLL_SECONDS", 5.0)
        # The default client never rotates its thumbhash, so any poll after
        # the first read would sleep the (huge) poll interval and time out.
        client = self._client([self._version(position=0)])
        fake_render, _ = self._fake_render(delay=0.1)
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        # Pre-commit capture plus exactly one post-commit read.
        assert client.assets.retrieve.await_count == 2
        assert [call.args[0] for call in emit.await_args_list] == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]

    @pytest.mark.anyio
    async def test_put_duplicate_resave_skips_artifact_wait(
        self, sample_uuid, mock_current_user, monkeypatch
    ):
        """An unchanged re-save duplicates the current version: the API
        answers 200 and stores nothing, so no thumbhash refresh will follow
        and the route must emit from a single retrieve instead of polling to
        the deadline."""
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from tests.conftest import make_gumnut_asset

        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_DEADLINE_SECONDS", 5.0)
        versions = [
            self._version(position=0),
            self._version(
                position=1,
                kind="edit",
                version_id="asset_version_cur",
                params=self.RECIPE_PARAMS,
            ),
        ]
        client = self._client(
            versions,
            asset=make_gumnut_asset(
                kind="edit", current_version_id="asset_version_cur"
            ),
        )
        client.assets.versions.with_raw_response.replace = AsyncMock(
            return_value=self._raw_version(
                status_code=200, version_id="asset_version_cur"
            )
        )
        # Pre-commit capture plus exactly one post-commit read.
        client.assets.retrieve = AsyncMock(
            side_effect=[
                make_gumnut_asset(kind="edit", current_version_id="asset_version_cur"),
                make_gumnut_asset(kind="edit", current_version_id="asset_version_cur"),
            ]
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        assert client.assets.retrieve.await_count == 2
        assert emit.await_count == 2
        assert [row.action.value for row in result.edits] == ["crop"]

    @pytest.mark.anyio
    async def test_delete_root_noop_skips_artifact_wait(
        self, sample_uuid, mock_current_user, monkeypatch
    ):
        """The idempotent root-current delete commits nothing, so it emits
        from a single plain retrieve without capturing a pre-commit key."""
        from routers.api.assets import remove_asset_edits

        client = self._client(
            [self._version(position=0)],
            asset=None,
        )
        from tests.conftest import make_gumnut_asset

        # A live deadline plus a single-shot retrieve: if the no-op path ever
        # polled (thumbhash None == None never rotates), the second retrieve
        # would exhaust the side_effect and emission would be skipped.
        monkeypatch.setattr("routers.api.assets._EDIT_EVENT_DEADLINE_SECONDS", 5.0)
        client.assets.retrieve = AsyncMock(
            side_effect=[
                make_gumnut_asset(kind="original", current_version_id="asset_version_0")
            ]
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )

        client.assets.versions.delete.assert_not_awaited()
        assert client.assets.retrieve.await_count == 1
        assert emit.await_count == 2

    @pytest.mark.anyio
    async def test_delete_refresh_failure_returns_success_without_events(
        self, sample_uuid, mock_current_user
    ):
        """A failed post-delete refresh keeps the 204: the edit version is
        already gone, so a 5xx would misreport the restore as failed."""
        from gumnut import APIConnectionError

        from routers.api.assets import remove_asset_edits
        from tests.conftest import make_gumnut_asset

        versions = [
            self._version(position=0),
            self._version(position=1, kind="edit", params=self.RECIPE_PARAMS),
        ]
        client = self._client(versions)
        client.assets.retrieve = AsyncMock(
            side_effect=[
                make_gumnut_asset(kind="edit"),  # pre-commit capture
                APIConnectionError(request=Mock()),  # post-commit refresh
            ]
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            result = await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )

        assert result is None
        client.assets.versions.delete.assert_awaited_once()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_adjustment_replaces_current_edit(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        versions = [
            self._version(position=0),
            self._version(
                position=1,
                kind="edit",
                version_id="asset_version_cur",
                params=self.RECIPE_PARAMS,
            ),
        ]
        client = self._client(versions)
        fake_render, render_calls = self._fake_render()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", AsyncMock()),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        client.assets.versions.with_raw_response.append.assert_not_awaited()
        client.assets.versions.with_raw_response.replace.assert_awaited_once()
        replace_call = client.assets.versions.with_raw_response.replace.call_args
        # Replaces exactly the snapshotted current edit at the same depth.
        assert replace_call.args[0] == "asset_version_cur"
        assert replace_call.kwargs["kind"] == "edit"
        # The render is handed the recipe, never the prior edit's bytes.
        assert len(render_calls) == 1

    @pytest.mark.anyio
    async def test_put_opaque_tip_conflicts_before_rendering(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        versions = [
            self._version(position=0),
            self._version(position=1, kind="external:acme"),
        ]
        client = self._client(versions)
        fake_render, render_calls = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        assert exc_info.value.status_code == 409
        assert render_calls == []
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        client.assets.versions.with_raw_response.replace.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_invalid_crop_returns_400_without_writing(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0, width=50, height=50)])
        emit = AsyncMock()
        with (
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(
                    edits=self._crop_edits(x=0, y=0, width=100, height=100)
                ),
                client=client,
                current_user=mock_current_user,
            )
        assert exc_info.value.status_code == 400
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_missing_base_dimensions_returns_400(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0, width=0, height=0)])
        with pytest.raises(HTTPException) as exc_info:
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        assert exc_info.value.status_code == 400

    @pytest.mark.anyio
    async def test_put_cas_loss_propagates_409_without_retry_or_emit(
        self, sample_uuid, mock_current_user
    ):
        from gumnut import APIStatusError

        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0)])
        conflict = make_sdk_status_error(409, "version conflict")
        client.assets.versions.with_raw_response.append = AsyncMock(
            side_effect=conflict
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(APIStatusError),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        # A losing CAS is never retried against a newly fetched tip.
        client.assets.versions.list.assert_awaited_once()
        client.assets.versions.with_raw_response.append.assert_awaited_once()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_quota_and_storage_errors_reach_global_mapping(
        self, sample_uuid, mock_current_user
    ):
        from gumnut import APIStatusError

        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        for status_code in (507, 502):
            client = self._client([self._version(position=0)])
            client.assets.versions.with_raw_response.append = AsyncMock(
                side_effect=make_sdk_status_error(status_code, "upstream failure")
            )
            fake_render, _ = self._fake_render()
            emit = AsyncMock()
            with (
                patch("routers.api.assets.render_asset_edit", fake_render),
                patch("routers.api.assets.emit_user_event", emit),
                pytest.raises(APIStatusError) as exc_info,
            ):
                await apply_asset_edits(
                    id=sample_uuid,
                    request=AssetEditsCreateDto(edits=self._crop_edits()),
                    client=client,
                    current_user=mock_current_user,
                )
            # Untouched by the route: the global GumnutError handler owns the
            # Immich-shaped response (including the 507 -> 400 quota remap).
            assert exc_info.value.response.status_code == status_code
            emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_render_errors_map_to_stable_statuses(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from services.asset_edit_renderer import (
            EditRenderInputError,
            EditRenderLimitError,
            EditRenderSourceError,
            EditRenderTimeoutError,
        )

        cases = [
            (EditRenderInputError("corrupt_image", "corrupt"), 400),
            (EditRenderLimitError("image_too_large", "too large"), 400),
            (EditRenderSourceError("source_bytes_unavailable", "no bytes"), 502),
            (EditRenderTimeoutError("render_timeout", "timed out"), 502),
        ]
        for error, expected_status in cases:
            client = self._client([self._version(position=0)])
            fake_render, _ = self._fake_render(error=error)
            emit = AsyncMock()
            with (
                patch("routers.api.assets.render_asset_edit", fake_render),
                patch("routers.api.assets.emit_user_event", emit),
                pytest.raises(HTTPException) as exc_info,
            ):
                await apply_asset_edits(
                    id=sample_uuid,
                    request=AssetEditsCreateDto(edits=self._crop_edits()),
                    client=client,
                    current_user=mock_current_user,
                )
            assert exc_info.value.status_code == expected_status, error.code
            client.assets.versions.with_raw_response.append.assert_not_awaited()
            emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_websocket_failure_does_not_fail_committed_edit(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0)])
        fake_render, _ = self._fake_render()
        # Use the real emit_user_event and fail the transport underneath it:
        # its contract is to swallow SocketIOError, so the committed edit
        # must still return 200.
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch(
                "services.websockets._emit_event",
                AsyncMock(side_effect=SocketIOError("transport down")),
            ),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        assert result.assetId == sample_uuid
        client.assets.versions.with_raw_response.append.assert_awaited_once()

    @pytest.mark.anyio
    async def test_put_refresh_failure_returns_success_without_events(
        self, sample_uuid, mock_current_user
    ):
        """The post-commit retrieve runs after the write is durable, so its
        failure must not surface as a 5xx (which would misreport a committed
        edit as failed and invite a retry); it logs and skips emission."""
        from gumnut import APIConnectionError

        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from tests.conftest import make_gumnut_asset

        client = self._client([self._version(position=0)])
        client.assets.retrieve = AsyncMock(
            side_effect=[
                make_gumnut_asset(kind="original"),  # pre-commit capture
                APIConnectionError(request=Mock()),  # post-commit refresh
            ]
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        client.assets.versions.with_raw_response.append.assert_awaited_once()
        assert result.assetId == sample_uuid
        assert [row.action.value for row in result.edits] == ["crop"]
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_payload_conversion_failure_returns_success_without_events(
        self, sample_uuid, mock_current_user
    ):
        """Payload conversion runs after the durable write, so a converter
        error must degrade to a log rather than a 5xx."""
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0)])
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
            patch(
                "routers.api.assets.gumnut_asset_to_sync_asset_v2",
                side_effect=RuntimeError("boom"),
            ),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )

        client.assets.versions.with_raw_response.append.assert_awaited_once()
        assert result.assetId == sample_uuid
        assert [row.action.value for row in result.edits] == ["crop"]
        emit.assert_not_awaited()

    # --- DELETE ------------------------------------------------------------

    @pytest.mark.anyio
    async def test_delete_root_is_idempotent_but_still_emits_ready(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import remove_asset_edits
        from services.websockets import WebSocketEvent
        from tests.conftest import make_gumnut_asset

        client = self._client(
            [self._version(position=0)],
            asset=make_gumnut_asset(
                kind="original", current_version_id="asset_version_0"
            ),
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            result = await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        assert result is None
        client.assets.versions.delete.assert_not_awaited()
        # Immich web awaits AssetEditReadyV2 after an empty-edits apply, so
        # the idempotent no-op still emits it (with no edit rows).
        ready_call = emit.await_args_list[0]
        assert ready_call.args[0] == WebSocketEvent.ASSET_EDIT_READY_V2
        assert ready_call.args[2].edit == []
        assert ready_call.args[2].asset.isEdited is False

    @pytest.mark.anyio
    async def test_delete_edit_sends_exact_tip_and_restores(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import remove_asset_edits
        from services.websockets import WebSocketEvent
        from tests.conftest import make_gumnut_asset

        versions = [
            self._version(position=0),
            self._version(
                position=1,
                kind="edit",
                version_id="asset_version_cur",
                params=self.RECIPE_PARAMS,
            ),
        ]
        client = self._client(
            versions,
            asset=make_gumnut_asset(
                kind="original", current_version_id="asset_version_0"
            ),
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        client.assets.versions.delete.assert_awaited_once()
        delete_call = client.assets.versions.delete.call_args
        assert delete_call.args[0] == "asset_version_cur"
        events = [call.args[0] for call in emit.await_args_list]
        assert events == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]
        # The refreshed payload reflects the restored original.
        assert emit.await_args_list[0].args[2].asset.isEdited is False
        assert emit.await_args_list[0].args[2].edit == []

    @pytest.mark.anyio
    async def test_delete_opaque_tip_conflicts(self, sample_uuid, mock_current_user):
        from routers.api.assets import remove_asset_edits

        versions = [
            self._version(position=0),
            self._version(position=1, kind="external:acme"),
        ]
        client = self._client(versions)
        emit = AsyncMock()
        with (
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        assert exc_info.value.status_code == 409
        client.assets.versions.delete.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_delete_cas_loss_propagates_without_emit(
        self, sample_uuid, mock_current_user
    ):
        from gumnut import APIStatusError

        from routers.api.assets import remove_asset_edits

        versions = [
            self._version(position=0),
            self._version(position=1, kind="edit", params=self.RECIPE_PARAMS),
        ]
        client = self._client(versions)
        client.assets.versions.delete = AsyncMock(
            side_effect=make_sdk_status_error(409, "buried version")
        )
        emit = AsyncMock()
        with (
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(APIStatusError),
        ):
            await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        client.assets.versions.delete.assert_awaited_once()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_superseded_commit_suppresses_events(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from tests.conftest import make_gumnut_asset

        # Another edit-route write won between this request's append and the
        # retrieve (current kind is "edit"): that winner emits its own event,
        # so this request's stale one is suppressed.
        client = self._client(
            [self._version(position=0)],
            asset=make_gumnut_asset(
                kind="edit", current_version_id="asset_version_other"
            ),
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        # The commit stands and the response reports it; only the stale
        # events are suppressed (the winning write emits the current state).
        client.assets.versions.with_raw_response.append.assert_awaited_once()
        assert result.assetId == sample_uuid
        assert len(result.edits) == 1
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_superseded_by_external_writer_emits_refreshed_state(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto
        from services.websockets import AssetEditReadyV2Payload, WebSocketEvent
        from tests.conftest import make_gumnut_asset

        # An external (non-edit-route) writer won between this request's
        # append and the retrieve. Nothing else emits AssetEditReadyV2, so
        # suppressing would leave the web editor's 10s wait to time out on a
        # write that succeeded — emit the refreshed state (empty edit list,
        # matching how GET reads an opaque tip) instead.
        client = self._client(
            [self._version(position=0)],
            asset=make_gumnut_asset(
                kind="external:acme", current_version_id="asset_version_other"
            ),
        )
        fake_render, _ = self._fake_render()
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
        ):
            result = await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        # The response still reports this request's committed rows.
        assert len(result.edits) == 1
        events = [call.args[0] for call in emit.await_args_list]
        assert events == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]
        ready_payload = emit.await_args_list[0].args[2]
        assert isinstance(ready_payload, AssetEditReadyV2Payload)
        assert ready_payload.edit == []
        assert ready_payload.asset.isEdited is True

    @pytest.mark.anyio
    async def test_delete_restores_buried_external_survivor_and_emits(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import remove_asset_edits
        from services.websockets import WebSocketEvent
        from tests.conftest import make_gumnut_asset

        # An external rendering buried under the edit tip is the survivor —
        # the suppression guard must key on it, not on the root.
        versions = [
            self._version(position=0),
            self._version(position=1, kind="external:acme"),
            self._version(position=2, kind="edit", params=self.RECIPE_PARAMS),
        ]
        client = self._client(
            versions,
            asset=make_gumnut_asset(
                kind="external:acme", current_version_id="asset_version_1"
            ),
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        delete_call = client.assets.versions.delete.call_args
        assert delete_call.args[0] == "asset_version_2"
        events = [call.args[0] for call in emit.await_args_list]
        assert events == [
            WebSocketEvent.ASSET_EDIT_READY_V2,
            WebSocketEvent.ASSET_UPDATE,
        ]

    @pytest.mark.anyio
    async def test_delete_superseded_restore_suppresses_events(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import remove_asset_edits
        from tests.conftest import make_gumnut_asset

        versions = [
            self._version(position=0),
            self._version(position=1, kind="edit", params=self.RECIPE_PARAMS),
        ]
        # After this delete restored the root, another write appended a new
        # version before the retrieve — the expected survivor is not current.
        client = self._client(
            versions,
            asset=make_gumnut_asset(
                kind="edit", current_version_id="asset_version_other"
            ),
        )
        emit = AsyncMock()
        with patch("routers.api.assets.emit_user_event", emit):
            result = await remove_asset_edits(
                id=sample_uuid, client=client, current_user=mock_current_user
            )
        assert result is None
        client.assets.versions.delete.assert_awaited_once()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_single_chain_snapshot_shared_with_renderer(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        versions = [self._version(position=0)]
        client = self._client(versions)
        fake_render, render_calls = self._fake_render()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", AsyncMock()),
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        # The route lists once with variants and hands that snapshot to the
        # renderer, which must not re-list.
        client.assets.versions.list.assert_awaited_once()
        assert client.assets.versions.list.call_args.kwargs["include"] == ["variants"]
        assert render_calls[0][3] is versions

    @pytest.mark.anyio
    async def test_put_identity_edit_list_returns_400(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import (
            AssetEditAction,
            AssetEditActionItemDto,
            AssetEditsCreateDto,
            RotateParameters,
        )

        client = self._client([self._version(position=0)])
        emit = AsyncMock()
        with (
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(
                    edits=[
                        AssetEditActionItemDto(
                            action=AssetEditAction.rotate,
                            parameters=RotateParameters(angle=0),
                        )
                    ]
                ),
                client=client,
                current_user=mock_current_user,
            )
        # A non-empty list reducing to no transformation must not commit a
        # lossy re-encode that reads back as zero edits; "remove all edits"
        # is DELETE on this route.
        assert exc_info.value.status_code == 400
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_cdn_open_failure_maps_to_502(
        self, sample_uuid, mock_current_user
    ):
        import httpx

        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        client = self._client([self._version(position=0)])
        fake_render, _ = self._fake_render(error=httpx.ConnectError("boom"))
        emit = AsyncMock()
        with (
            patch("routers.api.assets.render_asset_edit", fake_render),
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        assert exc_info.value.status_code == 502
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        emit.assert_not_awaited()

    @pytest.mark.anyio
    async def test_put_chain_without_edit_base_returns_502(
        self, sample_uuid, mock_current_user
    ):
        from routers.api.assets import apply_asset_edits
        from routers.immich_models import AssetEditsCreateDto

        # A root whose kind claims "edit" leaves the chain with no non-edit
        # base: tip selection succeeds but select_edit_base cannot.
        client = self._client([self._version(position=0, kind="edit")])
        emit = AsyncMock()
        with (
            patch("routers.api.assets.emit_user_event", emit),
            pytest.raises(HTTPException) as exc_info,
        ):
            await apply_asset_edits(
                id=sample_uuid,
                request=AssetEditsCreateDto(edits=self._crop_edits()),
                client=client,
                current_user=mock_current_user,
            )
        assert exc_info.value.status_code == 502
        client.assets.versions.with_raw_response.append.assert_not_awaited()
        emit.assert_not_awaited()
