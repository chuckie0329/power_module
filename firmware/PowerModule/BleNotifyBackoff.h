#pragma once

#include "Config.h"

namespace pm {

// Only the low-priority notification path consults this clock. Clearing a
// pending state frame does not clear its cooldown; a complete frame does.
class BleNotifyBackoff {
public:
    bool blocked(uint32_t now) const { return delayMs_ && !due(now, deadline_); }
    void onMemoryPressure(uint32_t now) {
        delayMs_ = delayMs_ == 0 ? kInitialMs : delayMs_ < kMaxMs ? delayMs_ * 2 : kMaxMs;
        deadline_ = now + delayMs_;
    }
    void reset() { delayMs_ = 0; }

private:
    static constexpr uint32_t kInitialMs = 100;
    static constexpr uint32_t kMaxMs = 1600;
    uint32_t delayMs_ = 0;
    uint32_t deadline_ = 0;
};

}  // namespace pm
