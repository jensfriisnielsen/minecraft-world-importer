{
  description = "mcctl: switch Minecraft worlds, versions and settings on a k8s-hosted itzg/minecraft-server, and push single-player worlds to it";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs =
    { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      # Players run `mcctl push` from their own machines.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      linuxSystems = lib.filter (lib.hasSuffix "-linux") systems;
      forSystems = lib.genAttrs systems;
      pkgsFor = sys: nixpkgs.legacyPackages.${sys};
      mcctlFor = sys: (pkgsFor sys).python3Packages.callPackage ./package.nix { };
    in
    {
      packages = forSystems (sys: rec {
        mcctl = mcctlFor sys;
        default = mcctl;
      });

      apps = forSystems (sys: {
        default = {
          type = "app";
          program = lib.getExe self.packages.${sys}.mcctl;
        };
      });

      overlays.default = final: _prev: {
        mcctl = final.python3Packages.callPackage ./package.nix { };
      };

      nixosModules = rec {
        mcctl = ./nix/module.nix;
        default = mcctl;
      };

      checks = lib.genAttrs linuxSystems (
        sys:
        let
          # Evaluates the module with every role on, so option or unit typos
          # fail `nix flake check`.
          eval = lib.nixosSystem {
            system = sys;
            modules = [
              self.nixosModules.default
              {
                networking.hostName = "mcctl-check";
                system.stateVersion = "26.11";
                boot.loader.grub.enable = false;
                fileSystems."/" = {
                  device = "none";
                  fsType = "tmpfs";
                };
                services.mcctl.server = {
                  enable = true;
                  import = {
                    enable = true;
                    tokenFile = "/run/secrets/mcctl-import-token.json";
                  };
                };
              }
            ];
          };
          units = eval.config.systemd.units;
        in
        {
          # The package build runs the unit tests.
          mcctl = self.packages.${sys}.mcctl;
          module = (pkgsFor sys).linkFarm "mcctl-module-check" [
            {
              name = "mcctl-reconcile.service";
              path = units."mcctl-reconcile.service".unit;
            }
            {
              name = "mcctl-import.service";
              path = units."mcctl-import.service".unit;
            }
          ];
        }
      );

      formatter = forSystems (sys: (pkgsFor sys).nixfmt);

      devShells = forSystems (sys: {
        default = (pkgsFor sys).mkShell {
          inputsFrom = [ self.packages.${sys}.mcctl ];
          packages = [ (pkgsFor sys).python3Packages.pytest ];
        };
      });
    };
}
