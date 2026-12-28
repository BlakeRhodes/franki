"""Optional HTTPS access for one browser peer on a Linux WireGuard interface."""

import json
import re
import socket
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from franki.echo_tls import PEM, certificate, private_pem
from franki.storage import write_private

PRIVATE = tuple(IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


@dataclass(frozen=True)
class Phone:
    interface: str
    listen: str
    peer: str

    @classmethod
    def load(cls, directory: Path):
        try:
            config = json.loads((directory / "wireguard.json").read_text())
        except FileNotFoundError:
            return None
        if not isinstance(config, dict) or set(config) != {"interface", "listen", "peer"}:
            raise ValueError("wireguard.json needs interface, listen and peer.")
        if not all(isinstance(field, str) for field in config.values()):
            raise ValueError("WireGuard settings must be strings.")
        phone = cls(**config)
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,14}", phone.interface):
            raise ValueError("Invalid WireGuard interface name.")
        for address in (phone.listen, phone.peer):
            ip = IPv4Address(address)
            if not any(ip in network for network in PRIVATE):
                raise ValueError("Use private IPv4 addresses for WireGuard.")
        if phone.listen == phone.peer:
            raise ValueError("WireGuard host and phone addresses must differ.")
        return phone

    def bind(self, port: int) -> socket.socket:
        # Binding the IP alone would also accept packets arriving on other interfaces.
        device = Path("/sys/class/net") / self.interface / "uevent"
        if "DEVTYPE=wireguard" not in device.read_text().splitlines():
            raise ValueError(f"{self.interface} is not a WireGuard interface.")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.listen, port))
            sock.setblocking(False)
            return sock
        except BaseException:
            sock.close()
            raise

    def server_context(self, directory: Path) -> ssl.SSLContext:
        folder = directory / "wireguard"
        folder.mkdir(mode=0o700, exist_ok=True)
        server, public = folder / "server.pem", folder / "phone-ca.crt"
        if not server.exists() and not public.exists():
            self._issue(server, public)
        if (
            not public.is_file()
            or not server.is_file()
            or server.is_symlink()
            or server.stat().st_mode & 0o077
        ):
            raise ValueError("Expected phone-ca.crt and an owner-only WireGuard server.pem.")
        leaf = x509.load_pem_x509_certificate(server.read_bytes())
        root = x509.load_pem_x509_certificate(public.read_bytes())
        try:
            leaf.verify_directly_issued_by(root)
            names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        except (InvalidSignature, x509.ExtensionNotFound) as error:
            raise ValueError("Invalid WireGuard certificate pair.") from error
        if x509.IPAddress(IPv4Address(self.listen)) not in names:
            raise ValueError("WireGuard certificate does not match the configured host address.")
        if not leaf.not_valid_before_utc <= datetime.now(UTC) < leaf.not_valid_after_utc:
            raise ValueError("Check the host clock or replace the WireGuard certificates.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(server)
        return context

    def _issue(self, server: Path, public: Path):
        # Sign just this IP once. Never save a CA signing key that could issue
        # certificates for other sites trusted by the phone.
        now = datetime.now(UTC)
        expires = now + timedelta(days=365)
        signer = ec.generate_private_key(ec.SECP256R1())
        root = certificate("Franki phone CA", signer, None, now, expires, ca=True).sign(
            signer, hashes.SHA256()
        )
        key = ec.generate_private_key(ec.SECP256R1())
        leaf = (
            certificate(self.listen, key, root, now, expires, ca=False)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(IPv4Address(self.listen))]),
                critical=False,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(root.public_key()),
                critical=False,
            )
            .sign(signer, hashes.SHA256())
        )
        write_private(server, leaf.public_bytes(PEM).decode("ascii") + private_pem(key))
        write_private(public, root.public_bytes(PEM).decode("ascii"))
