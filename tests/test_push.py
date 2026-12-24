"""mcctl push / login / token / import: format checks, sealing, and both flows."""

import argparse
import gzip
import io
import json
import stat
import tarfile
from datetime import datetime, timedelta, timezone

import pytest

from mcctl import cli, nbt, sealed
from mcctl import push_format as PF
from mcctl.java import Resolver
from mcctl.store import TOKEN_FORMAT

from fakes import FakeStore, fake_fetch, level_dat, make_save
from test_cli import FakeCluster

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
TOKEN = {
    "format": TOKEN_FORMAT,
    "endpoint": "https://s3.example",
    "region": "eu-central-1",
    "bucket": "kilenflex-push",
    "access_key_id": "AK",
    "secret_access_key": "SK",
}
PASS = "correct horse battery staple"


def packed(tmp_path, **kwargs):
    save = make_save(tmp_path / "saves" / "My World", **kwargs)
    info = PF.inspect_save(save)
    archive = tmp_path / "world.tar.gz"
    manifest = PF.pack(save, archive, "my-world", info, client="test", now=NOW)
    return save, archive, manifest


# --- NBT / level.dat -----------------------------------------------------------


def test_level_dat_parsed():
    info = PF.parse_level_dat(level_dat(version="26.4.1", data_version=4800, seed=-7))
    assert info == PF.SaveInfo("My World", "26.4.1", 4800, False, "-7")


@pytest.mark.parametrize(
    "raw",
    [b"", b"not gzip", gzip.compress(b"\x0a\x00\x00\x01\x00"), gzip.compress(b"\x08")],
)
def test_bad_nbt_rejected(raw):
    with pytest.raises(PF.FormatError):
        PF.parse_level_dat(raw)


def test_nbt_huge_list_count_is_bounded():
    # A list claiming 2^31-1 elements must fail fast, not allocate.
    data = b"\x0a\x00\x00" + b"\x09\x00\x01L" + b"\x01" + b"\x7f\xff\xff\xff"
    with pytest.raises(nbt.NBTError):
        nbt.loads(data)


# --- pack / verify ---------------------------------------------------------------


def test_pack_verify_round_trip(tmp_path):
    _, archive, manifest = packed(tmp_path)
    assert manifest["files"] == 3  # level.dat, region/r.0.0.mca, playerdata/uuid.dat
    m = PF.verify_manifest(PF.manifest_bytes(manifest), NOW)
    assert PF.verify_archive(archive, m).mc_version == "1.21.11"
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "world/session.lock" not in names
    assert all(n == "world" or n.startswith("world/") for n in names)


def test_pack_skips_symlinks(tmp_path):
    save = make_save(tmp_path / "s")
    (save / "link").symlink_to("/etc/passwd")
    archive = tmp_path / "w.tar.gz"
    PF.pack(save, archive, "s", PF.inspect_save(save), client="t", now=NOW)
    with tarfile.open(archive) as tar:
        assert "world/link" not in tar.getnames()


def test_inspect_rejects_non_worlds(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(PF.FormatError, match="no level.dat"):
        PF.inspect_save(tmp_path / "empty")
    save = make_save(tmp_path / "noregion")
    (save / "region" / "r.0.0.mca").unlink()
    (save / "region").rmdir()
    with pytest.raises(PF.FormatError, match="region"):
        PF.inspect_save(save)


def test_slug():
    assert PF.slug("My World!") == "my-world"
    assert PF.slug("???") == "world"
    assert len(PF.slug("x" * 80)) == 50


@pytest.mark.parametrize(
    "change, match",
    [
        ({"format": "mcctl-push/0"}, "unknown format"),
        ({"name": "Bad Name"}, "invalid world name"),
        ({"id": "other-123"}, "bad upload id"),
        ({"sha256": "nothex"}, "sha256"),
        ({"size": True}, "size"),
        ({"created": (NOW - timedelta(days=8)).isoformat()}, "older"),
        ({"created": (NOW + timedelta(days=2)).isoformat()}, "future"),
    ],
)
def test_bad_manifest(tmp_path, change, match):
    _, _, manifest = packed(tmp_path)
    with pytest.raises(PF.FormatError, match=match):
        PF.verify_manifest(PF.manifest_bytes({**manifest, **change}), NOW)


def _retar(archive, manifest, members):
    """Rewrite the archive with extra members and fix size/sha in the manifest."""
    buf = io.BytesIO()
    with tarfile.open(archive) as src, tarfile.open(fileobj=buf, mode="w:gz") as dst:
        for m in src:
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        for ti, data in members:
            dst.addfile(ti, io.BytesIO(data) if data is not None else None)
    archive.write_bytes(buf.getvalue())
    return {**manifest, "size": archive.stat().st_size, "sha256": PF.sha256_file(archive)}


def _ti(name, type_=tarfile.REGTYPE, data=b"x", linkname=""):
    ti = tarfile.TarInfo(name)
    ti.type = type_
    ti.size = len(data) if type_ == tarfile.REGTYPE else 0
    ti.linkname = linkname
    return ti, (data if type_ == tarfile.REGTYPE else None)


@pytest.mark.parametrize(
    "member, match",
    [
        (_ti("world/../../etc/cron.d/x"), "unsafe path"),
        (_ti("/abs"), "unsafe path"),
        (_ti("elsewhere/file"), "outside"),
        (_ti("world/link", tarfile.SYMTYPE, linkname="/etc/passwd"), "not a regular file"),
        (_ti("world/hard", tarfile.LNKTYPE, linkname="world/level.dat"), "not a regular file"),
    ],
)
def test_unsafe_archive_rejected(tmp_path, member, match):
    _, archive, manifest = packed(tmp_path)
    manifest = _retar(archive, manifest, [member])
    with pytest.raises(PF.FormatError, match=match):
        PF.verify_archive(archive, manifest)


def test_tampered_archive_rejected(tmp_path):
    _, archive, manifest = packed(tmp_path)
    raw = archive.read_bytes()
    archive.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(PF.FormatError, match="sha256"):
        PF.verify_archive(archive, manifest)


def test_version_mismatch_and_modded_rejected(tmp_path):
    _, archive, manifest = packed(tmp_path)
    with pytest.raises(PF.FormatError, match="level.dat says"):
        PF.verify_archive(archive, {**manifest, "mc_version": "1.20.4"})
    _, archive, manifest = packed(tmp_path / "m", modded=True)
    with pytest.raises(PF.FormatError, match="mods"):
        PF.verify_archive(archive, manifest)


# --- sealing ---------------------------------------------------------------------


def test_seal_round_trip_and_failures():
    blob = sealed.seal({**TOKEN, "token_id": "t1"}, PASS, n=2**10)
    assert sealed.header(blob)["token_id"] == "t1"
    assert sealed.unseal(blob, PASS)["secret_access_key"] == "SK"
    assert b"SK" not in blob
    with pytest.raises(sealed.SealError, match="wrong passphrase"):
        sealed.unseal(blob, PASS + "!")
    env = json.loads(blob)
    # The header is authenticated: a swapped token_id breaks decryption.
    with pytest.raises(sealed.SealError):
        sealed.unseal(json.dumps({**env, "token_id": "t2"}).encode(), PASS)
    with pytest.raises(sealed.SealError, match="out of range"):
        sealed.unseal(json.dumps({**env, "kdf": {**env["kdf"], "n": 2**30}}).encode(), PASS)
    with pytest.raises(sealed.SealError, match="at least"):
        sealed.seal(TOKEN, "short")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("MCCTL_PUSH_TOKEN", raising=False)
    monkeypatch.delenv("KUBECONFIG", raising=False)

    def no_cluster(**_):
        raise AssertionError("this command must not touch the cluster")

    monkeypatch.setattr(cli, "Cluster", no_cluster)
    return tmp_path


def test_login_writes_private_token(home, monkeypatch):
    blob = sealed.seal({**TOKEN, "token_id": "t1"}, PASS, n=2**10)
    monkeypatch.setattr(sealed, "packaged", lambda: blob)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASS)
    assert cli.main(["login"]) == 0
    path = home / "config" / "mcctl" / "push.json"
    assert json.loads(path.read_text())["token_id"] == "t1"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    monkeypatch.setattr("getpass.getpass", lambda prompt="": "wrong wrong wrong wrong")
    assert cli.main(["login"]) == 1


def test_token_seal_reads_stdin(home, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(TOKEN)))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASS)
    monkeypatch.setattr(sealed, "SCRYPT_N", 2**10)
    out = home / "push-token.enc"
    assert cli.main(["token", "seal", "-o", str(out)]) == 0
    token = sealed.unseal(out.read_bytes(), PASS)
    assert token["bucket"] == "kilenflex-push" and token["token_id"]


# --- push (player) -------------------------------------------------------------


def test_push_uploads_archive_then_manifest(home, monkeypatch, capsys):
    from mcctl.store import save_token

    save_token({**TOKEN, "token_id": "old"})
    monkeypatch.setattr(sealed, "packaged_token_id", lambda: "new")
    bucket = {}
    monkeypatch.setattr(cli.Store, "from_token", FakeStore.shared(bucket))
    save = make_save(home / "saves" / "Castle Build")
    assert cli.main(["push", str(save)]) == 0
    err = capsys.readouterr().err
    assert "newer push token" in err
    manifests = [k for k in bucket if k.endswith(".json")]
    assert len(manifests) == 1 and manifests[0].startswith("incoming/castle-build-")
    manifest = PF.verify_manifest(bucket[manifests[0]])
    archive_key, _ = PF.keys(manifest["id"])
    assert archive_key in bucket


def test_push_without_token(home):
    save = make_save(home / "s")
    assert cli.main(["push", str(save)]) == 1


# --- import (server) -----------------------------------------------------------


class ImportCluster(FakeCluster):
    def __init__(self, fail=False):
        super().__init__()
        self.jobs = []
        self.fail = fail

    def run_pvc_job(self, name, script, env, timeout=600, image=""):
        from mcctl.cluster import ClusterError

        self.jobs.append((name, env, image))
        if self.fail:
            raise ClusterError("job failed")
        return ""


def upload(store, tmp_path, name="castle", **kwargs):
    save = make_save(tmp_path / name, **kwargs)
    archive = tmp_path / f"{name}.tar.gz"
    manifest = PF.pack(save, archive, name, PF.inspect_save(save), client="t", now=NOW)
    archive_key, manifest_key = PF.keys(manifest["id"])
    store.put_file(archive_key, archive)
    store.put_bytes(manifest_key, PF.manifest_bytes(manifest))
    return manifest


def app(cluster):
    return cli.App(cluster, argparse.Namespace(), resolver=Resolver(fetch=fake_fetch()))


def test_import_creates_pinned_world_and_cleans_up(tmp_path):
    store, cluster = FakeStore(), ImportCluster()
    manifest = upload(store, tmp_path, seed=99)
    assert app(cluster).import_once(store, NOW) == ["castle"]
    assert cluster.cms["mc-world-castle"] == {"TYPE": "VANILLA", "VERSION": "1.21.11", "SEED": "99"}
    (name, env, image), = cluster.jobs
    assert env["W"] == "castle" and env["SHA256"] == manifest["sha256"]
    assert image == cli.IMPORT_IMAGE
    assert store.objects == {}
    # Never switched to.
    assert cluster.active_world() == "2026-lan" and cluster.restarts == 0


def test_import_rejects_and_deletes_bad_uploads(tmp_path):
    store, cluster = FakeStore(), ImportCluster()
    upload(store, tmp_path, name="2026-lan")  # name taken
    m = upload(store, tmp_path / "x", name="tampered")
    archive_key, _ = PF.keys(m["id"])
    store.objects[archive_key] += b"junk"
    store.put_bytes("incoming/garbage.json", b"{not json")
    assert app(cluster).import_once(store, NOW) == []
    assert store.objects == {}
    assert cluster.jobs == [] and "mc-world-tampered" not in cluster.cms


def test_import_failure_on_our_side_keeps_upload(tmp_path):
    store, cluster = FakeStore(), ImportCluster(fail=True)
    upload(store, tmp_path)
    assert app(cluster).import_once(store, NOW) == []
    assert "mc-world-castle" not in cluster.cms  # rolled back
    assert len(store.objects) == 2  # retried next pass


def test_import_ignores_incomplete_uploads(tmp_path):
    store, cluster = FakeStore(), ImportCluster()
    store.put_bytes("incoming/castle-x.tar.gz", b"partial")
    assert app(cluster).import_once(store, NOW) == []
    assert list(store.objects) == ["incoming/castle-x.tar.gz"]


# --- 26.x layout ------------------------------------------------------------------


def test_26_layout_inspected(tmp_path):
    save = make_save(tmp_path / "w", layout="26", version="26.4.1", data_version=5141, seed=-5699897409614622535)
    info = PF.inspect_save(save)
    assert (info.mc_version, info.seed) == ("26.4.1", "-5699897409614622535")


def test_26_layout_round_trip(tmp_path):
    save = make_save(tmp_path / "w", layout="26", version="26.4.1", data_version=5141, seed=-7)
    archive = tmp_path / "w.tar.gz"
    manifest = PF.pack(save, archive, "w", PF.inspect_save(save), client="t", now=NOW)
    info = PF.verify_archive(archive, PF.verify_manifest(PF.manifest_bytes(manifest), NOW))
    assert (info.mc_version, info.seed) == ("26.4.1", "-7")


def test_26_layout_without_regions_rejected(tmp_path):
    save = make_save(tmp_path / "w", layout="26")
    region = save / "dimensions" / "minecraft" / "overworld" / "region"
    (region / "r.0.0.mca").unlink()
    region.rmdir()
    with pytest.raises(PF.FormatError, match="region"):
        PF.inspect_save(save)
