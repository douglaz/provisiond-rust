# MariaDB 12, taken out of its public container image. The provider's migrations name foreign keys as this
# version does, and the package set has no version later than 11.8.
{ dockerTools, runCommand, jq }:
let
  container = dockerTools.pullImage {
    imageName = "docker.io/library/mariadb";
    imageDigest = "sha256:535cf0cf5ce7a526af8f544d8ec92f75c4ca349e40fa9ef6a3d69cee7d7c098c";
    hash = "sha256-CMk4u872r859/Ob/tbt6RObgbIzSpef8AzWjR4l1k6E=";
    finalImageTag = "12.3.4";
  };
in
runCommand "mariadb-12-root" { nativeBuildInputs = [ jq ]; } ''
  mkdir image $out
  tar xf ${container} -C image
  for layer in $(jq -r '.[0].Layers[]' image/manifest.json); do
    tar xf "image/$layer" -C $out --no-same-permissions --exclude='.wh.*' --exclude='dev/*'
    chmod -R u+w $out
  done
  # Where systemd mounts what the server may see.
  mkdir -p $out/nix/store $out/run/mysqld $out/run/systemd $out/var/lib/mysql
  echo '127.0.0.1 localhost' > $out/etc/hosts
''
