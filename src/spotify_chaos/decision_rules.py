"""Validated local evidence and cooldown policies; no credentials or network use."""

from dataclasses import dataclass

from .errors import ConfigError


@dataclass(frozen=True)
class FamiliarityPolicy:
    min_listen_seconds: int = 30
    recent_days: int = 90
    min_qualifying_plays: int = 3
    min_qualifying_days: int = 2
    min_recent_plays: int = 1

    def __post_init__(self) -> None:
        for name, maximum in (
            ("min_listen_seconds", 86400),
            ("recent_days", 36500),
            ("min_qualifying_plays", 100000),
            ("min_qualifying_days", 36500),
            ("min_recent_plays", 100000),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ConfigError(f"familiarity.{name} must be an integer from 1 to {maximum}")


@dataclass(frozen=True)
class CooldownPolicy:
    artist_days: int = 7
    track_days: int = 30

    def __post_init__(self) -> None:
        for name in ("artist_days", "track_days"):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= 36500:
                raise ConfigError(f"cooldowns.{name} must be an integer from 0 to 36500")
