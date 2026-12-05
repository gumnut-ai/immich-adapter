from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis
import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient

from main import app
from routers.utils.current_user import get_current_user_id
from services.session_store import SessionStore


@pytest.mark.anyio
async def test_unsupported_profile_image_upload_returns_400_without_image_telemetry(
    monkeypatch, telemetry
):
    filename = "synthetic-avatar.jpg"
    metadata = "synthetic-avatar-exif"
    image = b"\xff\xd8\xff\xe1\x00\x1dExif\x00\x00" + metadata.encode() + b"\xff\xd9"
    user_id = uuid4()

    async with fakeredis.FakeAsyncRedis(decode_responses=True) as redis:
        store = SessionStore(redis)
        session = await store.create(
            jwt_token="test-jwt",
            user_id=str(user_id),
            library_id="",
            device_type="iOS",
            device_os="iOS",
            app_version="3.4.2",
        )
        monkeypatch.setattr(
            "routers.middleware.auth_middleware.get_session_store",
            AsyncMock(return_value=store),
        )
        monkeypatch.setitem(
            app.dependency_overrides, get_current_user_id, lambda: user_id
        )

        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/api/users/profile-image",
                headers={"x-immich-user-token": str(session.token)},
                files={"file": (filename, image, "image/jpeg")},
            )

    emitted = telemetry.flush()

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {
        "message": "Profile image uploads are not supported.",
        "statusCode": status.HTTP_400_BAD_REQUEST,
        "error": "Bad Request",
    }
    assert "transaction" in telemetry.item_types
    assert "event" not in telemetry.item_types
    for marker in (filename, metadata):
        assert marker not in emitted
        assert telemetry.records_with(marker) == []
