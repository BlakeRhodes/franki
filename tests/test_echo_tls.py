import asyncio
import ssl
import wave
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes

from franki import echo_tls
from franki.receiver import Receiver


def test_identity_is_private_stable_and_renewable(tmp_path):
    root, _ = echo_tls.authority(tmp_path)
    for host in ("127.0.0.1", "192.168.1.10"):
        ctx, info = echo_tls.server_context(tmp_path, host)
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
        assert root == echo_tls.authority(tmp_path)[0]
        assert info["ca_sha256"] == root.fingerprint(hashes.SHA256()).hex()
        assert datetime.fromisoformat(info["expires"]) > datetime.now(UTC) + timedelta(days=360)
    folder = tmp_path / "tls"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert {p.name for p in folder.iterdir()} == {"ca.pem", "ca.key"}
    assert (folder / "ca.key").stat().st_mode & 0o777 == 0o600
    assert b"PRIVATE" not in (folder / "ca.pem").read_bytes()
    with pytest.raises(ValueError, match="validity"):
        echo_tls.load_authority(folder, root.not_valid_after_utc)
    (folder / "ca.key").chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        echo_tls.authority(tmp_path)
    (folder / "ca.key").unlink()
    with pytest.raises(ValueError, match="Incomplete"):
        echo_tls.authority(tmp_path)
    (folder / "ca.key").symlink_to(folder / "ca.pem")
    with pytest.raises(ValueError, match="owner-only"):
        echo_tls.authority(tmp_path)


def test_wrong_authority_is_rejected_without_overwriting_existing_files(tmp_path):
    echo_tls.authority(tmp_path)
    echo_tls.authority(tmp_path / "other")
    key = (tmp_path / "tls/ca.key").read_bytes()
    (tmp_path / "tls/ca.pem").write_bytes((tmp_path / "other/tls/ca.pem").read_bytes())
    with pytest.raises(ValueError, match="mismatched"):
        echo_tls.server_context(tmp_path, "127.0.0.1")
    assert (tmp_path / "tls/ca.key").read_bytes() == key


async def test_device_route_also_refuses_plaintext_when_mounted_without_tls(tmp_path):
    receiver = Receiver(tmp_path)
    async with TestClient(TestServer(receiver.device_app())) as client:
        headers = {"Authorization": "Bearer " + receiver.settings.token}
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
            await client.ws_connect("/audio", headers=headers)
        assert exc.value.status == 403
        assert not receiver.connections.events


async def test_wss_requires_trust_and_pairing_and_supports_duplex_audio(tmp_path):
    receiver = Receiver(tmp_path)
    tls, receiver.tls_info = echo_tls.server_context(tmp_path, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=tmp_path / "tls/ca.pem")
    legacy = ssl.create_default_context(cafile=tmp_path / "tls/ca.pem")
    legacy.maximum_version = ssl.TLSVersion.TLSv1_2
    echo_tls.authority(tmp_path / "other")
    wrong = ssl.create_default_context(cafile=tmp_path / "other/tls/ca.pem")
    server = TestServer(receiver.device_app())
    await server.start_server(ssl=tls)
    try:
        async with aiohttp.ClientSession() as client:
            url = server.make_url("/audio").with_scheme("wss")
            with pytest.raises((aiohttp.ClientConnectionError, asyncio.TimeoutError)):
                await asyncio.wait_for(client.ws_connect(url.with_scheme("ws")), 3)
            with pytest.raises(aiohttp.ClientConnectionError):
                await asyncio.wait_for(client.ws_connect(url, ssl=legacy), 3)
            for ctx, name in ((wrong, echo_tls.SERVER_NAME), (trusted, "wrong.invalid")):
                with pytest.raises(aiohttp.ClientConnectorCertificateError):
                    await client.ws_connect(url, ssl=ctx, server_hostname=name)
            assert not receiver.connections.events
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
                await client.ws_connect(url, ssl=trusted)
            assert exc.value.status == 401
            headers = {"Authorization": "Bearer " + receiver.settings.token}
            async with client.ws_connect(
                url, ssl=trusted, headers=headers, server_hostname=echo_tls.SERVER_NAME
            ) as ws:
                assert receiver.tls_version == "TLSv1.3"
                await ws.send_json({"type": "hello", "protocol": 2, "playback": True})
                await ws.send_json({"type": "start", "sample_rate": 16000})
                assert (await ws.receive_json())["type"] == "ready"
                await ws.send_bytes(bytes(1024))
                await ws.send_json({"type": "end"})
                event = await ws.receive_json()
                assert event["type"] == "captured"
                path = receiver.recordings / event["recording"]
                with wave.open(str(path)) as wav:
                    assert wav.readframes(512) == bytes(1024)
                speaker = receiver.speaker
                playback = asyncio.create_task(speaker.play(path, speaker.token, path))
                start = await ws.receive_json(timeout=4)
                assert start["type"] == "speaker_start"
                await ws.send_json({"type": "speaker_ready", "id": start["id"]})
                assert await ws.receive_bytes(timeout=4) == bytes(1024)
                await ws.send_json({"type": "speaker_ack", "id": start["id"], "bytes": 1024})
                assert (await ws.receive_json(timeout=4))["type"] == "speaker_end"
                await ws.send_json({"type": "speaker_finished", "id": start["id"], "bytes": 1024})
                await playback
            async with client.ws_connect(url, ssl=trusted, headers=headers):
                assert receiver.tls_version == "TLSv1.3"
    finally:
        await server.close()
    assert not receiver.connected and receiver.tls_version is None
