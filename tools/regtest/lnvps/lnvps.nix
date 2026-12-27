# The provider's API and worker, built from the unchanged public source with the features of its own Dockerfile.
{ rustPlatform, fetchFromGitHub, pkg-config, protobuf, cmake, perl, openssl, libvirt, sqlite }:
rustPlatform.buildRustPackage {
  pname = "lnvps-api";
  version = "0-unstable-2026-12-11";
  src = fetchFromGitHub {
    owner = "LNVPS";
    repo = "api";
    rev = "4da5d8a2a28a7dd72567e1cc1ecbc0b2c4191d1b";
    hash = "sha256-NzQu5VBze8zCZgozitUV9hn2x2YkI2ExEtR4lC7bjeo=";
  };
  cargoHash = "sha256-LwGMog8d0w4FofrqrbQLPKjPGZQayC/KhFMK1QfaOHk=";
  cargoBuildFlags = [ "-p" "lnvps_api" "--bin" "lnvps_api" "--features" "lnvps_api/libvirt" ];
  # Its own tests need a database and the network.
  doCheck = false;
  nativeBuildInputs = [ pkg-config protobuf cmake perl ];
  dontUseCmakeConfigure = true;
  buildInputs = [ openssl libvirt sqlite ];
}
