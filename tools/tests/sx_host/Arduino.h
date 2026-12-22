#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <utility>
#include <vector>

constexpr int HIGH = 1, LOW = 0, SERIAL_8N1 = 0;
inline uint32_t nowMs = 0;
inline bool pins[64]{};
inline uint32_t millis() { return nowMs; }
inline uint32_t micros() { return nowMs * 1000u; }
inline void delay(uint32_t ms) { nowMs += ms; }
inline void digitalWrite(int pin, int state) { pins[pin] = state; }

struct HardwareSerial {
    std::array<uint16_t, 256> regs{};
    std::deque<uint8_t> rx;
    std::vector<std::pair<int, int>> writes;
    unsigned missedSamples = 0;
    int ignoreWrite = -1;
    bool changeGroupDuringProfile = false;

    void begin(unsigned, int, int, int) {}
    void setRxBufferSize(unsigned) {}
    void setRxFIFOFull(int) {}
    int read() {
        if (rx.empty()) return -1;
        const auto byte = rx.front();
        rx.pop_front();
        return byte;
    }
    size_t write(const uint8_t* frame, size_t size);
};
