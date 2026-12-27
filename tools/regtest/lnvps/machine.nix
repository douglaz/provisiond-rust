# The provider: the LNVPS API and worker, their database and the hypervisor of the machines they sell.
# `restrict=on` below and the `closed` table keep everything inside, except answers to the operator's
# SSH and the calls to the provider's own Lightning node on the host.
{ lib, modulesPath, pkgs, ... }:
let
  lnvps = pkgs.callPackage ./lnvps.nix { };
  image = pkgs.callPackage ./guest-image.nix { };
  node = "10.0.2.100";
  settings = pkgs.writeText "lnvps.yaml" (builtins.toJSON {
    db = "mysql://lnvps:lnvps@127.0.0.1:3306/lnvps";
    public-url = "http://127.0.0.1:8000";
    listen = "127.0.0.1:8000";
    delete-after = 3;
    read-only = false;
    sanctions.enabled = false;
    chain-explorer = "none";
    encryption = { key-file = "/var/lib/lnvps/encryption.key"; auto-generate = false; };
    rate-limit.enabled = false;
    provisioner.libvirt = {
      qemu = { machine = "q35"; os-type = "l26"; bridge = "machines"; cpu = "host"; kvm = true; arch = "x86_64"; };
      image-pool = "lnvps";
      image-cache-dir = "/var/lib/lnvps/os-images";
      vlan-aware-bridge = false;
      secure-boot = false;
      shutdown-timeout-secs = 60;
    };
  });
  database = "mariadb --batch --skip-column-names lnvps";
  # One region, one hypervisor, one image, one address range and one monthly offer of 10,000 sats.
  # `sha2` makes the provider verify the image that it installs.
  seed = pkgs.writeText "seed.sql" ''
    SET @company = (SELECT MIN(id) FROM company);
    INSERT INTO payment_method_config (company_id, payment_method, name, enabled, provider_type, config) VALUES
      (@company, 0, 'Lightning', 1, 'lnd', '${builtins.toJSON lightning}'),
      (@company, 4, 'On-chain', 1, 'onchain', '${builtins.toJSON (lightning // {
        type = "onchain"; address_type = "witness_pubkey_hash"; min_confirmations = 1; })}');
    INSERT INTO region (id, name, enabled, company_id) VALUES (1, 'regtest', 1, @company);
    INSERT INTO vm_host (id, kind, region_id, name, ip, cpu, memory, enabled, api_token)
      VALUES (1, 1, 1, 'hypervisor', 'qemu:///system', 4, 4294967296, 1, "");
    INSERT INTO vm_host_disk (id, host_id, name, size, kind, interface, enabled) VALUES (1, 1, 'lnvps', 53687091200, 1, 2, 1);
    INSERT INTO vm_os_image (id, distribution, flavour, version, enabled, url, release_date, default_username, sha2)
      VALUES (1, 1, 'Server', '13', 1, 'http://127.0.0.1:8099/debian-13.qcow2', '2026-12-09', 'debian', '@sha256@');
    INSERT INTO ip_range (id, cidr, enabled, region_id, gateway, allocation_mode, use_full_range)
      VALUES (1, '10.77.0.0/24', 1, 1, '10.77.0.1/24', 0, 0);
    INSERT INTO vm_cost_plan (id, name, amount, currency, interval_amount, interval_type) VALUES (1, 'monthly', 10000000, 'BTC', 1, 1);
    INSERT INTO vm_template (id, name, enabled, cpu, memory, disk_size, disk_type, disk_interface, cost_plan_id, region_id, ip6_count)
      VALUES (1, 'small', 1, 1, 1073741824, 10737418240, 1, 2, 1, 1, 0);
  '';
  lightning = {
    type = "lnd";
    url = "https://${node}:10009";
    cert_path = "/run/credentials/lnvps.service/lnd-certificate";
    macaroon_path = "/run/credentials/lnvps.service/lnd-macaroon";
  };
  run = {
    after = [ "mysql.service" "machines-pool.service" "images.service" "closed.service" ];
    requires = [ "mysql.service" "machines-pool.service" "images.service" "closed.service" ];
    environment.RUST_LOG = "info";
    serviceConfig = { StateDirectory = "lnvps"; ImportCredential = "lnd-*"; };
  };
in
{
  imports = [ (modulesPath + "/virtualisation/qemu-vm.nix") ];
  system.stateVersion = lib.trivial.release;
  documentation.enable = false;
  nix.enable = false;
  environment.systemPackages = [ pkgs.curl pkgs.mariadb pkgs.nftables ];

  virtualisation = {
    cores = 6;
    memorySize = 6144;
    # Room for four machines. The provider offers nothing once its disk cannot take another.
    diskSize = 49152;
    graphics = false;
    writableStore = false;
    # The one shared folder is the package store, which the user of QEMU cannot write.
    sharedDirectories = lib.mkForce { nix-store = { source = builtins.storeDir; target = "/nix/.ro-store"; }; };
    qemu.package = pkgs.qemu_kvm;
    # PROVIDER_* are set by provider.py. The credentials reach systemd as files, and no command line shows them.
    qemu.networkingOptions = lib.mkForce [
      "-nic \"user,model=virtio-net-pci,restrict=on,hostfwd=tcp:127.0.0.1:$PROVIDER_SSH-:22,guestfwd=tcp:${node}:10009-cmd:${pkgs.netcat}/bin/nc 127.0.0.1 $PROVIDER_NODE\""
    ];
    qemu.options = map (name: "-fw_cfg \"name=opt/io.systemd.credentials/${name},file=$PROVIDER_CREDENTIALS/${name}\"")
      [ "operator-key" "lnd-certificate" "lnd-macaroon" ];
    libvirtd = { enable = true; qemu.package = pkgs.qemu_kvm; };
  };

  networking = {
    hostName = "provider";
    useDHCP = false;
    firewall.enable = false;
    enableIPv6 = false;
    interfaces.eth0.ipv4.addresses = [ { address = "10.0.2.15"; prefixLength = 24; } ];
    # Leads nowhere. It is here so that an attempt to leave meets the rule that counts it.
    defaultGateway = "10.0.2.2";
    nameservers = [ "10.0.2.3" ];
    bridges.machines.interfaces = [ ];
    interfaces.machines.ipv4.addresses = [ { address = "10.77.0.1"; prefixLength = 24; } ];
  };
  services.timesyncd.enable = false;
  systemd.services.closed = {
    wantedBy = [ "multi-user.target" ];
    before = [ "network-pre.target" ];
    wants = [ "network-pre.target" ];
    unitConfig.DefaultDependencies = false;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.nftables}/bin/nft -f ${pkgs.writeText "closed.nft" ''
        table inet closed {
          counter refused {}
          counter refused_machines {}
          chain output {
            type filter hook output priority 0; policy accept;
            oifname "eth0" ct state established,related accept
            oifname "eth0" ip daddr ${node} tcp dport 10009 accept
            oifname "eth0" counter name refused reject
          }
          chain input {
            type filter hook input priority 0; policy accept;
            ct state established,related accept
            iifname "eth0" tcp dport != 22 reject
            iifname "machines" meta l4proto != icmp counter name refused_machines reject
          }
          # Before routing: this machine routes nothing, and would drop these uncounted.
          chain prerouting {
            type filter hook prerouting priority 0; policy accept;
            iifname "machines" ip daddr != 10.77.0.0/24 counter name refused_machines reject
          }
        }
      ''}";
    };
  };

  services.openssh = {
    enable = true;
    authorizedKeysFiles = lib.mkForce [ "/run/credentials/@system/operator-key" ];
    settings = { PermitRootLogin = "prohibit-password"; PasswordAuthentication = false; KbdInteractiveAuthentication = false; };
  };

  users.users.mysql = { isSystemUser = true; group = "mysql"; };
  users.groups.mysql = { };
  systemd.services.mysql = {
    serviceConfig = {
      Type = "notify";
      User = "mysql";
      RootDirectory = pkgs.callPackage ./database-image.nix { };
      MountAPIVFS = true;
      PrivateTmp = true;
      BindReadOnlyPaths = [ "/nix/store" ];
      StateDirectory = "mysql";
      RuntimeDirectory = "mysqld";
      ExecStartPre = "/usr/bin/mariadb-install-db --no-defaults --datadir=/var/lib/mysql --skip-test-db --auth-root-authentication-method=socket --auth-root-socket-user=root";
      # The disk is thrown away with the machine, so nothing waits for it.
      ExecStart = "/usr/sbin/mariadbd --no-defaults --datadir=/var/lib/mysql --socket=/run/mysqld/mysqld.sock --bind-address=127.0.0.1 --innodb-flush-log-at-trx-commit=0 --init-file=${pkgs.writeText "initial.sql" ''
        CREATE DATABASE IF NOT EXISTS lnvps;
        CREATE USER IF NOT EXISTS 'lnvps'@'127.0.0.1' IDENTIFIED BY 'lnvps';
        GRANT ALL ON lnvps.* TO 'lnvps'@'127.0.0.1';
      ''}";
    };
  };

  systemd.services.images = {
    wantedBy = [ "multi-user.target" ];
    serviceConfig.ExecStart = "${pkgs.darkhttpd}/bin/darkhttpd ${image} --addr 127.0.0.1 --port 8099";
  };
  systemd.services.machines-pool = {
    after = [ "libvirtd.service" ];
    requires = [ "libvirtd.service" ];
    path = [ pkgs.libvirt ];
    serviceConfig = { Type = "oneshot"; RemainAfterExit = true; };
    script = ''
      mkdir -p -m 0711 /var/lib/libvirt/images/lnvps
      virsh -c qemu:///system pool-define-as lnvps dir --target /var/lib/libvirt/images/lnvps
      virsh -c qemu:///system pool-start lnvps
    '';
  };
  # The software makes its tables at its first start, and that start ends for want of a payment method.
  systemd.services.lnvps-seed = lib.recursiveUpdate run {
    path = [ pkgs.mariadb ];
    serviceConfig = { Type = "oneshot"; RemainAfterExit = true; };
    script = ''
      (umask 077; head -c 32 /dev/urandom > /var/lib/lnvps/encryption.key)
      ${lnvps}/bin/lnvps_api --config ${settings} > /tmp/first-start 2>&1 || true
      grep 'No enabled Lightning payment_method_config' /tmp/first-start || { cat /tmp/first-start; exit 1; }
      sed "s/@sha256@/$(sha256sum ${image}/debian-13.qcow2 | cut -d' ' -f1)/" ${seed} | ${database}
    '';
  };
  systemd.services.lnvps = lib.recursiveUpdate run {
    wantedBy = [ "multi-user.target" ];
    after = run.after ++ [ "lnvps-seed.service" ];
    requires = run.requires ++ [ "lnvps-seed.service" ];
    serviceConfig.ExecStart = "${lnvps}/bin/lnvps_api --config ${settings}";
  };
}
