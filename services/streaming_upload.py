"""Streaming upload pipeline for forwarding large files to the Gumnut API.

Uses a three-thread pipeline to stream multipart uploads without buffering
the entire file to disk or memory:
- Event loop thread: reads request.stream() and dispatches chunks
- Parser thread: runs python-multipart, pushes file data to pipe
- Upload thread: runs sync httpx POST, reads file data from pipe

iOS live photo .MOV detection is skipped here because it requires file seeks
(random access), which is incompatible with streaming. Live photo videos are
always small (1-5MB), well below the default 100MB threshold, so they take
the buffered path where the check runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import queue
import threading
from collections.abc import Callable
from typing import IO, Any, cast
from uuid import uuid4

import httpx
import sentry_sdk
from fastapi import HTTPException, Request, status

from routers.api.constants import GUMNUT_UPLOAD_DEVICE_ID
from routers.utils.error_mapping import (
    QUOTA_EXCEEDED_DETAIL,
    QUOTA_EXCEEDED_STATUS,
    log_upstream_response,
)
from routers.utils.gumnut_client import set_refreshed_token
from services.streaming_form_parser import StreamingFormParser
from services.streaming_pipe import StreamingPipe

logger = logging.getLogger(__name__)

# How long to keep reading the request body after the Gumnut API has answered.
# The rest of a client's body (any trailing fields and the closing boundary)
# follows the file data at once, so a body still arriving this long after the
# upstream response is not part of the upload.
POST_UPLOAD_DRAIN_TIMEOUT_SECONDS = 10.0

# --- Shared httpx client (lazy singleton) ---

_streaming_http_client: httpx.Client | None = None
_streaming_client_lock = threading.Lock()


def _get_streaming_http_client() -> httpx.Client:
    global _streaming_http_client
    if _streaming_http_client is None:
        with _streaming_client_lock:
            if _streaming_http_client is None:
                _streaming_http_client = httpx.Client(
                    timeout=httpx.Timeout(
                        connect=30.0, read=600.0, write=600.0, pool=30.0
                    ),
                    limits=httpx.Limits(
                        max_connections=10, max_keepalive_connections=5
                    ),
                )
    return _streaming_http_client


def close_streaming_http_client() -> None:
    """Close the shared streaming httpx client. Call on application shutdown."""
    global _streaming_http_client
    with _streaming_client_lock:
        if _streaming_http_client is not None:
            _streaming_http_client.close()
            _streaming_http_client = None


class StreamingUploadPipeline:
    """Coordinates the three-thread streaming upload pipeline.

    Usage:
        pipeline = StreamingUploadPipeline(request, api_base_url, jwt_token, library_id)
        result = await pipeline.execute(extract_fields_fn)
        # result is the JSON dict from the Gumnut API
        # pipeline.last_status_code has the HTTP status (200=duplicate, 201=created)
        # pipeline.refreshed_token has the JWT if the Gumnut API refreshed it
    """

    def __init__(
        self,
        request: Request,
        api_base_url: str,
        jwt_token: str,
        library_id: str | None,
    ) -> None:
        self._request = request
        self._api_base_url = api_base_url
        self._jwt_token = jwt_token
        # Bypassing the SDK also bypasses its default query parameter, so the
        # bound library travels as the form field the upload endpoint reads.
        self._library_id = library_id

        self._pipe = StreamingPipe(maxsize=64)
        self._form_parser = StreamingFormParser(self._pipe)
        self._parser = self._form_parser.create_parser(
            request.headers.get("content-type", "")
        )
        self._chunk_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        self._parse_error: BaseException | None = None

        # Populated after successful upload
        self.refreshed_token: str | None = None
        self.last_status_code: int | None = None
        # The upstream error detail behind a raised HTTPException, so the
        # caller can react to what the Gumnut API said (e.g. library gone).
        self.last_error_detail: str | None = None

    @property
    def form_parser(self) -> StreamingFormParser:
        return self._form_parser

    # --- Thread workers ---

    def _run_parser(self) -> None:
        """Run the multipart parser, reading chunks from the queue."""
        try:
            while True:
                try:
                    chunk = self._chunk_queue.get(timeout=300)
                except queue.Empty:
                    raise TimeoutError("Timed out waiting for request body chunks")
                if chunk is None:
                    break
                self._parser.write(chunk)
            self._parser.finalize()
            self._form_parser.mark_finalized()
        except Exception as e:
            self._parse_error = e
            self._pipe.set_error(e)
            self._form_parser.headers_ready.set()
            raise

    def _put_chunk_blocking(self, chunk_data: bytes | None) -> None:
        """Put a chunk into the queue with 1s timeout loop.

        Checks parse_error between attempts so a failed parser thread is
        detected quickly rather than blocking a thread pool worker forever.
        """
        elapsed = 0.0
        while True:
            if self._parse_error is not None:
                raise self._parse_error
            try:
                self._chunk_queue.put(chunk_data, timeout=1.0)
                return
            except queue.Full:
                elapsed += 1.0
                if elapsed >= 300:
                    raise TimeoutError("chunk_queue stalled — full for 300s")

    def _drain_and_signal_parser_exit(self) -> None:
        """Drain chunk_queue and send sentinel to unblock _run_parser."""
        try:
            while True:
                self._chunk_queue.get_nowait()
        except queue.Empty:
            pass
        for _ in range(10):
            try:
                self._chunk_queue.put(None, timeout=0.1)
                return
            except queue.Full:
                with contextlib.suppress(queue.Empty):
                    self._chunk_queue.get_nowait()

    async def _feed_chunks(self) -> None:
        """Read request body and enqueue chunks for the parser thread."""
        try:
            async for chunk in self._request.stream():
                await asyncio.to_thread(self._put_chunk_blocking, chunk)
            await asyncio.to_thread(self._put_chunk_blocking, None)
        except asyncio.CancelledError:
            # Unblock parser thread on cancellation; pipe error is already
            # set by the caller before cancel.
            self._drain_and_signal_parser_exit()
            raise
        except Exception as e:
            if self._parse_error is None:
                self._parse_error = e
            self._pipe.set_error(e)
            self._drain_and_signal_parser_exit()
            raise

    def _sync_upload(
        self,
        extract_fields_fn: Callable[[dict[str, str]], Any],
    ) -> dict[str, Any]:
        """Run the sync httpx POST to the Gumnut API.

        Args:
            extract_fields_fn: Callable that extracts upload fields from
                form_parser.form_fields. Passed as argument to avoid
                circular imports with assets.py.
        """
        if not self._form_parser.headers_ready.wait(timeout=30):
            raise TimeoutError("Timed out waiting for file part headers")

        if self._parse_error is not None:
            raise self._parse_error

        filename = self._form_parser.filename
        content_type = self._form_parser.content_type
        if not filename or not content_type:
            raise ValueError("Missing file part 'assetData'")

        file_created_at, file_modified_at = extract_fields_fn(
            self._form_parser.form_fields
        )
        # Synthesize the device fields the Gumnut API requires (see
        # GUMNUT_UPLOAD_DEVICE_ID).
        device_asset_id = str(uuid4())
        device_id = GUMNUT_UPLOAD_DEVICE_ID

        content_length = self._request.headers.get("content-length", "unknown")
        logger.info(
            "Streaming %s to the Gumnut API (%s bytes)",
            filename,
            content_length,
            extra={
                "upload_filename": filename,
                "content_type": content_type,
                "content_length": content_length,
            },
        )

        form_fields = {
            "device_asset_id": device_asset_id,
            "device_id": device_id,
            "file_created_at": file_created_at.isoformat(),
            "file_modified_at": file_modified_at.isoformat(),
        }
        if self._library_id:
            form_fields["library_id"] = self._library_id

        # Bypasses the Gumnut SDK because the pipe-backed body is non-replayable,
        # making SDK-level retry impossible. Token refresh is captured from the
        # response headers after the POST completes, but if the JWT expires during
        # a multi-minute upload, the request will fail with no recovery path.
        try:
            response = _get_streaming_http_client().post(
                f"{self._api_base_url}/api/assets",
                params={"respect_exclusions": "true"},
                headers={"Authorization": f"Bearer {self._jwt_token}"},
                files={
                    "asset_data": (
                        filename,
                        cast(IO[bytes], self._pipe),
                        content_type,
                    ),
                },
                data=form_fields,
            )
        except httpx.TimeoutException as e:
            raise TimeoutError("Upstream upload timed out") from e
        except httpx.HTTPError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Upload failed",
            ) from e

        self.last_status_code = response.status_code
        detail: str | None = None
        if response.status_code in (200, 201):
            logger.info(
                "the Gumnut API responded %d for %s",
                response.status_code,
                filename,
                extra={
                    "status_code": response.status_code,
                    "upload_filename": filename,
                },
            )
        else:
            try:
                body = response.json()
                detail = str(body.get("detail", response.text))
            except Exception:
                detail = response.text
            self.last_error_detail = detail
            log_upstream_response(
                logger,
                context="streaming_upload",
                status_code=response.status_code,
                message=f"the Gumnut API upload error for {filename}",
                extra={
                    "upload_filename": filename,
                    "error_detail": detail[:500],
                },
            )

        if response.status_code == 429:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Service temporarily unavailable",
            )

        if response.status_code not in (200, 201):
            if detail is None:
                detail = response.text
            # Over-quota upload: surface Immich's native 400 instead of letting
            # the 507 fall through to the generic 5xx -> 502 mapping below.
            if response.status_code == status.HTTP_507_INSUFFICIENT_STORAGE:
                raise HTTPException(
                    status_code=QUOTA_EXCEEDED_STATUS,
                    detail=QUOTA_EXCEEDED_DETAIL,
                )
            # Map upstream 5xx and 401 to 502: a 401 from the Gumnut API means
            # the adapter's internal JWT expired, not the client's session.
            # Forwarding 401 would cause Immich clients to clear their session.
            client_status = (
                status.HTTP_502_BAD_GATEWAY
                if response.status_code >= 500 or response.status_code == 401
                else response.status_code
            )
            raise HTTPException(
                status_code=client_status,
                detail="Upload failed",
            )

        # Capture refreshed token for propagation to event loop
        new_token = response.headers.get("x-new-access-token")
        if new_token:
            self.refreshed_token = new_token

        return response.json()

    # --- Main orchestration ---

    async def execute(
        self, extract_fields_fn: Callable[[dict[str, str]], Any]
    ) -> dict[str, Any]:
        """Run the full streaming upload pipeline.

        Args:
            extract_fields_fn: Callable that extracts UploadFields from a
                dict of form field strings. Passed to avoid circular imports.

        Returns:
            The JSON response dict from the Gumnut API.

        Raises:
            HTTPException: On auth, validation, timeout, or upstream errors.
        """
        feed_task: asyncio.Task[None] | None = None
        parser_future: asyncio.Future[None] | None = None
        try:
            with sentry_sdk.start_span(
                op="http.client", name="gumnut.assets.create.streaming"
            ) as span:
                span.set_data("upload.strategy", "streaming")

                feed_task = asyncio.create_task(self._feed_chunks())
                parser_future = asyncio.get_running_loop().run_in_executor(
                    None, self._run_parser
                )
                result = await asyncio.to_thread(self._sync_upload, extract_fields_fn)

                # Publish any refreshed token captured during the threaded
                # upload onto the request's holder. Calling set_refreshed_token
                # inside the to_thread context would propagate only when the
                # middleware already installed this request's holder (the
                # copied context shares the holder object); without one, the
                # lazily created holder stays in the copied context. The
                # explicit re-publish here keeps the pipeline correct without
                # depending on that precondition.
                if self.refreshed_token:
                    set_refreshed_token(self.refreshed_token)

                # Wait for feed + parser to complete. The asset already exists,
                # so a body that keeps arriving is cut off (the finally block
                # stops the feed) rather than failing the upload.
                try:
                    async with asyncio.timeout(POST_UPLOAD_DRAIN_TIMEOUT_SECONDS):
                        await asyncio.shield(feed_task)
                        await asyncio.shield(parser_future)
                except TimeoutError:
                    logger.warning(
                        "Request body still arriving after the upload completed",
                        extra={
                            "asset_id": result.get("id"),
                            "drain_timeout_seconds": POST_UPLOAD_DRAIN_TIMEOUT_SECONDS,
                        },
                    )
                except Exception:
                    if self._parse_error is not None:
                        logger.exception(
                            "Parser error after upload completed",
                            extra={"error": str(self._parse_error)},
                        )

                span.set_data("upload.filename", self._form_parser.filename)
                span.set_data("upload.content_type", self._form_parser.content_type)

            return result

        finally:
            if self._parse_error is not None:
                self._pipe.set_error(self._parse_error)

            if feed_task is not None:
                if not feed_task.done():
                    if not self._pipe.has_error:
                        self._pipe.set_error(Exception("Upload aborted"))
                    feed_task.cancel()
                # Always await, even when the task already finished: a feeder
                # that failed (e.g. the client disconnected mid-body) holds its
                # exception until retrieved, and an unretrieved task exception
                # is logged by asyncio at error level on garbage collection.
                # The failure itself still reaches the caller through the pipe
                # error, so swallowing it here loses nothing.
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await feed_task

            self._drain_and_signal_parser_exit()

            if parser_future is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(parser_future, timeout=5)
