# The package on a real k3s, in two virtual machines without any other network. `node` is the cluster. `outside`
# has everything that is not part of it: a regtest Lightning network, the stand-ins for the provider and the
# price venues, and the customers. test.py follows docs/kubernetes.md, whose command blocks it runs as they are.
{ pkgs, images }:
let
  inherit (pkgs) lib;
  forward = port: {
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:${port},bind=192.168.1.2,fork,reuseaddr TCP:127.0.0.1:${port}";
      Restart = "always";
    };
  };
  tool = command: {
    wantedBy = [ "multi-user.target" ];
    path = [ pkgs.bitcoind pkgs.lnd ];
    environment.PYTHONDONTWRITEBYTECODE = "1";
    serviceConfig = { ExecStart = "${pkgs.python3}/bin/python3 ${command}"; StateDirectory = "stand-in"; };
  };
  tools = ../../../tools/regtest;
in
pkgs.testers.runNixOSTest {
  name = "provisiond-kubernetes";
  globalTimeout = 3000;
  skipTypeCheck = true;

  nodes.node = {
    virtualisation = { cores = 6; memorySize = 5120; diskSize = 16384; restrictNetwork = true; };
    networking.firewall.enable = false;
    # A node that gives swap to pods that do not refuse it.
    swapDevices = lib.mkOverride 5 [ { device = "/var/swapfile"; size = 256; } ];
    services.k3s.extraKubeletConfig.memorySwap.swapBehavior = "LimitedSwap";
    networking.dhcpcd.denyInterfaces = [ "veth*" "cni*" "flannel*" ];
    # Like a real node, which speaks to its own services from its main address.
    networking.defaultGateway = { address = "192.168.1.2"; interface = "eth1"; };
    environment.systemPackages = [ pkgs.kubectl pkgs.jq pkgs.openssl pkgs.curl pkgs.rsync pkgs.rrsync ];
    services.openssh.enable = true;
    environment.variables.KUBECONFIG = "/etc/rancher/k3s/k3s.yaml";
    services.k3s = {
      enable = true;
      nodeIP = "192.168.1.1";
      extraFlags = [ "--flannel-iface=eth1" ];
      disable = [ "metrics-server" ];
      images = [
        pkgs.k3s.airgap-images
        (pkgs.dockerTools.buildLayeredImage { name = "test.local/socat"; tag = "local"; contents = [ pkgs.socat ]; })
      ];
      manifests.traefik-config.content = {
        apiVersion = "helm.cattle.io/v1";
        kind = "HelmChartConfig";
        metadata = { name = "traefik"; namespace = "kube-system"; };
        spec.valuesContent = "service: {spec: {externalTrafficPolicy: Local}}";
      };
    };
  };

  nodes.outside = {
    virtualisation = { cores = 2; memorySize = 2048; restrictNetwork = true; };
    networking.firewall.enable = false;
    environment.systemPackages = [ pkgs.python3 pkgs.bitcoind pkgs.lnd pkgs.curl pkgs.openssh pkgs.openssl pkgs.jq pkgs.age pkgs.rsync ];
    environment.extraInit = "export PATH=${pkgs.postgresql_18}/bin:$PATH";
    # Who keeps the encrypted dumps, on a machine that is not the node.
    users.users.keeper.isNormalUser = true;
    environment.etc.provider-token.text = lib.concatStrings (lib.genList (_: "standintoken") 5);
    systemd.services = {
      lightning = tool "${tools}/network.py --dir /var/lib/stand-in/net start --lightning-only --port 10000";
      provider = tool "${tools}/hetzner.py --port 4010 --token-file /etc/provider-token --boot-seconds 2";
      venues = tool (pkgs.writeText "venues.py" ''
        import sys, threading, time, types
        sys.path.insert(0, '${tools}')
        import exchange
        # The clocks of the two machines are not in step, so the last trade is always a little old.
        exchange.time = types.SimpleNamespace(time_ns=lambda: time.time_ns() - 2 * 10**9)
        server = exchange.Exchange(4011)
        threading.Event().wait()
      '');
      forward-lightning = forward "10001";
      forward-provider = forward "4010";
      forward-venues = forward "4011";
      # Any address of the public Internet, with a port that the engine may use and one that it may not.
      public-https = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:443,fork,reuseaddr SYSTEM:true"; };
      public-ssh = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:22,fork,reuseaddr SYSTEM:true"; };
      public-http = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:80,fork,reuseaddr SYSTEM:true"; };
    };
  };

  testScript = ''
    PACKAGE = "${lib.cleanSource ../.}"
    DOCUMENTS = ("${../../../docs/kubernetes.md}", "${../../../docs/provider-token.md}", "${../../../docs/abuse.md}")
    REGTEST = "${tools}"
    IMAGES = dict(test="${images.image-test}", next="${images.image-test-next}", real="${images.image}", database="${images.image-database}")
  '' + builtins.readFile ./test.py;
}
