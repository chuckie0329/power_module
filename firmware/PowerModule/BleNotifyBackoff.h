#pragma once

#include "Config.h"

namespace pm {

// Only the low-priority notification path consults this clock. Clearing a
// pending state frame does not clear its cooldown; a complete frame does.
class BleNotifyBackoff {
public:
    bool blocked(uint32_t now) const { return delayMs_ && !due(now, deadline_); }
    bool shouldDefer(uint32_t now, int freeBlocks) {
        if (blocked(now)) return true;
        if (freeBlocks >= kNotifyBlocks + kControlReserve) return false;
        onMemoryPressure(now);
        return true;
    }

    void onMemoryPressure(uint32_t now) {
        delayMs_ = delayMs_ == 0 ? kInitialMs : delayMs_ < kMaxMs ? delayMs_ * 2 : kMaxMs;
        deadline_ = now + delayMs_;
    }
    void reset() { delayMs_ = 0; }

private:
    // With 12 x 256-byte MSYS blocks, a full MTU-247 notification can use
    // two payload blocks and one ATT header. Leave room for a reply and RX.
    // This is a snapshot, so the sender must still handle ENOMEM.
    static constexpr int kNotifyBlocks = 3;
    static constexpr int kControlReserve = 4;
    static constexpr uint32_t kInitialMs = 100;
    static constexpr uint32_t kMaxMs = 1600;
    uint32_t delayMs_ = 0;
    uint32_t deadline_ = 0;
};

}  // namespace pm
