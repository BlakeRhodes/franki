import json
import ssl

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from franki.receiver import Receiver
from franki.wireguard import Phone


def test_wireguard_opt_in_and_interface_check(tmp_path):
    assert Phone.load(tmp_path) is None
    path = tmp_path / "wireguard.json"
    config = {"interface": "wg0", "listen": "10.0.0.1", "peer": "10.0.0.2"}
    path.write_text(json.dumps(config))
    assert Phone.load(tmp_path) == Phone(**config)
    for change in (
        {"listen": "0.0.0.0"},
        {"listen": "127.0.0.1"},
        {"peer": "10.0.0.1"},
        {"peer": "10.0.0.0/24"},
        {"interface": "../lo"},
        {"extra": True},
    ):
        path.write_text(json.dumps(config | change))
        with pytest.raises(ValueError):
            Phone.load(tmp_path)
    with pytest.raises(ValueError, match="not a WireGuard"):
        Phone("lo", "10.0.0.1", "10.0.0.2").bind(0)


def test_phone_identity_persists_without_ca_key(tmp_path):
    phone = Phone("wg0", "10.0.0.1", "10.0.0.2")
    phone.server_context(tmp_path)
    folder = tmp_path / "wireguard"
    assert {p.name for p in folder.iterdir()} == {"phone-ca.crt", "server.pem"}
    server = folder / "server.pem"
    assert server.stat().st_mode & 0o777 == 0o600
    saved = server.read_bytes()
    phone.server_context(tmp_path)
    assert saved == server.read_bytes()
    with pytest.raises(ValueError, match="does not match"):
        Phone("wg0", "10.0.0.3", phone.peer).server_context(tmp_path)
    server.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        phone.server_context(tmp_path)


async def test_phone_rejects_plaintext_and_wrong_peer(tmp_path):
    receiver = Receiver(tmp_path)
    phone = Phone("wg0", "127.0.0.1", "127.0.0.1")
    async with TestClient(TestServer(receiver.setup_app(phone=phone))) as client:
        assert (await client.get("/", headers={"Host": "127.0.0.1:8766"})).status == 403
    wrong = Phone("wg0", phone.listen, "10.0.0.2")
    server = TestServer(receiver.setup_app(phone=wrong), scheme="https")
    await server.start_server(ssl=wrong.server_context(tmp_path))
    context = ssl.create_default_context(cafile=tmp_path / "wireguard" / "phone-ca.crt")
    async with TestClient(server) as client:
        headers = {"Host": "127.0.0.1:8766", "X-Forwarded-For": wrong.peer}
        assert (await client.get("/", headers=headers, ssl=context)).status == 403


async def test_phone_tls_login_chat_and_voice(tmp_path):
    receiver = Receiver(tmp_path)
    phone = Phone("wg0", "127.0.0.1", "127.0.0.1")
    server = TestServer(receiver.setup_app(phone=phone), scheme="https")
    await server.start_server(ssl=phone.server_context(tmp_path))
    context = ssl.create_default_context(cafile=tmp_path / "wireguard" / "phone-ca.crt")
    host = "127.0.0.1:8766"
    headers = {"Host": host, "Origin": f"https://{host}"}
    async with TestClient(server, connector=aiohttp.TCPConnector(ssl=context)) as client:
        assert (await client.get("/", headers=headers)).status == 200
        for change in ({"Host": "localhost:8766"}, {"Origin": "http://" + host}):
            assert (await client.get("/", headers=headers | change)).status == 403
        assert (await client.get("/settings", headers=headers)).status == 401
        login = {"key": (tmp_path / "admin.key").read_text().strip()}
        session = await (await client.post("/login", headers=headers, json=login)).json()
        headers["X-franki-Session"] = session["session"]
        assert (await client.post("/talk-ticket", headers=headers, json={})).status == 403
        headers["X-franki-CSRF"] = session["csrf"]
        for path, protocol in (("/chat", "franki-chat"), ("/talk", "franki-voice")):
            response = await client.post(path + "-ticket", headers=headers, json={})
            ticket = (await response.json())["ticket"]
            async with client.ws_connect(
                path, headers={"Host": host}, origin=headers["Origin"], protocols=[protocol, ticket]
            ) as socket:
                assert socket.protocol == protocol
        async with TestClient(TestServer(receiver.setup_app())) as local:
            assert (
                await local.get("/settings", headers={"X-franki-Session": session["session"]})
            ).status == 401
