# Flash the original ATOM Echo

The Echo needs a firmware image built with the public certificate authority (CA) of the host it will connect to. An Echo already running this firmware for the same CA can go straight to [pairing](network.md). If your board uses plaintext or TLS 1.2, upgrade it over USB before switching to the TLS 1.3 receiver.

> **Uploading replaces the firmware on the selected USB device.** Confirm the board and serial port first. The target is the original ESP32-PICO-D4 ATOM Echo. EchoS3R and Atomic Echo Base need different firmware.

## Identify the port

Connect the Echo directly with a USB data cable. From the project root, use the same terminal for these steps so PlatformIO keeps its toolchain under `.local/`.

```sh
uv sync --locked --group firmware
export PLATFORMIO_CORE_DIR="$PWD/.local/platformio8"
uv run --no-sync pio device list
```

Compare the list with the board unplugged and plugged in if needed. Replace `/dev/ttyUSB0` below with the port that appeared. Close any program holding that port, including an open serial monitor.

If Linux denies access, check the group and permissions with `ls -l /dev/ttyUSB0`. Follow [PlatformIO’s Linux USB access instructions](https://docs.platformio.org/en/latest/core/installation/udev-rules.html), reconnect the board and start a new login session if group membership changed. Run the build as your normal user.

## Build and upload

On the host, print the CA fingerprint. This creates a private CA if needed. If you use a custom data directory, append the same `--data-dir` argument you use to start franki.

```sh
uv run --no-sync python -m franki.echo_tls
```

Match the printed SHA-256 fingerprint to **ATOM Echo setup** in the running host UI. The build embeds only the public certificate in the firmware. Use a trusted USB cable and a trusted build machine.

For a custom data directory, set the build environment variable to the absolute path of the public certificate, for example `export FRANKI_CA=/path/to/data/tls/ca.pem`. To build on a different machine, transfer **only ca.pem** over a trusted channel and verify the printed fingerprint. Never copy `ca.key` to the Echo or commit it.

The [PlatformIO board](https://docs.platformio.org/en/latest/boards/espressif32/m5stack-atom.html), platform and libraries are pinned in `firmware/atom-echo/platformio.ini`. The first build downloads them. Allow about 6 GiB for the toolchain and build files, plus temporary space for downloads. Check the CA fingerprint again in the build output before upload.

This project builds Arduino-ESP32 3.3.13 with ESP-IDF 5.5.6 using [pioarduino 55.03.313](https://github.com/pioarduino/platform-espressif32/releases/tag/55.03.313). Keep both frameworks enabled. The build uses `sdkconfig.defaults` to compile mbedTLS with TLS 1.3 and certificate time checks. An Arduino-only build with the precompiled libraries lacks these settings.

```sh
export ECHO_PORT=/dev/ttyUSB0
uv run --no-sync pio run --project-dir firmware/atom-echo
```

After a successful build, upload to the verified port.

```sh
uv run --no-sync pio run --project-dir firmware/atom-echo \
  --target upload --upload-port "$ECHO_PORT"
```

## Provision the pairing key over USB

For a new board or key rotation, start the [host](install.md) and wait for pending work and confirmations to finish. Close the serial monitor with **Ctrl+C**. Verify the port again. **This resets the selected device and replaces the pairing key on both the Echo and host.** Skip this step to keep a trusted existing key or use [manual pairing](network.md).

```sh
uv run --no-sync python scripts/pair-echo.py "$ECHO_PORT"
```

The utility requires admin key mode. With [OpenID Connect](install.md#sign-in-with-keycloak), sign in through the browser and use [manual pairing](network.md). In key mode the utility authenticates to the loopback admin API. It generates a fresh device key and writes it to the Echo during a 2.5-second boot window. After a USB acknowledgement it saves the same key on the host. It accepts `--data-dir` and `--setup-port` for custom installations. If interrupted, rerun it with the correct device attached. The admin key stays on the host.

Expect **New key saved on Echo and receiver**. Leave the pairing key blank in the Wi-Fi portal to keep this key. For a configured device with working Wi-Fi, verify the TLS status and test a spoken request.

## Get the setup password

For a new board or a Wi-Fi change, open the serial monitor.

```sh
uv run --no-sync pio device monitor --port "$ECHO_PORT" --baud 115200
```

1. If you missed the startup output, tap the side reset button with the monitor open.
2. Find **Setup Wi-Fi** in the serial output. The device generates and stores the password for **franki-Echo**. Keep the serial output private.
3. First boot opens the setup network. To reopen it on a configured device, hold the front button, press and release the side reset button, then release the front button once setup starts.

The portal times out after five minutes. Repeat the reset sequence if needed. Keep the monitor open during [Wi-Fi setup](network.md) to see the assigned IP. Exit with **Ctrl+C** before another upload or key rotation.

---

## Upgrade and rotate the pairing key

1. Back up the host data directory privately. Keep its CA and the last working firmware image together with the matching server version for recovery.
2. Install the current dependencies and build with the same host CA. Upload over USB. The original 4 MiB layout in `partitions.csv` keeps Wi-Fi and pairing settings in a separate partition. Avoid erasing flash.
3. If the previous receiver already supports TLS 1.3, leave it running for a test. Wait for clock sync, a green LED and **TLSv1.3** in **ATOM Echo setup**. Ask a short question and listen for the reply. If upgrading from plaintext, stop the old receiver before uploading. Start the new receiver [on loopback](install.md), rotate the key over USB and restore LAN access for this test.
4. Restart with the updated receiver and confirm **TLSv1.3** again. A TLS 1.2 board cannot connect to this version. If the upgrade fails, check [troubleshooting](troubleshooting.md) before changing the pairing key. For recovery, use a matched encrypted firmware and server backup.

Keep a trusted existing key unless it was exposed. Replace any key previously sent over plaintext.

## Echo button controls for tap to talk and hold to talk

**Tap to talk.** When the Echo is green, press and release the front button in less than 0.8 seconds. You can let go while the light is still blue. Wait for red, then speak. The microphone stays on while the light is red.

If you pause while talking, franki stops listening after about 2½ seconds of quiet. To stop recording and send early, tap again while the light is red. If franki detects no speech in the first six seconds, she ends the recording. Background voices can delay automatic stopping.

**Hold to talk.** For longer pauses, keep the button down while you speak. Hold for at least 0.8 seconds and release to send. Both modes send automatically at the limit under **franki configuration → Voice recording** (three minutes by default). If your Echo still stops at 29 seconds, build and upload the current firmware once. Later adjustments apply at the start of the next recording. Both modes work for [spoken confirmations](security.md). Only the words you say can approve an action.

The microphone starts after a button press and the receiver’s ready signal. The Linux host detects speech locally. Both the receiver and firmware must support tap to talk. With the Echo connected, check **ATOM Echo setup** for the available controls. If either side is older, use hold-to-talk until you upgrade.

## Interrupting a working sound

You can interrupt a wordless grumble with the front button. The same press starts a new recording, which can interrupt the current [foreground request](tools.md). Wait for spoken answers and confirmation prompts to finish before pressing the button. Devices without `working_sounds` support skip grumbles.

Check the feature under **franki configuration → Working sounds**. Choose **Preview on Echo**, tap the button during the sound and wait for red. Ask a short question and pause. Look for one new recording and its transcript in the debug log.

Next → [Pair and connect](network.md)
