import io
import logging
from typing import Any

import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.logging import SentryLogsHandler
from sentry_sdk.transport import Transport

from config.sentry import _before_send_log


def _export(records: list[logging.LogRecord]) -> tuple[list[dict[str, Any]], str]:
    """Exercise stdlib-to-Sentry conversion and the serialized export boundary."""
    envelopes: list[Envelope] = []

    class CaptureTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            envelopes.append(envelope)

    client = sentry_sdk.Client(
        dsn="https://key@example.invalid/1",
        default_integrations=False,
        transport=CaptureTransport(),
        _experiments={"enable_logs": True},
        before_send_log=_before_send_log,
    )
    output = io.StringIO()
    console = logging.StreamHandler(output)
    sentry = SentryLogsHandler()
    with sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        try:
            for record in records:
                console.handle(record)
                sentry.handle(record)
            client.flush()
        finally:
            client.close()
    logs = []
    for envelope in envelopes:
        for item in envelope.items:
            if item.type == "log":
                payload = item.payload.json
                assert payload is not None
                logs.extend(payload["items"])
    return logs, output.getvalue()


def _record(
    name: str, message: str, args: tuple, level: int = logging.INFO
) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, message, args, None)


ACCESS_TEMPLATE = '%s - "%s %s HTTP/%s" %d'


def test_successful_health_checks_stay_on_console_but_not_in_sentry():
    records = [
        _record(
            "uvicorn.access",
            ACCESS_TEMPLATE,
            ("192.0.2.1:1234", "GET", path, "1.1", 200),
        )
        for path in ("/api/server/ping", "/api/server/ping?source=monitor")
    ]
    logs, console = _export(records)

    assert logs == []
    for record in records:
        assert record.getMessage() in console


def test_sentry_keeps_failures_and_unrelated_access_records():
    records = [
        _record(
            "uvicorn.access",
            ACCESS_TEMPLATE,
            ("192.0.2.1:1234", method, path, "1.1", status),
            level=level,
        )
        for method, path, status, level in (
            ("GET", "/api/server/ping", 500, logging.INFO),
            ("GET", "/api/server/ping", 404, logging.INFO),
            ("GET", "/api/server/ping", 204, logging.INFO),
            ("POST", "/api/server/ping", 200, logging.INFO),
            ("GET", "/api/server/ping-extra", 200, logging.INFO),
            ("GET", "/api/server/ping/", 200, logging.INFO),
            ("GET", "/api/assets?next=/api/server/ping", 200, logging.INFO),
            ("GET", "/api/server/ping", 200, logging.WARNING),
            ("GET", "/api/server/ping", 200, logging.ERROR),
        )
    ]
    records.append(
        _record(
            "another.logger",
            ACCESS_TEMPLATE,
            ("192.0.2.1:1234", "GET", "/api/server/ping", "1.1", 200),
        )
    )
    logs, _ = _export(records)

    assert [log["body"] for log in logs] == [r.getMessage() for r in records]


def test_sentry_keeps_info_without_access_metadata():
    log = {"severity_text": "info", "body": "diagnostic", "attributes": {}}

    assert _before_send_log(log, {}) is not None
