"""Per-installation trust for the Echo. Only ca.pem goes to the USB build."""

import argparse
import fcntl
import os
import ssl
import stat
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from franki.storage import write_private

# TLS identity stays fixed even when DHCP reservations change. Each installation
# has its own root. The firmware connects to the configured IP using this SNI.
SERVER_NAME = "franki.home.arpa"
PEM = serialization.Encoding.PEM


def private_pem(key):
    return key.private_bytes(
        PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")


def certificate(name, key, issuer, now, expires, *, ca):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer.subject if issuer else subject)
        .serial_number(x509.random_serial_number())
        .public_key(key.public_key())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=not ca,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca,
                crl_sign=ca,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )


def authority(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = directory / "tls"
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Franki's tls directory must be owner-only (0700).")
        fcntl.flock(fd, fcntl.LOCK_EX)
        return load_authority(folder, datetime.now(UTC))
    finally:
        os.close(fd)


def load_authority(folder: Path, now):
    secret, public = folder / "ca.key", folder / "ca.pem"
    present = []
    for path in (secret, public):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError(f"Expected an owner-only regular file for {path.name}.")
        present.append(path)

    if not present:
        key = ec.generate_private_key(ec.SECP256R1())
        root = certificate(
            "Franki Echo private CA", key, None, now, now + timedelta(days=3650), ca=True
        ).sign(key, hashes.SHA256())
        write_private(secret, private_pem(key))
        write_private(public, root.public_bytes(PEM).decode("ascii"))
    elif len(present) != 2:
        raise ValueError("Incomplete Echo CA. Restore both ca.key and ca.pem from backup.")
    else:
        key = serialization.load_pem_private_key(secret.read_bytes(), password=None)
        root = x509.load_pem_x509_certificate(public.read_bytes())
        if (
            not isinstance(key, ec.EllipticCurvePrivateKey)
            or not isinstance(key.curve, ec.SECP256R1)
            or key.public_key() != root.public_key()
            or not root.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        ):
            raise ValueError("Invalid or mismatched Echo CA files.")
        root.verify_directly_issued_by(root)
    if not root.not_valid_before_utc <= now < root.not_valid_after_utc:
        raise ValueError("Echo CA outside its validity period. Check the clock and CA.")
    return root, key


def server_context(directory: Path, listen: str):
    root, signer = authority(directory)
    now = datetime.now(UTC)
    expires = min(now + timedelta(days=365), root.not_valid_after_utc)
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        certificate(SERVER_NAME, key, root, now, expires, ca=False)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(SERVER_NAME), x509.IPAddress(IPv4Address(listen))]
            ),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root.public_key()), critical=False
        )
        .sign(signer, hashes.SHA256())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    # The leaf and its key are disposable. A restart renews them without changing
    # the trust installed on the board. SSLContext requires a filesystem path.
    with TemporaryDirectory(dir=directory / "tls") as tmp:
        path = Path(tmp) / "server.pem"
        write_private(path, private_pem(key) + leaf.public_bytes(PEM).decode("ascii"))
        context.load_cert_chain(path)
    return context, {
        "ca_sha256": root.fingerprint(hashes.SHA256()).hex(),
        "expires": leaf.not_valid_after_utc.isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".local"))
    args = parser.parse_args()
    root, _ = authority(args.data_dir)
    print("Echo CA:", args.data_dir / "tls" / "ca.pem")
    print("SHA-256:", root.fingerprint(hashes.SHA256()).hex())
    print("Expires:", root.not_valid_after_utc.isoformat())


if __name__ == "__main__":
    main()
