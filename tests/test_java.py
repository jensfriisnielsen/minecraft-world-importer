import pytest

from mcctl import java as J
from mcctl.settings import SettingsError

from fakes import MOJANG, fake_fetch, offline


@pytest.mark.parametrize(("version", "major"), MOJANG.items())
def test_fallback_table_matches_mojang(version, major):
    assert J.fallback_java(version) == major


@pytest.mark.parametrize(
    ("version", "major"),
    [("1.20.5", 21), ("1.20.6", 21), ("1.18", 17), ("26.1", 25), ("27.2", 25), ("26w14a", 25)],
)
def test_fallback_edges(version, major):
    assert J.fallback_java(version) == major


@pytest.mark.parametrize(("required", "tag"), [(8, 8), (16, 16), (18, 21), (21, 21), (25, 25), (30, 25)])
def test_tag_for(required, tag):
    assert J.tag_for(required) == tag


@pytest.mark.parametrize(
    ("image", "repo"),
    [
        ("docker.io/itzg/minecraft-server:java21", "docker.io/itzg/minecraft-server"),
        ("itzg/minecraft-server", "itzg/minecraft-server"),
        ("registry:5000/itzg/minecraft-server", "registry:5000/itzg/minecraft-server"),
        ("registry:5000/itzg/minecraft-server:java8", "registry:5000/itzg/minecraft-server"),
    ],
)
def test_image_repo(image, repo):
    assert J.image_repo(image) == repo


def test_resolver_uses_mojang_and_caches():
    calls = []
    r = J.Resolver(fetch=fake_fetch(calls))
    assert r.required_java("26.4.1") == (25, "Mojang")
    assert r.required_java("26.4.1") == (25, "Mojang")
    assert calls.count("https://meta/26.4.1.json") == 1
    assert r.required_java("LATEST") == (25, "Mojang")
    assert r.exists("1.21.11") is True
    assert r.exists("26.4.2") is False


def test_resolver_offline_falls_back():
    r = J.Resolver(fetch=offline)
    assert r.required_java("26.4.1") == (25, "built-in table")
    assert r.exists("26.4.1") is None


IMAGE = "docker.io/itzg/minecraft-server:java21"


def test_desired_image_ingenting_gets_java25():
    image, why = J.desired_image(IMAGE, {"VERSION": "26.4.1"}, J.Resolver(fetch=fake_fetch()))
    assert image == "docker.io/itzg/minecraft-server:java25"
    assert "Java 25" in why


def test_desired_image_override_and_validation():
    r = J.Resolver(fetch=fake_fetch())
    assert J.desired_image(IMAGE, {"VERSION": "26.4.1", "MC_JAVA": "21"}, r)[0].endswith(":java21")
    with pytest.raises(SettingsError):
        J.desired_image(IMAGE, {"MC_JAVA": "22"}, r)
