import json
import logging

from spotify_chaos.logging_config import JsonFormatter, redact


def test_redacts_oauth_callback_and_token_fields():
    text = 'http://127.0.0.1:8765/callback?code=sensitive-code&state=sensitive-state {"refresh_token": "refresh-value"} Bearer access-value client_secret=secret-value'
    safe = redact(text)
    for value in (
        "sensitive-code",
        "sensitive-state",
        "refresh-value",
        "access-value",
        "secret-value",
    ):
        assert value not in safe
    assert safe.count("[REDACTED]") == 5


def test_known_secret_in_unstructured_message_is_redacted():
    assert (
        redact("unexpected plain-secret response", ["plain-secret"])
        == "unexpected [REDACTED] response"
    )


def test_json_log_omits_raw_exception_and_traceback():
    try:
        raise RuntimeError("private request body")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "chaos", logging.ERROR, __file__, 1, "request failed", (), sys.exc_info()
        )
    event = json.loads(JsonFormatter().format(record))
    assert event["message"] == "request failed"
    assert event["error_type"] == "RuntimeError"
    assert "private request body" not in json.dumps(event)
    assert event["timestamp"].endswith("+00:00")
