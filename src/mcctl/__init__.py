"""Switch Minecraft worlds, versions and settings on kilenflex without a rebuild.

How the pieces fit (see modules/workloads/minecraft.nix):

  minecraft-defaults  ConfigMap rendered by Nix: defaults for every world and
                      the bootstrap MC_WORLD.
  mc-world-<name>     ConfigMap per world holding its overrides (TYPE, VERSION
                      and SEED are pinned at creation).
  minecraft-active    ConfigMap owned by mcctl, never by Nix: MC_WORLD plus the
                      active world's overrides, layered over the defaults via
                      envFrom, so a deploy never reverts a switch.
  worlds/<name>/      the world's own /data on the PVC (subPathExpr).
"""

__version__ = "0.1.0"
