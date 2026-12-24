# NixOS module for mcctl.
#
#   programs.mcctl.enable          install the CLI
#   services.mcctl.server.enable   run the host side: the Java-image reconciler
#                                  and (optionally) the importer for worlds that
#                                  players upload with `mcctl push`
#
# The server role does NOT deploy Minecraft or Kubernetes. It expects a
# cluster running the workload layout described in docs/server.md.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cli = config.programs.mcctl;
  cfg = config.services.mcctl.server;

  # Flags every host-side invocation shares.
  clusterArgs = [
    (lib.getExe cfg.package)
    "--namespace"
    cfg.namespace
    "--pvc"
    cfg.pvc
    "--node"
    cfg.node
  ];

  hardening = {
    Restart = "always";
    RestartSec = 10;
    DynamicUser = true;
    NoNewPrivileges = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
  };

  unitDeps = {
    wantedBy = [ "multi-user.target" ];
    inherit (cfg) after wants;
  };
in
{
  options.programs.mcctl = {
    enable = lib.mkEnableOption "the mcctl CLI";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.python3Packages.callPackage ../package.nix { };
      defaultText = lib.literalExpression "pkgs.python3Packages.callPackage <mcctl>/package.nix { }";
      description = "The mcctl package.";
    };
  };

  options.services.mcctl.server = {
    enable = lib.mkEnableOption ''
      the mcctl host services. Needs a Kubernetes cluster that runs the
      Minecraft workload layout described in mcctl's docs/server.md
    '';

    package = lib.mkOption {
      type = lib.types.package;
      default = cli.package;
      defaultText = lib.literalExpression "config.programs.mcctl.package";
      description = "The mcctl package the services run.";
    };

    namespace = lib.mkOption {
      type = lib.types.str;
      default = "games";
      description = "Namespace of the Minecraft workload.";
    };

    pvc = lib.mkOption {
      type = lib.types.str;
      default = "minecraft-data";
      description = "PersistentVolumeClaim that holds `worlds/<name>/`.";
    };

    node = lib.mkOption {
      type = lib.types.str;
      default = config.networking.hostName;
      defaultText = lib.literalExpression "config.networking.hostName";
      description = ''
        Name of a node that must exist in the cluster. mcctl refuses to touch
        a cluster without it, so a wrong kubeconfig cannot hit another cluster.
      '';
    };

    kubeconfig = lib.mkOption {
      type = lib.types.str;
      default = "/etc/rancher/k3s/k3s.yaml";
      description = ''
        Kubeconfig the services use. It must be readable by a DynamicUser
        (on k3s: `--write-kubeconfig-mode=0644`).
      '';
    };

    after = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = lib.optional config.services.k3s.enable "k3s.service" ++ [ "network-online.target" ];
      defaultText = lib.literalExpression ''lib.optional config.services.k3s.enable "k3s.service" ++ [ "network-online.target" ]'';
      description = "Units the services are ordered after.";
    };

    wants = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = cfg.after;
      defaultText = lib.literalExpression "config.services.mcctl.server.after";
      description = "Units the services pull in.";
    };

    reconcile = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Run `mcctl reconcile --watch` (unit `mcctl-reconcile`). If the
          Deployment is re-applied from static manifests (k3s does this on
          every deploy and restart), its image goes back to the rendered tag.
          The reconciler puts back the `javaN` tag the active world needs.
        '';
      };

      interval = lib.mkOption {
        type = lib.types.ints.positive;
        default = 15;
        description = "Seconds between reconcile passes.";
      };
    };

    import = {
      enable = lib.mkEnableOption ''
        importing worlds that players upload with `mcctl push`
        (unit `mcctl-import`)
      '';

      tokenFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = lib.literalExpression ''config.sops.templates."mcctl-import-token.json".path'';
        description = ''
          Path to the importer's push token: JSON with format
          `mcctl-push-token/1`, endpoint, region, bucket, access_key_id and
          secret_access_key. It must hold the importer key (list/get/delete),
          not the player key. Passed to the service with LoadCredential.
          It must not be in the Nix store.
        '';
      };

      interval = lib.mkOption {
        type = lib.types.ints.positive;
        default = 60;
        description = "Seconds between scans of the inbox.";
      };
    };
  };

  config = lib.mkMerge [
    (lib.mkIf cli.enable {
      environment.systemPackages = [ cli.package ];
    })

    (lib.mkIf cfg.enable {
      # Admins on the server want the CLI too.
      programs.mcctl.enable = lib.mkDefault true;

      assertions = [
        {
          assertion = cfg.import.enable -> cfg.import.tokenFile != null;
          message = "services.mcctl.server.import.enable needs services.mcctl.server.import.tokenFile.";
        }
        {
          assertion =
            cfg.import.tokenFile == null || !(lib.hasPrefix builtins.storeDir (toString cfg.import.tokenFile));
          message = "services.mcctl.server.import.tokenFile must not be in the world-readable Nix store.";
        }
      ];

      systemd.services.mcctl-reconcile = lib.mkIf cfg.reconcile.enable (
        unitDeps
        // {
          description = "Keep the Minecraft server on the Java its active world needs";
          environment.KUBECONFIG = cfg.kubeconfig;
          serviceConfig = hardening // {
            ExecStart = lib.escapeShellArgs (
              clusterArgs
              ++ [
                "reconcile"
                "--watch"
                (toString cfg.reconcile.interval)
              ]
            );
          };
        }
      );

      systemd.services.mcctl-import = lib.mkIf cfg.import.enable (
        unitDeps
        // {
          description = "Import Minecraft worlds pushed by players (mcctl push)";
          environment = {
            KUBECONFIG = cfg.kubeconfig;
            # Archives (up to a few GiB) are verified here, not in a tmpfs /tmp.
            TMPDIR = "/var/cache/mcctl-import";
          };
          serviceConfig = hardening // {
            # %d is the credentials directory systemd fills from LoadCredential.
            ExecStart = lib.escapeShellArgs (
              clusterArgs
              ++ [
                "import"
                "--token-file"
                "%d/token"
                "--watch"
                (toString cfg.import.interval)
              ]
            );
            LoadCredential = "token:${cfg.import.tokenFile}";
            CacheDirectory = "mcctl-import";
          };
        }
      );
    })
  ];
}
