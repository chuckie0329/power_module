#pragma once

#include <cstddef>
#include <cstdint>

struct Preferences {
    uint32_t getUInt(const char*, uint32_t fallback) { return fallback; }
    size_t putUInt(const char*, uint32_t value) { return sizeof(value); }
    uint64_t getULong64(const char*, uint64_t fallback) { return fallback; }
    size_t putULong64(const char*, uint64_t value) { return sizeof(value); }
};
