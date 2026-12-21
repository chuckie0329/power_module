#include "DiagnosticProtocol.h"
#include "BleQuality.h"
#include "BleNotifyBackoff.h"
#include <cassert>
#include <climits>
#include <iostream>
#include <string_view>

using namespace pm;

static void checkWire(const Message& line, JsonDocument& decoded) {
    assert(!line.empty() && line.size() <= kMaxLine && line.back() == '\n');
    Message canonical;
    assert(!decode(line, decoded, canonical));
}

static void emitFixture() {
    DiagnosticRing ring;
    ring.append(1, DiagEvent::Boot, 1, 0);
    ring.append(20, DiagEvent::AdvertisingInitial, 1, 0);
    ring.append(100, DiagEvent::Connect, 3, 0);
    ring.append(202, DiagEvent::Authentication, 3, 7);
    ring.append(2000, DiagEvent::DisconnectRequested, 6, 1);
    ring.append(2030, DiagEvent::Termination, 6, 0);
    BleQuality quality;
    quality.begin(1);
    quality.sample(2020, -66);
    quality.notifyFailed(1, 2100, 6);
    quality.notifyFailed(1, 2370, 7);
    quality.indicateFailed(1);
    quality.summarize(2400, 24, 2, 600, [&](DiagEvent code, int32_t a, int32_t b) {
        ring.append(2400, code, a, b);
    });
    ring.append(2400, DiagEvent::GapDisconnect, 3, 520);
    ring.append(2500, DiagEvent::AdvertisingRetry, 0, 0);
    ring.append(3000, DiagEvent::AdvertisingRetry, 1, 0);
    const auto range = ring.range();
    JsonDocument info;
    fillDiagInfo(info.to<JsonObject>(), 4242, range);
    std::cout << encodeDiagReply(1, nullptr, &info);
    DiagnosticRing::Page page;
    uint32_t cursor = range.oldest;
    for (uint32_t id = 2; cursor < range.next; ++id) {
        assert(ring.read(cursor, range.next, page));
        JsonDocument data;
        fillDiagPage(data.to<JsonObject>(), page);
        std::cout << encodeDiagReply(id, nullptr, &data);
        cursor = page.next;
    }
}

int main(int argc, char** argv) {
    if (argc > 1 && std::string_view(argv[1]) == "--wire-fixture") {
        emitFixture();
        return 0;
    }
    BleNotifyBackoff backoff;
    uint32_t now = UINT32_MAX - 50;  // The first deadline straddles rollover.
    assert(!backoff.blocked(now));
    for (uint32_t delay : {100u, 200u, 400u, 800u, 1600u, 1600u}) {
        backoff.onMemoryPressure(now);
        assert(backoff.blocked(now));
        assert(backoff.blocked(now + delay - 1));
        now += delay;
        assert(!backoff.blocked(now));
    }
    backoff.onMemoryPressure(now);
    backoff.reset();
    assert(!backoff.blocked(now));

    now = UINT32_MAX - 50;
    assert(!backoff.shouldDefer(now, 12));
    assert(!backoff.shouldDefer(now, 7));  // Three for the fragment, four left for control.
    assert(backoff.shouldDefer(now, 6));
    assert(backoff.shouldDefer(now + 50, 2));  // Rechecking must not extend the cooldown.
    assert(backoff.shouldDefer(now + 99, 12));
    now += 100;
    assert(!backoff.shouldDefer(now, 12));
    // A partial frame must not reset backoff. The next fragment is checked again.
    assert(backoff.shouldDefer(now + 10, 2));
    assert(backoff.shouldDefer(now + 209, 12));
    assert(!backoff.shouldDefer(now + 210, 7));
    backoff.reset();  // Frame completed.
    now += 220;
    assert(backoff.shouldDefer(now, 0));
    assert(backoff.blocked(now + 99) && !backoff.blocked(now + 100));
    backoff.reset();  // A new connection can send immediately.
    assert(!backoff.shouldDefer(now, 12));

    BleQuality quality;
    quality.begin(2);
    quality.sample(UINT32_MAX - 9, -80);
    quality.sample(4, 127);
    quality.notifyFailed(1, 4, 8);  // Old session: ignored.
    quality.notifyFailed(2, 4, 0);  // Success: ignored.
    quality.notifyFailed(2, UINT32_MAX - 4, 6, true);
    quality.notifyFailed(2, 8, 7);
    quality.indicateFailed(2);
    quality.finish();
    quality.indicateFailed(2);
    quality.notifyFailed(2, 9, 8);  // Closed session: ignored.
    unsigned summaries = 0;
    quality.summarize(10, 24, 3, 600, [&](DiagEvent code, int32_t a, int32_t b) {
        ++summaries;
        if (code == DiagEvent::BleLastRssi) assert(a == -80 && b == 20);
        else if (code == DiagEvent::BleConnectionParameters) assert(a == 24 && b == 3 * 65536 + 600);
        else if (code == DiagEvent::BleTxFailures) assert(a == 2 && b == 1);
        else if (code == DiagEvent::BleNotifyFirstFailure) assert(a == 6 && b == 15);
        else { assert(code == DiagEvent::BleNotifyLastFailure && a == 7 && b == 2); }
    });
    assert(summaries == 5);
    quality.summarizeNotificationSources([](DiagEvent code, int32_t a, int32_t b) {
        assert(code == DiagEvent::BleNotifyFailureSplit && a == 1 && b == 1);
    });
    quality.begin(3);
    quality.summarize(50, 12, 0, 200, [](DiagEvent code, int32_t a, int32_t b) {
        if (code == DiagEvent::BleLastRssi) assert(a == 127 && b == -1);
        if (code == DiagEvent::BleTxFailures) assert(a == 0 && b == 0);
        assert(code != DiagEvent::BleNotifyFirstFailure && code != DiagEvent::BleNotifyLastFailure);
    });
    DiagnosticRing ring;
    DiagnosticRing::Page page;
    assert(ring.range().oldest == 1 && ring.range().next == 1);
    assert(ring.read(1, 1, page) && page.count == 0 && page.next == 1 && page.lost == 0);
    assert(!ring.read(0, 1, page));
    assert(!ring.read(2, 1, page));
    assert(!ring.read(1, 2, page));
    for (unsigned i = 0; i < 10; ++i) ring.append(i, DiagEvent::GapDisconnect, 1, -1);
    const auto snapshot = ring.range();
    assert(snapshot.oldest == 1 && snapshot.next == 11);
    ring.append(10, DiagEvent::AdvertisingRetry, 1, 0);
    assert(ring.read(1, snapshot.next, page) && page.count == 8 && page.next == 9 && !page.lost);
    assert(page.events[0].seq == 1 && page.events[0].ms == 0 && page.events[0].b == -1);
    assert(ring.read(page.next, snapshot.next, page) && page.count == 2 && page.next == snapshot.next);
    for (unsigned i = 11; i < 74; ++i) ring.append(i, DiagEvent::GapDisconnect, INT32_MIN, INT32_MAX);
    const auto full = ring.range();
    assert(full.oldest == 11 && full.next == 75);
    assert(ring.read(1, snapshot.next, page) && page.count == 0 && page.next == snapshot.next && page.lost == 10);
    assert(ring.read(1, full.next, page) && page.count == 8 && page.next == 19 && page.lost == 10);
    assert(page.events[0].seq == 11 && page.events[7].seq == 18);
    assert(ring.read(67, full.next, page) && page.events[7].seq == 74 && page.next == 75);
    JsonDocument info, data, decoded;
    fillDiagInfo(info.to<JsonObject>(), UINT32_MAX, full);
    checkWire(encodeDiagReply(UINT32_MAX, nullptr, &info), decoded);
    assert(decoded["data"]["schema"] == 1 && decoded["data"]["capacity"] == 64);
    assert(decoded["data"]["boot_id"].as<uint32_t>() == UINT32_MAX);
    assert(decoded["data"]["oldest"] == 11 && decoded["data"]["next"] == 75);
    for (size_t i = 0; i < page.count; ++i) {
        page.events[i].seq = page.events[i].ms = UINT32_MAX - 8 + i;
        page.events[i].a = page.events[i].b = INT32_MIN;
    }
    page.next = UINT32_MAX;
    fillDiagPage(data.to<JsonObject>(), page);
    checkWire(encodeDiagReply(UINT32_MAX, nullptr, &data), decoded);
    assert(decoded["data"]["events"].size() == DiagnosticRing::kPageSize);
    assert(decoded["data"]["events"][7][3].as<int32_t>() == INT32_MIN);
    assert(decoded["data"]["next"].as<uint32_t>() == UINT32_MAX);
    checkWire(encodeDiagReply(1, "USB_ONLY"), decoded);
    assert(decoded["ok"] == false && decoded["fault"]["code"] == "USB_ONLY");
    assert(decoded["data"].isNull());
}
