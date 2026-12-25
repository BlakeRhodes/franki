# Install the host

Run these commands on the Linux computer that will stay on while you use Franki. Use your regular account. Start in the project directory containing `pyproject.toml`, `uv.lock` and `firmware/`.

## What you need

- The **original M5Stack ATOM Echo** with ESP32-PICO-D4, a USB data cable and a 2.4 GHz Wi-Fi network. The firmware targets this board only. See the [hardware specifications](https://docs.m5stack.com/en/atom/Atom_Voice).
- A local browser, access to your router’s address reservations and a way to restrict incoming traffic on the host.
- Internet access for the initial packages, firmware toolchain and speech models. Allow several GiB of disk space plus room for recordings and any local reply model. The Echo needs a reachable NTP time server for certificate checks. For offline use, choose a LAN time server during setup.
- Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/getting-started/installation/). The project selects Python 3.12. uv can install it for you.

You can run the receiver without Home Assistant, an external MCP server or a separate speech API. [Computer tools](tools.md) start enabled and run commands with your Linux account’s permissions. [OpenAI or Ollama](providers.md) supplies spoken answers.

## Install the software

If uv is missing, follow the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/). For example, on Debian or Ubuntu with `pipx` available from the distribution, run these commands and reopen your terminal.

```sh
sudo apt install pipx
pipx install uv
pipx ensurepath
```

Return to the project root. Create a private data directory before installing PlatformIO or downloading models.

```sh
uv --version
uv python install 3.12
mkdir -p -m 700 .local
uv sync --locked --group firmware
uv run --no-sync python -m franki.assets
```

The firmware group installs PlatformIO alongside the server. For a host that will never flash the Echo, use `uv sync --locked` instead. The last command downloads and verifies Whisper small.en and Piper en_US-lessac-medium. Expect **Verified Whisper and Piper assets**. The first use can still take time to load them.

## Start locally

```sh
uv run --no-sync franki
```

Leave this terminal open. A new installation listens on loopback for both services. The Echo cannot connect yet. An existing `.local/network.json` changes the audio address. To force a local-only start, use this command **instead**.

```sh
uv run --no-sync franki --listen 127.0.0.1 --echo-ip 127.0.0.1
```

Open [Franki on this computer](http://127.0.0.1:8766/). In another private terminal in the same directory, read the generated admin key.

```sh
cat .local/admin.key
```

Enter it under **Sign in**. Keep this tab open. A reload or restart ends the session, and it expires after 30 minutes. The admin key belongs only in the host sign-in form.

For browser voice, review the permissions below and [choose a model](providers.md). Then use [Talk](index.md) on the host. The Echo and firmware steps are optional for browser use.

## Check permissions before pairing

1. Open **Franki configuration → Long-term memory and MCP tools**. **Enable computer tools** starts checked. Clear it for a voice-only setup and wait for the disabled status. This switch saves immediately.
2. Review **Provider privacy**. All three boxes start checked. Choose the data you want to share and press **Save settings**. You can finish [provider setup](providers.md) now or after testing the microphone.
3. Review **Storage and retention**. Zero days keeps the files indefinitely. [Storage and recovery](operations.md) explains what expires.

Keep the audio service on loopback until you are ready to [restrict the network](network.md). Use **Ctrl+C** in the receiver terminal to stop it.

---

Next → [Flash the Echo](firmware.md)
