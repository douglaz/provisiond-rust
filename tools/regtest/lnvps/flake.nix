{
  # The disposable virtual machine of tools/regtest/provider.py. Its package set is its own: the
  # provider's software needs a newer compiler than the repository's development shell has.
  description = "the LNVPS software and its hypervisor in one disposable virtual machine";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/5845f98838c97f955775009bea141c8e442b692c";

  outputs = { self, nixpkgs }: {
    nixosConfigurations.provider = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [ ./machine.nix ];
    };
    packages.x86_64-linux = {
      default = self.nixosConfigurations.provider.config.system.build.vm;
      lnvps = nixpkgs.legacyPackages.x86_64-linux.callPackage ./lnvps.nix { };
      guest-image = nixpkgs.legacyPackages.x86_64-linux.callPackage ./guest-image.nix { };
    };
  };
}
