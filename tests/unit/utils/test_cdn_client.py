"""Tests for cdn_client.py CDN streaming helper."""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from routers.utils.cdn_client import (
    iter_cdn_response_bytes,
    probe_cdn_image,
    stream_from_cdn,
)


@pytest.fixture
def mock_cdn_response():
    """Create a mock httpx response for CDN fetches."""

    def _create(status_code=200, headers=None):
        response = Mock()
        response.status_code = status_code
        response.headers = headers or {}
        response.aclose = AsyncMock()

        async def _aiter_bytes(chunk_size=None):
            yield b"fake cdn data"

        response.aiter_bytes = _aiter_bytes
        return response

    return _create


class TestStreamFromCdn:
    """Test the stream_from_cdn helper."""

    @pytest.mark.anyio
    async def test_success(self, mock_cdn_response):
        """Test successful CDN streaming."""
        cdn_response = mock_cdn_response(200)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with patch(
            "routers.utils.cdn_client.get_cdn_http_client",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            result = await stream_from_cdn(
                "https://cdn.example.com/asset.jpg", "image/jpeg"
            )

        assert result.status_code == 200
        assert result.media_type == "image/jpeg"

    @pytest.mark.anyio
    async def test_shared_body_iterator_always_closes_response(self, mock_cdn_response):
        """Archive members and individual downloads release the connection."""
        cdn_response = mock_cdn_response(200)

        chunks = [chunk async for chunk in iter_cdn_response_bytes(cdn_response)]

        assert chunks == [b"fake cdn data"]
        cdn_response.aclose.assert_awaited_once()

    @pytest.mark.anyio
    async def test_shared_body_iterator_closes_response_after_read_error(
        self, mock_cdn_response
    ):
        cdn_response = mock_cdn_response(200)

        async def failing_body(chunk_size=None):
            yield b"partial"
            raise httpx.ReadError("connection interrupted")

        cdn_response.aiter_bytes = failing_body

        with pytest.raises(httpx.ReadError, match="connection interrupted"):
            _ = [chunk async for chunk in iter_cdn_response_bytes(cdn_response)]

        cdn_response.aclose.assert_awaited_once()

    @pytest.mark.anyio
    async def test_accept_ranges_on_200(self, mock_cdn_response):
        """Accept-Ranges: bytes is advertised on non-Range 200 responses.

        iOS AVPlayer probes Accept-Ranges on the initial 200 response to decide
        whether the source is seekable. Without it, MP4s whose moov atom isn't
        at the front are not playable.
        """
        cdn_response = mock_cdn_response(200)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with patch(
            "routers.utils.cdn_client.get_cdn_http_client",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            result = await stream_from_cdn(
                "https://cdn.example.com/video.mp4", "video/mp4"
            )

        assert result.status_code == 200
        assert result.headers["Accept-Ranges"] == "bytes"

    @pytest.mark.anyio
    async def test_range_request_206(self, mock_cdn_response):
        """Test range request forwarding returns 206."""
        cdn_response = mock_cdn_response(
            206,
            headers={
                "content-range": "bytes 0-999/5000",
                "content-length": "1000",
            },
        )
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with patch(
            "routers.utils.cdn_client.get_cdn_http_client",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            result = await stream_from_cdn(
                "https://cdn.example.com/video.mp4",
                "video/mp4",
                range_header="bytes=0-999",
            )

        assert result.status_code == 206
        assert result.headers["Content-Range"] == "bytes 0-999/5000"
        assert result.headers["Accept-Ranges"] == "bytes"
        assert result.headers["Content-Length"] == "1000"

        # Verify Range header was included in the request
        mock_client.build_request.assert_called_once()
        call_kwargs = mock_client.build_request.call_args
        assert call_kwargs[1]["headers"]["Range"] == "bytes=0-999"

    @pytest.mark.anyio
    async def test_cdn_403_maps_to_404(self, mock_cdn_response):
        """Test CDN 403 is mapped to adapter 404."""
        cdn_response = mock_cdn_response(403)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn("https://cdn.example.com/asset.jpg", "image/jpeg")

        assert exc_info.value.status_code == 404
        cdn_response.aclose.assert_called_once()

    @pytest.mark.anyio
    async def test_signed_cdn_query_is_never_logged(self, mock_cdn_response, caplog):
        """Signed query parameters are asset-access credentials."""
        cdn_response = mock_cdn_response(403)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)
        signed_url = "https://cdn.example.com/asset.jpg?verify=secret-token&dl=name"

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            caplog.at_level(logging.WARNING),
            pytest.raises(HTTPException),
        ):
            await stream_from_cdn(signed_url, "image/jpeg")

        log_data = " ".join(str(record.__dict__) for record in caplog.records)
        assert "secret-token" not in log_data
        assert "verify=" not in log_data
        assert caplog.records[-1].cdn_host == "cdn.example.com"

    @pytest.mark.anyio
    async def test_cdn_404_maps_to_404(self, mock_cdn_response):
        """Test CDN 404 is mapped to adapter 404."""
        cdn_response = mock_cdn_response(404)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn("https://cdn.example.com/asset.jpg", "image/jpeg")

        assert exc_info.value.status_code == 404
        cdn_response.aclose.assert_called_once()

    @pytest.mark.anyio
    async def test_cdn_416_passes_through(self, mock_cdn_response):
        """Test CDN 416 Range Not Satisfiable is passed through as 416."""
        cdn_response = mock_cdn_response(416)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn(
                "https://cdn.example.com/video.mp4",
                "video/mp4",
                range_header="bytes=99999999-",
            )

        assert exc_info.value.status_code == 416
        cdn_response.aclose.assert_called_once()

    @pytest.mark.anyio
    async def test_forwards_default_headers(self, mock_cdn_response):
        """Test that default headers (Content-Length, caching) are forwarded but not Content-Disposition."""
        cdn_response = mock_cdn_response(
            200,
            headers={
                "content-length": "12345",
                "content-disposition": 'attachment; filename="photo.jpg"',
                "etag": '"abc123"',
                "last-modified": "Mon, 30 Mar 2026 00:00:00 GMT",
                "cache-control": "public, max-age=31536000",
            },
        )
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with patch(
            "routers.utils.cdn_client.get_cdn_http_client",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            result = await stream_from_cdn(
                "https://cdn.example.com/photo.jpg", "image/jpeg"
            )

        assert result.headers["Content-Length"] == "12345"
        assert result.headers["etag"] == '"abc123"'
        assert result.headers["Last-Modified"] == "Mon, 30 Mar 2026 00:00:00 GMT"
        assert result.headers["Cache-Control"] == "public, max-age=31536000"
        assert "Content-Disposition" not in result.headers

    @pytest.mark.anyio
    async def test_forwards_content_disposition_when_requested(self, mock_cdn_response):
        """Test that Content-Disposition is forwarded when explicitly included."""
        from routers.utils.cdn_client import DEFAULT_FORWARDED_HEADERS

        cdn_response = mock_cdn_response(
            200,
            headers={
                "content-disposition": 'attachment; filename="photo.jpg"',
            },
        )
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with patch(
            "routers.utils.cdn_client.get_cdn_http_client",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            result = await stream_from_cdn(
                "https://cdn.example.com/photo.jpg",
                "image/jpeg",
                forwarded_headers=DEFAULT_FORWARDED_HEADERS + ("content-disposition",),
            )

        assert (
            result.headers["Content-Disposition"] == 'attachment; filename="photo.jpg"'
        )

    @pytest.mark.anyio
    async def test_cdn_502_maps_to_502(self, mock_cdn_response):
        """Test CDN 5xx is mapped to adapter 502."""
        cdn_response = mock_cdn_response(502)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn("https://cdn.example.com/asset.jpg", "image/jpeg")

        assert exc_info.value.status_code == 502
        cdn_response.aclose.assert_called_once()

    @pytest.mark.anyio
    async def test_cdn_429_maps_to_502(self, mock_cdn_response):
        """Test CDN 429 is mapped to adapter 502 (never expose 429 to Immich clients)."""
        cdn_response = mock_cdn_response(429)
        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(return_value=cdn_response)

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn("https://cdn.example.com/asset.jpg", "image/jpeg")

        assert exc_info.value.status_code == 502
        cdn_response.aclose.assert_called_once()

    @pytest.mark.anyio
    async def test_cdn_connection_error_maps_to_502(self):
        """Test CDN connection errors are mapped to adapter 502."""
        import httpx

        mock_client = AsyncMock()
        mock_client.build_request = Mock(return_value=Mock())
        mock_client.send = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused")
        )

        with (
            patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                new_callable=AsyncMock,
                return_value=mock_client,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await stream_from_cdn("https://cdn.example.com/asset.jpg", "image/jpeg")

        assert exc_info.value.status_code == 502


class TestProbeCdnImage:
    """Checking whether the CDN can serve an image."""

    @staticmethod
    async def _probe(handler) -> int | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch(
                "routers.utils.cdn_client.get_cdn_http_client",
                AsyncMock(return_value=client),
            ):
                return await probe_cdn_image("https://cdn.example.com/a.webp")

    @pytest.mark.anyio
    @pytest.mark.parametrize("status", [200, 403, 404, 502])
    async def test_returns_the_status(self, status):
        assert await self._probe(lambda _: httpx.Response(status)) == status

    @pytest.mark.anyio
    async def test_connection_error_is_no_answer(self):
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        assert await self._probe(fail) is None

    @pytest.mark.anyio
    async def test_slow_answer_is_no_answer(self):
        async def hang(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(60)
            return httpx.Response(200)

        with patch("routers.utils.cdn_client._PROBE_TIMEOUT_SECONDS", 0.01):
            assert await self._probe(hang) is None
