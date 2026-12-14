"""Structured logs that avoid printing credentials or OAuth callback codes."""

import json
import logging
import re
import sys
from collections.abc import Iterable
from datetime import UTC, datetime

_SENSITIVE_FIELD = re.compile(
    r"(?i)(\b(?:access_token|refresh_token|client_secret|code_verifier|authorization|code|state)"
    r"[\"']?\s*[:=]\s*[\"']?)([^\s&,\"'<>}]+)"
)
_BEARER = re.compile(r"(?i)(\bBearer\s+)[^\s,\"'<>]+")


def redact(message: str, secrets: Iterable[str] = ()) -> str:
    result = message
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        result = result.replace(secret, "[REDACTED]")
    result = _BEARER.sub(r"\1[REDACTED]", result)
    return _SENSITIVE_FIELD.sub(r"\1[REDACTED]", result)


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        event = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage(), self.secrets),
        }
        if record.exc_info and record.exc_info[0]:
            # Third-party exception messages and tracebacks may embed requests.
            event["error_type"] = record.exc_info[0].__name__
        return json.dumps(event, ensure_ascii=False)


def configure_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter(secrets))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # HTTP debug logs can reveal request headers before our app sees errors.
    for name in ("urllib3", "requests", "httpx", "httpcore", "spotipy"):
        logging.getLogger(name).setLevel(logging.WARNING)
