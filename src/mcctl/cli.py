"""mcctl: switch Minecraft worlds, versions and settings on kilenflex."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from kubernetes.client.rest import ApiException

from mcctl import __doc__ as PACKAGE_DOC
from mcctl import __version__
from mcctl import push_format as PF
from mcctl import saves as SV
from mcctl import sealed
from mcctl import settings as S
from mcctl.cluster import ACTIVE_CM, Cluster, ClusterError, info
from mcctl.java import Resolver, desired_image
from mcctl.store import Store, StoreError, load_token, save_token, validate_token

# The PVC job that unpacks an imported world needs wget with TLS and sha256sum.
IMPORT_IMAGE = os.environ.get("IMPORT_IMAGE", "docker.io/library/alpine:3.22")
PRESIGN_SECONDS = 1800


def warn(msg: str) -> None:
    print(f"mcctl: warning: {msg}", file=sys.stderr)


class App:
    def __init__(
        self, cluster: Cluster | None, args: argparse.Namespace, resolver: Resolver | None = None
    ) -> None:
        self.k = cluster
        self.args = args
        self.java = resolver or Resolver()

    # --- helpers ----------------------------------------------------------

    def overrides(self, world: str) -> dict[str, str] | None:
        return self.k.cm(S.world_cm(world))

    def require_world(self, world: str) -> dict[str, str]:
        data = self.overrides(world)
        if data is None:
            raise S.SettingsError(
                f"no world {world!r} (see: mcctl list; create with: mcctl new {world})"
            )
        return data

    def effective(self, world: str) -> dict[str, str]:
        return S.effective(self.k.defaults(), self.overrides(world) or {}, world)

    def target_world(self) -> str:
        world = getattr(self.args, "world", None) or self.k.active_world()
        if not world:
            raise S.SettingsError("no active world")
        return world

    def activate(self, world: str) -> None:
        # Written whole (PUT), so a legacy WORLD key from before MC_WORLD is dropped.
        data = {**self.require_world(world), S.WORLD_KEY: world}
        self.k.write_cm(ACTIVE_CM, data, world)

    def desired_image(self, world: str) -> tuple[str, str]:
        """The image (javaN tag) the world's effective settings need."""
        return desired_image(self.k.server_image(), self.effective(world), self.java)

    def check_version(self, version: str) -> None:
        """Catch typos before they turn into a crash-looping server."""
        known = self.java.exists(version)
        if known is None:
            warn(f"cannot reach Mojang to verify that version {version} exists")
        elif not known and not getattr(self.args, "force", False):
            raise S.SettingsError(
                f"Mojang does not know Minecraft version {version!r}. "
                "Re-run with --force to use it anyway."
            )

    def restart(self) -> None:
        """Make the server run the active world as configured, on the right Java."""
        world = self.k.active_world() or ""
        current = self.k.server_image()
        image, why = self.desired_image(world)
        change = image if image != current else None

        if getattr(self.args, "no_restart", False):
            info("config saved; restart later with: mcctl restart")
            if change:
                warn(
                    f"the Java image has to change ({current} -> {image}); "
                    "the host's mcctl-reconcile service will roll that out shortly"
                )
            return
        if not self.k.replicas():
            if change:
                self.k.set_image(image)
                info(f"Java image {current} -> {image} ({why})")
            info(
                "server is scaled to 0; start it with: "
                f"kubectl -n {self.k.namespace} scale deployment/minecraft --replicas=1"
            )
            return
        if change:
            info(f"Java image {current} -> {image} ({why})")
        info("saving and restarting the server")
        self.k.restart(change)
        if not getattr(self.args, "no_wait", False):
            self.k.wait_ready()

    def reconcile_once(self) -> bool:
        """Re-apply the image the active world needs, e.g. after k3s re-applied
        the Nix manifest (it resets the image to my.minecraft.image)."""
        world = self.k.active_world()
        current = self.k.server_image()
        if not world or not current:
            return False
        image, why = self.desired_image(world)
        if image == current:
            return False
        info(f"{world}: Java image {current} -> {image} ({why})")
        self.k.set_image(image)
        return True

    # --- commands ---------------------------------------------------------

    def cmd_status(self) -> None:
        world = self.k.active_world() or "?"
        eff = self.effective(world)
        container = self.k.server_container()
        print(f"world:    {world}")
        print(f"type:     {eff.get('TYPE', '?')}")
        print(f"version:  {eff.get('VERSION', '?')}")
        if self.overrides(world) is None:
            print(f"          (no {S.world_cm(world)} yet: run 'mcctl migrate' or 'mcctl new {world}')")
        current = container.image if container else "?"
        print(f"image:    {current}")
        if container and self.overrides(world) is not None:
            image, why = self.desired_image(world)
            note = "ok" if image == current else f"SHOULD BE {image}: run 'mcctl reconcile'"
            print(f"java:     {why} -> {note}")
        print(f"replicas: {self.k.replicas()}")
        pods = self.k.pods()
        if not pods:
            print("pod:      none")
        for pod in pods:
            ready = any(
                s.name == "server" and s.ready for s in (pod.status.container_statuses or [])
            )
            print(f"pod:      {pod.metadata.name} {pod.status.phase} ready={str(ready).lower()}")

    def cmd_list(self) -> None:
        active = self.k.active_world()
        defaults = self.k.defaults()
        print(f"  {'WORLD':<24} {'TYPE':<8} VERSION")
        for world in self.k.world_names():
            eff = S.effective(defaults, self.overrides(world) or {}, world)
            mark = "*" if world == active else " "
            print(f"{mark} {world:<24} {eff.get('TYPE', ''):<8} {eff.get('VERSION', '')}")

    def cmd_show(self) -> None:
        world = self.args.name or self.target_world()
        overrides = self.overrides(world)
        if overrides is None:
            warn(f"no {S.world_cm(world)}; showing defaults only")
            overrides = {}
        print(f"# {world}  (* = set for this world, otherwise the Nix default)")
        for key, value in S.effective(self.k.defaults(), overrides, world).items():
            mark = "*" if key == S.WORLD_KEY or key in overrides else " "
            print(f"{mark} {key}={value}")

    def cmd_new(self) -> None:
        a = self.args
        world = S.validate_world_name(a.name)
        if self.overrides(world) is not None:
            raise S.SettingsError(f"world {world!r} already exists")
        data = S.new_world_settings(
            self.k.defaults(), a.type, a.version, a.seed, S.parse_assignments(a.settings)
        )
        self.check_version(data["VERSION"])
        self.k.write_cm(S.world_cm(world), data, world)
        info(
            f"created world {world!r} ({data['TYPE']} {data['VERSION']}, seed {data['SEED']}); "
            "files appear on first start"
        )
        if a.switch:
            self.cmd_switch(world)
        else:
            info(f"switch to it with: mcctl switch {world}")

    def cmd_switch(self, world: str | None = None) -> None:
        world = S.validate_world_name(world or self.args.name)
        self.require_world(world)
        current = self.k.active_world()
        # Skip only if minecraft-active really holds this world: a map from
        # before MC_WORLD resolves to the default world but must be rewritten.
        recorded = (self.k.cm(ACTIVE_CM) or {}).get(S.WORLD_KEY)
        if world == current == recorded and not self.args.force:
            info(f"{world!r} is already active (use 'mcctl restart' to restart it)")
            return
        eff = self.effective(world)
        info(f"switching {current or '?'} -> {world} ({eff.get('TYPE')} {eff.get('VERSION')})")
        self.activate(world)
        self.restart()

    def cmd_set(self, assignments: Sequence[str] | None = None) -> None:
        world = self.target_world()
        overrides = self.require_world(world)
        changes = S.parse_assignments(assignments or self.args.settings)
        if "VERSION" in changes:
            self.check_version(changes["VERSION"])
        for w in S.check_change(world, self.effective(world), changes, self.args.force):
            warn(w)
        self._store(world, {**overrides, **changes})

    def cmd_unset(self) -> None:
        world = self.target_world()
        overrides = self.require_world(world)
        S.check_unset(world, self.args.keys, self.args.force)
        self._store(world, {k: v for k, v in overrides.items() if k not in self.args.keys})

    def cmd_version(self) -> None:
        self.cmd_set([f"VERSION={self.args.value}"])

    def cmd_type(self) -> None:
        self.cmd_set([f"TYPE={self.args.value}"])

    def _store(self, world: str, data: dict[str, str]) -> None:
        self.k.write_cm(S.world_cm(world), data, world)
        info(f"updated {world!r}")
        if world == self.k.active_world():
            self.activate(world)
            self.restart()

    def cmd_restart(self) -> None:
        world = self.k.active_world()
        if world and self.overrides(world) is not None:
            self.activate(world)
        self.restart()

    def cmd_reconcile(self) -> None:
        if not self.args.watch:
            if not self.reconcile_once():
                info("the server image already matches the active world")
            return
        info(f"watching every {self.args.watch:g}s")
        while True:
            try:
                self.reconcile_once()
            except Exception as exc:  # noqa: BLE001 - keep the watcher alive
                warn(f"reconcile failed: {exc}")
            time.sleep(self.args.watch)

    def cmd_delete(self) -> None:
        a = self.args
        world = S.validate_world_name(a.name)
        if world == self.k.active_world():
            raise S.SettingsError(f"{world!r} is the active world; switch to another one first")
        if not a.yes:
            if a.purge:
                print(f"This deletes the settings AND all files of {world!r} (worlds/{world} on the PVC).")
            else:
                print(f"This forgets the settings of {world!r}; its files stay in worlds/{world}.")
            if input("Type the world name to confirm: ").strip() != world:
                raise S.SettingsError("aborted")
        self.k.delete_cm(S.world_cm(world))
        if a.purge:
            out = self.k.run_pvc_job(
                f"mcctl-purge-{world}"[:63],
                'set -eu; rm -rf "/pvc/worlds/$W"; echo "removed worlds/$W"',
                {"W": world},
            )
            sys.stdout.write(out)
        info(f"deleted {world!r}")

    # --- push (player side; no cluster) ----------------------------------

    def cmd_push(self) -> None:
        a = self.args
        save = Path(a.save).expanduser()
        world = PF.inspect_save(save)
        if world.modded:
            raise S.SettingsError("this world was played with mods; only vanilla worlds can be imported")
        if PF.session_locked(save) and not a.force:
            raise S.SettingsError(
                "the world is open in Minecraft: quit it to the title screen first "
                "(or --force to upload anyway)"
            )
        name = S.validate_world_name(a.name or PF.slug(save.name))
        token = load_token(a.token_file)
        packaged_id = sealed.packaged_token_id()
        if packaged_id and token.get("token_id") and token["token_id"] != packaged_id:
            warn("this mcctl ships a newer push token: run 'mcctl login'")
        store = Store.from_token(token)

        info(f"packing {world.level_name or save.name!r} ({world.mc_version}) as world {name!r}")
        with tempfile.TemporaryDirectory(prefix="mcctl-push-") as tmp:
            archive = Path(tmp) / "world.tar.gz"
            manifest = PF.pack(save, archive, name, world, client=f"mcctl {__version__}")
            archive_key, manifest_key = PF.keys(manifest["id"])
            info(f"uploading {manifest['size'] / (1 << 20):.1f} MiB ({manifest['files']} files)")
            try:
                store.put_file(archive_key, archive)
                # Last: the manifest tells the server the upload is complete.
                store.put_bytes(manifest_key, PF.manifest_bytes(manifest))
            except StoreError as exc:
                if exc.auth:
                    raise StoreError(
                        f"the push token was refused ({exc.code}); it may have been rotated: "
                        "upgrade mcctl and run 'mcctl login'"
                    ) from exc
                raise
        print(f"uploaded {manifest['id']}")
        info(
            f"the server imports it within a minute or two as world {name!r} "
            f"({world.mc_version}); ask an admin to switch to it"
        )

    def cmd_saves(self) -> None:
        a = self.args
        if a.dirs:
            locations = [SV.user_location(Path(d).expanduser()) for d in a.dirs]
        else:
            locations = SV.default_locations()
        found = SV.scan(locations)
        if not found:
            info("no Minecraft saves found in:")
            for loc in locations:
                info(f"  {loc.path}  ({loc.launcher})")
            info("pass the saves folder if your launcher keeps it elsewhere: mcctl saves DIR")
            return
        for s in found:
            when = s.last_played.astimezone().strftime("%Y-%m-%d %H:%M") if s.last_played else "?"
            title = s.level_name or s.path.name
            print(f"{title}  ({s.mc_version or '?'}, {s.launcher}, last played {when}, {s.size / (1 << 20):.0f} MiB)")
            if s.problem:
                print(f"  cannot push: {s.problem}")
                print(f"  {s.path}")
            else:
                print(f"  {SV.push_command(s)}")
            print()
        ok = sum(1 for s in found if not s.problem)
        info(f"{len(found)} saves, {ok} pushable; names must not already exist on the server")

    def cmd_login(self) -> None:
        a = self.args
        if a.sealed:
            blob = Path(a.sealed).read_bytes()
        else:
            blob = sealed.packaged()
            if blob is None:
                raise S.SettingsError("this mcctl ships no push token; ask an admin for one")
        head = sealed.header(blob)
        passphrase = getpass.getpass("push token passphrase: ")
        token = validate_token(sealed.unseal(blob, passphrase))
        path = save_token(token, a.token_file)
        info(f"saved the push token ({head.get('token_id') or 'no id'}) to {path}")

    def cmd_token_seal(self) -> None:
        try:
            token = validate_token(json.load(sys.stdin))
        except json.JSONDecodeError as exc:
            raise S.SettingsError(f"stdin is not a JSON push token: {exc}") from exc
        token = {**token, "token_id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}
        first = getpass.getpass("new passphrase: ")
        if len(first) < sealed.MIN_PASSPHRASE:
            raise S.SettingsError(
                f"use a passphrase of at least {sealed.MIN_PASSPHRASE} characters (several random words)"
            )
        if getpass.getpass("again: ") != first:
            raise S.SettingsError("the passphrases differ")
        blob = sealed.seal(token, first)
        out = Path(self.args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(blob)
        info(f"sealed token {token['token_id']} into {out}; commit it and tell players to run 'mcctl login'")

    def cmd_token_info(self) -> None:
        blob = Path(self.args.sealed).read_bytes() if self.args.sealed else sealed.packaged()
        print(f"packaged: {sealed.header(blob).get('token_id') if blob else 'none'}")
        try:
            print(f"installed: {load_token(self.args.token_file).get('token_id', 'no id')}")
        except StoreError as exc:
            print(f"installed: none ({exc})")

    # --- import (server side) --------------------------------------------

    def cmd_import(self) -> None:
        store = Store.from_token(load_token(self.args.token_file))
        if not self.args.watch:
            self.import_once(store)
            return
        info(f"watching the push inbox every {self.args.watch:g}s")
        while True:
            try:
                self.import_once(store)
            except Exception as exc:  # noqa: BLE001 - keep the watcher alive
                warn(f"import pass failed: {exc}")
            time.sleep(self.args.watch)

    def import_once(self, store, now: datetime | None = None) -> list[str]:
        """Handle every complete upload in the inbox; returns the imported worlds.

        A bad upload is rejected and deleted. A failure on our side (S3,
        cluster) leaves it in place for the next pass; the manifest's age
        limit makes it give up eventually.
        """
        imported = []
        for key in store.list(PF.INCOMING):
            if not key.endswith(".json"):
                continue
            upload_id = key[len(PF.INCOMING) : -len(".json")]
            try:
                imported.append(self.import_one(store, upload_id, now))
            except S.SettingsError as exc:
                warn(f"rejected {upload_id}: {exc}")
            except (StoreError, ClusterError, ApiException, OSError) as exc:
                warn(f"could not import {upload_id} (will retry): {exc}")
                continue
            for k in PF.keys(upload_id):
                store.delete(k)
        return imported

    def import_one(self, store, upload_id: str, now: datetime | None = None) -> str:
        archive_key, manifest_key = PF.keys(upload_id)
        manifest = PF.verify_manifest(store.get_bytes(manifest_key, PF.MAX_MANIFEST), now)
        if manifest["id"] != upload_id:
            raise PF.FormatError("manifest id does not match its object name")
        world = manifest["name"]
        if self.overrides(world) is not None:
            raise S.SettingsError(f"world {world!r} already exists (push it under another --name)")

        with tempfile.TemporaryDirectory(prefix="mcctl-import-") as tmp:
            archive = Path(tmp) / "world.tar.gz"
            store.download(archive_key, archive, manifest["size"])
            save = PF.verify_archive(archive, manifest)
        self.check_version(save.mc_version)

        # Pinned, so neither the Nix defaults nor itzg ever upgrade it.
        data = {"TYPE": "VANILLA", "VERSION": save.mc_version}
        if save.seed:
            data["SEED"] = save.seed
        self.k.write_cm(S.world_cm(world), data, world)
        try:
            out = self.k.run_pvc_job(
                f"mcctl-import-{world}"[:63],
                IMPORT_SCRIPT,
                {
                    "W": world,
                    "URL": store.presign_get(archive_key, PRESIGN_SECONDS),
                    "SHA256": manifest["sha256"],
                },
                image=IMPORT_IMAGE,
                timeout=PRESIGN_SECONDS,
            )
        except BaseException:
            self.k.delete_cm(S.world_cm(world))
            raise
        sys.stdout.write(out)
        info(
            f"imported {upload_id} as world {world!r} (VANILLA {save.mc_version}); "
            f"switch to it with: mcctl switch {world}"
        )
        return world

    def cmd_migrate(self) -> None:
        """One-time move from the flat layout (everything at the PVC root) to
        worlds/<world>/. Safe to re-run, before or after the new manifests are
        deployed: an empty worlds/<world> from an early start is set aside."""
        container = self.k.server_container()
        # The pre-migration Deployment carried every setting in env.
        env = {
            e.name: e.value
            for e in ((container.env or []) if container else [])
            if e.value is not None
        }
        defaults = self.k.defaults()
        world = self.args.name or env.get("LEVEL")
        if not world or world.startswith("$("):
            world = self.k.active_world()
        if not world:
            raise S.SettingsError("cannot tell the world name; pass it: mcctl migrate WORLD")
        S.validate_world_name(world)

        pinned = {
            "TYPE": env.get("TYPE") or defaults.get("TYPE") or "VANILLA",
            "VERSION": env.get("VERSION") or defaults.get("VERSION") or "",
            "SEED": env.get("SEED") or defaults.get("SEED") or "",
        }
        if not pinned["VERSION"]:
            raise S.SettingsError("cannot tell the current VERSION")
        pinned = {k: v for k, v in pinned.items() if v}

        info(f"migrating world {world!r} ({pinned['TYPE']} {pinned['VERSION']}) into worlds/{world}")
        self.k.stop()
        out = self.k.run_pvc_job("mcctl-migrate", MIGRATE_SCRIPT, {"W": world})
        sys.stdout.write(out)

        if self.overrides(world) is None:
            self.k.write_cm(S.world_cm(world), pinned, world)
            info(f"created {S.world_cm(world)}")
        self.activate(world)

        mounts = container.volume_mounts if container else []
        if not any(m.sub_path_expr for m in mounts or []):
            info("migrated. The cluster still runs the old manifests: run 'just deploy' now")
            info("(the server stays at 0 replicas until then; the deploy brings it back)")
        else:
            info("starting the server")
            self.k.scale(1)
            if not self.args.no_wait:
                self.k.wait_ready()


MIGRATE_SCRIPT = r"""
set -eu
cd /pvc
if [ ! -e "$W/level.dat" ]; then
  echo "no $W/level.dat at the PVC root: nothing to move"
  ls -la /pvc /pvc/worlds 2>/dev/null || true
  exit 0
fi
mkdir -p worlds
if [ -e "worlds/$W" ]; then
  aside="worlds/.$W.pre-migrate-$(date +%s)"
  echo "setting aside existing worlds/$W -> $aside"
  mv "worlds/$W" "$aside"
fi
mkdir "worlds/$W"
for f in * .[!.]* ..?*; do
  [ -e "$f" ] || continue
  [ "$f" = worlds ] && continue
  mv "$f" "worlds/$W/"
done
chown 1000:1000 worlds "worlds/$W"
echo "moved into worlds/$W:"
ls -la "worlds/$W"
"""


# Runs in IMPORT_IMAGE with the PVC root at /pvc. The importer already checked
# the archive (paths, file types, level.dat); the sha256 ties this download to
# exactly that archive. Existing files of the same name are set aside, not
# overwritten.
IMPORT_SCRIPT = r"""
set -eu
cd /pvc
mkdir -p worlds
tmp="worlds/.$W.import"
rm -rf "$tmp"
mkdir -p "$tmp/x"
wget -q -O "$tmp/world.tar.gz" "$URL"
echo "$SHA256  $tmp/world.tar.gz" | sha256sum -c -
tar -xzf "$tmp/world.tar.gz" -C "$tmp/x"
if [ -e "worlds/$W" ]; then
  aside="worlds/.$W.pre-import-$(date +%s)"
  echo "setting aside existing worlds/$W -> $aside"
  mv "worlds/$W" "$aside"
fi
mkdir "worlds/$W"
mv "$tmp/x/world" "worlds/$W/$W"
rm -rf "$tmp"
chown -R 1000:1000 "worlds/$W"
echo "unpacked into worlds/$W/$W:"
ls -la "worlds/$W/$W"
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcctl",
        description=__doc__,
        epilog=PACKAGE_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-n", "--namespace", default=os.environ.get("NS", "games"))
    parser.add_argument("--pvc", default=os.environ.get("PVC", "minecraft-data"))
    parser.add_argument("--node", default=os.environ.get("NODE", "kilenflex"))
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    restart = argparse.ArgumentParser(add_help=False)
    restart.add_argument("--no-restart", action="store_true", help="only store the change")
    restart.add_argument("--no-wait", action="store_true", help="do not wait for the server to become ready")
    force = argparse.ArgumentParser(add_help=False)
    force.add_argument("--force", action="store_true", help="allow version downgrades / unsetting pinned keys")
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument("-w", "--world", type=S.validate_world_name, help="world to change (default: active)")

    def add(name: str, help: str, parents=(), aliases=()):
        p = sub.add_parser(name, help=help, description=help, parents=list(parents), aliases=list(aliases))
        p.set_defaults(func="cmd_" + name)
        return p

    add("status", "what is running")
    add("list", "worlds, * = active", aliases=["ls"])
    add("show", "effective settings of a world").add_argument("name", nargs="?")

    p = add("new", "create a world (TYPE, VERSION and SEED are pinned)", [restart, force], ["create"])
    p.add_argument("name")
    p.add_argument("--type", choices=[t.lower() for t in S.TYPES] + list(S.TYPES))
    p.add_argument("--version")
    p.add_argument("--seed")
    p.add_argument("--switch", action="store_true", help="switch to it right away")
    p.add_argument("settings", nargs="*", metavar="KEY=VALUE")

    p = add("switch", "save, stop, swap the world, start", [restart, force], ["use"])
    p.add_argument("name")

    p = add("set", "change settings (restarts if the world is active)", [restart, force, target])
    p.add_argument("settings", nargs="+", metavar="KEY=VALUE")
    p = add("unset", "fall back to the Nix default", [restart, force, target])
    p.add_argument("keys", nargs="+", metavar="KEY")
    p = add("version", "= set VERSION=V", [restart, force, target])
    p.add_argument("value", metavar="V")
    p = add("type", "= set TYPE=T (vanilla|paper|fabric)", [restart, force, target])
    p.add_argument("value", metavar="T")

    p = add("restart", "restart the server as configured")
    p.add_argument("--no-wait", action="store_true")

    p = add("reconcile", "put the server on the Java image its active world needs")
    p.add_argument(
        "--watch", type=float, metavar="SECONDS", help="keep doing so every SECONDS (host service)"
    )

    p = add("delete", "forget a world", aliases=["rm"])
    p.add_argument("name")
    p.add_argument("--purge", action="store_true", help="also delete its files on the PVC")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")

    p = add("migrate", "one-time: move the flat PVC layout into worlds/WORLD")
    p.add_argument("name", nargs="?")
    p.add_argument("--no-wait", action="store_true")

    # Player side: no kubeconfig needed.
    token_file = argparse.ArgumentParser(add_help=False)
    token_file.add_argument(
        "--token-file", help="push token (default: $MCCTL_PUSH_TOKEN or ~/.config/mcctl/push.json)"
    )
    p = add("push", "upload a single-player/LAN save to the server", [token_file])
    p.add_argument("save", metavar="SAVE_DIR", help="the save folder, e.g. .../minecraft/saves/MyWorld")
    p.add_argument("--name", help="world name on the server (default: from the folder name)")
    p.add_argument("--force", action="store_true", help="upload even if the world looks open")
    p.set_defaults(needs_cluster=False)

    p = add("saves", "find local saves in the usual launcher folders; suggest push commands", aliases=["scan"])
    p.add_argument("dirs", nargs="*", metavar="DIR", help="search here instead (a saves or instances folder)")
    p.set_defaults(needs_cluster=False)

    p = add("login","unlock the push token that ships with mcctl", [token_file])
    p.add_argument("--sealed", metavar="FILE", help="a sealed token file instead of the packaged one")
    p.set_defaults(needs_cluster=False)

    p = add("token", "admin: manage the sealed push token")
    tsub = p.add_subparsers(dest="token_command", required=True, metavar="ACTION")
    t = tsub.add_parser("seal", help="encrypt a token JSON (stdin) with a passphrase")
    t.add_argument("-o", "--output", required=True, help="where to write the sealed token")
    t.set_defaults(func="cmd_token_seal", needs_cluster=False)
    t = tsub.add_parser("info", help="token ids of the packaged and the installed token", parents=[token_file])
    t.add_argument("--sealed", metavar="FILE")
    t.set_defaults(func="cmd_token_info", needs_cluster=False)

    p = add("import", "server: import pushed worlds from the S3 inbox", [token_file])
    p.add_argument("--watch", type=float, metavar="SECONDS", help="keep doing so every SECONDS (host service)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cluster = (
            Cluster(namespace=args.namespace, pvc=args.pvc, node=args.node)
            if getattr(args, "needs_cluster", True)
            else None
        )
        getattr(App(cluster, args), args.func)()
    except (S.SettingsError, ClusterError, StoreError, sealed.SealError) as exc:
        print(f"mcctl: {exc}", file=sys.stderr)
        return 1
    except ApiException as exc:
        print(f"mcctl: Kubernetes API error: {exc.status} {exc.reason}\n{exc.body}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
