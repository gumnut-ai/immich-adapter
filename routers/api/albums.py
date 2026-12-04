import logging
from itertools import batched
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from gumnut import AsyncGumnut, omit
from pydantic.json_schema import SkipJsonSchema

from routers.api.constants import GUMNUT_API_MAX_BULK_IDS, GUMNUT_API_MAX_PAGE_SIZE
from routers.immich_models import (
    AddUsersDto,
    AlbumResponseDto,
    AlbumsAddAssetsDto,
    AlbumsAddAssetsResponseDto,
    AlbumStatisticsResponseDto,
    BulkIdErrorReason,
    BulkIdResponseDto,
    BulkIdsDto,
    CreateAlbumDto,
    MapMarkerResponseDto,
    UpdateAlbumDto,
    UpdateAlbumUserDto,
    UserResponseDto,
)
from routers.utils.album_conversion import convert_gumnut_album_to_immich
from routers.utils.album_reads import retrieve_live_album
from routers.utils.bulk import (
    BulkChunkError,
    chunked_per_item_bulk,
)
from routers.utils.concurrency import (
    BULK_FANOUT_CONCURRENCY_LIMIT,
    gather_with_concurrency,
)
from routers.utils.current_user import get_current_user
from routers.utils.gumnut_client import (
    get_authenticated_gumnut_client,
    get_current_library_id,
)
from routers.utils.gumnut_id_conversion import (
    uuid_to_gumnut_album_id,
    uuid_to_gumnut_asset_id,
)
from routers.utils.map_markers import collect_geotagged_markers

logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/albums",
    tags=["albums"],
    responses={404: {"description": "Not found"}},
)


@router.get("")
async def get_all_albums(
    asset_id: Annotated[UUID | SkipJsonSchema[None], Query(alias="assetId")] = None,
    shared: Annotated[bool | SkipJsonSchema[None], Query(alias="shared")] = None,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> list[AlbumResponseDto]:
    """
    Fetch albums from Gumnut and convert to AlbumResponseDto format.
    Shared albums are not supported in this adapter and will return an empty list.
    """

    if shared:
        # Shared albums not supported in this adapter
        return []

    kwargs = {}
    if asset_id:
        kwargs["asset_id"] = uuid_to_gumnut_asset_id(asset_id)

    gumnut_albums = client.albums.list(limit=GUMNUT_API_MAX_PAGE_SIZE, **kwargs)

    return [
        convert_gumnut_album_to_immich(
            album, current_user, asset_count=album.asset_count
        )
        async for album in gumnut_albums
    ]


@router.get("/statistics")
async def get_album_statistics(
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> AlbumStatisticsResponseDto:
    """
    Get album statistics from Gumnut.
    Since Gumnut doesn't support shared albums, all albums are considered owned and not shared.
    """

    gumnut_albums = client.albums.list(limit=GUMNUT_API_MAX_PAGE_SIZE)
    albums_list = [a async for a in gumnut_albums]
    total_albums = len(albums_list)

    # Gumnut doesn't support shared albums, so all albums are owned and unshared.
    return AlbumStatisticsResponseDto(
        notShared=total_albums,
        owned=total_albums,
        shared=0,
    )


@router.get("/{id}")
async def get_album_info(
    id: UUID,
    withoutAssets: bool = Query(default=None, alias="withoutAssets"),
    key: str = Query(default=None, alias="key"),
    slug: str = Query(default=None, alias="slug"),
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> AlbumResponseDto:
    """
    Fetch a specific album from Gumnut and convert to AlbumResponseDto format.

    Immich v3's AlbumResponseDto no longer inlines assets, so the album's
    assets are not fetched here — clients load them separately via the timeline
    API. The `withoutAssets` query param is retained for client compatibility
    but no longer affects the response.
    """

    gumnut_album_id = uuid_to_gumnut_album_id(id)

    gumnut_album = await retrieve_live_album(client, gumnut_album_id)

    return convert_gumnut_album_to_immich(
        gumnut_album,
        current_user,
        asset_count=gumnut_album.asset_count,
    )


@router.get("/{id}/map-markers")
async def get_album_map_markers(
    id: UUID,
    key: Annotated[str | SkipJsonSchema[None], Query(alias="key")] = None,
    slug: Annotated[str | SkipJsonSchema[None], Query(alias="slug")] = None,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[MapMarkerResponseDto]:
    """Return map markers for the GPS-tagged assets in a single album.

    New in Immich v3 (the global `/map/markers` dropped its `albumIds` filter),
    the v3 web album view calls this on every album open. Markers are the
    album's geotagged assets, collected by the shared `collect_geotagged_markers`
    helper with the album filter AND-combined with the world bbox.

    `key` / `slug` are accepted for client compatibility (shared-link tokens)
    but dropped — this adapter doesn't support shared links. A missing or
    trashed album 404s, consistent with `get_album_info`.
    """
    _ = key, slug  # accepted for client compat, dropped

    gumnut_album_id = uuid_to_gumnut_album_id(id)

    # Retrieve first so a missing album 404s instead of returning an empty list.
    await retrieve_live_album(client, gumnut_album_id)

    return await collect_geotagged_markers(client, album_id=gumnut_album_id)


@router.post("", status_code=201)
async def create_album(
    request: CreateAlbumDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
    library_id: str | None = Depends(get_current_library_id),
) -> AlbumResponseDto:
    """
    Create or reuse an album and associate any initial assets.

    Album creation and asset association are separate Gumnut API operations.
    Association failures preserve the album and successful memberships for a
    retry. Even a newly created album may already be reused by another request,
    so deleting it on failure could erase that request's saved data.
    albumUsers remain unsupported.
    """

    gumnut_album = await client.albums.create(
        name=request.albumName or "",
        description=request.description
        if "description" in request.model_fields_set
        else omit,
        library_id=library_id,
    )
    await _add_initial_assets_to_album(
        client,
        gumnut_album.id,
        request.assetIds or [],
    )

    gumnut_album = await client.albums.retrieve(gumnut_album.id)

    return convert_gumnut_album_to_immich(
        gumnut_album,
        current_user,
        asset_count=gumnut_album.asset_count,
    )


async def _add_initial_assets_to_album(
    client: AsyncGumnut,
    gumnut_album_id: str,
    asset_uuids: list[UUID],
) -> None:
    """Associate assets and verify every requested membership is confirmed upstream."""

    for asset_uuid_chunk in batched(asset_uuids, GUMNUT_API_MAX_BULK_IDS):
        gumnut_asset_ids = [
            uuid_to_gumnut_asset_id(asset_uuid) for asset_uuid in asset_uuid_chunk
        ]
        requested_asset_ids = set(gumnut_asset_ids)

        response = await client.albums.assets_associations.add(
            gumnut_album_id,
            asset_ids=gumnut_asset_ids,
        )

        added_asset_ids = set(response.added_assets)
        duplicate_asset_ids = set(response.duplicate_assets)
        not_found_asset_ids = set(response.not_found_assets)

        if not_found_asset_ids:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="One or more initial album assets were not found or are not accessible",
            )

        reported_asset_ids = added_asset_ids | duplicate_asset_ids
        if reported_asset_ids != requested_asset_ids:
            logger.error(
                "Initial album asset association response did not account for every asset",
                extra={
                    "album_id": gumnut_album_id,
                    "requested_count": len(requested_asset_ids),
                    "reported_count": len(reported_asset_ids),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Upstream did not report membership for every initial album asset",
            )


@router.put("/{id}/assets")
async def add_assets_to_album(
    id: UUID,
    request: BulkIdsDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[BulkIdResponseDto]:
    """
    Add assets to an album using the Gumnut SDK.
    Returns a list of results indicating success/failure for each asset.
    """

    gumnut_album_id = uuid_to_gumnut_album_id(id)

    added: set[str] = set()
    duplicate: set[str] = set()
    not_found: set[str] = set()
    errors_by_uuid: dict[UUID, BulkIdErrorReason] = {}
    async for outcome in chunked_per_item_bulk(
        request.ids,
        lambda ids: client.albums.assets_associations.add(
            gumnut_album_id, asset_ids=ids
        ),
        log_context="add_assets_to_album",
        log_extra={"album_id": str(id)},
    ):
        if isinstance(outcome, BulkChunkError):
            for asset_uuid in outcome.chunk_uuids:
                errors_by_uuid[asset_uuid] = outcome.error
            continue
        added.update(outcome.response.added_assets)
        duplicate.update(outcome.response.duplicate_assets)
        not_found.update(outcome.response.not_found_assets)

    # The helper converts uuids internally but doesn't surface the mapping;
    # build it once here so the response-assembly loop is pure dict lookups.
    gumnut_id_by_uuid = {u: uuid_to_gumnut_asset_id(u) for u in request.ids}

    results: list[BulkIdResponseDto] = []
    for asset_uuid in request.ids:
        gumnut_asset_id = gumnut_id_by_uuid[asset_uuid]
        if asset_uuid in errors_by_uuid:
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid,
                    success=False,
                    error=errors_by_uuid[asset_uuid],
                )
            )
        elif gumnut_asset_id in added:
            results.append(BulkIdResponseDto(id=asset_uuid, success=True))
        elif gumnut_asset_id in duplicate:
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid, success=False, error=BulkIdErrorReason.duplicate
                )
            )
        elif gumnut_asset_id in not_found:
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid, success=False, error=BulkIdErrorReason.not_found
                )
            )
        else:
            # Contract drift: every requested id should land in exactly one of
            # added / duplicate / not_found. Surface as `unknown` + warning
            # rather than silently succeeding.
            logger.warning(
                "Asset missing from add_assets bulk response",
                extra={"album_id": str(id), "asset_id": str(asset_uuid)},
            )
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid, success=False, error=BulkIdErrorReason.unknown
                )
            )
    return results


@router.patch("/{id}")
async def update_album(
    id: UUID,
    request: UpdateAlbumDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
    current_user: UserResponseDto = Depends(get_current_user),
) -> AlbumResponseDto:
    """
    Update an album using the Gumnut SDK.
    Supports name, description, and cover (albumThumbnailAssetId).
    """

    gumnut_album_id = uuid_to_gumnut_album_id(id)

    update_params = {}
    if request.albumName is not None:
        update_params["name"] = request.albumName
    if request.description is not None:
        update_params["description"] = request.description
    if request.albumThumbnailAssetId is not None:
        update_params["album_cover_asset_id"] = uuid_to_gumnut_asset_id(
            request.albumThumbnailAssetId
        )

    if update_params:
        # The Gumnut API 404s an update to a missing or trashed album.
        updated_album = await client.albums.update(gumnut_album_id, **update_params)
    else:
        # No-op update still needs to validate existence.
        updated_album = await retrieve_live_album(client, gumnut_album_id)

    return convert_gumnut_album_to_immich(updated_album, current_user, asset_count=0)


@router.delete("/{id}/assets")
async def remove_asset_from_album(
    id: UUID,
    request: BulkIdsDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> list[BulkIdResponseDto]:
    """
    Remove assets from an album using the Gumnut SDK.
    Returns a list of results indicating success/failure for each asset removal.
    """

    gumnut_album_id = uuid_to_gumnut_album_id(id)

    # The Gumnut API splits each chunk into `removed_assets` and
    # `not_in_album_assets`. Like Immich, report ids that weren't in the album
    # as `not_found`.
    removed: set[str] = set()
    not_in_album: set[str] = set()
    errors_by_uuid: dict[UUID, BulkIdErrorReason] = {}
    async for outcome in chunked_per_item_bulk(
        request.ids,
        lambda ids: client.albums.assets_associations.remove(
            gumnut_album_id, asset_ids=ids
        ),
        log_context="remove_asset_from_album",
        log_extra={"album_id": str(id)},
    ):
        if isinstance(outcome, BulkChunkError):
            for asset_uuid in outcome.chunk_uuids:
                errors_by_uuid[asset_uuid] = outcome.error
            continue
        removed.update(outcome.response.removed_assets)
        not_in_album.update(outcome.response.not_in_album_assets)

    results: list[BulkIdResponseDto] = []
    # Immich reports only the first occurrence of a repeated id as removed.
    reported_removed: set[str] = set()
    for asset_uuid in request.ids:
        gumnut_asset_id = uuid_to_gumnut_asset_id(asset_uuid)
        if asset_uuid in errors_by_uuid:
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid,
                    success=False,
                    error=errors_by_uuid[asset_uuid],
                )
            )
        elif gumnut_asset_id in removed and gumnut_asset_id not in reported_removed:
            reported_removed.add(gumnut_asset_id)
            results.append(BulkIdResponseDto(id=asset_uuid, success=True))
        elif gumnut_asset_id in removed or gumnut_asset_id in not_in_album:
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid, success=False, error=BulkIdErrorReason.not_found
                )
            )
        else:
            # Contract drift: every requested id should land in exactly one of
            # removed / not_in_album. Surface as `unknown` + warning rather
            # than silently succeeding.
            logger.warning(
                "Asset missing from remove_assets bulk response",
                extra={"album_id": str(id), "asset_id": str(asset_uuid)},
            )
            results.append(
                BulkIdResponseDto(
                    id=asset_uuid, success=False, error=BulkIdErrorReason.unknown
                )
            )
    return results


@router.delete("/{id}", status_code=204)
async def delete_album(
    id: UUID,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> Response:
    """
    Move an album to the Gumnut trash.

    Immich has no album trash, so its clients treat this as a delete, but the
    album stays restorable from other Gumnut clients for the trash retention
    period. Trashing an album already in trash succeeds. A missing album
    raises the SDK's `NotFoundError`, mapped to 404 by the global handler.
    """

    await client.albums.trash(uuid_to_gumnut_album_id(id))
    return Response(status_code=204)


@router.put("/assets")
async def add_assets_to_albums(
    request: AlbumsAddAssetsDto,
    client: AsyncGumnut = Depends(get_authenticated_gumnut_client),
) -> AlbumsAddAssetsResponseDto:
    """
    Add assets to multiple albums using the Gumnut SDK.
    Returns a single result indicating overall success/failure.
    """

    chunks_per_album = (
        len(request.assetIds) + GUMNUT_API_MAX_BULK_IDS - 1
    ) // GUMNUT_API_MAX_BULK_IDS
    upstream_call_count = len(request.albumIds) * chunks_per_album
    if upstream_call_count > BULK_FANOUT_CONCURRENCY_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Album asset request exceeds the maximum upstream call budget of "
                f"{BULK_FANOUT_CONCURRENCY_LIMIT}"
            ),
        )

    per_album_errors: list[BulkIdErrorReason | None] = await gather_with_concurrency(
        [
            _add_assets_to_one_album(client, album_uuid, request.assetIds)
            for album_uuid in request.albumIds
        ]
    )

    # Walk in input order so the surfaced error is sticky-first-by-input-order,
    # not first-to-complete (which would vary with scheduler timing).
    first_error: BulkIdErrorReason | None = next(
        (err for err in per_album_errors if err is not None), None
    )
    if first_error is None:
        return AlbumsAddAssetsResponseDto(success=True)
    return AlbumsAddAssetsResponseDto(success=False, error=first_error)


async def _add_assets_to_one_album(
    client: AsyncGumnut,
    album_uuid: UUID,
    asset_uuids: list[UUID],
) -> BulkIdErrorReason | None:
    """Return the first failed-chunk error, else not_found from any response."""
    gumnut_album_id = uuid_to_gumnut_album_id(album_uuid)
    response_error: BulkIdErrorReason | None = None
    async for outcome in chunked_per_item_bulk(
        asset_uuids,
        lambda ids: client.albums.assets_associations.add(
            gumnut_album_id, asset_ids=ids
        ),
        log_context="add_assets_to_albums",
        log_extra={"album_id": str(album_uuid)},
    ):
        if isinstance(outcome, BulkChunkError):
            return outcome.error
        if outcome.response.not_found_assets:
            response_error = BulkIdErrorReason.not_found
    return response_error


@router.delete("/{id}/user/{userId}", status_code=204)
async def remove_user_from_album(id: UUID, userId: str) -> Response:
    """
    Remove a user from an album.
    This is a stub implementation as user functionality is not currently supported.
    """
    raise HTTPException(
        status_code=501,
        detail="User functionality is not supported in this adapter. Albums cannot be shared.",
    )


@router.put("/{id}/user/{userId}", status_code=204)
async def update_album_user(
    id: UUID, userId: str, request: UpdateAlbumUserDto
) -> Response:
    """
    Update a user's role in an album.
    This is a stub implementation as user functionality is not currently supported.
    """
    raise HTTPException(
        status_code=501,
        detail="User functionality is not supported in this adapter. Albums cannot be shared.",
    )


@router.put("/{id}/users")
async def add_users_to_album(id: UUID, request: AddUsersDto) -> AlbumResponseDto:
    """
    Add users to an album.
    This is a stub implementation as user functionality is not currently supported.
    """
    raise HTTPException(
        status_code=501,
        detail="User functionality is not supported in this adapter. Albums cannot be shared.",
    )
