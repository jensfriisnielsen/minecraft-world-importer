# mcctl

Switch Minecraft worlds, versions and settings on an
[`itzg/minecraft-server`](https://github.com/itzg/docker-minecraft-server)
running on Kubernetes, without redeploying. Players can also use it to push
their single-player or LAN worlds to the server.

```sh
mcctl status                         # active world, type, version, pod
mcctl list                           # all worlds, * = active
mcctl show [WORLD]                   # effective settings
mcctl new creative --type paper --version 1.21.4 MODE=creative --switch
mcctl switch 2026-lan                # save, stop, swap, start, wait until up
mcctl set DIFFICULTY=3 MAX_PLAYERS=10
mcctl reconcile                      # put the server on the Java its world needs
mcctl <command> --help

# players, no cluster access needed
mcctl login                          # unlock the bundled push token
mcctl saves                          # find local worlds, print push commands
mcctl push SAVE_DIR
```

Cluster commands use `$KUBECONFIG`, `~/.kube/kilenflex.yaml` or
`~/.kube/config`, in that order. `--namespace`, `--pvc` and `--node` (or `NS`,
`PVC`, `NODE`) select the workload. The defaults are `games`,
`minecraft-data` and `kilenflex`.

## Install

```sh
nix profile install github:jensfriisnielsen/minecraft-world-importer
nix run github:jensfriisnielsen/minecraft-world-importer -- --help
uv tool install "git+https://github.com/jensfriisnielsen/minecraft-world-importer.git"
```

## NixOS module

```nix
inputs.mcctl = {
  url = "github:jensfriisnielsen/minecraft-world-importer";
  inputs.nixpkgs.follows = "nixpkgs";
};
# modules = [ mcctl.nixosModules.default ... ];
```

| Option | |
|---|---|
| `programs.mcctl.enable` | Install the CLI |
| `programs.mcctl.package` | Package override (defaults to a build against the host's nixpkgs) |
| `services.mcctl.server.enable` | Host services on the Minecraft node: `mcctl-reconcile` (on by default), `mcctl-import` (opt-in) |
| `services.mcctl.server.{namespace,pvc,node,kubeconfig}` | Where the workload is |
| `services.mcctl.server.reconcile.{enable,interval}` | Java-image reconciler |
| `services.mcctl.server.import.{enable,tokenFile,interval}` | Importer for pushed worlds |
| `services.mcctl.server.{after,wants}` | Unit ordering (`k3s.service` when k3s is enabled) |

**The server role has prerequisites.** You need a cluster, a readable
kubeconfig, and a Minecraft workload laid out the way mcctl expects. Read
[docs/server.md](docs/server.md) before you enable it.

## Docs

- [docs/server.md](docs/server.md): server prerequisites, the workload layout
  mcctl expects, and a NixOS example
- [docs/push-world.md](docs/push-world.md): `mcctl push` for players, and the
  import setup for admins

## Flake outputs

`packages.<system>.{mcctl,default}` (x86_64/aarch64 Linux and macOS),
`apps.<system>.default`, `overlays.default` (adds `pkgs.mcctl`),
`nixosModules.{mcctl,default}`, `checks` (package build with unit tests, and
module evaluation), `devShells.default`, `formatter`.

## Development

```sh
nix develop -c pytest
nix flake check
```

## Push token

`src/mcctl/data/push-token.enc` is the passphrase-sealed player token for
kilenflex's push bucket. To ship your own, see
[docs/push-world.md](docs/push-world.md#for-admins-one-time-setup).
