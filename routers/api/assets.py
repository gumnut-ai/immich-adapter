import asyncio
import base64
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched
from typing import Annotated, Any, Literal, NamedTuple, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import sentry_sdk
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse, StreamingResponse
from gumnut import AsyncGumnut, NotFoundError
from gumnut.types.asset_bulk_update_assets_params import Update, UpdateChange
from gumnut.types.asset_response import AssetResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Message

from config.settings import Settings, get_settings
from routers.api.constants import (
    GUMNUT_API_MAX_BULK_IDS,
    GUMNUT_API_MAX_PAGE_SIZE,
    GUMNUT_UPLOAD_DEVICE_ID,
)
from routers.api.sync.converters import gumnut_asset_to_sync_asset_v2
from routers.immich_models import (
    AssetBulkDeleteDto,
    AssetBulkUpdateDto,
    AssetBulkUploadCheckDto,
    AssetBulkUploadCheckResponseDto,
    AssetCopyDto,
    AssetEditActionItemResponseDto,
    AssetEditsCreateDto,
    AssetEditsResponseDto,
    AssetJobsDto,
    AssetMediaResponseDto,
    AssetMediaSize,
    AssetMediaStatus,
    AssetMetadataResponseDto,
    AssetMetadataUpsertDto,
    AssetOcrResponseDto,
    AssetResponseDto,
    AssetStatsResponseDto,
    AssetTypeEnum,
    AssetVisibility,
    SyncAssetEditV1,
    UpdateAssetDto,
    UserResponseDto,
)
from routers.utils.asset_conversion import (
    ASSET_INCLUDE,
    ASSET_INCLUDE_METADATA_ONLY,
    build_asset_upload_ready_payload,
    convert_gumnut_asset_to_immich,
    mime_type_to_asset_type,
    resolve_created_at,
)
from routers.utils.asset_edit_conversion import (
    AssetEditValidationError,
    UnsupportedEditRecipeError,
    immich_edits_to_recipe,
    recipe_to_immich_edits,
)
from routers.utils.asset_version_chain import (
    InvalidVersionChainError,
    VersionLike,
    is_edit_kind,
    is_edit_version,
    select_current,
    select_edit_base,
    select_root,
)
from routers.utils.cdn_client import (
    DEFAULT_FORWARDED_HEADERS,
    CDNAssetNotFound,
    stream_from_cdn,
)
from routers.utils.current_user import get_current_user, get_current_user_id
from routers.utils.error_mapping import invalid_chain_error, map_gumnut_error
from routers.utils.gumnut_client import (
    forget_bound_library_if_gone,
    get_authenticated_gumnut_client,
    get_current_library_id,
)
from routers.utils.gumnut_id_conversion import (
    safe_uuid_from_asset_id,
    uuid_to_gumnut_asset_id,
)
from routers.utils.rating import (
    FAVORITE_RATING,
    rating_extra_query,
    rating_filter_values,
)
from routers.utils.stack_conversion import build_asset_stack_summary, hydrate_stack
from routers.utils.thumbnail_cache import (
    ThumbnailCacheContext,
    get_thumbnail_cache_bypass_reason,
    get_thumbnail_cache_context,
    get_video_cache_context,
)
from services.asset_edit_renderer import (
    EditRenderError,
    EditRenderInputError,
    EditRenderLimitError,
    render_asset_edit,
)
from services.streaming_form_parser import MAX_FIELD_BYTES, MAX_FORM_FIELDS
from services.streaming_upload import StreamingUploadPipeline
from services.thumbnail_cache import (
    CacheBypassReason,
    ThumbnailVariant,
    get_thumbnail_cache,
    opaque_key,
    record_thumbnail_cache_lookup,
    record_thumbnail_cache_refresh,
    record_video_cache_lookup,
    record_video_cache_refresh,
)
from services.upload_announcer import MAX_WAIT_SECONDS, get_upload_announcer
from services.video_cache import VIDEO_METADATA_CACHE_TTL_SECONDS, get_video_cache
from services.websockets import (
    AssetEditReadyV2Payload,
    WebSocketEvent,
    emit_user_event,
    emit_user_event_per_id,
)
from utils.livephoto import is_live_photo_video

logger = logging.getLogger(__name__)

# Non-standard status used when the client hangs up mid-upload. The response is
# never delivered (the socket is already closed) — it exists only to give the
# handler a well-defined return instead of letting ClientDisconnect escape as an
# unhandled 500.
HTTP_499_CLIENT_CLOSED_REQUEST = 499

router = APIRouter(
    prefix="/api/assets",
    tags=["assets"],
    responses={404: {"description": "Not found"}},
)


AssetVariant = Literal["thumbnail", "small", "preview", "fullsize", "original"]

_IMMICH_SIZE_TO_VARIANT: dict[AssetMediaSize, AssetVariant] = {
    AssetMediaSize.fullsize: "fullsize",
    AssetMediaSize.preview: "preview",
    AssetMediaSize.thumbnail: "thumbnail",
}

# Variants that get an `_image` suffix for video assets.
_VIDEO_IMAGE_VARIANTS: frozenset[AssetVariant] = frozenset(
    {"thumbnail", "small", "preview", "fullsize"}
)

# Aspect ratio (width / height) above which a landscape asset's `thumbnail`
# request is upgraded to the larger `small` variant. The Immich web timeline
# is a justified-rows grid where every row renders at a fixed target height
# (~235px). The `thumbnail` variant is 360px on its longest edge, so for a
# landscape asset that 360px is the *width* and the height is only 360/aspect.
# Tiles shorter than the row get upscaled, but a mild upscale is barely
# perceptible — a 16:9 tile (height 360/1.78 ~= 202px) filled to ~235px still
# looks fine, so the 720px `small` bump isn't worth its bandwidth there. Only
# when the asset is wider than 2:1 does the tile get short enough (aspect 2 ->
# 360/2 = 180px) that the upscale visibly softens it; serving the 720px `small`
# keeps those panorama/ultrawide cells crisp at roughly a quarter of the pixels
# of the 1440px `preview`, which is far more resolution than a timeline tile
# needs.
# 2 leaves 16:9/3:2/4:3 on the cheap thumbnail and catches only wider-than-2:1
# panorama/ultrawide assets.
# Portrait assets are unaffected: 360px lands on their height, which already
# meets the row height, so they stay sharp without the bandwidth cost. Tunable.
_LANDSCAPE_SMALL_ASPECT_THRESHOLD = 2.0


def _upgrade_variant_for_aspect(
    variant: AssetVariant, width: int | None, height: int | None
) -> AssetVariant:
    """Upgrade a wide-landscape `thumbnail` request to the `small` variant.

    Only `thumbnail` requests are affected; `small`/`preview`/`fullsize`/
    `original` pass through unchanged. The upgrade applies when the asset is
    landscape (`width > height`) and its aspect ratio exceeds
    `_LANDSCAPE_SMALL_ASPECT_THRESHOLD` (see that constant for the rationale).
    Missing or zero dimensions (the Gumnut API stores `0` for unknown dims) fall
    back to the requested `thumbnail` — a safe default when shape is unknown.

    `width`/`height` are display-space dims (post-rotation), so `width > height`
    means visually landscape. The returned variant still flows through
    `_resolve_variant_key`, so a video upgrade resolves to `small_image`. This
    relies on the backend generating `small`/`small_image` whenever
    `thumbnail`/`thumbnail_image` exists (image variants are resized URLs of the
    same file; a video's still-image variants materialize together); otherwise
    the upgraded request would 404 instead of serving the thumbnail.
    """
    if variant != "thumbnail":
        return variant
    if not width or not height or width <= height:
        return variant
    if width / height > _LANDSCAPE_SMALL_ASPECT_THRESHOLD:
        return "small"
    return variant


def _resolve_variant_key(mime_type: str, variant: AssetVariant) -> str:
    """Return the asset_urls key for the requested variant.

    Video assets expose still-image variants under `_image`-suffixed keys
    (`thumbnail_image`, `preview_image`, `fullsize_image`); images and the
    `original` variant keep the un-suffixed names.
    """
    if mime_type.startswith("video/") and variant in _VIDEO_IMAGE_VARIANTS:
        return f"{variant}_image"
    return variant


async def _retrieve_and_stream_variant(
    asset_uuid: UUID,
    client: AsyncGumnut,
    variant: AssetVariant,
    range_header: str | None = None,
    forwarded_headers: tuple[str, ...] = DEFAULT_FORWARDED_HEADERS,
) -> StreamingResponse:
    """Retrieve asset metadata and stream the requested variant from CDN.

    Args:
        asset_uuid: Immich-format asset UUID.
        client: Authenticated Gumnut client.
        variant: Logical variant name (thumbnail, preview, fullsize, original).
            For video assets the still-image variants resolve to the
            `_image`-suffixed asset_urls keys. A `thumbnail` request for a
            wide-landscape asset is upgraded to `small` (see
            `_upgrade_variant_for_aspect`).
        range_header: Optional Range header for video seeking.
        forwarded_headers: Upstream headers to forward from CDN response.

    Returns:
        StreamingResponse streaming CDN bytes to the Immich client.
    """
    selected = await _retrieve_variant(asset_uuid, client, variant)
    return await stream_from_cdn(
        selected.url,
        selected.mimetype,
        range_header=range_header,
        forwarded_headers=forwarded_headers,
    )


async def _retrieve_variant(
    asset_uuid: UUID, client: AsyncGumnut, variant: AssetVariant
) -> ThumbnailVariant:
    gumnut_asset_id = uuid_to_gumnut_asset_id(asset_uuid)
    # `variants` opts into the non-thumbnail asset_urls rungs (small/preview/
    # fullsize/original and their video `_image` equivalents). Once the API
    # trims asset_urls to the thumbnail rung for callers that omit it, every
    # non-thumbnail size served here would 404 without this.
    asset = await client.assets.retrieve(gumnut_asset_id, include=["variants"])

    variant = _upgrade_variant_for_aspect(variant, asset.width, asset.height)
    variant_key = _resolve_variant_key(asset.mime_type, variant)

    if not asset.asset_urls or variant_key not in asset.asset_urls:
        logger.warning(
            "Asset variant not available",
            extra={"variant": variant_key, "asset_id": gumnut_asset_id},
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Asset variant '{variant_key}' not available",
        )

    variant_info = asset.asset_urls[variant_key]
    return ThumbnailVariant(
        variant_info.url,
        variant_info.mimetype,
        asset.thumbhash if isinstance(asset.thumbhash, str) else None,
        resolve_created_at(asset),
    )


# Preserve filenames when proxying downloads.
_ORIGINAL_DOWNLOAD_FORWARDED_HEADERS = DEFAULT_FORWARDED_HEADERS + (
    "content-disposition",
)


async def _stream_exact_original(
    asset_uuid: UUID,
    client: AsyncGumnut,
    range_header: str | None = None,
) -> StreamingResponse:
    """Stream the unique position-zero version's uploaded bytes.

    This is deliberately the root, not the edit renderer's base: Immich's
    *Download original* and backup tools expect the upload for every asset it
    reports as edited. An invalid chain returns 502 rather than substituting
    another rendering.
    """
    gumnut_asset_id = uuid_to_gumnut_asset_id(asset_uuid)
    versions = await client.assets.versions.list(gumnut_asset_id, include=["variants"])

    try:
        root = select_root(versions, asset_id=gumnut_asset_id)
    except InvalidVersionChainError:
        raise invalid_chain_error()

    original = (root.version_urls or {}).get("original")
    if original is None:
        logger.warning(
            "Asset original version bytes not available",
            extra={"asset_id": gumnut_asset_id, "version_id": root.id},
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Asset variant 'original' not available",
        )

    return await stream_from_cdn(
        original.url,
        root.mime_type,
        range_header=range_header,
        forwarded_headers=_ORIGINAL_DOWNLOAD_FORWARDED_HEADERS,
    )


async def _stream_edit_base_variant(
    asset_uuid: UUID,
    client: AsyncGumnut,
    variant: AssetVariant,
) -> StreamingResponse:
    """Stream a display variant of the edit-base version (the un-edited rendering).

    An ``edited=false`` media request must serve the rendering the saved edit
    recipe was authored against: Immich's editor loads it as the canvas base
    and re-applies the recipe client-side, so serving the current (already
    rendered) edit would double-apply the recipe on screen. The base is
    ``select_edit_base``'s highest-position non-edit version — for an asset
    with no edit that is the current rendering, so the response matches the
    ``edited=true`` path. An invalid chain returns 502 rather than
    substituting another rendering.
    """
    selected = await _retrieve_edit_base_variant(asset_uuid, client, variant)
    return await stream_from_cdn(selected.url, selected.mimetype)


async def _retrieve_edit_base_variant(
    asset_uuid: UUID, client: AsyncGumnut, variant: AssetVariant
) -> ThumbnailVariant:
    gumnut_asset_id = uuid_to_gumnut_asset_id(asset_uuid)
    versions = await client.assets.versions.list(gumnut_asset_id, include=["variants"])

    try:
        base = select_edit_base(versions, asset_id=gumnut_asset_id)
    except InvalidVersionChainError:
        raise invalid_chain_error()

    variant = _upgrade_variant_for_aspect(variant, base.width, base.height)
    variant_key = _resolve_variant_key(base.mime_type, variant)

    variant_info = (base.version_urls or {}).get(variant_key)
    if variant_info is None:
        logger.warning(
            "Asset base-version variant not available",
            extra={
                "variant": variant_key,
                "asset_id": gumnut_asset_id,
                "version_id": base.id,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Asset variant '{variant_key}' not available",
        )

    return ThumbnailVariant(variant_info.url, variant_info.mimetype)


def _immich_checksum_to_base64(checksum: str) -> str:
    """
    Convert an Immich checksum (hex or base64) to base64 format for Gumnut.

    Immich clients send SHA-1 checksums as either:
    - 40-character hex strings (from web client)
    - 28-character base64 strings (from mobile clients)

    Gumnut expects base64-encoded checksums.

    Note: Invalid hex checksums are handled silently to match Immich server behavior.
    JavaScript's Buffer.from(str, 'hex') silently produces empty/garbage output for
    invalid input, so we do the same here. This results in false negatives (failing
    to detect duplicates) rather than request failures.
    """
    if len(checksum) == 28:
        # Already base64 encoded
        return checksum
    else:
        # Hex encoded - convert to base64
        try:
            checksum_bytes = bytes.fromhex(checksum)
        except ValueError as e:
            # Match Immich server behavior: invalid hex produces empty buffer
            # This will cause duplicate detection to fail silently (false negative)
            logger.warning(
                f"Invalid hex checksum '{checksum}': {e}. "
                "Returning empty checksum to match Immich server behavior."
            )
            checksum_bytes = b""
        return base64.b64encode(checksum_bytes).decode("ascii")


@router.post("/bulk-upload-check")
async def bulk_upload_check(
    request: AssetBulkUploadCheckDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> AssetBulkUploadCheckResponseDto:
    """
    Check which assets from a bulk upload already exist in Gumnut.
    """

    results = []
    # Build a map to avoid converting each checksum twice
    checksum_to_b64 = {
        asset.checksum: _immich_checksum_to_base64(asset.checksum)
        for asset in request.assets
    }

    existing_assets_response = await client.assets.check_existence(
        checksum_sha1s=list(checksum_to_b64.values())
    )

    b64_to_existing_asset = {
        existing_asset.checksum_sha1: existing_asset
        for existing_asset in existing_assets_response.assets
        if existing_asset.checksum_sha1
    }

    for asset in request.assets:
        existing_asset = b64_to_existing_asset.get(checksum_to_b64[asset.checksum])
        if existing_asset:
            results.append(
                {
                    "id": asset.id,
                    "action": "reject",
                    "reason": "duplicate",
                    "assetId": str(safe_uuid_from_asset_id(existing_asset.id)),
                    "isTrashed": False,
                }
            )
        else:
            results.append({"id": asset.id, "action": "accept"})

    return AssetBulkUploadCheckResponseDto(results=results)


def _parse_datetime(value: str | None, fallback: datetime) -> datetime:
    """Parse an ISO 8601 datetime string, falling back to the given default."""
    if not value:
        return fallback
    try:
        # The replace also accepts a date-only value with Z, which fromisoformat
        # rejects on its own.
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
        # Normalize naive datetimes to match the fallback's timezone
        if dt.tzinfo is None and fallback.tzinfo is not None:
            dt = dt.replace(tzinfo=fallback.tzinfo)
        return dt
    except ValueError, AttributeError:
        return fallback


class UploadFields(NamedTuple):
    file_created_at: datetime
    file_modified_at: datetime


def _extract_upload_fields(fields: dict[str, str]) -> UploadFields:
    """Extract and validate common upload fields from a form data dict.

    Raises ValueError if required fields are missing.
    """
    file_created_at_str = fields.get("fileCreatedAt", "")

    if not file_created_at_str:
        raise ValueError("Missing required field: fileCreatedAt")

    file_modified_at_str = fields.get("fileModifiedAt") or None
    file_created_at = _parse_datetime(file_created_at_str, datetime.now(UTC))
    file_modified_at = _parse_datetime(file_modified_at_str, file_created_at)

    return UploadFields(file_created_at, file_modified_at)


async def _emit_upload_event(
    event: WebSocketEvent, gumnut_asset: AssetResponse, current_user: UserResponseDto
) -> None:
    """Emit UPLOAD_SUCCESS (web) or ASSET_UPLOAD_READY_V1 (mobile)."""
    try:
        payload = (
            convert_gumnut_asset_to_immich(gumnut_asset, current_user)
            if event == WebSocketEvent.UPLOAD_SUCCESS
            else build_asset_upload_ready_payload(gumnut_asset, current_user.id)
        )
        await emit_user_event(event, current_user.id, payload)
    except Exception as ws_error:
        logger.warning(
            "Failed to emit WebSocket event after upload",
            extra={
                "gumnut_id": getattr(gumnut_asset, "id", "unknown"),
                "error": str(ws_error),
            },
        )


def _schedule_upload_events(
    gumnut_asset: AssetResponse,
    current_user: UserResponseDto,
) -> None:
    """Schedule the WebSocket events for a successful upload.

    Immich web shows a thumbnail that fails to load as broken until the page is
    reloaded, so its event waits for the thumbnail. Mobile loads a failed
    thumbnail again, and a late event would overwrite newer data in its
    database, so its event does not wait. The HTTP response never waits.
    """
    try:
        announcer = get_upload_announcer()
        announcer.announce_now(
            partial(
                _emit_upload_event,
                WebSocketEvent.ASSET_UPLOAD_READY_V1,
                gumnut_asset,
                current_user,
            )
        )
        thumbnail = (gumnut_asset.asset_urls or {}).get(
            _resolve_variant_key(gumnut_asset.mime_type, "thumbnail")
        )
        announcer.announce_when_ready(
            gumnut_asset.id,
            thumbnail.url if thumbnail else None,
            partial(
                _emit_upload_event,
                WebSocketEvent.UPLOAD_SUCCESS,
                gumnut_asset,
                current_user,
            ),
        )
    except Exception:
        # The upload is already stored; failing the request would repeat it.
        logger.warning(
            "Failed to schedule WebSocket events after upload",
            extra={"gumnut_id": getattr(gumnut_asset, "id", "unknown")},
            exc_info=True,
        )


async def _mark_upload_running() -> AsyncIterator[None]:
    """Lets a stop wait for this upload, so it is still announced."""
    with get_upload_announcer().upload_running():
        yield


@router.post(
    "",
    status_code=201,
    dependencies=[Depends(_mark_upload_running)],
    response_model=AssetMediaResponseDto,
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {"$ref": "#/components/schemas/AssetMediaCreateDto"}
                }
            }
        }
    },
    responses={
        200: {
            "model": AssetMediaResponseDto,
            "description": "Duplicate asset detected",
        }
    },
)
async def upload_asset(
    request: Request,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    library_id: str | None = Depends(get_current_library_id),
) -> AssetMediaResponseDto | JSONResponse:
    """
    Upload an asset using the Gumnut SDK.
    Creates a new asset in Gumnut from the provided asset data.
    Returns 201 on success, 200 if the asset is a duplicate.

    Uses a dual-path strategy:
    - Small files (below threshold): buffered via Starlette's UploadFile
    - Large files (above threshold): streamed directly to the Gumnut API
    """
    threshold = settings.streaming_upload_threshold_bytes

    raw_cl = request.headers.get("content-length")
    try:
        content_length: int | None = int(raw_cl) if raw_cl is not None else None
    except ValueError:
        content_length = None

    # Only stream when we know the size exceeds the threshold (or threshold is 0
    # to force streaming). Missing/invalid Content-Length and chunked transfers
    # fall through to the buffered path to preserve live photo detection, which
    # requires file seeks incompatible with streaming.
    use_streaming = threshold == 0 or (
        content_length is not None and content_length > threshold
    )

    strategy = "streaming" if use_streaming else "buffered"
    logger.info(
        "Upload strategy: %s",
        strategy,
        extra={
            "strategy": strategy,
            "content_length": content_length,
            "threshold": threshold,
        },
    )

    try:
        if use_streaming:
            return await _upload_streaming(
                request,
                client,
                current_user,
                settings.gumnut_api_base_url,
                library_id,
            )
        if content_length is None:
            # The threshold bounds a buffered body with a Content-Length; one
            # without (immich-go sends chunked bodies) needs its own bound.
            request = _limit_body(request, _UPLOAD_WITHOUT_LENGTH_MAX_BYTES)
        return await _upload_buffered(request, client, current_user, library_id)
    except ClientDisconnect:
        # The client hung up before finishing the upload (mobile backgrounding,
        # cancel, network blip). The connection is gone, so there's no one to
        # receive a response — treat it as a normal aborted upload rather than
        # letting it surface as an unhandled 500.
        logger.info(
            "Client disconnected during %s upload before it completed",
            strategy,
            extra={"strategy": strategy},
        )
        return JSONResponse(
            content={"detail": "Client disconnected before upload completed"},
            status_code=HTTP_499_CLIENT_CLOSED_REQUEST,
        )


_GIB = 1024**3

# Cap on a buffered upload body sent without a Content-Length, which is spooled
# to local disk as it arrives. Render documents no size for an instance's
# ephemeral disk, only that exceeding it gets the instance evicted; the one
# reported figure is about 2 GB. 1 GiB keeps one upload to about half of that;
# several concurrent large uploads can still exceed it.
_UPLOAD_WITHOUT_LENGTH_MAX_BYTES = 1 * _GIB


def _limit_body(request: Request, limit: int) -> Request:
    """Wrap `request` in a new Request whose body reads raise a 413 once more
    than `limit` bytes have arrived."""
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                logger.warning(
                    "Upload body without a Content-Length is over the limit",
                    extra={"body_limit_bytes": limit},
                )
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=(
                        "Uploads sent without a Content-Length are limited to "
                        f"{limit // _GIB} GiB"
                    ),
                )
        return message

    return Request(request.scope, receive)


async def _upload_buffered(
    request: Request,
    client: AsyncGumnut,
    current_user: UserResponseDto,
    library_id: str | None,
) -> AssetMediaResponseDto | JSONResponse:
    """Standard buffered upload path — Starlette spools file to /tmp."""
    # Immich clients send at most two files: assetData, plus sidecarData when
    # immich-go has an XMP sidecar. The sidecar is accepted and ignored.
    async with request.form(
        max_files=2, max_fields=MAX_FORM_FIELDS, max_part_size=MAX_FIELD_BYTES
    ) as form:
        asset_data_raw = form.get("assetData")
        # Duck-type check: Starlette's UploadFile may not pass isinstance against
        # FastAPI's UploadFile in all environments, so fall back to attribute check.
        if not (
            hasattr(asset_data_raw, "filename")
            and getattr(asset_data_raw, "filename", None)
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="File has no filename",
            )
        asset_data = cast(UploadFile, asset_data_raw)

        # Convert Starlette form values to plain strings for shared helper
        fields = {key: str(value) for key, value in form.items() if key != "assetData"}
        try:
            file_created_at, file_modified_at = _extract_upload_fields(fields)
        except ValueError as ve:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(ve),
            )

        # Synthesize the device fields the Gumnut API requires (see
        # GUMNUT_UPLOAD_DEVICE_ID).
        device_asset_id = str(uuid4())

        try:
            # Drop iOS live photo .MOV files — they upload as separate video files
            # that would become orphan assets since Gumnut doesn't support live photos.
            filename_lower = (asset_data.filename or "").lower()
            may_be_video = (
                asset_data.content_type and asset_data.content_type.startswith("video/")
            ) or filename_lower.endswith((".mov", ".mp4", ".m4v"))
            if may_be_video and is_live_photo_video(asset_data.file):
                logger.info(
                    "Dropping iOS live photo video",
                    extra={
                        "upload_filename": asset_data.filename,
                        "content_type": asset_data.content_type,
                    },
                )
                return AssetMediaResponseDto(
                    id=uuid4(),
                    status=AssetMediaStatus.created,
                )

            await asset_data.seek(0)
            with sentry_sdk.start_span(
                op="http.client", name="gumnut.assets.create"
            ) as span:
                span.set_data("upload.filename", asset_data.filename)
                span.set_data("upload.content_type", asset_data.content_type)
                span.set_data("upload.strategy", "buffered")
                # Use with_raw_response to access the HTTP status code:
                # The Gumnut API returns 200 for duplicates, 201 for new assets,
                # but the SDK parses both into the same AssetResponse type.
                raw_response = await client.assets.with_raw_response.create(
                    asset_data=(
                        asset_data.filename,
                        asset_data.file,
                        asset_data.content_type,
                    ),
                    device_asset_id=device_asset_id,
                    device_id=GUMNUT_UPLOAD_DEVICE_ID,
                    file_created_at=file_created_at,
                    file_modified_at=file_modified_at,
                    library_id=library_id,
                )

            gumnut_asset = await raw_response.parse()
            asset_uuid = safe_uuid_from_asset_id(gumnut_asset.id)

            if raw_response.status_code == status.HTTP_200_OK:
                return JSONResponse(
                    content={
                        "id": str(asset_uuid),
                        "status": AssetMediaStatus.duplicate.value,
                    },
                    status_code=status.HTTP_200_OK,
                )

            _schedule_upload_events(gumnut_asset, current_user)

            return AssetMediaResponseDto(id=asset_uuid, status=AssetMediaStatus.created)

        except Exception as e:
            raise map_gumnut_error(
                e,
                "Failed to upload asset",
                extra={
                    "upload_filename": asset_data.filename,
                    "content_type": asset_data.content_type,
                    "device_asset_id": device_asset_id,
                    "strategy": "buffered",
                },
                exc_info=True,
            ) from e


async def _upload_streaming(
    request: Request,
    client: AsyncGumnut,
    current_user: UserResponseDto,
    api_base_url: str,
    library_id: str | None,
) -> AssetMediaResponseDto | JSONResponse:
    """Streaming upload path — pipes file data to the Gumnut API without buffering.

    Note: requires the multipart form field fileCreatedAt to precede the file
    part. All known Immich clients send fields first. Clients that send the file
    before fields will receive a 422 error; those uploads fall below the
    streaming threshold in practice, so they use the buffered path.
    """
    jwt_token = getattr(request.state, "jwt_token", None)
    if not jwt_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    pipeline: StreamingUploadPipeline | None = None
    try:
        pipeline = StreamingUploadPipeline(request, api_base_url, jwt_token, library_id)
        result = await pipeline.execute(_extract_upload_fields)

        asset_id = result.get("id", "")

        if pipeline.last_status_code is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Streaming pipeline did not capture upstream status code",
            )
        http_status = pipeline.last_status_code

        if http_status == status.HTTP_200_OK:
            if not asset_id:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Duplicate response from upstream missing asset ID",
                )
            dup_uuid = safe_uuid_from_asset_id(asset_id)
            return JSONResponse(
                content={
                    "id": str(dup_uuid),
                    "status": AssetMediaStatus.duplicate.value,
                },
                status_code=status.HTTP_200_OK,
            )

        asset_uuid = safe_uuid_from_asset_id(asset_id)

        # Fetch asset metadata for WebSocket events (lightweight GET, no image bytes)
        try:
            gumnut_asset = await client.assets.retrieve(asset_id, include=ASSET_INCLUDE)
            _schedule_upload_events(gumnut_asset, current_user)
        except Exception as ws_err:
            logger.warning(
                "Failed to emit WebSocket events for streaming upload",
                extra={"asset_id": asset_id, "error": str(ws_err)},
            )

        return AssetMediaResponseDto(id=asset_uuid, status=AssetMediaStatus.created)

    except HTTPException:
        # The pipeline posts through its own HTTP client, so the shared
        # response hook never sees this upload's 404; forward it here.
        if pipeline and pipeline.last_status_code and pipeline.last_error_detail:
            await forget_bound_library_if_gone(
                pipeline.last_status_code, pipeline.last_error_detail
            )
        raise
    except ClientDisconnect:
        # Let the disconnect propagate to upload_asset's handler instead of
        # mapping it to a 500/502 — the client is already gone.
        raise
    except (ValueError, ValidationError) as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        )
    except TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT, detail="Upload timed out"
        )
    except httpx.HTTPError as e:
        logger.exception(
            "Streaming upload connection error",
            extra={"error": str(e), "strategy": "streaming"},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Upload failed"
        )
    except Exception as e:
        log_extra = {"strategy": "streaming"}
        if pipeline is not None:
            form_parser = pipeline.form_parser
            if form_parser.filename:
                log_extra["upload_filename"] = form_parser.filename
            if form_parser.content_type:
                log_extra["content_type"] = form_parser.content_type

        raise map_gumnut_error(
            e,
            "Failed to upload asset",
            extra=log_extra,
            exc_info=True,
        ) from e


def _resolve_timezone(tz_name: str) -> ZoneInfo:
    """Resolve an IANA timezone name, mapping bad input to 422.

    `ZoneInfo()` raises `ValueError` for malformed keys (empty string,
    absolute paths, non-normalized paths like "../..") and
    `ZoneInfoNotFoundError` for well-formed-but-unknown zones; both must
    surface as the 422 the rest of this module uses rather than an uncaught
    500.
    """
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid timeZone: {tz_name!r}",
        ) from exc


def _combine_datetime_with_timezone(dt: datetime, tz_name: str) -> datetime:
    """Apply an IANA timezone to a parsed `dateTimeOriginal`.

    The Immich bulk DTO carries `timeZone` as an IANA name (e.g.
    `America/Los_Angeles`). The Gumnut API encodes the offset directly into
    `original_datetime`, so we localize wall-clock here. Aware inputs are
    re-anchored: the wall-clock components are preserved and re-tagged with
    the new tz, matching Immich's "interpret these clock digits in this zone"
    UX (the modal sends a naive `dateTimeOriginal` when `timeZone` is set,
    but we handle aware too for safety).
    """
    return dt.replace(tzinfo=_resolve_timezone(tz_name))


class _RelativeShift(NamedTuple):
    """Shift each asset's existing `original_datetime` by a fixed number of
    minutes (`dateTimeRelative`).

    Immich applies `dateTimeRelative` as a minute offset (its
    `updateDateTimeOriginal` adds `${delta} minute`::interval in both v2.7.5
    and v3.0), so the adapter matches that unit — the DTO's field description
    ("seconds") is a known upstream doc-string error.
    """

    relative_minutes: float

    def apply(self, current: datetime) -> datetime:
        return current + timedelta(minutes=self.relative_minutes)


class _ReinterpretTimezone(NamedTuple):
    """Re-anchor each asset's existing wall-clock to a zone (standalone
    `timeZone`): preserve the clock digits, swap the tzinfo, exactly as
    `_combine_datetime_with_timezone` does for the absolute path."""

    tz: ZoneInfo

    def apply(self, current: datetime) -> datetime:
        return current.replace(tzinfo=self.tz)


# A per-asset `original_datetime` rewrite that depends on each asset's current
# value, so the handler must read the batch before writing. A tagged union so
# each mode's field is non-optional — the "exactly one mode" invariant lives in
# the type rather than a runtime assert.
_PerAssetDatetime = _RelativeShift | _ReinterpretTimezone


class _BulkMetadataChange(NamedTuple):
    """The two inputs a bulk update is split into.

    - `base` — fields identical across every id (homogeneous); may be empty.
    - `transform` — an optional per-asset `original_datetime` rewrite that needs
      each asset's current value read first, or `None`.
    """

    base: dict[str, Any]
    transform: _PerAssetDatetime | None


def _build_bulk_metadata_change(
    request: AssetBulkUpdateDto,
) -> _BulkMetadataChange:
    """Split an `AssetBulkUpdateDto` into the two bulk-update inputs.

    Returns a `_BulkMetadataChange(base, transform)`:

    - `base` — fields identical across every id (homogeneous):
      `description`, favorite/rating, paired `latitude` + `longitude`, and an
      absolute `original_datetime` (from `dateTimeOriginal`, optionally
      localized by a paired `timeZone`). May be empty.
    - `transform` — a per-asset `original_datetime` rewrite that needs each
      asset's current value read first (`dateTimeRelative`, or standalone
      `timeZone` without `dateTimeOriginal`), or `None`. See
      `_PerAssetDatetime`.

    Mirrors `_build_metadata_patch` for the single-asset path: uses
    `model_fields_set` to distinguish "field omitted" from "field explicitly
    null" and validates paired lat/lon adapter-side. Explicit `null` for
    `dateTimeRelative` / `timeZone` is treated as "field not set" — clients
    send null for fields they don't intend to change — so the per-asset
    rewrites only trigger on non-null values.

    Favorite and rating map onto the same backend rating dial; explicit rating
    wins when both are present. Out-of-scope DTO fields (`visibility`,
    `duplicateId`) are silently ignored.

    The three datetime modes (absolute `dateTimeOriginal`, relative
    `dateTimeRelative`, standalone `timeZone` reinterpret) are mutually
    exclusive; combining them is rejected with 422 since the intended result
    would be ambiguous.
    """
    provided = request.model_fields_set

    has_absolute_dt = "dateTimeOriginal" in provided
    relative = request.dateTimeRelative if "dateTimeRelative" in provided else None
    tz_name = request.timeZone if "timeZone" in provided else None

    transform: _PerAssetDatetime | None = None
    base: dict[str, Any] = {}

    # The three datetime modes are mutually exclusive.
    if relative is not None and has_absolute_dt:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="dateTimeRelative and dateTimeOriginal cannot be combined",
        )
    if relative is not None and tz_name is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="dateTimeRelative and timeZone cannot be combined",
        )

    if relative is not None:
        # Per-asset minute-shift; needs each asset's current datetime.
        transform = _RelativeShift(relative_minutes=relative)
    elif tz_name is not None and not has_absolute_dt:
        # Standalone timeZone reinterprets each asset's existing wall-clock;
        # resolve the zone eagerly so a bad name 422s before any read.
        transform = _ReinterpretTimezone(tz=_resolve_timezone(tz_name))
    elif has_absolute_dt:
        # Absolute datetime (optionally localized) is the same for every id.
        parsed = _parse_update_original_datetime(request.dateTimeOriginal)
        if parsed is not None and tz_name is not None:
            parsed = _combine_datetime_with_timezone(parsed, tz_name)
        base["original_datetime"] = parsed

    if "description" in provided:
        base["description"] = request.description

    has_rating, rating = _rating_change(request)
    if has_rating:
        base["rating"] = rating

    lat_set = "latitude" in provided
    lon_set = "longitude" in provided
    if lat_set != lon_set:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="latitude and longitude must be provided together",
        )
    if lat_set and lon_set:
        if (request.latitude is None) != (request.longitude is None):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="latitude and longitude must be cleared together",
            )
        base["latitude"] = request.latitude
        base["longitude"] = request.longitude

    return _BulkMetadataChange(base, transform)


@router.put("", status_code=204)
async def update_assets(
    request: AssetBulkUpdateDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> Response:
    """Bulk-update asset metadata.

    Wires Immich's `PUT /api/assets` to the Gumnut API `bulk_update_assets`
    call, which accepts heterogeneous per-item `change` dicts.

    In-scope fields: `description`, favorite/rating, paired `latitude` +
    `longitude`, and the capture time via one of three mutually exclusive
    datetime modes:

    - absolute `dateTimeOriginal` (optionally localized by a paired
      `timeZone`) — identical for every id, so it's replicated as a single
      homogeneous `change`;
    - `dateTimeRelative` — a per-asset minute-shift (matching Immich, whose
      server applies this field as minutes); and
    - standalone `timeZone` — reinterpret each asset's existing wall-clock in
      the given zone.

    The two per-asset modes need each asset's *current* `original_datetime`,
    so the handler reads the chunk first (`client.assets.list(state="all",
    ids=...)`) and builds a per-item `change`. This is the "bulk GET + bulk
    PATCH" shape: one read and one write per chunk, not a fan-out of per-asset
    GETs. `state="all"` so trashed assets are read too: the homogeneous path
    forwards every id to `bulk_update_assets` regardless of trash state, and the
    default live-only filter would otherwise silently drop trashed ids from the
    read — leaving the per-asset modes asymmetrically skipping them. Assets with
    no existing `original_datetime` (and ids not returned by the read) are
    skipped for the datetime rewrite — if they carry no other in-scope field
    they drop out of the write entirely. There is a small read-then-write
    window in which an asset's datetime could change between the two calls.

    Favorite writes 5/0; explicit rating writes 0-5 and wins when both fields
    are present. `visibility` and `duplicateId` remain accepted no-ops.
    Conflicting datetime modes are rejected with 422 — see
    `_build_bulk_metadata_change`.

    No WebSocket events are emitted on success: `bulk_update_assets` returns
    no per-asset payload, so we don't have post-update assets to mirror the
    single-asset path's `ASSET_UPDATE` payload cheaply (the per-asset read
    above is pre-update state for the datetime modes only). Clients fall back
    to refresh on next sync.

    Calls are capped at ``GUMNUT_API_MAX_BULK_IDS`` items, so larger requests
    are split into chunks. The Gumnut API guarantees per-call atomicity (a
    single chunk either fully commits or writes nothing), but that guarantee
    does not extend across chunks: a failure on chunk N (N ≥ 2) leaves chunks
    1..N-1 already committed, with no compensating rollback and no per-chunk
    error report — the exception propagates as one 5xx. Consistent with
    `_bulk_permanent_delete` / `_bulk_trash`.
    """
    if not request.ids:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    base_change, transform = _build_bulk_metadata_change(request)
    if not base_change and transform is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    for chunk in batched(request.ids, GUMNUT_API_MAX_BULK_IDS):
        gumnut_ids = [uuid_to_gumnut_asset_id(uid) for uid in chunk]
        updates: list[Update]

        if transform is None:
            sdk_change = cast(UpdateChange, base_change)
            updates = [{"id": gid, "change": sdk_change} for gid in gumnut_ids]
        else:
            # Per-asset datetime rewrite: read current values, then write.
            # state="all" so trashed assets aren't silently dropped from the
            # read (and thus the rewrite) — the homogeneous path above forwards
            # them regardless, so the per-asset path must too.
            page = await client.assets.list(
                state="all",
                ids=gumnut_ids,
                limit=len(gumnut_ids),
                # Only `metadata.original_datetime` is read below.
                include=ASSET_INCLUDE_METADATA_ONLY,
            )
            current_by_id = {
                asset.id: asset.metadata.original_datetime
                for asset in page.data
                if asset.metadata is not None
            }
            updates = []
            for gid in gumnut_ids:
                change = dict(base_change)
                current = current_by_id.get(gid)
                if current is not None:
                    change["original_datetime"] = transform.apply(current)
                if change:
                    updates.append({"id": gid, "change": cast(UpdateChange, change)})
            if not updates:
                continue

        await client.assets.bulk_update_assets(updates=updates)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("", status_code=204)
async def delete_assets(
    request: AssetBulkDeleteDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user_id: UUID = Depends(get_current_user_id),
) -> Response:
    """
    Delete multiple assets, branching on the Immich `force` flag.

    - ``force=True`` permanently deletes via the SDK's bulk
      ``assets.delete_list``. Emits one ``on_asset_delete`` per id — Immich's
      wire shape is single-id-per-event for permanent deletes.
    - ``force=False`` or absent (Immich's native default) soft-deletes via the
      SDK's bulk ``assets.trash``. Emits a single batched ``on_asset_trash``
      event per chunk carrying the full id array.

    The backend bulk endpoints are idempotent — already-trashed or already-purged
    rows are skipped without erroring — so the previous per-id 404 swallowing
    is not needed. Bulk failures (validation, transport, 5xx) propagate to the
    client via the global ``GumnutError`` handler.
    """
    if not request.ids:
        return Response(status_code=204)

    if request.force:
        await _bulk_permanent_delete(client, request.ids, str(current_user_id))
    else:
        await _bulk_trash(client, request.ids, str(current_user_id))

    return Response(status_code=204)


async def _bulk_permanent_delete(
    client: AsyncGumnut,
    asset_uuids: list[UUID],
    user_id: str,
) -> None:
    """Bulk hard-delete; emits one on_asset_delete per id."""
    for chunk in batched(asset_uuids, GUMNUT_API_MAX_BULK_IDS):
        gumnut_ids = [uuid_to_gumnut_asset_id(uid) for uid in chunk]
        await client.assets.delete_list(ids=gumnut_ids)
        # A late upload event would put the asset back in the web timeline.
        get_upload_announcer().forget(gumnut_ids)
        await emit_user_event_per_id(
            WebSocketEvent.ASSET_DELETE,
            user_id,
            (str(asset_uuid) for asset_uuid in chunk),
        )


async def _bulk_trash(
    client: AsyncGumnut,
    asset_uuids: list[UUID],
    user_id: str,
) -> None:
    """Bulk soft-delete; emits one batched on_asset_trash per chunk."""
    for chunk in batched(asset_uuids, GUMNUT_API_MAX_BULK_IDS):
        gumnut_ids = [uuid_to_gumnut_asset_id(uid) for uid in chunk]
        await client.assets.trash(ids=gumnut_ids)
        # A late upload event would put the asset back in the web timeline.
        get_upload_announcer().forget(gumnut_ids)
        chunk_uuid_strs = [str(uid) for uid in chunk]
        await emit_user_event(
            WebSocketEvent.ASSET_TRASH,
            user_id,
            chunk_uuid_strs,
        )


@router.get("/statistics")
async def get_asset_statistics(
    isFavorite: bool = Query(default=None, alias="isFavorite"),
    isTrashed: bool = Query(default=None, alias="isTrashed"),
    visibility: AssetVisibility = Query(default=None, alias="visibility"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> AssetStatsResponseDto:
    """
    Get asset statistics from Gumnut.
    Counts total assets and categorizes them by type (images vs videos) using mime_type.
    """

    list_kwargs: dict[str, Any] = {"limit": GUMNUT_API_MAX_PAGE_SIZE}
    if isTrashed:
        list_kwargs["state"] = "trashed"
    extra_query = rating_extra_query(rating_filter_values(is_favorite=isFavorite))
    if extra_query is not None:
        list_kwargs["extra_query"] = extra_query

    gumnut_assets = client.assets.list(**list_kwargs)

    total_assets = 0
    image_count = 0
    video_count = 0

    async for asset in gumnut_assets:
        total_assets += 1
        asset_type = mime_type_to_asset_type(asset.mime_type)
        if asset_type == AssetTypeEnum.IMAGE:
            image_count += 1
        elif asset_type == AssetTypeEnum.VIDEO:
            video_count += 1

    return AssetStatsResponseDto(
        images=image_count,
        videos=video_count,
        total=total_assets,
    )


@router.post("/jobs", status_code=204)
async def run_asset_jobs(
    request: AssetJobsDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> Response:
    """
    Run asset jobs.
    This is a stub implementation as Gumnut does not support running asset jobs.
    Returns HTTP 204 (No Content) as specified by the Immich API.
    """
    # Stub implementation: asset jobs are not supported in Gumnut
    return Response(status_code=204)


@router.put("/copy", status_code=204)
async def copy_asset(
    request: AssetCopyDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> Response:
    """
    Copy asset metadata between assets.
    This is a stub implementation as Gumnut does not support copying asset metadata.
    Returns HTTP 204 (No Content) as specified by the Immich API.
    """
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _parse_update_original_datetime(value: str | None) -> datetime | None:
    """Parse the `dateTimeOriginal` field on an `UpdateAssetDto`.

    Distinct from `_parse_datetime` (which substitutes a fallback on parse
    failure for upload paths) — here an invalid input must surface as 422.
    A `None` value means "clear" and is passed through.
    """
    if value is None:
        return None
    try:
        # See _parse_datetime: the replace keeps date-only Z values parseable.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
    except (ValueError, AttributeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid dateTimeOriginal: {value!r}",
        ) from exc


def _rating_change(
    request: UpdateAssetDto | AssetBulkUpdateDto,
) -> tuple[bool, int]:
    """Resolve Immich's favorite/rating fields onto one 0-5 rating value.

    The DTOs default both fields to ``None``, so ``model_fields_set`` is
    required to distinguish omission from an explicit ``rating: null``. Immich
    uses null for unrated; the Gumnut USER layer uses ``0`` for that deliberate
    state (whereas backend null would clear the override and reveal a FILE-layer
    rating). When both fields are present, rating wins as the finer-grained
    signal.
    """
    provided = request.model_fields_set
    if "rating" in provided:
        rating = request.rating if request.rating is not None else 0
        if not 0 <= rating <= 5:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="rating must be between 0 and 5",
            )
        return True, rating

    if "isFavorite" in provided and request.isFavorite is not None:
        return True, FAVORITE_RATING if request.isFavorite else 0

    return False, 0


def _build_metadata_patch(request: UpdateAssetDto) -> dict[str, Any] | None:
    """Build the SDK `update_asset` kwargs from an `UpdateAssetDto`.

    Uses `model_fields_set` to distinguish "field omitted" from "field
    explicitly null" — both look like `None` on the model because the DTO
    defaults every field to `None`. Favorite and rating map onto the same
    backend rating dial; explicit `rating` wins over `isFavorite` when both are
    present. Out-of-scope DTO fields (`visibility`, `livePhotoVideoId`) are
    silently ignored. Returns `None` when no in-scope fields were set,
    signalling the caller to skip the PATCH entirely.

    Validates paired lat/lon adapter-side so the request 422s before the
    network call when the client sends half-set or half-cleared coords.
    """
    provided = request.model_fields_set
    patch: dict[str, Any] = {}

    if "description" in provided:
        patch["description"] = request.description

    has_rating, rating = _rating_change(request)
    if has_rating:
        patch["rating"] = rating

    lat_set = "latitude" in provided
    lon_set = "longitude" in provided
    if lat_set != lon_set:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="latitude and longitude must be provided together",
        )
    if lat_set and lon_set:
        if (request.latitude is None) != (request.longitude is None):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="latitude and longitude must be cleared together",
            )
        patch["latitude"] = request.latitude
        patch["longitude"] = request.longitude

    if "dateTimeOriginal" in provided:
        patch["original_datetime"] = _parse_update_original_datetime(
            request.dateTimeOriginal
        )

    return patch or None


@router.put("/{id}")
async def update_asset(
    id: UUID,
    request: UpdateAssetDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> AssetResponseDto:
    """Update single-asset metadata.

    Wires Immich's `PUT /api/assets/{id}` to the Gumnut API
    `update_asset` PATCH. In-scope DTO fields: `description`, favorite/rating,
    `latitude` + `longitude`, and `dateTimeOriginal`. Favorite writes 5/0;
    explicit rating writes 0-5 and wins when both fields are present.
    `visibility` and `livePhotoVideoId` remain accepted no-ops.
    """
    payload = _build_metadata_patch(request)
    if payload is None:
        gumnut_asset = await client.assets.retrieve(
            uuid_to_gumnut_asset_id(id), include=ASSET_INCLUDE
        )
        return convert_gumnut_asset_to_immich(gumnut_asset, current_user)

    gumnut_asset = await client.assets.update_asset(
        uuid_to_gumnut_asset_id(id), **payload
    )
    immich_asset = convert_gumnut_asset_to_immich(gumnut_asset, current_user)
    await emit_user_event(WebSocketEvent.ASSET_UPDATE, current_user.id, immich_asset)
    return immich_asset


@router.get("/{id}")
async def get_asset_info(
    id: UUID,
    key: str = Query(default=None, alias="key"),
    slug: str = Query(default=None, alias="slug"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> AssetResponseDto:
    gumnut_asset_id = uuid_to_gumnut_asset_id(id)
    gumnut_asset = await client.assets.retrieve(gumnut_asset_id, include=ASSET_INCLUDE)
    stack_summary = None
    if gumnut_asset.stack_id is not None:
        try:
            stack = await client.stacks.retrieve_stack(gumnut_asset.stack_id)
            stack_summary = build_asset_stack_summary(
                await hydrate_stack(client, stack)
            )
        except NotFoundError:
            logger.warning(
                "Stack %s referenced by asset %s was not found",
                gumnut_asset.stack_id,
                gumnut_asset.id,
                extra={
                    "stack_id": gumnut_asset.stack_id,
                    "gumnut_id": gumnut_asset.id,
                },
            )
    return convert_gumnut_asset_to_immich(
        gumnut_asset, current_user, stack=stack_summary
    )


# Waiting for a new upload's thumbnail. Every wait holds a client connection, so
# it is short, and few run at once. All clients share the 5 slots, and even one
# browser keeps 1 of its 6 HTTP/1.1 connections for thumbnails that are ready.
_THUMBNAIL_WAIT_DELAYS_SECONDS = (0.5, 1.0, 1.5)
_thumbnail_wait_slots = asyncio.Semaphore(5)
# The CDN answers 404 both for "not ready yet" and for "gone", so only an asset
# this new is worth a wait.
_THUMBNAIL_WAIT_MAX_ASSET_AGE = timedelta(seconds=MAX_WAIT_SECONDS)


async def _stream_thumbnail(selected: ThumbnailVariant) -> StreamingResponse:
    """Stream a thumbnail, waiting briefly if a new upload's isn't ready."""
    try:
        return await stream_from_cdn(selected.url, selected.mimetype)
    except CDNAssetNotFound as exc:
        if (
            exc.upstream_status != 404
            or selected.created_at is None
            or datetime.now(UTC) - selected.created_at > _THUMBNAIL_WAIT_MAX_ASSET_AGE
            or _thumbnail_wait_slots.locked()
        ):
            raise
    async with _thumbnail_wait_slots:
        for delay in _THUMBNAIL_WAIT_DELAYS_SECONDS:
            await asyncio.sleep(delay)
            with suppress(CDNAssetNotFound):
                return await stream_from_cdn(selected.url, selected.mimetype)
    raise CDNAssetNotFound(404)


@router.get(
    "/{id}/thumbnail",
    responses={
        200: {
            "description": "Any binary media",
            "content": {
                "image/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
                "video/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
                "*/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
            },
        }
    },
)
async def view_asset(
    id: UUID,
    size: AssetMediaSize = Query(default=None, alias="size"),
    edited: Annotated[
        bool, Query(description="Return edited asset if available")
    ] = False,
    key: str = Query(default=None, alias="key"),
    slug: str = Query(default=None, alias="slug"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    c: Annotated[str | None, Query()] = None,
    cache_context: ThumbnailCacheContext | None = Depends(get_thumbnail_cache_context),
    cache_bypass_reason: CacheBypassReason = Depends(get_thumbnail_cache_bypass_reason),
) -> StreamingResponse:
    """
    Get a thumbnail for an asset.

    ``edited=true`` streams the requested variant of the current rendering;
    the default ``false`` streams the edit-base version's variant — the
    rendering Immich's editor re-applies the saved recipe against (Immich web
    sends ``edited=true`` everywhere except the editor's canvas base load).
    """
    preferred_size = size if size is not None else AssetMediaSize.thumbnail
    variant = _IMMICH_SIZE_TO_VARIANT.get(preferred_size, "thumbnail")
    if isinstance(cache_context, ThumbnailCacheContext):

        async def load() -> ThumbnailVariant:
            if edited:
                return await _retrieve_variant(id, client, variant)
            return await _retrieve_edit_base_variant(id, client, variant)

        cache = get_thumbnail_cache()
        cache_scope = opaque_key(cache_context.scope, str(id), variant, str(edited))
        result = await cache.get(
            cache_scope,
            c,
            load,
            max_age_seconds=cache_context.remaining_seconds(),
        )
        try:
            if result.outcome == "hit":
                return await stream_from_cdn(
                    result.variant.url, result.variant.mimetype
                )
            return await _stream_thumbnail(result.variant)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            cache.evict(cache_scope, c, result.variant)
            if result.outcome != "hit":
                raise
            # A cached capability can disappear before its TTL. Reauthorize
            # once through the live API; never retry an upstream metadata error.
            record_thumbnail_cache_refresh(cache.ttl_seconds, cache.max_entries)
            selected = await load()
            return await _stream_thumbnail(selected)
    cache = get_thumbnail_cache()
    cache.observe()
    reason = (
        cache_bypass_reason
        if isinstance(cache_bypass_reason, str)
        else "context_unavailable"
    )
    if cache.ttl_seconds <= 0:
        reason = "disabled"
    record_thumbnail_cache_lookup(
        "bypass", cache.ttl_seconds, cache.max_entries, reason
    )
    if edited:
        return await _stream_thumbnail(await _retrieve_variant(id, client, variant))
    return await _stream_edit_base_variant(id, client, variant)


@router.get(
    "/{id}/original",
    responses={
        200: {
            "description": "Any binary media",
            "content": {
                "image/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
                "video/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
                "*/*": {"schema": {"$ref": "#/components/schemas/BinaryFile"}},
            },
        }
    },
)
async def download_asset(
    id: UUID,
    request: Request,
    edited: Annotated[
        bool, Query(description="Return edited asset if available")
    ] = False,
    key: str = Query(default=None, alias="key"),
    slug: str = Query(default=None, alias="slug"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> StreamingResponse:
    """Stream full-quality asset bytes in their stored format.

    ``edited=true`` selects the current rendering; the default ``false`` selects
    the exact uploaded bytes from the version-chain root.
    """
    range_header = request.headers.get("range")
    if edited:
        return await _retrieve_and_stream_variant(
            id,
            client,
            "original",
            range_header=range_header,
            forwarded_headers=_ORIGINAL_DOWNLOAD_FORWARDED_HEADERS,
        )
    return await _stream_exact_original(id, client, range_header=range_header)


# --- Immich web editor: /api/assets/{id}/edits ------------------------------
#
# The chain stores one consolidated recipe on the current `edit` version, so
# GET/PUT/DELETE all operate on the tip. The tip-state contract (root vs edit
# vs opaque tip) and the CAS/no-retry concurrency model are documented in
# docs/references/asset-and-media-handling.md § Edited state; the emission
# contract lives in docs/references/websocket-events-reference.md
# § AssetEditReadyV2.

# Upload filename by rendered MIME type; the Gumnut API detects the actual
# format from the bytes, this only labels the multipart file part.
_EDIT_UPLOAD_FILENAMES = {"image/jpeg": "edit.jpg", "image/png": "edit.png"}


def _edits_chain_tip[V: VersionLike](
    versions: Sequence[V], *, gumnut_asset_id: str
) -> V:
    """Validate the chain and return its current (highest-position) version."""
    try:
        return select_current(versions, asset_id=gumnut_asset_id)
    except InvalidVersionChainError:
        raise invalid_chain_error()


def _require_editable_tip(tip: VersionLike) -> None:
    """409 when the current version is an opaque non-edit rendering."""
    if tip.position != 0 and not is_edit_version(tip):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The current asset version was not produced by the Immich editor",
        )


def _edit_rows_to_sync_edits(
    gumnut_asset: AssetResponse,
    rows: list[AssetEditActionItemResponseDto],
) -> list[SyncAssetEditV1]:
    asset_uuid = safe_uuid_from_asset_id(gumnut_asset.id)
    return [
        SyncAssetEditV1(
            id=row.id,
            assetId=asset_uuid,
            action=row.action,
            parameters=row.parameters.model_dump(mode="json"),
            sequence=sequence,
        )
        for sequence, row in enumerate(rows)
    ]


# AssetEditReadyV2 means "the edited renders are ready to fetch", so its
# retrieve waits for the refreshed thumbhash (the client's image cache key)
# to land. Immich web arms a 10-second wait for the event *before* sending
# the request, so the deadline is measured from route entry — the render and
# upload spend from the same budget — with margin for request latency.
_EDIT_EVENT_DEADLINE_SECONDS = 8.5
_EDIT_EVENT_ARTIFACT_POLL_SECONDS = 0.5


def _edit_event_deadline() -> float:
    """Absolute loop time by which the edit-committed events must emit."""
    return asyncio.get_running_loop().time() + _EDIT_EVENT_DEADLINE_SECONDS


async def _retrieve_asset_for_edit_event(
    client: AsyncGumnut,
    gumnut_asset_id: str,
    *,
    previous_thumbhash: str | None,
    deadline: float,
    wait_for_refresh: bool = True,
) -> AssetResponse | None:
    """Retrieve the refreshed asset for the edit-committed events.

    Polls until ``thumbhash`` differs from ``previous_thumbhash`` (Immich
    clients key image URLs on it, and the Gumnut API recomputes it in the
    background) or ``deadline`` (an absolute loop time from
    ``_edit_event_deadline`` at route entry) passes, which logs and emits
    anyway; a slow render leaves less budget but never skips the first read.
    ``wait_for_refresh=False`` reads once, for a write that stored nothing.

    Returns ``None`` when the read fails: the write is already durable, so
    the caller skips emission rather than failing the request. Rationale:
    ``docs/references/websocket-events-reference.md`` § AssetEditReadyV2.
    """
    try:
        loop = asyncio.get_running_loop()
        while True:
            gumnut_asset = await client.assets.retrieve(
                gumnut_asset_id, include=ASSET_INCLUDE
            )
            if not wait_for_refresh or gumnut_asset.thumbhash != previous_thumbhash:
                return gumnut_asset
            if loop.time() >= deadline:
                logger.warning(
                    "Edit-committed event emitting before the thumbhash refreshed",
                    extra={"asset_id": gumnut_asset_id},
                )
                return gumnut_asset
            # Clamp so the loop wakes by the deadline instead of overshooting
            # it by a full poll interval (loop.time() < deadline, just checked).
            await asyncio.sleep(
                min(_EDIT_EVENT_ARTIFACT_POLL_SECONDS, deadline - loop.time())
            )
    except Exception as exc:
        logger.warning(
            "Post-commit asset refresh failed; skipping edit-committed events",
            extra={"asset_id": gumnut_asset_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return None


async def _emit_edit_committed_events(
    gumnut_asset: AssetResponse | None,
    current_user: UserResponseDto,
    rows: list[AssetEditActionItemResponseDto],
    *,
    committed_version_id: str,
) -> None:
    """Emit AssetEditReadyV2 plus on_asset_update for a committed edit write.

    ``committed_version_id`` is the version this write left current (the new
    edit, or the survivor a delete restored). If the refreshed asset shows a
    different current version, another write won in between: an ``edit`` /
    ``edit:*`` winner came through these routes and emits its own event, so
    this one is suppressed; any other winner never emits, so this request
    emits the refreshed state with an empty edit list instead. A ``None``
    asset (refresh failed, already logged) emits nothing. Never fails the
    committed write. Rationale:
    ``docs/references/websocket-events-reference.md`` § AssetEditReadyV2.
    """
    if gumnut_asset is None:
        return
    if gumnut_asset.current_version_id != committed_version_id:
        if is_edit_kind(gumnut_asset.kind):
            logger.info(
                "Suppressing edit-committed events superseded by a newer edit",
                extra={
                    "asset_id": gumnut_asset.id,
                    "committed_version_id": committed_version_id,
                    "current_version_id": gumnut_asset.current_version_id,
                },
            )
            return
        logger.info(
            "Edit write superseded by a non-emitting writer; emitting refreshed state",
            extra={
                "asset_id": gumnut_asset.id,
                "committed_version_id": committed_version_id,
                "current_version_id": gumnut_asset.current_version_id,
                "current_kind": gumnut_asset.kind,
            },
        )
        rows = []
    try:
        payload = AssetEditReadyV2Payload(
            asset=gumnut_asset_to_sync_asset_v2(gumnut_asset, current_user.id),
            edit=_edit_rows_to_sync_edits(gumnut_asset, rows),
        )
        await emit_user_event(
            WebSocketEvent.ASSET_EDIT_READY_V2, current_user.id, payload
        )
        await emit_user_event(
            WebSocketEvent.ASSET_UPDATE,
            current_user.id,
            convert_gumnut_asset_to_immich(gumnut_asset, current_user),
        )
    except Exception as exc:
        # Same shape as the upload path: payload conversion runs after the
        # durable write, so it must degrade to a log, not a 5xx.
        logger.warning(
            "Failed to emit edit-committed events",
            extra={"asset_id": gumnut_asset.id, "error_type": type(exc).__name__},
            exc_info=True,
        )


@router.get("/{id}/edits")
async def get_asset_edits(
    id: UUID,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> AssetEditsResponseDto:
    """Return the asset's current Immich edit-action list.

    The chain stores one consolidated recipe, so the response is the decoded
    current state, not an action history. Opaque tips (``external:*``) and
    undecodable recipes read as "no adjustable edits" — the latter logs, and a
    subsequent PUT self-heals it by replacing the malformed recipe outright.
    """
    gumnut_asset_id = uuid_to_gumnut_asset_id(id)
    versions = await client.assets.versions.list(gumnut_asset_id)
    tip = _edits_chain_tip(versions, gumnut_asset_id=gumnut_asset_id)

    if tip.position == 0 or not is_edit_version(tip):
        return AssetEditsResponseDto(assetId=id, edits=[])

    try:
        rows = recipe_to_immich_edits(gumnut_asset_id, tip.id, tip.params)
    except UnsupportedEditRecipeError as exc:
        logger.warning(
            "Stored edit recipe cannot be represented as Immich edits",
            extra={
                "asset_id": gumnut_asset_id,
                "version_id": tip.id,
                "error_code": exc.code,
            },
        )
        return AssetEditsResponseDto(assetId=id, edits=[])
    return AssetEditsResponseDto(assetId=id, edits=rows)


@router.put("/{id}/edits")
async def apply_asset_edits(
    id: UUID,
    request: AssetEditsCreateDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> AssetEditsResponseDto:
    """Apply the complete Immich edit list as one rendered `edit` version.

    The list replaces the current edit state wholesale: it is normalized to
    the v1 recipe, rendered server-side from the edit base, and committed via
    append (original current) or in-place replace (edit current). Typed SDK
    errors reach the global mapping — a CAS loss or depth conflict surfaces as
    the upstream 409 and is never retried against a refreshed tip.
    """
    deadline = _edit_event_deadline()
    gumnut_asset_id = uuid_to_gumnut_asset_id(id)
    # One snapshot serves tip selection, recipe validation, and the render:
    # `include=variants` carries the byte URLs the renderer needs, so it can
    # skip its own list call and work from the same chain state.
    versions = await client.assets.versions.list(gumnut_asset_id, include=["variants"])
    tip = _edits_chain_tip(versions, gumnut_asset_id=gumnut_asset_id)
    _require_editable_tip(tip)

    # The recipe frame is the edit base's display-oriented frame.
    try:
        base = select_edit_base(versions, asset_id=gumnut_asset_id)
    except InvalidVersionChainError:
        raise invalid_chain_error()
    if not base.width or not base.height:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Asset dimensions are not available for editing",
        )

    try:
        recipe = immich_edits_to_recipe(request.edits, base.width, base.height)
    except AssetEditValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if recipe.is_identity:
        # "Remove all edits" is DELETE on this route (that is what Immich web
        # sends); a non-empty list that reduces to no transformation would
        # commit a lossy re-encode that reads back as zero edits.
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Edit actions perform no transformation",
        )

    try:
        async with render_asset_edit(
            client, gumnut_asset_id, recipe, versions
        ) as rendered:
            file = (
                _EDIT_UPLOAD_FILENAMES.get(rendered.mime_type, "edit.bin"),
                rendered.body,
                rendered.mime_type,
            )
            params_json = recipe.to_params_json()
            # Capture the pre-commit cache key after the (possibly slow)
            # render so an earlier write's background refresh landing
            # mid-render is not mistaken for this write's.
            previous_thumbhash = (
                await client.assets.retrieve(gumnut_asset_id)
            ).thumbhash
            versions_api = client.assets.versions.with_raw_response
            if tip.position == 0:
                raw = await versions_api.append(
                    gumnut_asset_id, file=file, kind="edit", params=params_json
                )
            else:
                raw = await versions_api.replace(
                    tip.id,
                    asset_id=gumnut_asset_id,
                    file=file,
                    kind="edit",
                    params=params_json,
                )
            new_version = await raw.parse()
            # 200 is an exact duplicate of the current version (an unchanged
            # re-save): nothing was stored, so no artifact refresh follows.
            stored = raw.status_code == status.HTTP_201_CREATED
    except (EditRenderInputError, EditRenderLimitError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except EditRenderError as exc:
        # Source, timeout, and internal render failures are server-side.
        logger.warning(
            "Edit render failed",
            extra={"asset_id": gumnut_asset_id, "error_code": exc.code},
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail="Failed to render the edited asset",
        )
    except httpx.HTTPError as exc:
        # The renderer's CDN open retains its original exception type
        # (post-open stream failures are already EditRenderSourceError).
        logger.warning(
            "Edit render source fetch failed",
            extra={"asset_id": gumnut_asset_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch source image bytes",
        )

    gumnut_asset = await _retrieve_asset_for_edit_event(
        client,
        gumnut_asset_id,
        previous_thumbhash=previous_thumbhash,
        deadline=deadline,
        wait_for_refresh=stored,
    )
    rows = recipe_to_immich_edits(gumnut_asset_id, new_version.id, recipe.to_params())
    await _emit_edit_committed_events(
        gumnut_asset, current_user, rows, committed_version_id=new_version.id
    )
    return AssetEditsResponseDto(assetId=id, edits=rows)


@router.delete("/{id}/edits", status_code=204)
async def remove_asset_edits(
    id: UUID,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> None:
    """Remove the current Immich edit, restoring the predecessor version.

    Root current is an idempotent success that still emits AssetEditReadyV2
    (see the event reference); an opaque non-edit tip conflicts rather than
    exposing a generic external-version delete through an edit route.
    """
    deadline = _edit_event_deadline()
    gumnut_asset_id = uuid_to_gumnut_asset_id(id)
    versions = await client.assets.versions.list(gumnut_asset_id)
    tip = _edits_chain_tip(versions, gumnut_asset_id=gumnut_asset_id)
    _require_editable_tip(tip)

    # Root current is an idempotent no-op: nothing is committed, so there is
    # no artifact refresh to wait for.
    committed = tip.position != 0
    previous_thumbhash = None
    restored_version_id = tip.id
    if committed:
        previous_thumbhash = (await client.assets.retrieve(gumnut_asset_id)).thumbhash
        await client.assets.versions.delete(tip.id, asset_id=gumnut_asset_id)
        # The delete restores the highest remaining version from the snapshot
        # (non-empty: the validated chain always has a root besides the tip).
        survivor = max(
            (version for version in versions if version.id != tip.id),
            key=lambda version: version.position,
        )
        restored_version_id = survivor.id
    gumnut_asset = await _retrieve_asset_for_edit_event(
        client,
        gumnut_asset_id,
        previous_thumbhash=previous_thumbhash,
        deadline=deadline,
        wait_for_refresh=committed,
    )
    await _emit_edit_committed_events(
        gumnut_asset, current_user, [], committed_version_id=restored_version_id
    )


@router.get("/{id}/metadata")
async def get_asset_metadata(
    id: UUID,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[AssetMetadataResponseDto]:
    """
    Retrieve metadata for a specific asset.
    This is a stub implementation as Gumnut does not support querying asset metadata.
    Returns an empty array.
    """
    return []


@router.put("/{id}/metadata")
async def update_asset_metadata(
    id: UUID,
    request: AssetMetadataUpsertDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[AssetMetadataResponseDto]:
    """
    Update metadata for a specific asset.
    This is a stub implementation as Gumnut does not support updating asset metadata.
    Returns an empty array.
    """
    return []


@router.delete("/{id}/metadata/{key}", status_code=204)
async def delete_asset_metadata(
    id: UUID,
    key: str,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
):
    """
    Delete a specific metadata key for an asset.
    This is a stub implementation as Gumnut does not support deleting asset metadata.
    Returns an empty object.
    """
    return


@router.get("/{id}/metadata/{key}", response_model=AssetMetadataResponseDto)
async def get_asset_metadata_by_key(
    id: UUID,
    key: str,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
):
    """
    Retrieve a specific metadata key for an asset.
    This is a stub implementation as Gumnut does not support querying asset metadata.
    Returns an empty object.
    """
    return


async def _retrieve_playback_variant(
    asset_uuid: UUID, client: AsyncGumnut
) -> ThumbnailVariant:
    """Select the original for video playback, refusing non-video originals.

    Upstream Immich serves this route only for video assets and answers
    anything else with 404; other originals belong on the original-download
    route. The check reads the MIME type of the `original` rung that would be
    streamed.
    """
    selected = await _retrieve_variant(asset_uuid, client, "original")
    if not selected.mimetype.startswith("video/"):
        logger.warning(
            "Video playback requested for non-video asset",
            extra={
                "asset_id": uuid_to_gumnut_asset_id(asset_uuid),
                "mimetype": selected.mimetype,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Asset not found or asset is not a video",
        )
    return selected


@router.get("/{id}/video/playback")
async def play_asset_video(
    id: UUID,
    request: Request,
    key: str = Query(default=None, alias="key"),
    slug: str = Query(default=None, alias="slug"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    cache_context: ThumbnailCacheContext | None = Depends(get_video_cache_context),
) -> StreamingResponse:
    """
    Play the video for a specific asset.

    Streams the original video variant from CDN. Forwards the client's Range
    header for seeking; `stream_from_cdn` advertises `Accept-Ranges: bytes` on
    the initial 200 response so iOS AVPlayer treats the source as seekable.
    Non-video assets return 404, as upstream Immich does for this route (see
    `_retrieve_playback_variant`).
    """
    range_header = request.headers.get("range")
    if isinstance(cache_context, ThumbnailCacheContext):
        cache = get_video_cache()
        cache_scope = opaque_key(
            cache_context.scope, str(id), "original", "current-video"
        )

        async def load() -> ThumbnailVariant:
            return await _retrieve_playback_variant(id, client)

        result = await cache.get(
            cache_scope,
            None,
            load,
            max_age_seconds=cache_context.remaining_seconds(),
        )
        try:
            return await stream_from_cdn(
                result.variant.url, result.variant.mimetype, range_header=range_header
            )
        except CDNAssetNotFound as exc:
            if exc.upstream_status != 404:
                raise
            cache.evict(cache_scope, None, result.variant)
            if result.outcome != "hit":
                raise
            record_video_cache_refresh(cache.ttl_seconds)
            selected = await load()
            return await stream_from_cdn(
                selected.url, selected.mimetype, range_header=range_header
            )
    record_video_cache_lookup("bypass", VIDEO_METADATA_CACHE_TTL_SECONDS)
    selected = await _retrieve_playback_variant(id, client)
    return await stream_from_cdn(
        selected.url, selected.mimetype, range_header=range_header
    )


@router.get("/{id}/ocr")
async def get_asset_ocr(
    id: UUID,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[AssetOcrResponseDto]:
    """
    Retrieve OCR data for an asset.
    This is a stub implementation as Gumnut does not support OCR.
    Returns an empty list.
    """
    return []
