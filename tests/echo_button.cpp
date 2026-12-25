// Host-side tests for the same gesture tracking used by the ESP32 firmware.
#include <cassert>
#include "../firmware/atom-echo/src/CaptureButton.h"

int main() {
    CaptureButton button;
    assert(!button.recordingAllowed(true));

    // Release before ready still starts the microphone on a compatible receiver.
    button.begin(10);
    button.edge(false, 90);
    assert(button.tapped() && button.recordingAllowed(true));
    assert(!button.recordingAllowed(false));

    // A second press before or after ready must stop, even after its own release.
    button.edge(true, 180);
    assert(!button.recordingAllowed(true));
    button.edge(false, 250);
    assert(!button.recordingAllowed(true));

    // Ready before release starts an ordinary recording, then latches on a tap.
    button.begin(1000);
    assert(button.recordingAllowed(true) && button.recordingAllowed(false));
    assert(!button.tapped());
    button.edge(false, 1000 + CaptureButton::HOLD_MS - 1);
    assert(button.recordingAllowed(true) && button.tapped());
    button.edge(true, 2900);
    assert(!button.recordingAllowed(true));

    // Holding and releasing continues to send immediately.
    button.begin(3000);
    button.edge(false, 3000 + CaptureButton::HOLD_MS);
    assert(!button.recordingAllowed(true) && !button.recordingAllowed(false));
    assert(!button.tapped());

    // millis() wraps after about 49 days.
    button.begin(UINT32_MAX - 25);
    button.edge(false, 40);
    assert(button.recordingAllowed(true) && button.tapped());
    button.begin(UINT32_MAX - 25);
    button.edge(false, 950);
    assert(!button.recordingAllowed(true));
}
