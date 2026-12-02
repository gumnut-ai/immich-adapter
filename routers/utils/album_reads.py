"""By-ID album reads for Immich routes."""

from fastapi import HTTPException, status
from gumnut import AsyncGumnut
from gumnut.types.album_response import AlbumResponse


async def retrieve_live_album(client: AsyncGumnut, album_id: str) -> AlbumResponse:
    """Retrieve an album, treating one in trash as not found.

    The Gumnut API returns a trashed album by ID with `trashed_at` set, but
    Immich has no album trash: its clients drop the album on sync, and the
    album's contents already 404. A missing album raises the SDK's
    `NotFoundError`, which the global handler maps to 404.
    """
    album = await client.albums.retrieve(album_id)
    if album.trashed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Album not found"
        )
    return album
