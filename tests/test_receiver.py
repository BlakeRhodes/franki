import json
import wave
from types import SimpleNamespace

import pytest
from aiohttp import WSMessage, WSMsgType, web

from franki.receiver import MAX_BYTES, RATE, Receiver, Settings, network_addresses, wav_bytes


class Socket:
    def __init__(self, events):
        self.events = events
        self.sent = []
        self.closed = False

    async def prepare(self, request):
        pass

    def __aiter__(self):
        return self.iterate()

    async def iterate(self):
        for event in self.events:
            yield event

    async def send_json(self, body):
        self.sent.append(body)

    async def close(self, **kwargs):
        self.closed = True


def event(body):
    return WSMessage(WSMsgType.TEXT, json.dumps(body), "")


def connect(receiver, monkeypatch, events):
    socket = Socket(events)
    monkeypatch.setattr(web, "WebSocketResponse", lambda **kwargs: socket)
    request = SimpleNamespace(
        remote="127.0.0.1", headers={"Authorization": f"Bearer {receiver.settings.token}"}
    )
    return socket, request


async def test_capture_round_trip_preserves_pcm_and_metadata(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    pcm = bytes(3200)  # Silence; no generated speech or music.
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, pcm[:1024], ""),
            WSMessage(WSMsgType.BINARY, pcm[1024:], ""),
            event({"type": "end"}),
        ],
    )
    await receiver.audio(request)
    assert socket.sent[0] == {"type": "ready"}
    receipt = socket.sent[-1]
    assert receipt["type"] == "captured"
    assert receipt["seconds"] == 0.1
    path = tmp_path / "recordings" / receipt["recording"]
    with wave.open(str(path), "rb") as audio:
        assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (RATE, 1, 2)
        assert audio.readframes(audio.getnframes()) == pcm
    assert path.stat().st_mode & 0o777 == 0o600
    assert not receiver.connected
    assert receiver.connection is None


async def test_disconnect_discards_unfinished_recording(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    _, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, bytes(100), ""),
        ],
    )
    await receiver.audio(request)
    assert list(receiver.recordings.iterdir()) == []
    assert receiver.last_recording is None


@pytest.mark.parametrize("pcm", [b"", b"\x00", bytes(MAX_BYTES + 2)])
def test_reject_invalid_pcm(pcm):
    with pytest.raises(ValueError):
        wav_bytes(pcm)


async def test_reject_unauthorized_client_before_websocket(tmp_path):
    receiver = Receiver(tmp_path)
    with pytest.raises(web.HTTPUnauthorized):
        await receiver.audio(
            SimpleNamespace(remote="127.0.0.1", headers={"Authorization": "Bearer wrong"})
        )
    assert receiver.connection is None


async def test_reject_second_device(tmp_path):
    receiver = Receiver(tmp_path)
    receiver.connection = object()
    with pytest.raises(web.HTTPConflict):
        await receiver.audio(
            SimpleNamespace(
                remote="127.0.0.1", headers={"Authorization": f"Bearer {receiver.settings.token}"}
            )
        )


@pytest.mark.parametrize(
    "events",
    [
        [WSMessage(WSMsgType.BINARY, bytes(100), "")],
        [event({"type": "start", "sample_rate": RATE}), WSMessage(WSMsgType.BINARY, b"x", "")],
    ],
)
async def test_out_of_order_or_incomplete_samples_close_connection(tmp_path, monkeypatch, events):
    receiver = Receiver(tmp_path)
    socket, request = connect(receiver, monkeypatch, events)
    await receiver.audio(request)
    assert socket.closed
    assert list(receiver.recordings.iterdir()) == []


async def test_invalid_json_does_not_save_and_connection_can_recover(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            WSMessage(WSMsgType.TEXT, "{", ""),
            event([]),
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, bytes(100), ""),
            event({"type": "end"}),
        ],
    )
    await receiver.audio(request)
    assert [m["type"] for m in socket.sent] == ["error", "error", "ready", "captured"]


async def test_cancel_discards_audio(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, bytes(100), ""),
            event({"type": "cancel"}),
            event({"type": "end"}),
        ],
    )
    await receiver.audio(request)
    assert socket.sent[-1]["type"] == "error"
    assert list(receiver.recordings.iterdir()) == []


def test_pairing_key_is_persistent_private_and_rotatable(tmp_path):
    first = Settings(tmp_path)
    assert Settings(tmp_path).token == first.token
    first.save("a-new-pairing-key-with-enough-length")
    assert Settings(tmp_path).token == "a-new-pairing-key-with-enough-length"
    assert first.path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [first.path]


@pytest.mark.parametrize("token", [None, "short", "x" * 129, "x" * 24 + "\r\n", "é" * 32])
def test_bad_pairing_keys_do_not_replace_existing_key(tmp_path, token):
    settings = Settings(tmp_path)
    original = settings.token
    with pytest.raises(ValueError):
        settings.save(token)
    assert Settings(tmp_path).token == original


async def test_configuration_rejects_remote_browser_origin(tmp_path):
    receiver = Receiver(tmp_path)
    app = receiver.setup_app()
    request = SimpleNamespace(
        remote="127.0.0.1",
        host="127.0.0.1:8766",
        scheme="http",
        headers={"Origin": "http://unrelated.example"},
    )

    async def handler(request):
        pytest.fail("Cross-origin request reached the configuration handler")

    with pytest.raises(web.HTTPForbidden):
        await app.middlewares[0](request, handler)


async def test_configuration_rejects_dns_rebinding(tmp_path):
    app = Receiver(tmp_path).setup_app()
    request = SimpleNamespace(remote="127.0.0.1", host="unrelated.example:8766", headers={})

    async def handler(request):
        pytest.fail("Unrecognized Host reached the configuration handler")

    with pytest.raises(web.HTTPForbidden):
        await app.middlewares[0](request, handler)


def test_network_defaults_local_and_requires_an_explicit_pair(tmp_path):
    assert network_addresses(tmp_path) == ("127.0.0.1", "127.0.0.1")
    path = tmp_path / "network.json"
    path.write_text('{"listen":"192.168.1.3","echo_ip":"192.168.1.8"}')
    assert network_addresses(tmp_path) == ("192.168.1.3", "192.168.1.8")
    assert network_addresses(tmp_path, "10.0.0.1", "10.1.0.2") == ("10.0.0.1", "10.1.0.2")
    for pair in [
        ("0.0.0.0", "10.0.0.2"),
        ("10.0.0.1", None),
        ("10.0.0.1", "10.0.0.1"),
        ("::", "::1"),
        ("localhost", "10.0.0.2"),
        ("10.0.0.1", "8.8.8.8"),
    ]:
        with pytest.raises(ValueError):
            network_addresses(tmp_path, *pair)
    path.write_text('{"listen":"10.0.0.1"}')
    with pytest.raises(ValueError):
        network_addresses(tmp_path)


async def test_disallowed_peer_cannot_use_key_spoof_headers_or_exhaust_quota(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    receiver = Receiver(tmp_path, echo_ip="10.0.0.8")
    async with TestClient(TestServer(receiver.device_app())) as client:
        for _ in range(14):
            async with client.get(
                "/audio",
                headers={
                    "Authorization": f"Bearer {receiver.settings.token}",
                    "X-Forwarded-For": receiver.echo_ip,
                    "Forwarded": "for=10.0.0.8",
                },
            ) as response:
                assert response.status == 403
    assert not receiver.connections.events
    assert not receiver.connected


async def test_auth_and_reconnect_limits_recover(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    now = 100
    monkeypatch.setattr("franki.receiver.perf_counter", lambda: now)
    _, valid = connect(receiver, monkeypatch, [])
    for _ in range(5):
        with pytest.raises(web.HTTPUnauthorized):
            await receiver.audio(SimpleNamespace(remote=valid.remote, headers={}))
    with pytest.raises(web.HTTPTooManyRequests):
        await receiver.audio(valid)
    now += 60
    for _ in range(12):
        await receiver.audio(valid)
    with pytest.raises(web.HTTPTooManyRequests):
        await receiver.audio(valid)
    now += 60
    await receiver.audio(valid)


async def test_capture_limit_survives_reconnection_and_recovers(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    now = 100
    monkeypatch.setattr("franki.receiver.perf_counter", lambda: now)
    start = event({"type": "start", "sample_rate": RATE})
    socket, req = connect(receiver, monkeypatch, [start, event({"type": "cancel"})] * 12)
    await receiver.audio(req)
    assert len(socket.sent) == 12
    socket, req = connect(receiver, monkeypatch, [start])
    await receiver.audio(req)
    assert socket.sent[0]["type"] == "error"
    assert not list(receiver.recordings.iterdir())
    now += 60
    socket, req = connect(receiver, monkeypatch, [start])
    await receiver.audio(req)
    assert socket.sent == [{"type": "ready"}]
