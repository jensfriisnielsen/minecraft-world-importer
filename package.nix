# mcctl: switch Minecraft worlds, versions and settings on a k8s-hosted
# itzg/minecraft-server. Built by flake.nix and by nix/module.nix.
{
  lib,
  buildPythonApplication,
  setuptools,
  kubernetes,
  boto3,
  cryptography,
  pytestCheckHook,
}:
buildPythonApplication {
  pname = "mcctl";
  version = "0.1.0";
  pyproject = true;

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./src
      ./tests
    ];
  };

  build-system = [ setuptools ];
  dependencies = [
    kubernetes
    boto3
    cryptography
  ];

  nativeCheckInputs = [ pytestCheckHook ];
  pythonImportsCheck = [ "mcctl" ];

  meta = {
    description = "Switch Minecraft worlds, versions and settings on the kilenflex k3s cluster";
    mainProgram = "mcctl";
  };
}
