{ isTest, isVulnerable, isScenario ? true, hostName, isGraphics ? false, isOldKernelVM ? false, restrictNetwork ? true, configPath, caseDir, extraArgs ? {} }:
{ config, pkgs, lib, modulesPath, ... }:

let
  templateMinimal = import ./vm-minimal.nix {
    inherit isTest hostName restrictNetwork isGraphics;
  };
  # Handle both absolute paths and relative paths
  defaultConfigPath = if builtins.isPath configPath then
    configPath
  else if builtins.isString configPath then
    caseDir + "/" + configPath
  else
    caseDir + "/" + configPath;
  # The library, as the flakes call it, with this VM's pkgs already applied
  # to the helpers that need it.
  nice-archive-lib = import ../default.nix // {
    fetchGitWithSWH = args: import ../fetchers/fetch-git-swh.nix ({ inherit pkgs; } // args);
  };
  customConfig = if builtins.pathExists defaultConfigPath then
    import defaultConfigPath ({ inherit isTest isVulnerable isScenario isGraphics isOldKernelVM pkgs config lib modulesPath nice-archive-lib; } // extraArgs)
  else throw "NixOS configuration file ${toString defaultConfigPath} not found.";
in
{
  imports =
    lib.optionals isOldKernelVM [
      ./backdoor-service.nix
    ]
    ++
    lib.optionals (isOldKernelVM && isTest && isScenario) [
      ./ssh-backdoor.nix
    ]
    ++
    lib.optionals (!isTest || (isOldKernelVM)) [
      (modulesPath + "/virtualisation/qemu-vm.nix")
    ]
    ++ 
    [
      templateMinimal
      customConfig
    ];
}
