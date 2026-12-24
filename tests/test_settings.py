import pytest

from mcctl import settings as S

DEFAULTS = {"TYPE": "VANILLA", "VERSION": "1.21.11", "MOTD": "kilenflex", "MC_WORLD": "2026-lan", "SEED": "1"}


@pytest.mark.parametrize("name", ["2026-lan", "a", "creative-2"])
def test_valid_world_names(name):
    assert S.validate_world_name(name) == name


@pytest.mark.parametrize("name", ["", "../x", "Caps", "-lead", "trail-", "a/b", "x" * 51])
def test_invalid_world_names(name):
    with pytest.raises(S.SettingsError):
        S.validate_world_name(name)


@pytest.mark.parametrize("key", ["MC_WORLD", "WORLD", "LEVEL", "EULA", "RCON_PASSWORD", "motd", "1X", "A-B"])
def test_rejected_keys(key):
    with pytest.raises(S.SettingsError):
        S.validate_key(key)


def test_parse_assignments_keeps_equals_and_spaces_and_normalizes_type():
    assert S.parse_assignments(["MOTD=a=b c", "TYPE=paper"]) == {"MOTD": "a=b c", "TYPE": "PAPER"}
    with pytest.raises(S.SettingsError):
        S.parse_assignments(["NOEQUALS"])
    with pytest.raises(S.SettingsError):
        S.parse_assignments(["TYPE=forge"])


@pytest.mark.parametrize(
    ("old", "new", "down"),
    [
        ("1.21.11", "1.21.2", True),  # numeric, not lexical
        ("1.21.2", "1.21.11", False),
        ("1.21", "1.20.6", True),
        ("1.21.11", "1.21.11", False),
        ("LATEST", "1.20.1", False),  # cannot tell: allowed
        (None, "1.20.1", False),
    ],
)
def test_is_downgrade(old, new, down):
    assert S.is_downgrade(old, new) is down


def test_effective_layers_defaults_world_and_name():
    eff = S.effective(DEFAULTS, {"TYPE": "PAPER", "MC_WORLD": "ignored", "WORLD": "stale"}, "test")
    assert eff["TYPE"] == "PAPER"
    assert eff["VERSION"] == "1.21.11"
    assert eff["MC_WORLD"] == "test"
    # itzg would treat WORLD as a world to copy from; it must never leak through.
    assert "WORLD" not in eff


def test_downgrade_needs_force():
    current = S.effective(DEFAULTS, {}, "w")
    with pytest.raises(S.SettingsError, match="downgrade"):
        S.check_change("w", current, {"VERSION": "1.20.1"}, force=False)
    warnings = S.check_change("w", current, {"VERSION": "1.20.1"}, force=True)
    assert any("downgrading" in w for w in warnings)


def test_type_change_and_latest_warn():
    current = S.effective(DEFAULTS, {}, "w")
    assert S.check_change("w", current, {"TYPE": "PAPER"}, force=False)
    assert S.check_change("w", current, {"VERSION": "LATEST"}, force=False)
    assert S.check_change("w", current, {"VERSION": "1.21.11"}, force=False) == []


def test_unset_pinned_needs_force():
    with pytest.raises(S.SettingsError):
        S.check_unset("w", ["VERSION"], force=False)
    S.check_unset("w", ["VERSION", "MOTD"], force=True)


def test_new_world_pins_type_version_and_a_fresh_seed():
    data = S.new_world_settings(DEFAULTS, None, None, None, {"MODE": "creative"})
    assert data["TYPE"] == "VANILLA"
    assert data["VERSION"] == "1.21.11"
    assert data["SEED"] != DEFAULTS["SEED"]
    assert data["MODE"] == "creative"
    assert S.new_world_settings(DEFAULTS, "fabric", "1.21.4", "42", {})["TYPE"] == "FABRIC"
