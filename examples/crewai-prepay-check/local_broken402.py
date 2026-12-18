"""A tiny local server that answers a deliberately broken 402.

Run it, then point the example at it:

    python local_broken402.py
    python main.py http://127.0.0.1:8402/paid

The PAYMENT-REQUIRED header is not decodable, so the pre-pay check
reports fixes > 0 and the agent says it will not pay.

With --https the same broken 402 is also served over TLS on port 8443,
so the will-not-pay path can be exercised on https (the scheme the
tool checks by default):

    python local_broken402.py --https
    # the fixture prints the path of its throwaway self-signed cert;
    # with NODE_EXTRA_CA_CERTS=<that path> the check CLI trusts it and
    # parses the broken 402 (fixes > 0); without it the check fails
    # closed on TLS verification — both are will-not-pay outcomes:
    python main.py --check-only https://127.0.0.1:8443/paid

The certificate is generated at start-up into a fresh temp directory
(never into this repo), guards nothing, and is discarded with the
fixture. `cryptography` is used when available, otherwise the openssl
CLI; a failure to create one only disables --https, the plain-http
mode on 8402 keeps working.
"""

import pathlib
import ssl
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Broken402(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(402)
        self.send_header("PAYMENT-REQUIRED", "not-a-valid-payload")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error": "payment required"}')

    def log_message(self, *args):
        pass


def _serve(server, name):
    print(f"Serving {name} (Ctrl+C to stop)", flush=True)
    server.serve_forever()


def _make_self_signed_cert(cert_path, key_path):
    """Write a throwaway self-signed cert for 127.0.0.1. True on success.

    Tries `cryptography` first, then the openssl CLI. The key never
    leaves the temp directory and guards nothing: it exists only so
    the local fixture can speak TLS for the negative-path check.
    """
    try:
        import datetime
        import ipaddress

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        return True
    except ImportError:
        pass
    import shutil
    import subprocess

    openssl = shutil.which("openssl")
    if not openssl:
        return False
    proc = subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "30", "-keyout", str(key_path), "-out", str(cert_path),
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        capture_output=True,
    )
    return proc.returncode == 0


def main():
    https = "--https" in sys.argv[1:]
    http_server = ThreadingHTTPServer(("127.0.0.1", 8402), Broken402)
    threading.Thread(
        target=_serve,
        args=(http_server, "a broken 402 on http://127.0.0.1:8402/paid"),
        daemon=True,
    ).start()

    if https:
        cert_dir = pathlib.Path(tempfile.mkdtemp(prefix="broken402-"))
        cert_path = cert_dir / "cert.pem"
        key_path = cert_dir / "key.pem"
        if not _make_self_signed_cert(cert_path, key_path):
            print(
                "Could not create a self-signed certificate for --https "
                "(need the `cryptography` package or the openssl CLI). "
                "Plain-http mode on 8402 is still running.",
                file=sys.stderr,
                flush=True,
            )
        else:
            https_server = ThreadingHTTPServer(("127.0.0.1", 8443), Broken402)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            https_server.socket = context.wrap_socket(
                https_server.socket, server_side=True
            )
            # Print the cert info BEFORE starting the serve thread: two
            # threads printing at once can interleave their lines, and
            # the test reads the "cert:" line mechanically.
            print(f"cert: {cert_path}", flush=True)
            print(
                f"Set NODE_EXTRA_CA_CERTS={cert_path} to make the check CLI "
                "trust the fixture.",
                flush=True,
            )
            print(
                "(Without it the check fails closed on TLS verification — "
                "also a will-not-pay outcome.)",
                flush=True,
            )
            threading.Thread(
                target=_serve,
                args=(https_server, "the same broken 402 on https://127.0.0.1:8443/paid"),
                daemon=True,
            ).start()

    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()