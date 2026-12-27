# The Debian image that the provider installs on the machines it sells, taken out of a public container image.
{ dockerTools, runCommand, jq, qemu-utils }:
let
  container = dockerTools.pullImage {
    imageName = "quay.io/containerdisks/debian";
    imageDigest = "sha256:8f7cdc351210070f9412a31ddf1f546a960d7dc2c2bad9d409b70ef8d41c0982";
    hash = "sha256-H9r9bNfWs+7GoWBonA06WfJfjgp3C+mlkgSfjrktgZM=";
    finalImageTag = "13";
  };
in
runCommand "debian-13-image" { nativeBuildInputs = [ jq qemu-utils ]; } ''
  tar xf ${container}
  for layer in $(jq -r '.[0].Layers[]' manifest.json); do tar xf "$layer"; done
  mkdir $out
  qemu-img info --output=json disk/* | jq -e '.format == "qcow2"'
  cp disk/* $out/debian-13.qcow2
''
