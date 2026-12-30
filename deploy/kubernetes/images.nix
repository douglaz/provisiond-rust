# D-191: the two images of the cluster package, and the test variant of the first. Each is an OCI archive
# with a digest that depends on its content alone. A registry that gets it with `skopeo copy
# --preserve-digests` serves it under the same digest, which is the one the overlay names.
{ pkgs }:
let
  inherit (pkgs) lib;
  root = ../..;
  lean = pkgs.lean4;

  binaries = { hooks }: pkgs.rustPlatform.buildRustPackage {
    pname = if hooks then "provisiond-with-test-hooks" else "provisiond";
    version = "0.0.0";
    src = lib.fileset.toSource {
      inherit root;
      fileset = lib.fileset.unions (map (name: root + "/${name}") [
        "Cargo.toml" "Cargo.lock" "build.rs" "src" "crates" "lean" "migrations" "spec-lock.json"
        "tools/pinned_surface.json"
        # Cargo reads the targets of the manifest, though it builds only the four programs.
        "tests/postgres/client.rs" "tests/postgres/core_client.rs" "tests/postgres/provider_client.rs"
        "tests/lnvps/probe.rs"
      ]);
    };
    cargoLock.lockFile = root + "/Cargo.lock";
    cargoBuildFlags = [ "--bins" ];
    buildFeatures = lib.optional hooks "store-test-hooks";
    # The gate tests this commit. The image is what it builds.
    doCheck = false;
    nativeBuildInputs = [ lean pkgs.patchelf pkgs.removeReferencesTo ];
    PROVISIOND_LEAN_TOOLCHAIN = lean;
    LEAN_ABORT_ON_PANIC = "1";
    # The programs need one library of the Lean toolchain. The rest of it, a compiler, stays outside.
    postFixup = ''
      install -m 555 ${lean}/lib/lean/libleanshared.so $out/lib/
      for program in $out/bin/*; do
        patchelf --set-rpath "$out/lib:$(patchelf --print-rpath "$program" | tr : '\n' | grep -v ${lean} | paste -sd:)" "$program"
        remove-references-to -t ${lean} "$program"
      done
    '';
    preFixup = "mkdir -p $out/lib";
    disallowedReferences = [ lean ];
    meta.mainProgram = "api";
  };

  oci = image: pkgs.runCommand "${image.imageName}-oci" { nativeBuildInputs = [ pkgs.skopeo pkgs.jq ]; } ''
    mkdir $out
    skopeo --insecure-policy --tmpdir "$TMPDIR" copy --quiet docker-archive:${image} oci:layout:${image.imageName}
    tar --sort=name --mtime=@1 --owner=0 --group=0 --numeric-owner -C layout -cf $out/image.tar .
    jq -rj '.manifests[0].digest' layout/index.json > $out/digest
  '';

  service = { name, hooks, revision ? "1" }: oci (pkgs.dockerTools.buildLayeredImage {
    inherit name;
    tag = "package";
    contents = [
      (binaries { inherit hooks; })
      pkgs.cacert
    ];
    config = {
      User = "10001:10001";
      Labels."org.opencontainers.image.revision" = revision;
      Env = [ "LEAN_ABORT_ON_PANIC=1" "SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt" ];
    };
  });

  databaseScripts = pkgs.runCommand "provisiond-database-scripts" { nativeBuildInputs = [ pkgs.shellcheck pkgs.bash ]; } ''
    mkdir -p $out/bin $out/share/provisiond $out/etc
    install -m 555 ${./database/provisiond-db} $out/bin/provisiond-db
    ln -s ${pkgs.util-linuxMinimal.bin}/bin/flock $out/bin/flock
    patchShebangs $out/bin
    shellcheck $out/bin/provisiond-db
    install -m 444 ${./database/postgresql.conf} $out/share/provisiond/postgresql.conf
    install -m 444 ${./database/pg_hba.conf} $out/share/provisiond/pg_hba.conf
    install -m 444 ${root + "/tests/postgres/privileges.sql"} $out/share/provisiond/privileges.sql
    # `peer` in pg_hba.conf needs a name for the one user of this image.
    echo 'administrator:x:10002:10002::/tmp:/bin/bash' > $out/etc/passwd
    echo 'administrator:x:10002:' > $out/etc/group
  '';
in {
  image = service { name = "provisiond"; hooks = false; };
  # The one variant that speaks to the stand-in provider. Nothing in the package names it.
  image-test = service { name = "provisiond-test-hooks"; hooks = true; };
  # The same programs under another digest, so that the test has something to update to.
  image-test-next = service { name = "provisiond-test-hooks"; hooks = true; revision = "2"; };
  image-database = oci (pkgs.dockerTools.buildLayeredImage {
    name = "provisiond-database";
    tag = "package";
    contents = [ pkgs.postgresql_18 pkgs.bash pkgs.coreutils pkgs.gnugrep pkgs.age databaseScripts ];
    config = {
      User = "10002:10002";
      # A fast shutdown: the default signal waits for every client to leave.
      StopSignal = "SIGINT";
      Env = [ "PGHOST=/run/postgresql" "PGUSER=administrator" "PGDATABASE=postgres" ];
    };
  });
}
