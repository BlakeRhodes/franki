#pragma once

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WebSocketsClient.h>
#include <time.h>
#include "franki_ca.h"

#if !defined(MBEDTLS_SSL_PROTO_TLS1_3) || !defined(MBEDTLS_HAVE_TIME_DATE)
#error "Build with the Franki ESP-IDF configuration for TLS 1.3 and X.509 time checks"
#endif

// The HTTP upgrade carries the pairing key. Require a verified 1.3 session
// before allowing the WebSocket library to send that header.
class EchoTLS final : public WiFiClientSecure {
public:
    bool verified() {
        const auto *session = &sslclient->ssl_ctx;
        return mbedtls_ssl_get_version_number(session) == MBEDTLS_SSL_VERSION_TLS1_3 &&
               mbedtls_ssl_get_verify_result(session) == 0 && getPeerCertificate() != nullptr;
    }
};

class SecureEcho final : public WebSocketsClient {
public:
    void start(const char *host, uint16_t port) {
        beginSslWithCA(host, port, "/audio", FRANKI_CA, "");
    }

    // Use the library's framing and heartbeat logic but own the connect step:
    // its stock loop sends the upgrade immediately after the TLS handshake.
    void loop() {
        if (clientIsConnected(&_client)) {
            handleClientData();
            if (_client.status == WSC_CONNECTED) {
                handleHBPing();
                handleHBTimeout(&_client);
            }
            return;
        }
        if (!_port || WiFi.status() != WL_CONNECTED ||
            millis() - _lastConnectionFail < _reconnectInterval) return;
        _lastConnectionFail = millis();
        const time_t now = time(nullptr);
        if (now < CA_START || now >= CA_END) {
            Serial.println("Waiting for clock sync. Check NTP and the Echo CA lifetime.");
            return;
        }
        IPAddress address;
        if (!WiFi.hostByName(_host.c_str(), address)) {
            Serial.println("Could not resolve Franki host.");
            return;
        }
        // Bind the TLS identity to this installation, independently of the LAN IP.
        EchoTLS *tls = new EchoTLS();
        _client.ssl = tls;
        _client.tcp = tls;
        tls->setConnectionTimeout(5000);
        tls->setHandshakeTimeout(10);
        if (!tls->connect(address, _port, "franki.home.arpa", FRANKI_CA, nullptr, nullptr) ||
            !tls->verified()) {
            Serial.println("TLS 1.3 failed. Check receiver, CA, certificate dates and clock.");
            clientDisconnect(&_client);
            return;
        }
        connectedCb();
        _lastConnectionFail = 0;
    }
};
