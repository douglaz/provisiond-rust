{
  # Dev shell for the implementation. The nixpkgs revision matches the specification repository's
  # flake at the pinned commit. PostgreSQL 18.6 is measured by the foreground harness (D-3).
  description = "provisiond-rust development shell";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/aff8a0b28396750446e5537a96461bc4facdb287";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in {
      # The images of deploy/kubernetes/, and its test in a virtual machine (docs/kubernetes.md).
      packages.x86_64-linux =
        let
          pkgs = nixpkgs.legacyPackages.x86_64-linux;
          images = import ./deploy/kubernetes/images.nix { inherit pkgs; };
        in images // { kubernetes-test = import ./deploy/kubernetes/test { inherit pkgs images; }; };
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = with pkgs; [
            cargo
            rustc
            clippy
            rustfmt
            python3
            git
            postgresql_18
            openssh
            # The regtest network of tools/regtest/network.py. Neither speaks to another network there.
            bitcoind
            lnd
            lean4
            stdenv.cc
          ];
          PROVISIOND_LEAN_TOOLCHAIN = "${pkgs.lean4}";
          LEAN_ABORT_ON_PANIC = "1";
        };
      });
    };
}
