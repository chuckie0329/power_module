// Host regression tests for the serial session boundary and BLE error replies.
#include "Protocol.h"
#include <cassert>
#include <cstring>

using namespace pm;

namespace {

Message command() {
    JsonDocument doc;
    doc["v"] = kProtocol;
    doc["id"] = 123456789;
    doc["client_id"] = 1234567890;
    doc["op"] = "set_relay";
    doc["args"]["channel"] = 1;
    doc["args"]["enabled"] = true;
    return encode(doc);
}

void serialFraming() {
    const Message frame = command();
    const Message missingLF = frame.substr(0, frame.size() - 1);
    const Message sync("\0\n", 2);
    Message line, canonical;
    JsonDocument doc;
    // Older line readers deliver the NUL to decode() instead of dropping
    // the line. It must still be impossible to commit the old request.
    assert(std::strcmp(decode(missingLF + sync, doc, canonical), "BAD_JSON") == 0);
    assert(decode(frame, doc, canonical) == nullptr);

    LineReader reader;
    auto feed = [&](const Message& bytes, uint32_t now, Receive expected) {
        for (size_t i = 0; i < bytes.size(); ++i) {
            const auto got = reader.push(bytes[i], now, line);
            assert(got == (i + 1 == bytes.size() ? expected : Receive::Incomplete));
        }
        if (expected == Receive::Complete) assert(line == frame);
    };
    for (const auto& prefix : {Message{}, missingLF.substr(0, 7), missingLF, Message(kMaxLine, 'x')}) {
        feed(prefix, 10, Receive::Incomplete);
        feed(sync, 11, Receive::Incomplete);
        feed(frame, 12, Receive::Complete);
    }
    // An old client sending just LF after a long idle cannot finish the frame.
    feed(missingLF, 20, Receive::Incomplete);
    feed("\n", 20020, Receive::Incomplete);
    feed(frame, 20021, Receive::Complete);
    feed(Message(kMaxLine, 'x') + "\n", 20022, Receive::Bad);
    feed(missingLF, UINT32_MAX - 10, Receive::Incomplete);
    feed("\n", 15, Receive::Complete);  // Valid frame spanning millis() wrap.
    feed(missingLF, UINT32_MAX - 10, Receive::Incomplete);
    feed("\n", 2000, Receive::Incomplete);
}

void bleFraming() {
    const Message frame = command();
    constexpr uint16_t mtu = 23;
    const auto stride = gattValueLimit(mtu) - kFragmentHeader;
    const auto count = (frame.size() + stride - 1) / stride;
    assert(count > 6);
    FragmentReader reader;
    Message line;
    uint8_t packet[20];
    auto feed = [&](uint8_t index, uint32_t now, uint16_t number = 1) {
        const auto length = writeFragment(frame, number, stride, index, packet);
        return reader.push(packet, length, mtu, now, line);
    };
    // The subscription was missing on the first write. The remaining writes
    // must not generate a backlog of error indications.
    Outbox replies;
    for (size_t i = 1; i < count; ++i) {
        const auto result = feed(i, i * 30);
        assert(result == (i == 1 ? Receive::Bad : Receive::Incomplete));
        if (result == Receive::Bad) assert(replies.push("BAD_FRAGMENT"));
    }
    assert(!replies.empty() && line.empty());
    replies.pop();
    assert(replies.empty());
    // A malformed start cannot rearm the error response.
    assert(reader.push(packet, kFragmentHeader, mtu, 450, line) == Receive::Incomplete);
    for (size_t i = 0; i < count; ++i) {
        assert(feed(i, 500 + i * 30, 2) == (i + 1 == count ? Receive::Complete : Receive::Incomplete));
    }
    assert(line == frame);
    assert(feed(0, 1000) == Receive::Incomplete);
    assert(feed(2, 1030) == Receive::Bad);
    assert(feed(3, 1060) == Receive::Incomplete);
    assert(feed(0, 1100) == Receive::Incomplete);
    assert(reader.expire(1100 + kFragmentMs));
    assert(!reader.expire(1101 + kFragmentMs));
    assert(feed(1, 1102 + kFragmentMs) == Receive::Incomplete);
    reader.reset();  // A new connection must not inherit suppression.
    assert(feed(1, 1200 + kFragmentMs) == Receive::Bad);
    assert(feed(0, 1300 + kFragmentMs) == Receive::Incomplete);
    assert(feed(1, 1300 + 2 * kFragmentMs) == Receive::Bad);
    assert(feed(2, 1301 + 2 * kFragmentMs) == Receive::Incomplete);
}

}  // namespace

int main() {
    serialFraming();
    bleFraming();
}
