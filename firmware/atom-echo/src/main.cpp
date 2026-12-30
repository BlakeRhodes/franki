// Original ATOM Echo (ESP32-PICO-D4), not EchoS3R or an Atomic Echo Base.
// Tap to speak until quiet, or hold the front button for manual release.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <Adafruit_NeoPixel.h>
#include <Preferences.h>
#include "CaptureButton.h"
#include "SecureEcho.h"
#include <WiFi.h>
#include <WiFiManager.h>
#include <driver/i2s_pdm.h>
#include <driver/i2s_std.h>

constexpr int BUTTON_PIN = 39;
constexpr uint32_t SAMPLE_RATE = 16000;
constexpr uint32_t LEGACY_RECORD_SECONDS = 29;  // Older hosts reject audio beyond 30 s.
constexpr uint32_t MAX_RECORD_SECONDS = 600;
uint32_t recordSeconds = LEGACY_RECORD_SECONDS;
uint32_t bytesRemaining = 0;
Adafruit_NeoPixel led(1, 27, NEO_GRB + NEO_KHZ800);
Preferences prefs;
SecureEcho socketClient;
enum class State { Offline, Idle, Waiting, Recording, Saving, Playing };
State state = State::Offline;
i2s_chan_handle_t mic = nullptr;
i2s_chan_handle_t speaker = nullptr;
String speechId;
bool workingSound = false;
uint32_t speechBytes = 0;
uint32_t expectedSpeechBytes = 0;
uint32_t lastSpeakerPacket = 0;
CaptureButton captureButton;
bool tapSupported = false;
bool sentAudio = false;
bool lastButton = false;
uint32_t stateSince = 0;
uint32_t lastEdge = 0;

void setState(State next) {
    state = next;
    stateSince = millis();
    switch (state) {
        case State::Offline: led.setPixelColor(0, led.Color(25, 12, 0)); break;
        case State::Idle: led.setPixelColor(0, led.Color(0, 20, 0)); break;
        case State::Recording: led.setPixelColor(0, led.Color(35, 0, 0)); break;
        case State::Playing: led.setPixelColor(0, led.Color(0, 20, 20)); break;
        default: led.setPixelColor(0, led.Color(0, 0, 25)); break;
    }
    led.show();
}

// I2S0 is shared between the PDM microphone and the stereo amplifier.
void releaseChannel(i2s_chan_handle_t &channel) {
    if (!channel) return;
    i2s_channel_disable(channel);
    i2s_del_channel(channel);
    channel = nullptr;
}

void stopMic() {
    releaseChannel(mic);
}

i2s_chan_config_t channelConfig() {
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channel.dma_desc_num = 6;
    channel.dma_frame_num = 256;
    return channel;
}

bool startMic() {
    auto channel = channelConfig();
    if (i2s_new_channel(&channel, nullptr, &mic) != ESP_OK) return false;
    i2s_pdm_rx_config_t config = {};
    config.clk_cfg = I2S_PDM_RX_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
    config.slot_cfg = I2S_PDM_RX_SLOT_PCM_FMT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
    config.slot_cfg.slot_mask = I2S_PDM_SLOT_RIGHT;
    config.gpio_cfg.clk = GPIO_NUM_33;
    config.gpio_cfg.din = GPIO_NUM_23;
    if (i2s_channel_init_pdm_rx_mode(mic, &config) != ESP_OK ||
        i2s_channel_enable(mic) != ESP_OK) {
        stopMic();
        return false;
    }
    return true;
}

bool stopSpeaker(bool drain = false) {
    bool ok = true;
    if (speaker && drain) {
        // Flush the last speech samples through the six DMA buffers.
        static const uint8_t silence[1024] = {};
        for (int i = 0; i < 7; ++i) {
            if (workingSound && digitalRead(BUTTON_PIN) == LOW) break;
            size_t written = 0;
            if (i2s_channel_write(speaker, silence, sizeof(silence), &written, 1000) != ESP_OK ||
                written != sizeof(silence)) {
                ok = false;
                break;
            }
        }
    }
    releaseChannel(speaker);
    return ok;
}

bool startSpeaker(uint32_t rate) {
    stopMic();
    stopSpeaker();
    auto channel = channelConfig();
    channel.auto_clear_after_cb = true;
    if (i2s_new_channel(&channel, &speaker, nullptr) != ESP_OK) return false;
    i2s_std_config_t config = {};
    config.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(rate);
    // Duplicate each sample across both slots. The amplifier takes the right one.
    config.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
    config.gpio_cfg.mclk = I2S_GPIO_UNUSED;
    config.gpio_cfg.bclk = GPIO_NUM_19;
    config.gpio_cfg.ws = GPIO_NUM_33;
    config.gpio_cfg.dout = GPIO_NUM_22;
    config.gpio_cfg.din = I2S_GPIO_UNUSED;
    if (i2s_channel_init_std_mode(speaker, &config) != ESP_OK ||
        i2s_channel_enable(speaker) != ESP_OK) {
        stopSpeaker();
        return false;
    }
    return true;
}

void speakerEvent(const char *kind, const String &identifier, uint32_t count) {
    JsonDocument event;
    event["type"] = kind;
    event["id"] = identifier;
    event["bytes"] = count;
    String message;
    serializeJson(event, message);
    socketClient.sendTXT(message);
}

void failSpeaker(const char *message) {
    Serial.println(message);
    speakerEvent("speaker_error", speechId, speechBytes);
    stopSpeaker();
    speechId = "";
    setState(State::Idle);
}

void finishRecording() {
    stopMic();
    // A double tap during the handshake can end before the first DMA frame.
    const char *event = sentAudio ? "{\"type\":\"end\"}" : "{\"type\":\"cancel\"}";
    if (socketClient.sendTXT(event)) {
        setState(sentAudio ? State::Saving : State::Idle);
    } else {
        socketClient.disconnect();
        setState(State::Offline);
    }
}

void listenUntilQuiet() {
    if (!socketClient.sendTXT("{\"type\":\"tap\"}")) {
        stopMic();
        socketClient.disconnect();
        setState(State::Offline);
    }
}

void onSocket(WStype_t type, uint8_t *payload, size_t length) {
    if (type == WStype_CONNECTED) {
        Serial.println("Connected to franki over verified WSS (TLS 1.3).");
        setState(State::Idle);
        socketClient.sendTXT("{\"type\":\"hello\",\"protocol\":2,\"playback\":true,"
                             "\"working_sounds\":true,\"tap_to_talk\":true}");
    } else if (type == WStype_DISCONNECTED) {
        Serial.println("franki disconnected; retrying. Check server address, port, pairing key, and firewall.");
        stopMic();
        stopSpeaker();
        speechId = "";
        setState(State::Offline);
    } else if (type == WStype_BIN && state == State::Playing) {
        if (length == 0 || length % 2 || length > 1024 || length > expectedSpeechBytes - speechBytes) {
            failSpeaker("Invalid speech audio frame.");
            return;
        }
        int16_t stereo[1024];
        for (size_t i = 0; i < length / 2; ++i) {
            int16_t sample = static_cast<int16_t>(
                static_cast<uint16_t>(payload[2 * i]) |
                (static_cast<uint16_t>(payload[2 * i + 1]) << 8));
            stereo[2 * i] = sample;
            stereo[2 * i + 1] = sample;
        }
        size_t written = 0;
        if (i2s_channel_write(speaker, stereo, length * 2, &written, workingSound ? 50 : 1000) != ESP_OK || written != length * 2) {
            failSpeaker("Speaker write failed.");
            return;
        }
        speechBytes += length;
        lastSpeakerPacket = millis();
        speakerEvent("speaker_ack", speechId, speechBytes);
    } else if (type == WStype_TEXT) {
        JsonDocument event;
        if (deserializeJson(event, payload, length)) return;
        String kind = event["type"] | "";
        if (kind == "speaker_start") {
            String identifier = event["id"] | "";
            uint32_t rate = event["sample_rate"] | 0;
            uint32_t bytes = event["bytes"] | 0;
            if (state != State::Idle || identifier.length() != 32 || rate < 8000 || rate > 48000 || bytes == 0 || bytes % 2) {
                speakerEvent("speaker_error", identifier, 0);
                return;
            }
            speechId = identifier;
            workingSound = event["working"] | false;
            speechBytes = 0;
            expectedSpeechBytes = bytes;
            if (!startSpeaker(rate)) {
                failSpeaker("Could not initialize the Echo speaker.");
                return;
            }
            lastSpeakerPacket = millis();
            setState(State::Playing);
            speakerEvent("speaker_ready", speechId, 0);
        } else if (kind == "speaker_end" && state == State::Playing && event["id"].as<String>() == speechId) {
            if (speechBytes != expectedSpeechBytes) {
                failSpeaker("Speech stream ended before all audio arrived.");
                return;
            }
            if (!stopSpeaker(true)) {
                failSpeaker("Speaker did not finish playback.");
                return;
            }
            speakerEvent(workingSound && digitalRead(BUTTON_PIN) == LOW
                             ? "speaker_interrupted" : "speaker_finished", speechId, speechBytes);
            speechId = "";
            setState(State::Idle);
        } else if (kind == "speaker_cancel" && state == State::Playing && event["id"].as<String>() == speechId) {
            stopSpeaker();
            speechId = "";
            setState(State::Idle);
        } else if (kind == "ready" && state == State::Waiting) {
            sentAudio = false;
            tapSupported = event["tap_to_talk"] | false;
            recordSeconds = event["max_seconds"] | LEGACY_RECORD_SECONDS;
            if (!recordSeconds || recordSeconds > MAX_RECORD_SECONDS) recordSeconds = LEGACY_RECORD_SECONDS;
            bytesRemaining = recordSeconds * SAMPLE_RATE * sizeof(int16_t);
            if (captureButton.recordingAllowed(tapSupported) && startMic()) {
                setState(State::Recording);
                if (captureButton.tapped()) listenUntilQuiet();
            } else {
                finishRecording();
            }
        } else if (kind == "finish" && state == State::Recording && captureButton.tapped()) {
            // A manual stop or the hard deadline may already have ended the stream.
            finishRecording();
        } else if (kind == "captured" && state == State::Saving) {
            Serial.println("Recording received by the host.");
            setState(State::Idle);
        } else if (kind == "error") {
            stopMic();
            stopSpeaker();
            Serial.println("Receiver rejected the recording.");
            setState(State::Idle);
        }
    }
}

// Optional physical provisioning at boot. Never send a key back over serial.
// Only a full 32-byte hex token is accepted, with no command interpreter.
void usbPair(String &token) {
    Serial.println("franki USB pairing ready");
    const uint32_t start = millis();
    char line[70];
    size_t n = 0;
    while (millis() - start < 2500) {
        if (!Serial.available()) {
            delay(5);
            continue;
        }
        const int c = Serial.read();
        if (c == '\n') {
            if (n != 69 || memcmp(line, "PAIR ", 5) != 0) return;
            for (size_t i = 5; i < n; ++i) {
                if (!isxdigit(static_cast<unsigned char>(line[i]))) return;
            }
            line[n] = 0;
            if (prefs.putString("token", line + 5) == 64) {
                token = line + 5;
                Serial.println("franki USB pairing saved");
            }
            return;
        }
        if (n >= sizeof(line) - 1 || c < 0) return;
        line[n++] = char(c);
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(BUTTON_PIN, INPUT);  // GPIO39 has no internal pull-up; board supplies it.
    led.begin();
    setState(State::Offline);
    prefs.begin("franki", false);
    String host = prefs.getString("host", "");
    String port = prefs.getString("port", "8765");
    // Leave the key field empty in HTML; preserve the saved key unless replaced.
    String token = prefs.getString("token", "");
    usbPair(token);
    static String ntp = prefs.getString("ntp", "pool.ntp.org");
    WiFiManager wifi;
    WiFiManagerParameter server("host", "Host LAN IP or hostname", host.c_str(), 100);
    WiFiManagerParameter serverPort("port", "Receiver port", port.c_str(), 5);
    WiFiManagerParameter key("token", "Pairing key (blank keeps existing)", "", 128,
                            "type=\"password\"");
    WiFiManagerParameter clockServer("ntp", "NTP server for certificate checks", ntp.c_str(), 100);
    wifi.addParameter(&clockServer);
    wifi.addParameter(&server);
    wifi.addParameter(&serverPort);
    wifi.addParameter(&key);
    wifi.setDebugOutput(false);
    wifi.setSaveConfigCallback([&]() {
        host = server.getValue();
        port = serverPort.getValue();
        if (strlen(key.getValue()) > 0) token = key.getValue();
        if (strlen(clockServer.getValue()) > 0) ntp = clockServer.getValue();
        prefs.putString("ntp", ntp);
        prefs.putString("host", host);
        prefs.putString("port", port);
        prefs.putString("token", token);
    });
    String portalPassword = prefs.getString("portal", "");
    if (portalPassword.length() == 0) {
        char value[17];
        snprintf(value, sizeof(value), "%08lx%08lx",
                 static_cast<unsigned long>(esp_random()), static_cast<unsigned long>(esp_random()));
        portalPassword = value;
        prefs.putString("portal", portalPassword);
    }
    bool forceSetup = digitalRead(BUTTON_PIN) == LOW || host.length() == 0 || token.length() == 0;
    Serial.printf("Setup Wi-Fi: franki-Echo; password: %s\n", portalPassword.c_str());
    wifi.setConfigPortalTimeout(300);
    bool connected = forceSetup
        ? wifi.startConfigPortal("franki-Echo", portalPassword.c_str())
        : wifi.autoConnect("franki-Echo", portalPassword.c_str());
    if (!connected || host.length() == 0 || token.length() < 24 || token.length() > 128) {
        Serial.println("Setup incomplete. Hold the button while restarting to configure.");
        delay(3000);
        ESP.restart();
    }
    for (size_t i = 0; i < token.length(); i++) {
        if (token[i] <= ' ' || token[i] > '~') {
            Serial.println("Pairing key must be printable ASCII without spaces.");
            delay(3000);
            ESP.restart();
        }
    }
    int portNumber = port.toInt();
    if (portNumber < 1 || portNumber > 65535) {
        Serial.println("Invalid port. Restart holding the button to reconfigure.");
        while (true) delay(1000);
    }
    WiFi.setSleep(false);
    Serial.printf("Wi-Fi connected. Echo IP: %s\n", WiFi.localIP().toString().c_str());
    Serial.printf("Connecting to franki at %s:%d/audio\n", host.c_str(), portNumber);
    configTime(0, 0, ntp.c_str());
    socketClient.start(host.c_str(), portNumber);
    // Let the library delimit the Authorization header. A trailing CRLF in
    // setExtraHeaders terminates the HTTP headers before the handshake is done.
    String authorization = "Bearer " + token;
    socketClient.setAuthorization(authorization.c_str());
    socketClient.onEvent(onSocket);
    socketClient.setReconnectInterval(5500);
    socketClient.enableHeartbeat(15000, 3000, 2);
    lastButton = digitalRead(BUTTON_PIN) == LOW;
}

void loop() {
    socketClient.loop();
    bool pressed = digitalRead(BUTTON_PIN) == LOW;
    if (pressed != lastButton && millis() - lastEdge >= 30) {
        lastEdge = millis();
        lastButton = pressed;
        if (pressed && state == State::Playing && workingSound) {
            // Yield I2S immediately. The normal start below uses this same edge.
            stopSpeaker(false);
            speakerEvent("speaker_interrupted", speechId, speechBytes);
            speechId = "";
            setState(State::Idle);
        }
        if (pressed && state == State::Idle) {
            if (socketClient.sendTXT("{\"type\":\"start\",\"sample_rate\":16000}")) {
                captureButton.begin(lastEdge);
                setState(State::Waiting);
            }
        } else if (state == State::Waiting || state == State::Recording) {
            captureButton.edge(pressed, lastEdge);
            if (state == State::Recording) {
                if (!captureButton.recordingAllowed(tapSupported)) finishRecording();
                else if (captureButton.tapped()) listenUntilQuiet();
            }
        }
    }
    if (state == State::Recording) {
        uint8_t samples[1024];
        size_t count = 0;
        esp_err_t error = i2s_channel_read(mic, samples, sizeof(samples), &count, 60);
        // The last DMA block can straddle the receiver's sample limit.
        if (count > bytesRemaining) count = bytesRemaining;
        if (error != ESP_OK || (count > 0 && !socketClient.sendBIN(samples, count))) {
            stopMic();
            socketClient.disconnect();
            setState(State::Offline);
        } else {
            sentAudio |= count > 0;
            bytesRemaining -= count;
            if (!bytesRemaining || millis() - stateSince >= recordSeconds * 1000) finishRecording();
        }
    } else if ((state == State::Waiting || state == State::Saving) && millis() - stateSince > 10000) {
        // Do not resend a possibly completed recording after an ambiguous timeout.
        stopMic();
        socketClient.disconnect();
        setState(State::Offline);
    } else if (state == State::Playing && millis() - lastSpeakerPacket > 10000) {
        failSpeaker("Speech stream timed out.");
    }
    delay(1);
}
