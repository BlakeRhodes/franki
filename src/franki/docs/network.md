# Pair and connect

To pair your Echo, provision the pairing key over USB or enter it manually. Join **Franki-Echo** and open [the setup portal](http://192.168.4.1/) to configure Wi-Fi and the host address. Reserve both addresses, restrict incoming traffic and then enable LAN audio on the host.

You need the [locally running receiver](install.md), the [Echo serial monitor](firmware.md) and access to your router. Keep the receiver on loopback while finding the Echo’s address. You can finish device setup even if the first connection fails.

> **Use a trusted or isolated LAN.** The receiver requires encrypted WebSockets. Keep the source IP and firewall restrictions too. Never forward either port to the internet. Read the [security guide](security.md) before continuing.

## 1. Find the host address and pairing key

On the host, run `ip -br -4 address`. Identify the interface connected to your LAN. Reserve its IPv4 address in the router using that interface’s MAC address. In this guide the server is `192.168.1.10` on `enp4s0`. Substitute your own values throughout.

If you already provisioned the key over USB, leave the portal’s key field blank. Otherwise, close the serial monitor before [USB pairing](firmware.md), then reopen it to read the setup password. For manual setup instead, open **ATOM Echo setup → Show key** on the signed-in host. A fresh installation already has a random device key. Keep it private.

## 2. Join the setup network

1. On a phone or laptop, join **Franki-Echo** with the password printed over USB. Stay connected even if the device reports no internet. Using a second device keeps the host on its usual network.
2. Open [the setup portal](http://192.168.4.1/) while connected to **Franki-Echo**. Choose **Configure WiFi**.
3. Select the trusted 2.4 GHz Wi-Fi network. Enter its password and the following values.

| Portal field | What to enter |
| --- | --- |
| Host LAN IP or hostname | The reserved host address, such as `192.168.1.10`, without a URL scheme or path |
| Receiver port | `8765` by default |
| Pairing key | Leave blank after USB pairing. For manual pairing enter the device key from the host. |
| NTP server for certificate checks | A reachable time server. The default is `pool.ntp.org`. On an isolated network use a trusted local NTP server. Allow outbound UDP 123 to it and DNS if using hostnames. |

Save, then return the setup device to your normal network. Read **Wi-Fi connected. Echo IP** in the USB monitor or identify the new client in the router. Reserve that address for the Echo’s Wi-Fi MAC. Here it is `192.168.1.20`. If you assign another address, reset the Echo and verify the new lease. Amber is expected while the host is still local-only.

## 3. Restrict incoming connections

Allow only the reserved Echo address to reach the host’s TCP audio port. Block other sources. Keep the admin and documentation port **8766** off the LAN. The desktop browser uses loopback. An optional [WireGuard listener](install.md) serves one phone on the tunnel. If using a separate IoT network, allow the required route and preserve the Echo’s source address.

For an **already active UFW firewall**, first run `sudo ufw status numbered`. The following example assumes one receiving interface and no existing matching rules. Replace the interface and addresses, then apply it once. For other firewalls use the same source, destination and port restrictions.

```sh
sudo ufw prepend deny in proto tcp to 192.168.1.10 port 8765
sudo ufw prepend allow in on enp4s0 proto tcp from 192.168.1.20 to 192.168.1.10 port 8765
sudo ufw status numbered
```

Each prepend places a rule first. Verify the specific Echo allow appears **above** the deny, and both precede broader allows. If more than one interface receives legitimate Echo traffic, add a matching source-specific allow for each before the deny. Review [UFW rule ordering](https://manpages.ubuntu.com/manpages/noble/man8/ufw.8.html) and [Ubuntu’s firewall guide](https://ubuntu.com/server/docs/how-to/security/firewalls/) before changing an existing policy. An inactive firewall does not enforce these rules.

## 4. Bind the receiver

Stop the foreground receiver with **Ctrl+C**. If you use `--data-dir`, substitute that directory for `.local` below and keep the same option when restarting. In the project root, create or edit `.local/network.json` with exactly these two fields and your reserved private IPv4 addresses.

```json
{
  "listen": "192.168.1.10",
  "echo_ip": "192.168.1.20"
}
```

```sh
chmod 600 .local/network.json
uv run --no-sync franki
```

Check the terminal’s **Audio receiver** and **allowed Echo** addresses. After clock synchronization the Echo connects to `wss://HOST:8765/audio`. Sign in again at [Franki](http://127.0.0.1:8766/). Check for **TLSv1.3** under **ATOM Echo setup**. If the board has made many connection attempts, allow a minute for the rate limit to clear.

Without this file both addresses default to loopback. A complete pair of `--listen` and `--echo-ip` overrides the file. Franki rejects incomplete pairs, wildcard and public addresses. LAN addresses must be different. Use `--port` for Echo audio and `--setup-port` for both the local browser and optional WireGuard browser. Update the device and firewall to match any audio port change.

## 5. Make a test recording

Wait for **ATOM Echo connected** and a green LED. Tap and release the front button. Wait for red, say “What is two plus two?” and pause for about 2½ seconds. Tap again to send sooner. You can also [hold to talk](firmware.md) and release to send. The Echo sends at the configured recording limit (three minutes by default with current firmware). In **Debug log**, look for `franki.receiver` and a completed `franki.stt` transcript with the same bracketed ID.

With no model configured, `not_configured` is expected. If the log is empty or the LED stays amber, see [troubleshooting](troubleshooting.md).

## What the Echo light colors mean

| LED | State |
| --- | --- |
| Amber | Connecting or offline |
| Green | Ready |
| Blue | Waiting for the server to start or acknowledge a recording |
| Red | Recording. Speak now. After a quick tap, pause or tap again to send. If holding the button, release it to send. |
| Cyan | Playing a reply, prompt, announcement or working sound with the microphone off. You can interrupt a wordless grumble. Wait for spoken audio to finish. |

---

Next → [Configure spoken answers](providers.md)
