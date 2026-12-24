"""mcctl saves: finding local saves and suggesting push commands."""

import shlex
from pathlib import Path

import pytest

from mcctl import cli
from mcctl import saves as SV

from fakes import make_save

DAY_MS = 86_400_000


def names(locs):
    return {loc.launcher: loc.path for loc in locs}


def test_default_locations_macos(tmp_path):
    locs = names(SV.default_locations("darwin", tmp_path, {}))
    support = tmp_path / "Library" / "Application Support"
    assert locs["Minecraft"] == support / "minecraft" / "saves"
    assert locs["Prism Launcher"] == support / "PrismLauncher" / "instances"
    assert locs["CurseForge"] == tmp_path / "Documents" / "curseforge" / "minecraft" / "Instances"


def test_default_locations_windows(tmp_path):
    appdata = tmp_path / "AppData" / "Roaming"
    locs = names(SV.default_locations("win32", tmp_path, {"APPDATA": str(appdata)}))
    assert locs["Minecraft"] == appdata / ".minecraft" / "saves"
    assert locs["Prism Launcher"] == appdata / "PrismLauncher" / "instances"
    assert locs["Modrinth App"] in (appdata / "ModrinthApp" / "profiles", appdata / "com.modrinth.theseus" / "profiles")
    assert locs["CurseForge"] == tmp_path / "curseforge" / "minecraft" / "Instances"


def test_default_locations_linux(tmp_path):
    locs = names(SV.default_locations("linux", tmp_path, {"XDG_DATA_HOME": str(tmp_path / "xdg")}))
    assert locs["Minecraft"] == tmp_path / ".minecraft" / "saves"
    assert locs["Prism Launcher"] == tmp_path / "xdg" / "PrismLauncher" / "instances"
    assert "Prism Launcher (Flatpak)" in locs
    assert "CurseForge" not in locs


def test_scan_official_and_prism(tmp_path):
    official = SV.Location("Minecraft", tmp_path / "mc" / "saves")
    prism = SV.Location("Prism Launcher", tmp_path / "prism" / "instances", True)
    make_save(official.path / "My World", last_played=1 * DAY_MS)
    make_save(prism.path / "1.21 vanilla" / ".minecraft" / "saves" / "My World", last_played=3 * DAY_MS)
    make_save(prism.path / "fabric" / "minecraft" / "saves" / "Modded", modded=True, last_played=2 * DAY_MS)
    (official.path / "not a save").mkdir()

    found = SV.scan([official, prism])
    # Most recently played first; the clashing folder name gets a distinct suggestion.
    assert [(s.launcher, s.suggested_name) for s in found] == [
        ("Prism Launcher", "my-world"),
        ("Prism Launcher", "modded"),
        ("Minecraft", "my-world-2"),
    ]
    assert found[0].problem is None and found[0].mc_version == "1.21.11"
    assert "mods" in found[1].problem


def test_broken_save_reported(tmp_path):
    loc = SV.Location("Minecraft", tmp_path / "saves")
    (loc.path / "Broken").mkdir(parents=True)
    (loc.path / "Broken" / "level.dat").write_bytes(b"junk")
    [save] = SV.scan([loc])
    assert save.problem and not save.mc_version


def test_user_location_accepts_game_dir_and_instances(tmp_path):
    make_save(tmp_path / "game" / "saves" / "A")
    make_save(tmp_path / "insts" / "one" / ".minecraft" / "saves" / "B")
    found = SV.scan([SV.user_location(tmp_path / "game"), SV.user_location(tmp_path / "insts")])
    assert sorted(s.path.name for s in found) == ["A", "B"]


def test_push_command_quotes_for_the_shell(tmp_path):
    save = SV.Save(Path("/x/saves/My World"), "Minecraft", suggested_name="my-world")
    assert shlex.split(SV.push_command(save, "darwin")) == ["mcctl", "push", "/x/saves/My World", "--name", "my-world"]
    assert SV.push_command(save, "win32") == 'mcctl push "/x/saves/My World" --name my-world'


def test_cli_saves(tmp_path, capsys):
    make_save(tmp_path / "saves" / "My World", last_played=DAY_MS)
    make_save(tmp_path / "saves" / "Modded", modded=True)
    (tmp_path / "saves" / "Junk").mkdir()
    (tmp_path / "saves" / "Junk" / "level.dat").write_bytes(b"x")

    assert cli.main(["saves", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert shlex.join(["mcctl", "push", str(tmp_path / "saves" / "My World"), "--name", "my-world"]) in out
    assert "cannot push: played with mods" in out
    # A save the push check refuses is still listed, with the reason.
    assert "Junk" in out and "has no region/" in out


def test_cli_saves_nothing_found(tmp_path, capsys):
    assert cli.main(["saves", str(tmp_path)]) == 0
    assert "no Minecraft saves found" in capsys.readouterr().err


def test_scan_finds_26_layout_in_prism(tmp_path):
    prism = SV.Location("Prism Launcher", tmp_path / "instances", True)
    make_save(prism.path / "26.4.1" / "minecraft" / "saves" / "New World", layout="26", version="26.4.1")
    [save] = SV.scan([prism])
    assert (save.problem, save.mc_version, save.suggested_name) == (None, "26.4.1", "new-world")
