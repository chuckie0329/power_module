// Exercise the production controller and Modbus transport using a simulated SX150C.
#include "Controller.h"
#include <algorithm>
#include <cassert>
#include <functional>

namespace pm {
// The safety tests don't perform OTA operations or access flash.
UpdateOp updateOp(std::string_view) { return UpdateOp::None; }
void FirmwareUpdate::boot() {}
void FirmwareUpdate::tick(uint32_t) {}
void FirmwareUpdate::describe(JsonObject) const {}
const char* FirmwareUpdate::run(UpdateOp, const UpdateOwner&, JsonObjectConst, JsonObject) { return nullptr; }
bool FirmwareUpdate::owns(const UpdateOwner&) const { return false; }
void FirmwareUpdate::abort() {}
void FirmwareUpdate::disconnected(Link, uint32_t) {}
}  // namespace pm

using namespace pm;
constexpr int kV = 0, kI = 1, kOn = 0x12, kGroup = 0x1d;
constexpr int kLvp = 0x52, kOvp = 0x53, kOcp = 0x54, kOpp = 0x55;

size_t HardwareSerial::write(const uint8_t* frame, size_t size) {
    assert(rx.empty() && modbusCrc(frame, size) == 0 && frame[0] == 1);
    auto word = [&](int n) { return frame[n] * 256 + frame[n + 1]; };
    const int reg = word(2), arg = word(4);
    std::vector<uint8_t> out;
    if (frame[1] == 3) {
        if (reg == kV && missedSamples) {
            --missedSamples;
            return size;
        }
        out = {frame[0], 3, uint8_t(2 * arg)};
        for (int i = 0; i < arg; ++i) {
            out.push_back(regs.at(reg + i) >> 8);
            out.push_back(regs.at(reg + i) & 255);
        }
        if (reg == kLvp && changeGroupDuringProfile) regs[kGroup] = 1;
    } else {
        // A lost write can still have a valid echo. Check the actual registers
        // at every step, including the transient state between two writes.
        out.assign(frame, frame + 6);
        assert(frame[1] == 6 || (frame[1] == 16 && arg == 2));
        for (int i = 0; i < (frame[1] == 6 ? 1 : arg); ++i) {
            const int value = frame[1] == 6 ? arg : word(7 + 2 * i);
            writes.emplace_back(reg + i, value);
            if (reg + i != ignoreWrite) regs.at(reg + i) = value;
        }
        if (regs[kOn]) assert(uint32_t(regs[kV]) * 10 * regs[kI] <= kMaxOutputMw * 1000);
    }
    const uint16_t crc = modbusCrc(out.data(), out.size());
    out.push_back(crc & 255);
    out.push_back(crc >> 8);
    rx.insert(rx.end(), out.begin(), out.end());
    return size;
}

struct Reply {
    Link link;
    uint32_t generation;
    JsonDocument data;
};
static std::vector<Reply> replies;
static std::function<bool()> service;

static void collect(Link link, Message line, uint32_t generation) {
    JsonDocument doc;
    Message canonical;
    assert(!decode(line, doc, canonical));
    replies.push_back({link, generation, std::move(doc)});
}

struct Fixture {
    HardwareSerial uart;
    Preferences preferences;
    DiagnosticLog log;
    Sx150 sx{uart, [] { return service(); }};
    Controller controller{sx, preferences, collect, nullptr, log, nullptr};

    Fixture() {
        service = [this] { return controller.allowRegularRtu(); };
        replies.clear();
        nowMs = 0;
        std::fill_n(pins, 64, false);
        auto& regs = uart.regs;
        regs[kV] = 1200;
        regs[kI] = 6000;
        regs[5] = 2000;
        regs[0x16] = 4008;
        regs[0x17] = 100;  // 1 mA per I-SET count.
        regs[kLvp] = 1800;
        regs[kOvp] = 3000;
        regs[kOcp] = 6500;
        regs[kOpp] = 750;
        sx.begin(kFastSxBaud, 1);
        controller.begin("PM-TEST", kFastSxBaud, 1);
        controller.bleChanged(1, kFastStreamMs);
        controller.tick();  // Boot OFF.
        controller.tick();  // Restore saved settings.
        controller.tick();  // Initial sample and protection read.
        uart.writes.clear();
    }

    void send(Link link, uint32_t id, const char* op, Target target = {}, int channel = 0) {
        JsonDocument doc;
        doc["v"] = kProtocol;
        doc["id"] = id;
        doc["client_id"] = link == Link::Usb ? 1 : 2;
        doc["op"] = op;
        auto args = doc["args"].to<JsonObject>();
        if (target.voltageMv) {
            doc["expected_rev"] = controller.stateRevision();
            args["enabled"] = true;
            args["voltage_mV"] = target.voltageMv;
            args["current_mA"] = target.currentMa;
        }
        if (channel) {
            args["channel"] = channel;
            args["enabled"] = true;
        }
        controller.receive(link, encode(doc));
    }

    void start(Target target = {12000, 6000}) {
        send(Link::Usb, 1, "set_output", target);
        controller.tick();
        assert(replies.back().data["ok"] == true && uart.regs[kOn]);
        uart.writes.clear();
        replies.clear();
    }

    void energizeRelays() {
        for (int ch : {1, 2}) {
            send(Link::Usb, 1 + ch, "set_relay", {}, ch);
            controller.tick();
            assert(pins[kRelayPins[ch - 1]]);
        }
        replies.clear();
    }
};

static void checkRevision() {
    for (bool switchGroup : {false, true}) {
        Fixture f;
        const auto rev = f.controller.stateRevision();
        if (switchGroup) f.uart.changeGroupDuringProfile = true;
        else f.uart.regs[kOcp] = 8000;
        f.send(Link::Usb, 1, "set_output", {10000, 3000});
        f.controller.tick();
        assert(replies.back().data["fault"]["code"] == "REV_CONFLICT");
        assert(f.controller.stateRevision() != rev && f.uart.writes.empty());
    }

    Fixture f;
    f.start();
    f.uart.regs[kOpp] = 1600;  // An unsafe live profile must still trigger OFF.
    f.send(Link::Usb, 2, "set_output", {24000, 3000});
    f.controller.tick();
    assert(replies.back().data["ok"] == false && f.uart.writes.empty());
    f.controller.tick();
    assert(!f.uart.regs[kOn]);
}

static void checkStops() {
    for (bool allFirst : {true, false}) {
        Fixture f;
        f.start();
        f.energizeRelays();
        f.send(Link::Ble, 4, allFirst ? "all_off" : "output_off");
        assert(pins[kRelayPins[0]] == !allFirst);
        f.send(Link::Usb, 5, allFirst ? "output_off" : "all_off");
        f.send(Link::Usb, 5, allFirst ? "output_off" : "all_off");  // Duplicate while in flight.
        assert(!pins[kRelayPins[0]] && !pins[kRelayPins[1]] && replies.empty());
        f.controller.tick();
        assert(f.uart.writes.size() == 1 && !f.uart.regs[kOn]);
        assert(replies.size() == 2 && replies[0].link == Link::Ble && replies[0].generation == 1);
        assert(replies[1].link == Link::Usb && replies[1].generation == 0);
        assert(replies[0].data["id"] == 4 && replies[1].data["id"] == 5);
        for (auto& reply : replies) {
            assert(reply.data["ok"] == true && reply.data["applied"]["enabled"] == false);
            assert(reply.data["applied"]["relay1"] == false && reply.data["applied"]["relay2"] == false);
        }
        f.send(Link::Usb, 5, allFirst ? "output_off" : "all_off");
        f.controller.tick();
        assert(replies.size() == 3 && replies.back().data["ok"] == true && f.uart.writes.size() == 1);
    }
    {
        Fixture f;
        f.start();
        f.energizeRelays();
        f.send(Link::Usb, 4, "output_off");
        bool injected = false;
        service = [&] {
            if (!injected && !f.uart.writes.empty()) {
                injected = true;
                f.send(Link::Ble, 5, "all_off");  // During the OFF exchange.
                assert(!pins[kRelayPins[0]] && !pins[kRelayPins[1]]);
            }
            return f.controller.allowRegularRtu();
        };
        f.uart.missedSamples = 2;
        f.controller.tick();
        assert(injected && replies.size() == 2);
        for (auto& reply : replies) {
            assert(reply.data["fault"]["code"] == "SX_TIMEOUT" && reply.data["applied"]["enabled"].isNull());
        }
    }
    {
        Fixture f;
        f.start();
        f.energizeRelays();
        f.send(Link::Usb, 4, "output_off");
        f.send(Link::Ble, 5, "all_off");
        f.controller.bleChanged(2, kFastStreamMs);
        f.controller.tick();
        assert(replies.size() == 1 && replies[0].link == Link::Usb);
        assert(!f.uart.regs[kOn] && !pins[kRelayPins[0]] && !pins[kRelayPins[1]]);
    }
    {
        Fixture f;
        f.start();
        f.energizeRelays();
        for (int id = 4; id < 8; ++id) f.send(Link::Usb, id, "output_off");
        f.send(Link::Ble, 8, "all_off");  // Even a full reply queue cannot suppress release.
        assert(!pins[kRelayPins[0]] && !pins[kRelayPins[1]]);
        assert(replies.size() == 1 && replies[0].data["fault"]["code"] == "BUSY");
        f.controller.tick();
        assert(!f.uart.regs[kOn] && f.uart.writes.size() == 1 && replies.size() == 5);
    }
}

static void checkTimeouts() {
    for (bool ignoreFirstOff : {false, true}) {
        Fixture f;
        f.start();
        f.uart.missedSamples = 3;
        delay(kPollMs);
        f.controller.tick();  // Two consecutive failures.
        assert(f.sx.failedAttempts() == 2 && !f.sx.requiresOff());
        f.controller.tick();  // Third failure. A fourth normal read would have succeeded.
        assert(f.sx.requiresOff() && millis() < kStaleMs);
        if (ignoreFirstOff) f.uart.ignoreWrite = kOn;
        f.controller.tick();
        assert(f.uart.writes.size() == 1 && f.uart.writes.front() == std::make_pair(kOn, 0));
        if (ignoreFirstOff) {
            assert(f.sx.requiresOff() && f.uart.regs[kOn]);
            f.uart.ignoreWrite = -1;
            delay(kStaleMs);
            f.controller.tick();
        }
        assert(!f.sx.requiresOff() && !f.uart.regs[kOn]);
    }
    Fixture f;
    f.start();
    f.uart.missedSamples = 2;
    delay(kPollMs);
    f.controller.tick();
    f.controller.tick();
    assert(!f.sx.requiresOff() && f.uart.regs[kOn] && f.uart.writes.empty());
}

static void checkPowerTransitions() {
    const Target lowV{12000, 6000}, highV{24000, 3000};
    for (bool raiseVoltage : {true, false}) {
        for (bool ignoreReduction : {true, false}) {
            Fixture f;
            f.start(raiseVoltage ? lowV : highV);
            const auto target = raiseVoltage ? highV : lowV;
            const int first = raiseVoltage ? kI : kV;
            if (ignoreReduction) f.uart.ignoreWrite = first;
            f.send(Link::Usb, 2, "set_output", target);
            f.controller.tick();
            assert(!f.uart.writes.empty() && f.uart.writes.front().first == first);
            if (ignoreReduction) {
                assert(f.uart.writes.size() == 1 && replies.back().data["fault"]["code"] == "READBACK_MISMATCH");
                f.controller.tick();
                assert(!f.uart.regs[kOn]);
            } else {
                assert(f.uart.writes.size() == 2 && replies.back().data["ok"] == true);
                assert(f.uart.regs[kV] * 10 == target.voltageMv && f.uart.regs[kI] == target.currentMa && f.uart.regs[kOn]);
            }
        }
    }
}

int main() {
    checkRevision();
    checkStops();
    checkTimeouts();
    checkPowerTransitions();
}
