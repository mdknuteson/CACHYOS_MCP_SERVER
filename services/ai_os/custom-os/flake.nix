{
  description = "AI_OS Nix — Declarative AI-Native Custom Linux OS (v0.6)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
  };

  outputs = { self, nixpkgs, ... }:
    let
      system = "x86_64-linux";
    in {
      nixosConfigurations.aios-nix = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          ./hosts/nix-dev.nix
          ./modules/aios-core.nix
          ./modules/aios-mesh-worker.nix
        ];
      };

      nixosConfigurations.aios-browser = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          ./hosts/nix-dev.nix
          ./modules/aios-core.nix
          ./modules/aios-browser.nix
          ({ lib, ... }: {
            networking.hostName = lib.mkForce "aios-browser";
          })
        ];
      };

      nixosConfigurations.aios-rdp = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          ./hosts/nix-dev.nix
          ./modules/aios-core.nix
          ./modules/aios-rdp.nix
          ({ lib, ... }: {
            networking.hostName = lib.mkForce "aios-rdp";
          })
        ];
      };

      # Bootable bare-metal live ISO target: `nix build /etc/aios-os#iso`
      packages.${system}.iso = (nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
          ./modules/aios-core.nix
          ./modules/aios-mesh-worker.nix
          ({ lib, ... }: {
            networking.hostName = lib.mkForce "aios-nix-live";
            isoImage.volumeID = "AI_OS_NIX_V06";
            isoImage.squashfsCompression = "zstd -Xcompression-level 6";
            boot.kernelParams = [ "console=tty1" "console=ttyS0,115200n8" ];
            boot.zfs.forceImportRoot = lib.mkDefault false;
            services.openssh.enable = true;
            users.users.nixos.openssh.authorizedKeys.keys = [
              "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINP8DL+S9dEyn9dntFr0NB7ZfsJ1aq1uN6XUs90B8dOY arkan@cachyos-aios-lab"
            ];
          })
        ];
      }).config.system.build.isoImage;
    };
}
