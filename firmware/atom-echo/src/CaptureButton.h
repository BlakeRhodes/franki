#pragma once

#include <stdint.h>

// Track the first press even when the receiver's ready message is delayed.
class CaptureButton {
public:
    static constexpr uint32_t HOLD_MS = 800;

    void begin(uint32_t now) {
        pressedAt = now;
        mode = Mode::Held;
    }

    void edge(bool pressed, uint32_t now) {
        // Only the first release can latch the microphone. A second press ends it.
        if (pressed || mode != Mode::Held || now - pressedAt >= HOLD_MS) {
            mode = Mode::Stop;
        } else {
            mode = Mode::Tap;
        }
    }

    bool tapped() const { return mode == Mode::Tap; }

    bool recordingAllowed(bool tapSupported) const {
        return mode == Mode::Held || (tapSupported && tapped());
    }

private:
    enum class Mode { Held, Tap, Stop };
    Mode mode = Mode::Stop;
    uint32_t pressedAt = 0;
};
