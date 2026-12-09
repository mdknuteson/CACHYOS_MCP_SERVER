{ config, lib, pkgs, modulesPath, ... }:

{
  imports = [
    "${toString modulesPath}/profiles/qemu-guest.nix"
    "${toString modulesPath}/profiles/headless.nix"
  ];

  fileSystems."/" = {
    device = "/dev/disk/by-label/nixos";
    fsType = "ext4";
    options = [ "noatime" "commit=30" ];
    autoResize = true;
  };

  boot.growPartition = true;
  boot.kernelParams = [ "console=tty1" "console=ttyS0,115200n8" ];
  boot.loader.grub.device = "/dev/vda";
  boot.loader.timeout = 1;
  boot.loader.grub.extraConfig = ''
    serial --unit=1 --speed=115200 --word=8 --parity=no --stop=1
    terminal_output console serial
    terminal_input console serial
  '';

  networking.hostName = lib.mkDefault "aios-nix";

  # Key-only SSH, no direct root SSH login
  services.openssh = {
    enable = true;
    settings = {
      PermitRootLogin = lib.mkForce "no";
      PasswordAuthentication = lib.mkForce false;
      KbdInteractiveAuthentication = lib.mkForce false;
    };
  };

  services.qemuGuest.enable = true;
  systemd.services."serial-getty@tty1".enable = true;

  # Declarative operator account with host AI_OS Lab SSH key
  users.users.root.hashedPassword = "!";
  users.users.nixos = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINP8DL+S9dEyn9dntFr0NB7ZfsJ1aq1uN6XUs90B8dOY arkan@cachyos-aios-lab"
    ];
  };
  security.sudo.wheelNeedsPassword = false;

  # Keep image lean
  documentation.enable = false;
  i18n.supportedLocales = [ "en_US.UTF-8/UTF-8" "C.UTF-8/UTF-8" ];
}
