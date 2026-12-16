"""Small, validated configuration layer with safe defaults for local use."""

import ipaddress
import os
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from .decision_rules import CooldownPolicy, FamiliarityPolicy
from .errors import ConfigError

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
MISSING_SPOTIFY_CLIENT_ID = "Set SPOTIFY_CLIENT_ID in your local .env before authorizing Spotify"
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def normalize_artist_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


@dataclass(frozen=True)
class Settings:
    client_id: str = field(default="", repr=False)
    redirect_uri: str = DEFAULT_REDIRECT_URI
    token_path: Path = Path("data/token.json")
    data_dir: Path = Path("data")
    log_level: str = "INFO"
    market: str | None = None
    excluded_artist_names: frozenset[str] = frozenset({"blue october"})
    excluded_artist_ids: frozenset[str] = frozenset()
    familiarity: FamiliarityPolicy = field(default_factory=FamiliarityPolicy)
    cooldowns: CooldownPolicy = field(default_factory=CooldownPolicy)

    def __post_init__(self) -> None:
        if not isinstance(self.familiarity, FamiliarityPolicy) or not isinstance(
            self.cooldowns, CooldownPolicy
        ):
            raise ConfigError("Use validated familiarity and cooldown policies")
        # The absolute exclusion cannot be removed by an empty custom list.
        object.__setattr__(
            self,
            "excluded_artist_names",
            frozenset(normalize_artist_name(name) for name in self.excluded_artist_names)
            | {"blue october"},
        )
        if self.log_level not in _LOG_LEVELS:
            raise ConfigError("CHAOS_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
        if self.market is not None and re.fullmatch(r"[A-Z]{2}", self.market) is None:
            raise ConfigError("SPOTIFY_MARKET must be a two-letter uppercase country code")

    def validate_for_auth(self) -> None:
        if not self.client_id or self.client_id.startswith("your_"):
            raise ConfigError(MISSING_SPOTIFY_CLIENT_ID)
        try:
            uri = urlsplit(self.redirect_uri)
            address = ipaddress.ip_address(uri.hostname or "")
            port = uri.port
        except ValueError:
            raise ConfigError("Redirect URI must use an explicit loopback IP and port") from None
        if (
            uri.scheme != "http"
            or str(address) != "127.0.0.1"
            or port is None
            or not 1 <= port <= 65535
            or uri.username
            or uri.password
            or uri.query
            or uri.fragment
            or not uri.path.startswith("/")
        ):
            raise ConfigError("Use a loopback callback such as http://127.0.0.1:8765/callback")

    def is_excluded_artist(self, name: str, spotify_id: str | None = None) -> bool:
        return normalize_artist_name(name) in self.excluded_artist_names or (
            spotify_id is not None and spotify_id in self.excluded_artist_ids
        )

    def is_excluded(self, artist_name: str, artist_id: str | None = None) -> bool:
        return self.is_excluded_artist(artist_name, artist_id)


def _table(config: dict, key: str) -> dict:
    value = config.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"Configuration section [{key}] must be a table")
    return value


def _string(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ConfigError(f"{label} must be a nonempty string")
    return value.strip()


def _string_list(value: object, label: str) -> frozenset[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ConfigError(f"{label} must be a list of nonempty strings")
    return frozenset(item.strip() for item in value)


def _rule_policy(config: dict, section: str, policy_type):
    values = _table(config, section)
    permitted = {item.name for item in fields(policy_type)}
    if any(key not in permitted for key in values):
        raise ConfigError(f"Unknown setting in [{section}]; check config.example.toml")
    return policy_type(**values)


def load_settings(env_file: Path | None = None, config_file: Path | None = None) -> Settings:
    """Read explicit TOML, then environment settings; .env never overrides env vars.

    Relative paths are relative to the current working directory. No directories
    are created, credentials required, or network requests made by this function.
    """
    dotenv_path = Path(".env") if env_file is None else Path(env_file)
    if dotenv_path.is_file():
        load_dotenv(dotenv_path=dotenv_path, override=False, interpolate=False)
    elif env_file is not None:
        raise ConfigError("The requested .env file does not exist")

    config: dict = {}
    if config_file is not None:
        try:
            with Path(config_file).open("rb") as handle:
                config = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            raise ConfigError(
                "Cannot read configuration TOML; check the path and TOML syntax"
            ) from None

    spotify = _table(config, "spotify")
    chaos = _table(config, "chaos")
    exclusions = _table(config, "exclusions")
    data_dir = Path(_string(os.getenv("CHAOS_DATA_DIR", chaos.get("data_dir", "data")), "data_dir"))
    token_path = Path(
        _string(
            os.getenv("SPOTIFY_TOKEN_PATH", chaos.get("token_path", str(data_dir / "token.json"))),
            "token_path",
        )
    )
    market = os.getenv("SPOTIFY_MARKET", spotify.get("market"))
    if market == "":
        market = None
    if market is not None:
        market = _string(market, "market").upper()
    return Settings(
        client_id=_string(
            os.getenv("SPOTIFY_CLIENT_ID", ""), "SPOTIFY_CLIENT_ID", allow_empty=True
        ),
        redirect_uri=_string(
            os.getenv("SPOTIFY_REDIRECT_URI", spotify.get("redirect_uri", DEFAULT_REDIRECT_URI)),
            "redirect_uri",
        ),
        data_dir=data_dir,
        token_path=token_path,
        log_level=_string(
            os.getenv("CHAOS_LOG_LEVEL", chaos.get("log_level", "INFO")), "log_level"
        ).upper(),
        market=market,
        excluded_artist_names=_string_list(exclusions.get("artists", []), "exclusions.artists"),
        excluded_artist_ids=_string_list(exclusions.get("artist_ids", []), "exclusions.artist_ids"),
        familiarity=_rule_policy(config, "familiarity", FamiliarityPolicy),
        cooldowns=_rule_policy(config, "cooldowns", CooldownPolicy),
    )
