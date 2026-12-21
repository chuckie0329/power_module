#pragma once

#include "Config.h"

namespace pm {

// NimBLE can deliver a subscription before it reports CONNECT. Keep only
// this peer's live callbacks, never a previous connection's persisted bits.
class BleSubscriptions {
public:
    static constexpr uint8_t kResponse = 1;
    static constexpr uint8_t kState = 2;

    void select(uint16_t handle) {
        if (handle_ != handle) {
            handle_ = handle;
            current_ = ever_ = 0;
        }
    }
    void update(uint16_t handle, uint8_t bit, bool enabled) {
        select(handle);
        if (enabled) current_ |= bit;
        else current_ &= ~bit;
        ever_ |= current_;
    }
    void disconnected(uint16_t handle) {
        if (handle_ == handle) *this = {};
    }
    uint8_t current() const { return current_; }
    uint8_t ever() const { return ever_; }

private:
    uint16_t handle_ = UINT16_MAX;
    uint8_t current_ = 0;
    uint8_t ever_ = 0;
};

inline uint16_t effectiveMtu(uint16_t mtu) {
    return mtu < 23 ? 23 : mtu;
}

// Give command clients the first exchange. Passive monitors that only
// subscribe to STATE can still receive the default stream after a grace period.
constexpr uint32_t kStateOnlyGraceMs = 3000;
inline bool canStreamBle(bool confirmed, bool sawWrite, uint32_t now, uint32_t stateOnlyAt) {
    return confirmed || (!sawWrite && due(now, stateOnlyAt));
}

}  // namespace pm
