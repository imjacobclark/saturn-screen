{ writeShellApplication, python3, inter, cacert }:
writeShellApplication {
  name = "saturn-screen";
  runtimeInputs = [ (python3.withPackages (ps: [ ps.pillow ps.pyserial ])) ];
  text = ''
    export SATURN_FONT=${inter}/share/fonts/truetype/InterVariable.ttf
    export SSL_CERT_FILE="''${SSL_CERT_FILE:-${cacert}/etc/ssl/certs/ca-bundle.crt}"
    exec python3 ${./screen.py} "$@"
  '';
}
