# Running the mcctl server role

`services.mcctl.server` runs two host services next to a Minecraft server
that runs on Kubernetes:

| Unit | Command | Purpose |
|---|---|---|
| `mcctl-reconcile` | `mcctl reconcile --watch 15` | Keeps the server Deployment on the `itzg/minecraft-server:javaN` tag that the active world's Minecraft version needs |
| `mcctl-import` | `mcctl import --token-file … --watch 60` | Imports worlds that players upload with `mcctl push` (opt-in) |

The module also installs the CLI (`programs.mcctl.enable` defaults to true).

The module does **not** set up Kubernetes or deploy Minecraft. You provide
both, laid out the way this page describes. mcctl only reads and patches
what is already there.

## Prerequisites

### 1. A Kubernetes cluster and a readable kubeconfig

- The services run as a systemd `DynamicUser`, a throwaway unprivileged uid.
  The file in `services.mcctl.server.kubeconfig` (default
  `/etc/rancher/k3s/k3s.yaml`) must be readable by that user. On k3s, start
  the server with `--write-kubeconfig-mode=0644`.
- The credentials in that kubeconfig need these permissions:

  | Resource | Verbs | Scope |
  |---|---|---|
  | `nodes` | get | cluster |
  | `configmaps` | get, list, create, update, delete | namespace |
  | `deployments` | get, patch | namespace |
  | `deployments/scale` | patch | namespace |
  | `pods` | list, deletecollection | namespace |
  | `pods/log` | get | namespace |
  | `pods/exec` | create | namespace |
  | `jobs`, `jobs/status` | get, create, delete | namespace |

  The k3s admin kubeconfig has all of these.
- The services are ordered after `k3s.service` when `services.k3s.enable` is
  set. For any other distribution, set `services.mcctl.server.after` and
  `wants`.

### 2. A node named `services.mcctl.server.node`

mcctl refuses to touch a cluster that has no node with this name (default
`networking.hostName`), so a stray kubeconfig cannot hit another cluster.
The CLI's default is `kilenflex`. Override it with `--node` or `NODE=`.

### 3. The workload layout mcctl expects

Your manifests must render the following. mcctl uses these names; they are
not configurable.

| Object | Name | Requirements |
|---|---|---|
| Namespace | `services.mcctl.server.namespace` (default `games`) | |
| PersistentVolumeClaim | `services.mcctl.server.pvc` (default `minecraft-data`) | ReadWriteOnce. Each world lives in `worlds/<MC_WORLD>/` on it, owned by uid/gid 1000 |
| ConfigMap | `minecraft-defaults` | Defaults for every world. Must contain `MC_WORLD` (bootstrap world), `TYPE` and `VERSION`. Rendered by your Nix config |
| ConfigMap | `minecraft-active` | Written by mcctl. **Do not render it** from your manifests, or every deploy reverts the active world. Mark it `optional: true` in `envFrom` so a fresh cluster boots from the defaults |
| ConfigMaps | `mc-world-<name>`, label `minecraft/world` | Per-world settings, created by mcctl |
| Deployment | `minecraft`, pods labelled `app=minecraft` | `replicas: 1`, `strategy: Recreate` (one server per world PVC) |
| Container | `server` in that Deployment | Image `<repo>:javaN` (e.g. `docker.io/itzg/minecraft-server:java21`). mcctl keeps the repository and only changes the tag |

How the `server` container must be wired:

- `envFrom`: first `minecraft-defaults`, then `minecraft-active`
  (`optional: true`). Later sources win.
- The PVC is mounted at `/data` with `subPathExpr: worlds/$(MC_WORLD)`.
  Kubelet expands `MC_WORLD` from the ConfigMaps above, so each world
  directory holds its own jars, `server.properties`, mods and plugins.
- `env`:
  - `EULA=TRUE`
  - `ENABLE_RCON=true`, with `RCON_PASSWORD` from a Secret. mcctl runs
    `rcon-cli save-all flush` in the container before stopping it.
  - `LEVEL=$(MC_WORLD)`
  - `WORLD=""`. In itzg, `WORLD` means "copy a world from here" and aborts if
    the source is missing, so pin it empty.

What mcctl needs from the cluster at runtime:

- **Helper jobs:** mcctl starts short-lived Jobs to move, unpack and delete
  world directories on the PVC. They use `docker.io/library/busybox:1.37`
  (override with `HELPER_IMAGE`) and mount the PVC at `/pvc`. Because the PVC
  is ReadWriteOnce, the jobs must be able to run on the same node as the
  server. On a single-node cluster they always can.
- **Why reconcile is needed:** k3s re-applies manifests from its auto-deploy
  directory on every deploy and restart. That resets the Deployment's image
  to the rendered tag. `mcctl-reconcile` puts back the tag the active world
  needs within one interval. Turn it off with `reconcile.enable = false` only
  if nothing re-applies the Deployment.

For a complete, working example, see
[kilenflex's `modules/workloads/minecraft.nix`](https://github.com/jensfriisnielsen/kilenflex/blob/master/modules/workloads/minecraft.nix).

### 4. Outbound network

- `https://piston-meta.mojang.com` (the version manifest) tells mcctl which
  Java each Minecraft version needs. If it is offline, mcctl falls back to a
  built-in table.
- The importer needs to reach the S3 endpoint.
- The cluster needs to pull the itzg and busybox images.

### 5. Import only: an S3 inbox and two keys

You need an S3-compatible bucket (Wasabi, AWS, MinIO, …) with an `https://`
endpoint, and two keys:

- **Importer key** (list, get and delete on `incoming/*`): goes to the host.
- **Player key** (put-only on `incoming/*`): sealed into the token that ships
  with mcctl.

The IAM policies, the token sealing and rotation are covered in
[push-world.md](push-world.md#for-admins-one-time-setup).

`import.tokenFile` points at a JSON file **outside the Nix store**:

```json
{
  "format": "mcctl-push-token/1",
  "endpoint": "https://s3.eu-central-1.wasabisys.com",
  "region": "eu-central-1",
  "bucket": "my-push-bucket",
  "access_key_id": "…",
  "secret_access_key": "…"
}
```

systemd hands the file to the service with `LoadCredential`, so it can stay
root-only (mode 0400). Archives are verified in `/var/cache/mcctl-import`, not
in a tmpfs, so that cache needs a few GiB free.

## NixOS configuration

```nix
# flake.nix
{
  inputs.mcctl = {
    url = "github:jensfriisnielsen/minecraft-world-importer";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs = { nixpkgs, mcctl, sops-nix, ... }: {
    nixosConfigurations.myhost = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        mcctl.nixosModules.default
        sops-nix.nixosModules.sops
        ./configuration.nix
      ];
    };
  };
}
```

```nix
# configuration.nix
{ config, ... }:
{
  services.k3s = {
    enable = true;
    extraFlags = [ "--write-kubeconfig-mode=0644" ];
  };
  # Plus your Minecraft manifests, laid out as described above.

  services.mcctl.server = {
    enable = true;
    namespace = "games";
    pvc = "minecraft-data";
    import = {
      enable = true;
      tokenFile = config.sops.templates."mcctl-import-token.json".path;
    };
  };

  # The importer token, rendered from two sops secrets.
  sops.secrets.push-s3-access-key-id = { };
  sops.secrets.push-s3-secret-access-key = { };
  sops.templates."mcctl-import-token.json" = {
    content = builtins.toJSON {
      format = "mcctl-push-token/1";
      endpoint = "https://s3.eu-central-1.wasabisys.com";
      region = "eu-central-1";
      bucket = "my-push-bucket";
      access_key_id = config.sops.placeholder.push-s3-access-key-id;
      secret_access_key = config.sops.placeholder.push-s3-secret-access-key;
    };
    restartUnits = [ "mcctl-import.service" ];
  };
}
```

On a workstation that only needs the CLI:

```nix
{ programs.mcctl.enable = true; }
```

## Checking it

```sh
systemctl status mcctl-reconcile mcctl-import
journalctl -u mcctl-reconcile -n 20     # "watching every 15s", then any image it rolled out
journalctl -u mcctl-import -n 50        # imported / rejected uploads
mcctl status                            # on the host; uses $KUBECONFIG
```
