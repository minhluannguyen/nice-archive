{
  nixpkgs,
  oldKernelNixpkgs ? null,
  title,
  caseDir,
  system ? "x86_64-linux",
  VMs ? {},
  testScriptPath,
  isVulnerable ? true,
  generateInteractiveTests ? true,
  enableOCR ? false
}:

let
  pkgs = import nixpkgs { inherit system; };
  lib = pkgs.lib;

  testsGenerator = import ./tests-generator.nix;
  oldKernelNixosTest = import ./test-configs/nixos-test-old-kernel.nix;

  # VMs booted from old nixpkgs: those that set `isOldKernel = true`.
  oldKernelVMNames =
    let
      names = builtins.attrNames (lib.filterAttrs (_: value: value.isOldKernel or false) VMs);
    in
      if names != [] then names
      else throw "Error: oldKernelTestsGenerator needs at least one VM with isOldKernel = true.";

  normalizeNixpkgsSource = src:
    if builtins.isAttrs src && src ? outPath then src.outPath
    else if builtins.isAttrs src && src ? path then src.path
    else src;

  getVM = name:
    if builtins.hasAttr name VMs then VMs.${name}
    else throw "Error: old-kernel VM '${name}' is not defined in VMs.";

  getConfigPath = name: value:
    if value ? configPath then value.configPath
    else throw "Error: VM '${name}' must define 'configPath'.";

  getVariant = value:
    if value ? variant then value.variant
    else if value ? nixpkgs then "system"
    else "invariant";

  getOldKernelGraphics = value:
    if value ? oldKernelGraphics then value.oldKernelGraphics
    else if value ? isGraphics then value.isGraphics
    else false;

  # A graphical VM on either kernel enables the test-interactive-* outputs.
  hasGraphicalVM = lib.any
    (value: (value.isGraphics or false) == true || (value.oldKernelGraphics or false) == true)
    (lib.attrValues VMs);

  # Same pinning shape as testsGenerator's `nixpkgs = { vulnerable; fixed; }`.
  isScenarioPinning = src:
    builtins.isAttrs src && ((src ? vulnerable) || (src ? fixed));

  getVMOldKernelSource = value:
    if value ? oldKernelNixpkgs then value.oldKernelNixpkgs
    else oldKernelNixpkgs;

  # Both scenarios get old-kernel VMs when any old-kernel source is a
  # vulnerable/fixed pinning, otherwise only the `isVulnerable` scenario.
  hasScenarioPinning = lib.any isScenarioPinning
    ([ oldKernelNixpkgs ] ++ map (name: getVMOldKernelSource (getVM name)) oldKernelVMNames);
  replaceVulnerable = hasScenarioPinning || isVulnerable;
  replaceFixed = hasScenarioPinning || !isVulnerable;

  getOldKernelNixpkgs = scenarioIsVulnerable: name: value:
    let
      source = getVMOldKernelSource value;
      scenarioSource =
        if !(isScenarioPinning source) then source
        else if source ? vulnerable && source ? fixed then
          (if scenarioIsVulnerable then source.vulnerable else source.fixed)
        else throw "Error: VM '${name}' oldKernelNixpkgs pinning must provide both vulnerable and fixed sources.";
    in
      if scenarioSource != null then normalizeNixpkgsSource scenarioSource
      else throw "Error: No old-kernel nixpkgs source was provided for VM '${name}'.";

  # When both scenarios use old-kernel VMs, their modern base VMs are built
  # only for the QEMU launch wiring and never booted: give them an empty
  # config, so case configs only need to evaluate against old nixpkgs.
  baseVMs = lib.mapAttrs
    (_: value:
      builtins.removeAttrs value [
        "isOldKernel"
        "oldKernelGraphics"
        "oldKernelNixpkgs"
        "oldKernelRestrictNetwork"
      ]
      // { isOldKernelVM = false; }
      // lib.optionalAttrs (replaceVulnerable && replaceFixed && (value.isOldKernel or false)) {
        configPath = ./vm-configs/old-kernel-base-stub.nix;
      })
    VMs;

  baseOutputs = testsGenerator {
    inherit
      nixpkgs
      title
      caseDir
      system
      testScriptPath
      generateInteractiveTests
      enableOCR
      ;
    VMs = baseVMs;
    generateInteractiveTestDrivers = hasGraphicalVM;
  };

  mkOldKernelVM = scenarioIsVulnerable: isInteractive: name:
    let
      value = getVM name;
      oldNixpkgs = getOldKernelNixpkgs scenarioIsVulnerable name value;
      variant = getVariant value;
      vmIsVulnerable =
        if variant == "invariant" then null
        else scenarioIsVulnerable;
      oldKernelIsGraphics = getOldKernelGraphics value;
    in
      import "${oldNixpkgs}/nixos" {
        configuration = import ./vm-configs/vm-template-instance.nix {
          isTest = true;
          hostName = value.hostname or name;
          isVulnerable = vmIsVulnerable;
          isScenario = isInteractive;
          isGraphics = oldKernelIsGraphics;
          isOldKernelVM = true;
          restrictNetwork = value.oldKernelRestrictNetwork or null;
          configPath = getConfigPath name value;
          inherit caseDir;
          extraArgs = value.extraArgs or {};
        };
        inherit system;
      };

  mkOldKernelVMs = scenarioIsVulnerable: isInteractive:
    lib.genAttrs oldKernelVMNames (mkOldKernelVM scenarioIsVulnerable isInteractive);

  # Buildable test, like nixpkgs' NixOS test derivation: building it runs the
  # driver, so a passing result is a cacheable store path.
  mkBuildTest = isVulnerable: driver:
    pkgs.runCommand
      (lib.strings.sanitizeDerivationName
        "vm-test-run-${title}-old-kernel-${if isVulnerable then "vulnerable" else "non-vulnerable"}")
      { requiredSystemFeatures = [ "nixos-test" "kvm" ]; }
      ''
        mkdir -p $out
        export LOGFILE=/dev/null
        ${driver}/bin/nixos-test-driver -o $out
      '';

  # Drivers of one scenario, with the old-kernel VMs swapped into the base
  # drivers (modern test runner, old guests).
  #   isReplace     use old-kernel VMs; if false, return baseDriver unchanged.
  #   isVulnerable  scenario: picks the old nixpkgs and the VM's isVulnerable.
  #   baseDriver    the scenario's testsGenerator outputs
  #                 { driver; build; driverScenario; driverInteractive; }.
  # Returns the same attributes, patched.
  mkOldKernelTest = isReplace: isVulnerable: baseDriver:
    if !isReplace then baseDriver else rec {
      driver = oldKernelNixosTest {
        inherit pkgs;
        oldKernelVMs = mkOldKernelVMs isVulnerable false;
        testBase.driver = baseDriver.driver;
        isInteractive = false;
      };

      build = mkBuildTest isVulnerable driver;

      driverScenario = oldKernelNixosTest {
        inherit pkgs;
        oldKernelVMs = mkOldKernelVMs isVulnerable true;
        testBase.driverInteractive = baseDriver.driverScenario;
        isInteractive = true;
      };

      # The real test script on the interactive driver. The old-kernel VMs are
      # built as test VMs (no SSH backdoor), and their display is kept only
      # when they are graphical.
      driverInteractive = oldKernelNixosTest {
        inherit pkgs;
        oldKernelVMs = mkOldKernelVMs isVulnerable false;
        testBase.driverInteractive = baseDriver.driverInteractive;
        isInteractive = false;
        useInteractiveDriver = true;
        vmGraphics = lib.genAttrs oldKernelVMNames (name: getOldKernelGraphics (getVM name));
      };
    };

  vulnerableTest = mkOldKernelTest replaceVulnerable true {
    driver = baseOutputs."test-vulnerable-true-${system}";
    build = baseOutputs."build-test-vulnerable-true-${system}";
    driverScenario = baseOutputs."start-scenario-vulnerable-true-${system}";
    driverInteractive = baseOutputs."test-interactive-vulnerable-true-${system}";
  };

  fixedTest = mkOldKernelTest replaceFixed false {
    driver = baseOutputs."test-vulnerable-false-${system}";
    build = baseOutputs."build-test-vulnerable-false-${system}";
    driverScenario = baseOutputs."start-scenario-vulnerable-false-${system}";
    driverInteractive = baseOutputs."test-interactive-vulnerable-false-${system}";
  };

in
  (if generateInteractiveTests then
    {
      "start-scenario-vulnerable-true-${system}" = vulnerableTest.driverScenario;
      "start-scenario-vulnerable-false-${system}" = fixedTest.driverScenario;
    }
  else {}) //
  {
    "test-vulnerable-true-${system}" = vulnerableTest.driver;
    "test-vulnerable-false-${system}" = fixedTest.driver;

    # Buildable test derivations: enable CI builds cache hit.
    "build-test-vulnerable-true-${system}" = vulnerableTest.build;
    "build-test-vulnerable-false-${system}" = fixedTest.build;
  }
  // lib.optionalAttrs hasGraphicalVM {
    "test-interactive-vulnerable-true-${system}" = vulnerableTest.driverInteractive;
    "test-interactive-vulnerable-false-${system}" = fixedTest.driverInteractive;
  }
