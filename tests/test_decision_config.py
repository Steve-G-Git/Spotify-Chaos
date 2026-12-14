import os
from dataclasses import asdict
from datetime import date

import pytest

from spotify_chaos.config import Settings, load_settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_rules import CooldownPolicy, FamiliarityPolicy
from spotify_chaos.errors import ConfigError
from spotify_chaos.history_models import HistoryError


@pytest.fixture(autouse=True)
def local_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.startswith(("SPOTIFY_", "CHAOS_")):
            monkeypatch.delenv(name, raising=False)


def test_rules_have_inspectable_defaults():
    settings = load_settings()
    assert asdict(settings.familiarity) == {
        "min_listen_seconds": 30,
        "recent_days": 90,
        "min_qualifying_plays": 3,
        "min_qualifying_days": 2,
        "min_recent_plays": 1,
    }
    assert asdict(settings.cooldowns) == {"artist_days": 7, "track_days": 30}


def test_toml_rules_configure_without_changing_absolute_exclusion(tmp_path):
    source = tmp_path / "rules.toml"
    source.write_text(
        "[familiarity]\nmin_listen_seconds=60\nrecent_days=45\n"
        "min_qualifying_plays=5\nmin_qualifying_days=3\nmin_recent_plays=2\n"
        "[cooldowns]\nartist_days=0\ntrack_days=14\n[exclusions]\nartists=[]\n",
        encoding="utf-8",
    )
    settings = load_settings(config_file=source)
    assert settings.familiarity == FamiliarityPolicy(60, 45, 5, 3, 2)
    assert settings.cooldowns == CooldownPolicy(0, 14)
    assert settings.is_excluded_artist("ＢＬＵＥ  OCTOBER")


@pytest.mark.parametrize(
    "content",
    [
        "[familiarity]\nmin_qualifying_plays=true",
        "[familiarity]\nmin_qualifying_days=0",
        '[familiarity]\nmin_listen_seconds="PRIVATE-INVALID-VALUE"',
        "[familiarity]\nrecent_days=36501",
        "[cooldowns]\nartist_days=-1",
        "[cooldowns]\ntrack_days=1.5",
        "[cooldowns]\nyesterday_ban=false",
        "[familiarity]\nPRIVATE_UNKNOWN_KEY=4",
    ],
)
def test_invalid_or_unsafe_rule_settings_fail_without_echoing_values(tmp_path, content):
    source = tmp_path / "rules.toml"
    source.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_settings(config_file=source)
    assert "PRIVATE" not in str(error.value)


def test_replaced_policy_cannot_bypass_cooldown_boundary_validation():
    policy = CooldownPolicy()
    object.__setattr__(policy, "artist_days", -2)
    with pytest.raises(HistoryError):
        CooldownIndex((), Settings(), target_date=date(2026, 11, 18), policy=policy)
