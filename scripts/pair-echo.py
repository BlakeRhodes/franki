"""Rotate the device key over a trusted USB cable and the local franki API."""

import argparse
import secrets
import time
from pathlib import Path

import httpx
import serial


def wait_for(port, marker):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        # The boot log includes the setup Wi-Fi password. Never echo it.
        if port.readline().strip() == marker:
            return
    raise SystemExit("Missing Echo USB acknowledgement. Check the firmware and retry pairing.")


def provision(device, token):
    with serial.Serial(device, 115200, timeout=0.25, write_timeout=2, exclusive=True) as port:
        port.dtr = False
        port.rts = True
        time.sleep(0.2)
        port.reset_input_buffer()
        port.rts = False
        wait_for(port, b"franki USB pairing ready")
        port.write(b"PAIR " + token.encode("ascii") + b"\n")
        port.flush()
        wait_for(port, b"franki USB pairing saved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device", type=Path, help="Verified Echo USB serial device")
    parser.add_argument("--data-dir", type=Path, default=Path(".local"))
    parser.add_argument("--setup-port", type=int, default=8766)
    args = parser.parse_args()
    if not args.device.is_char_device() or not args.device.resolve().name.startswith(
        ("ttyUSB", "ttyACM")
    ):
        parser.error("Supply a local USB serial port.")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.setup_port}", trust_env=False, follow_redirects=False
    ) as host:
        if host.get("/auth").raise_for_status().json()["method"] != "admin_key":
            raise SystemExit(
                "USB pairing requires admin key mode. Sign in to franki and use manual pairing "
                "under ATOM Echo setup."
            )
        key = (args.data_dir / "admin.key").read_text().strip()
        login = host.post("/login", json={"key": key}).raise_for_status().json()
        host.headers.update({"X-franki-Session": login["session"], "X-franki-CSRF": login["csrf"]})
        try:
            status = host.get("/security").raise_for_status().json()
            if not status.get("echo_tls"):
                raise SystemExit("Start the TLS receiver before provisioning.")
            if (
                any(status["queues"].values())
                or host.get("/settings").raise_for_status().json()["confirmation"]
            ):
                raise SystemExit("Wait for pending work to finish before pairing.")
            token = secrets.token_hex(32)
            provision(str(args.device), token)
            host.post("/settings", json={"device_token": token}).raise_for_status()
            print("New key saved on Echo and receiver. Check the TLS status in franki.")
        finally:
            host.post("/logout", json={})


if __name__ == "__main__":
    main()
