{
  description = "CLI-only microphone tuner for PipeWire and DeepFilterNet";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f:
        nixpkgs.lib.genAttrs systems
          (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAllSystems (pkgs:
        let
          micCtl = pkgs.writeShellApplication {
            name = "mic-ctl";
            runtimeInputs = [
              pkgs.python3
              pkgs.pipewire
              pkgs.wireplumber
              pkgs.systemd
            ];
            text = ''
              export MIC_CTL_PLUGIN="${pkgs.deepfilternet}/lib/ladspa/libdeep_filter_ladspa.so"
              exec python3 ${./mic_ctl.py} "$@"
            '';
          };
        in
        {
          inherit micCtl;
          default = micCtl;
        });
    };
}
