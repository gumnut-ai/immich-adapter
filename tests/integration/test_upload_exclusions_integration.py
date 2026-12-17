"""Exercise the Immich upload route through both real multipart senders."""

from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from gumnut import AsyncGumnut

from config.exceptions import configure_exception_handlers
from config.settings import get_settings
from routers.api.assets import router
from routers.immich_models import UserResponseDto
from routers.utils.current_user import get_current_user
from routers.utils.gumnut_client import (
    get_authenticated_gumnut_client,
    get_current_library_id,
)
from routers.utils.gumnut_id_conversion import uuid_to_gumnut_asset_id
from tests.conftest import MOBILE_UPLOAD_FIELDS


@pytest.mark.anyio
@pytest.mark.parametrize("threshold", [0, 100_000], ids=["streaming", "buffered"])
async def test_upload_retries_and_next_file(
    threshold: int, mock_current_user: UserResponseDto
) -> None:
    asset_id = uuid4()
    created = {"id": uuid_to_gumnut_asset_id(asset_id)}
    uploads: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":  # Streaming fetches metadata after creation.
            return httpx.Response(200, json=created)
        uploads.append(request)
        if threshold and len(uploads) == 1:
            # A transient failure exercises the buffered SDK's own retry.
            return httpx.Response(503, headers={"retry-after-ms": "1"})
        if b"removed-original" in request.content:
            return httpx.Response(
                409,
                headers={"x-should-retry": "false"},
                json={
                    "code": "backup_excluded",
                    "detail": "This file is excluded from backup in this library",
                },
            )
        if b"permission-denied" in request.content:
            return httpx.Response(403, json={"detail": "Forbidden"})
        return httpx.Response(201, json=created)

    app = FastAPI()
    configure_exception_handlers(app)
    app.include_router(router)
    settings = get_settings().model_copy(
        update={"streaming_upload_threshold_bytes": threshold}
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_current_user] = lambda: mock_current_user
    app.dependency_overrides[get_current_library_id] = lambda: "lib_bound"

    async def authenticated(request: Request) -> AsyncGumnut:
        request.state.jwt_token = "token"
        return sdk

    app.dependency_overrides[get_authenticated_gumnut_client] = authenticated
    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as streaming,
        patch(
            "services.streaming_upload._get_streaming_http_client",
            return_value=streaming,
        ) as get_streaming,
        patch("routers.api.assets._emit_upload_events") as emit,
    ):
        async with (
            AsyncGumnut(
                api_key="token",
                base_url="https://api.example.test",
                max_retries=3,
                default_query={"library_id": "lib_bound"},
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
            ) as sdk,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://adapter.example.test",
            ) as client,
        ):

            async def upload(data: bytes) -> httpx.Response:
                return await client.post(
                    "/api/assets?respect_exclusions=false",
                    data=dict(MOBILE_UPLOAD_FIELDS),
                    files={"assetData": ("photo.jpg", data, "image/jpeg")},
                )

            # A fresh client attempt must fail just like the first one.
            for _ in range(2):
                response = await upload(b"removed-original")
                assert response.status_code == 409
                assert set(response.json()) == {"error", "message", "statusCode"}
                assert response.json()["message"] != "Quota has been exceeded!"
            assert (await upload(b"permission-denied")).status_code == 403
            emit.assert_not_awaited()

            response = await upload(b"unrelated-original")
            assert response.status_code == 201
            assert response.json() == {"id": str(asset_id), "status": "created"}
            emit.assert_awaited_once()

    assert get_streaming.call_count == (0 if threshold else 4)
    assert len(uploads) == (5 if threshold else 4)
    for request in uploads:
        assert request.url.path == "/api/assets"
        assert request.url.params.get_list("respect_exclusions") == ["true"]
        assert b"lib_bound" in request.content
