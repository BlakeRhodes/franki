# Install the host

franki runs on a Linux computer that stays on while you use it. Run it as a regular user. Start with the browser, then add an Echo if you want a separate microphone and speaker.

## What you need

- **Host** — A local browser, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.12 or 3.13. The project selects Python 3.12 and uv can install it. Allow several GiB of disk space for packages and models, plus room for recordings. Initial downloads need internet access.
- **Browser voice** — A microphone and audio output on the host. The browser must support microphone access and Web Audio. You can use the browser without Home Assistant, an Echo or an external MCP server.
- **Chat and spoken answers** — An [OpenAI API key or Ollama server](providers.md). You can test recording and transcription before choosing a model.
- **Optional Echo** — The [original M5Stack ATOM Echo](https://docs.m5stack.com/en/atom/Atom_Voice) with ESP32-PICO-D4, a USB data cable, 2.4 GHz Wi-Fi, a reachable NTP time server and a way to reserve addresses and restrict incoming LAN traffic. The [firmware build](firmware.md) needs additional disk space and downloads.

## Get the project

If you already have franki, use the directory containing `pyproject.toml`, `uv.lock` and `firmware/`. For a fresh checkout with Git installed, run the following.

```sh
git clone https://github.com/BlakeRhodes/franki.git
cd franki
```

If uv is missing, follow the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/). On Debian or Ubuntu with `pipx` available from the distribution, one option is to run these commands and reopen your terminal.

```sh
sudo apt install pipx
pipx install uv
pipx ensurepath
```

## Install franki and optional speech models

From the project root, create the private data directory and [sync the locked environment](https://docs.astral.sh/uv/concepts/projects/sync/).

```sh
uv --version
uv python install 3.12
mkdir -p -m 700 .local
uv sync --locked
```

For chat alone, continue to the next section. For voice, download and verify the speech models before recording.

```sh
uv run --no-sync python -m franki.assets
```

Expect **Verified Whisper and Piper assets**. This checks Whisper small.en and Piper en_US-lessac-medium. The first recording and reply can still take time while the models load. See the firmware documentation to install PlatformIO when you need it.

## Start franki and sign in

```sh
uv run --no-sync franki
```

Leave the terminal open. A new installation listens on loopback for both services. A saved `.local/network.json` can enable LAN audio. A separate `.local/wireguard.json` can enable HTTPS for one phone. To force a local-only start, run this command **instead**.

```sh
uv run --no-sync franki --listen 127.0.0.1 --echo-ip 127.0.0.1
```

Open [franki on this computer](http://127.0.0.1:8766/). In another private terminal in the same directory, read the generated admin key.

```sh
cat .local/admin.key
```

Enter the key under **Sign in**. Keep the key private. The Echo uses a separate pairing key. Reloading the page or restarting the host requires another sign-in. A session expires after 30 minutes.

## Check permissions before your first request

1. Open **franki configuration → Memory & MCP tools**. **Enable computer tools** starts checked. Commands run with your Linux account’s permissions. To disable the shell, clear the checkbox and wait for the disabled status. The change saves immediately.
2. Open **Provider privacy**. All three boxes start checked. Choose the data you want to share and press **Save settings**. The provider still receives the message or transcript and character prompt when generating an answer. Results from [settings](settings.md), documentation and local utilities can also reach it.
3. Review **Storage and retention**. Zero days keeps a category indefinitely. [Storage and recovery](operations.md) explains what expires and how the separate memory archive works.

## Choose your next step

- **Browser** — [Choose a model](providers.md), then [try Chat or Talk](index.md). **Waiting for ATOM Echo** is normal on a browser-only installation.
- **Echo** — [Flash the firmware](firmware.md), then [pair and connect](network.md). Keep the audio service on loopback until the LAN restrictions are in place.

## Use a phone over WireGuard

Start with a working WireGuard tunnel. Reserve one peer address for the phone alone. The phone grants the same control of the host as a signed-in desktop browser. Read [Security and confirmations](security.md) before enabling access.

1. Allow TCP port 8766 on the WireGuard interface only, from the phone to the host’s tunnel address. For example, on a host with UFW already active, use `sudo ufw allow in on wg0 from 10.0.0.2 to 10.0.0.1 port 8766 proto tcp`. Substitute your own interface and addresses throughout. Do not open this port on the LAN or router.
2. In the private data directory, create `wireguard.json` with the following fields. The host and phone must use distinct private IPv4 addresses.

```json
{
  "interface": "wg0",
  "listen": "10.0.0.1",
  "peer": "10.0.0.2"
}
```

3. With the interface up, start or restart franki using `uv run --no-sync franki`. Check for **WireGuard browser** in the terminal. If the interface is missing or recreated, restart franki after reconnecting. The desktop URL stays the same. If the terminal reports **WireGuard browser disabled**, the local browser remains available. Check the interface name, addresses and certificate files before restarting.
4. Transfer only `.local/wireguard/phone-ca.crt` to the phone over a trusted connection such as USB. On Android, search Settings for **Install a certificate**, choose **CA certificate** and select the file. This adds a trusted root to the phone. franki discards the signing key after issuing the server certificate for this IP. Keep `server.pem` on the host.
5. Enable the tunnel, open `https://10.0.0.1:8766/` in a browser that trusts the certificate and sign in with the admin key. Stop if there is a certificate warning. The **Saved chats** sidebar starts hidden on narrow screens. Use the panel icon to open it. Tap **Talk** and grant microphone access for voice.

The certificate lasts one year. Before expiry or after a host IP change, stop franki, remove the old franki phone CA from the phone and move the private `wireguard/` directory to secure storage. Restart to issue a new pair and repeat the transfer. To disable access, remove `wireguard.json`, restart franki and remove the matching firewall rule and phone CA. The explicit local-only command above also suppresses the phone listener.

## Restart or change the data directory

Stop the foreground process with **Ctrl+C**. Start it again from the same directory with the same options. If a service manager already runs franki, use it to restart the service. A second instance cannot bind the same ports.

Use `uv run --no-sync franki --help` to see the options. With `--data-dir`, use the same private directory on every start and read `admin.key` there. The separate asset command above always targets `.local/` in the current working directory. See [custom storage and backups](operations.md).
