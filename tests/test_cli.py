"""CLI flows against an in-memory stand-in for the cluster."""

import pytest

from mcctl import cli
from mcctl.cluster import ACTIVE_CM, DEFAULTS_CM
from mcctl.java import Resolver

from fakes import fake_fetch

REPO = "docker.io/itzg/minecraft-server"

DEFAULTS = {"TYPE": "VANILLA", "VERSION": "1.21.11", "MC_WORLD": "2026-lan", "SEED": "1"}


class FakeCluster:
    def __init__(self, **_):
        self.cms = {DEFAULTS_CM: dict(DEFAULTS), "mc-world-2026-lan": {"TYPE": "VANILLA", "VERSION": "1.21.11"}}
        self.restarts = 0
        self.replica_count = 1
        self.namespace = "games"
        self.image = REPO + ":java21"
        self.image_rollouts = []

    def cm(self, name):
        return dict(self.cms[name]) if name in self.cms else None

    def write_cm(self, name, data, world):
        self.cms[name] = dict(data)

    def delete_cm(self, name):
        self.cms.pop(name, None)

    def defaults(self):
        return self.cm(DEFAULTS_CM) or {}

    def world_names(self):
        return sorted(n.removeprefix("mc-world-") for n in self.cms if n.startswith("mc-world-"))

    def active_world(self):
        return (self.cm(ACTIVE_CM) or {}).get("MC_WORLD") or self.defaults().get("MC_WORLD")

    def replicas(self):
        return self.replica_count

    def server_image(self):
        return self.image

    def set_image(self, image):
        self.image = image
        self.image_rollouts.append(image)

    def restart(self, image=None):
        self.restarts += 1
        if image:
            self.set_image(image)

    def wait_ready(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    holder = {}

    def make(**kwargs):
        holder.setdefault("c", FakeCluster(**kwargs))
        return holder["c"]

    monkeypatch.setattr(cli, "Cluster", make)
    return lambda: holder["c"]


def run(*argv):
    return cli.main(list(argv))


def test_new_switch_set_flow(fake, capsys):
    assert run("new", "creative", "--type", "paper", "--version", "1.21.4", "MODE=creative") == 0
    c = fake()
    assert c.cms["mc-world-creative"]["TYPE"] == "PAPER"
    assert c.restarts == 0

    assert run("switch", "creative") == 0
    assert c.cms[ACTIVE_CM] == {**c.cms["mc-world-creative"], "MC_WORLD": "creative"}
    assert c.restarts == 1

    assert run("set", "DIFFICULTY=3") == 0
    assert c.cms[ACTIVE_CM]["DIFFICULTY"] == "3"
    assert c.restarts == 2

    # Changing an inactive world does not restart the server.
    assert run("set", "-w", "2026-lan", "MOTD=hi") == 0
    assert c.cms["mc-world-2026-lan"]["MOTD"] == "hi"
    assert c.restarts == 2

    assert run("list") == 0
    out = capsys.readouterr().out
    assert "* creative" in out and "  2026-lan" in out


def test_downgrade_refused_then_forced(fake):
    assert run("version", "1.20.1") == 1
    assert fake().cms["mc-world-2026-lan"]["VERSION"] == "1.21.11"
    assert run("version", "1.20.1", "--force", "--no-restart") == 0
    assert fake().cms["mc-world-2026-lan"]["VERSION"] == "1.20.1"
    assert fake().restarts == 0


def test_unset_and_reserved(fake):
    assert run("set", "LEVEL=x") == 1
    assert run("set", "MAX_PLAYERS=10", "--no-restart") == 0
    assert run("unset", "MAX_PLAYERS", "--no-restart") == 0
    assert "MAX_PLAYERS" not in fake().cms["mc-world-2026-lan"]
    assert run("unset", "VERSION") == 1


def test_delete_refuses_active_and_needs_confirmation(fake, monkeypatch):
    assert run("delete", "2026-lan", "--yes") == 1
    assert run("new", "tmp") == 0
    monkeypatch.setattr("builtins.input", lambda _: "nope")
    assert run("delete", "tmp") == 1
    assert "mc-world-tmp" in fake().cms
    assert run("delete", "tmp", "--yes") == 0
    assert "mc-world-tmp" not in fake().cms


def test_switch_unknown_world(fake):
    assert run("switch", "nope") == 1


def test_switch_drops_legacy_world_key(fake):
    """A minecraft-active from before MC_WORLD carried WORLD=<name>, which itzg
    reads as a world to copy from. Activating rewrites the map without it."""
    assert run("new", "ingenting") == 0
    c = fake()
    c.cms[ACTIVE_CM] = {"WORLD": "ingenting", "TYPE": "VANILLA", "VERSION": "26.4.1"}
    assert run("switch", "2026-lan") == 0
    assert "WORLD" not in c.cms[ACTIVE_CM]
    assert c.cms[ACTIVE_CM]["MC_WORLD"] == "2026-lan"
