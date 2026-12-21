#include "BleLink.h"
#include "BleRecovery.h"
#include "BondRecovery.h"
#include <Arduino.h>
#include <cstring>
#include <esp_heap_caps.h>
#include <esp_log.h>

namespace pm {
namespace {
constexpr char kBleLog[] = "pm-ble";
constexpr uint32_t kRssiPeriodMs = 2000;

// Match NimBLECharacteristic::notify(value, length, connHandle) in the
// pinned NimBLE-Arduino 2.3.8, but retain the host return code. The notify
// API consumes the mbuf even on failure; do not free or resubmit it here.
struct NotifyResult {
    int rc;
    bool payloadAllocationFailed;
};

NotifyResult notifyWithResult(uint16_t connHandle, uint16_t attribute, const uint8_t* value, size_t length) {
    auto* packet = ble_hs_mbuf_from_flat(value, length);
    return packet ? NotifyResult{ble_gattc_notify_custom(connHandle, attribute, packet), false}
                  : NotifyResult{BLE_HS_ENOMEM, true};
}
}


bool BleLink::begin(const char* name, const Message& info) {
    // A conservative MTU-23 get_info handshake takes up to nine fragments.
    packets_ = xQueueCreate(10, sizeof(Packet));
    if (!packets_ || !NimBLEDevice::init(name)) return false;
    NimBLEDevice::setMTU(kFastBleMtu);
    NimBLEDevice::setSecurityIOCap(BLE_HS_IO_DISPLAY_ONLY);
    NimBLEDevice::setSecurityAuth(true, true, true);
    NimBLEDevice::setSecurityPasskey(kBlePasskey);

    server_ = NimBLEDevice::createServer();
    server_->setCallbacks(this, false);
    server_->advertiseOnDisconnect(true);
    auto service = server_->createService(kService);
    auto cmd = service->createCharacteristic(kCommand, NIMBLE_PROPERTY::WRITE |
                                            NIMBLE_PROPERTY::WRITE_ENC, kMaxGattValue);
    rsp_ = service->createCharacteristic(kResponse, NIMBLE_PROPERTY::INDICATE, kMaxGattValue);
    state_ = service->createCharacteristic(kState, NIMBLE_PROPERTY::NOTIFY, kMaxGattValue);
    auto infoCharacteristic = service->createCharacteristic(kInfo, NIMBLE_PROPERTY::READ);
    // Older clients still write this characteristic.
    service->createCharacteristic(kHeartbeat, NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_ENC, 4);
    cmd->setCallbacks(this);
    rsp_->setCallbacks(this);
    state_->setCallbacks(this);
    infoCharacteristic->setValue(info);

    if (!service->start()) return false;
    server_->start();
    auto advertising = NimBLEDevice::getAdvertising();
    advertising->addServiceUUID(kService);
    advertising->setName(name);
    ble_npl_event_init(&recoveryEvent_, runRecovery, this);
    const bool started = advertising->start();
    ready_ = true;  // The host and service are ready even if the first start failed.
    return started;
}

const char* BleLink::clearBonds(unsigned& cleared) {
    if (!ready_) return "BLE_UNAVAILABLE";
#if MYNEWT_VAL(BLE_STORE_MAX_BONDS)
    if (advertisingBusy_.exchange(true)) return "BLE_ACTIVE";
    struct Bonds {
        std::atomic<uint16_t>& handle;
        NimBLEAdvertising* adv;
        ble_addr_t peers[MYNEWT_VAL(BLE_STORE_MAX_BONDS)]{};
        bool active() { return handle.load() != BLE_HS_CONN_HANDLE_NONE; }
        bool advertising() { return adv->isAdvertising(); }
        bool stopAdvertising() { return adv->stop(); }
        bool startAdvertising() { return adv->start(); }
        bool enumerate(int& count) {
            return ble_store_util_bonded_peers(peers, &count, MYNEWT_VAL(BLE_STORE_MAX_BONDS)) == 0;
        }
        bool connected(int i) { return ble_gap_conn_find_by_addr(&peers[i], nullptr) == 0; }
        // Unlike 2.3.8 deleteAllBonds(), unpair updates the controller resolving list.
        bool remove(int i) { return NimBLEDevice::deleteBond(NimBLEAddress(peers[i])); }
    } bonds{handle_, NimBLEDevice::getAdvertising()};
    const char* error = recoverBonds(bonds, cleared);
    advertisingBusy_.store(false);
    return error;
#else
    return "BLE_UNAVAILABLE";
#endif
}

void BleLink::onConnect(NimBLEServer* server, NimBLEConnInfo& info) {
    const auto handle = info.getConnHandle();
    if (handle_.load() != BLE_HS_CONN_HANDLE_NONE) {
        server->disconnect(handle);
        return;
    }
    diagnostics_.append(millis(), DiagEvent::Connect, handle);
    secure_.store(false);
    subscriptions_.select(handle);
    subscribed_.store(subscriptions_.current());
    sawWrite_.store(false);
    writeRejectedLogged_ = false;
    // ATT exchange may precede the delayed GAP CONNECT callback.
    mtu_.store(effectiveMtu(info.getMTU()));
    handle_.store(handle);
    securityUntil_.store(millis() + kBleSecurityTimeoutMs);
    nextGeneration_ = (nextGeneration_ + 1) & (UINT32_MAX >> kReasonBits);
    if (!nextGeneration_) ++nextGeneration_;
    portENTER_CRITICAL(&bleQualityLock_);
    bleQuality_.begin(nextGeneration_);
    portEXIT_CRITICAL(&bleQualityLock_);
    nextRssi_ = millis();
    generation_.store(nextGeneration_);
    if (info.isEncrypted() && info.isAuthenticated() && info.isBonded()) {
        onAuthenticationComplete(info);
        return;
    }
    int rc = 0;
    if (!NimBLEDevice::startSecurity(handle, &rc)) {
        diagnostics_.append(millis(), DiagEvent::SecurityStartFailed, handle, rc);
    }
}

void BleLink::onDisconnect(NimBLEServer*, NimBLEConnInfo& info, int reason) {
    const uint32_t now = millis();
    if (info.getConnHandle() == handle_.load()) {
        BleQuality summary;
        portENTER_CRITICAL(&bleQualityLock_);
        summary = bleQuality_;
        bleQuality_.finish();
        portEXIT_CRITICAL(&bleQualityLock_);
        const auto log = [this, now](DiagEvent code, int32_t a, int32_t b) {
            diagnostics_.append(now, code, a, b);
        };
        summary.summarize(now, info.getConnInterval(), info.getConnLatency(), info.getConnTimeout(), log);
        summary.summarizeNotificationSources(log);
        log(DiagEvent::BleSessionSummary, mtu_.load(), subscriptions_.ever());
        // NimBLE deletes its connection (including queued TX mbufs) before GAP_DISCONNECT.
        logMemory(now, DiagEvent::BleMemoryDisconnectedPool, DiagEvent::BleMemoryDisconnectedHeap);
    }
    diagnostics_.append(now, DiagEvent::GapDisconnect, info.getConnHandle(), reason);
    ESP_LOGI(kBleLog, "GAP disconnect handle=%u reason=%d",
             unsigned(info.getConnHandle()), reason);
    if (info.getConnHandle() == handle_.load()) clearConnection();
    else subscriptions_.disconnected(info.getConnHandle());
}

void BleLink::clearConnection() {
    secure_.store(false);
    generation_.store(0);
    subscriptions_.disconnected(handle_.load());
    subscribed_.store(0);
    handle_.store(BLE_HS_CONN_HANDLE_NONE);
    closeRequest_.store(0);
}

void BleLink::onAuthenticationComplete(NimBLEConnInfo& info) {
    const auto session = generation();
    if (info.getConnHandle() != handle_.load() || !session) return;
    const int mask = (info.isEncrypted() ? 1 : 0) | (info.isAuthenticated() ? 2 : 0) |
                     (info.isBonded() ? 4 : 0);
    diagnostics_.append(millis(), DiagEvent::Authentication, info.getConnHandle(), mask);
    if (mask != 7) {
        requestDisconnect(session, CloseReason::SecurityRejected);
        return;
    }
    mtu_.store(effectiveMtu(info.getMTU()));
    stateOnlyAt_.store(millis() + kStateOnlyGraceMs);
    secure_.store(true);
}

void BleLink::onMTUChange(uint16_t mtu, NimBLEConnInfo& info) {
    if (info.getConnHandle() == handle_.load()) mtu_.store(effectiveMtu(mtu));
}

void BleLink::onSubscribe(NimBLECharacteristic* c, NimBLEConnInfo& info, uint16_t value) {
    const auto handle = info.getConnHandle();
    const auto tracked = handle_.load();
    if (tracked != BLE_HS_CONN_HANDLE_NONE && tracked != handle) return;
    if (c == rsp_) subscriptions_.update(handle, BleSubscriptions::kResponse, value & 2);
    if (c == state_) subscriptions_.update(handle, BleSubscriptions::kState, value & 1);
    if (handle == tracked) subscribed_.store(subscriptions_.current());
}

void BleLink::onWrite(NimBLECharacteristic* c, NimBLEConnInfo& info) {
    const auto session = generation();
    if (!session || info.getConnHandle() != handle_.load()) return;
    const auto mtu = effectiveMtu(info.getMTU());
    mtu_.store(mtu);
    const bool secure = secure_.load();
    const bool encrypted = info.isEncrypted();
    const uint8_t flags = subscriptions_.current() | (secure ? 4 : 0) | (encrypted ? 8 : 0);
    if (!sawWrite_.exchange(true)) diagnostics_.append(millis(), DiagEvent::BleFirstWrite, mtu, flags);
    if (!secure || !encrypted || !(flags & BleSubscriptions::kResponse)) {
        // Do not buffer a control command to execute later. The client can
        // re-enable RSP and retry its read-only handshake in this session.
        if (!writeRejectedLogged_) {
            diagnostics_.append(millis(), DiagEvent::BleWriteRejected, mtu, flags);
            writeRejectedLogged_ = true;
        }
        return;
    }
    const auto value = c->getValue();
    Packet packet{};
    packet.generation = session;
    packet.receivedAt = millis();
    packet.mtu = mtu;
    if (value.size() <= sizeof(packet.bytes)) {
        packet.size = value.size();
        memcpy(packet.bytes, value.data(), packet.size);
    }
    if (xQueueSend(packets_, &packet, 0) != pdTRUE) requestDisconnect(session, CloseReason::RxOverflow);
}

void BleLink::onStatus(NimBLECharacteristic* c, int code) {
    // NimBLE only calls this for an indication after confirmation or failure.
    if (c == rsp_) indicationStatus_.store(code == BLE_HS_EDONE ? 1 : -1);
}

uint32_t BleLink::generation() const {
    const auto session = generation_.load();
    return (closeRequest_.load() >> kReasonBits) == session ? 0 : session;
}

void BleLink::requestDisconnect(uint32_t session, CloseReason reason) {
    if (!session) return;
    const auto request = (session << kReasonBits) | static_cast<uint32_t>(reason);
    auto current = closeRequest_.load();
    while (generation_.load() == session && (current >> kReasonBits) != session) {
        if (closeRequest_.compare_exchange_weak(current, request)) {
            diagnostics_.append(millis(), DiagEvent::DisconnectRequested, static_cast<int32_t>(reason), session);
            return;
        }
    }
}

void BleLink::runRecovery(ble_npl_event* event) {
    auto& link = *static_cast<BleLink*>(ble_npl_event_get_arg(event));
    link.recover();
    link.recoveryQueued_.store(false);
}

void BleLink::recover() {
    const auto handle = handle_.load();
    const auto request = closeRequest_.load();
    struct Link {
        BleLink& owner;
        uint16_t handle;
        uint32_t request;

        bool synced() { return ble_hs_synced(); }
        bool tracked() { return handle != BLE_HS_CONN_HANDLE_NONE; }
        BlePeerState peerState() {
            const int result = ble_gap_conn_find(handle, nullptr);
            return result == 0 ? BlePeerState::Present :
                   result == BLE_HS_ENOTCONN ? BlePeerState::Absent : BlePeerState::Unknown;
        }
        bool closing() {
            return request && (request >> kReasonBits) == owner.generation_.load();
        }
        void retryDisconnect() {
            const int rc = ble_gap_terminate(handle, BLE_ERR_REM_USER_CONN_TERM);
            if (request != owner.loggedRequest_ || rc != owner.loggedResult_) {
                owner.diagnostics_.append(millis(), DiagEvent::Termination, request & kReasonMask, rc);
                ESP_LOGI(kBleLog, "terminate handle=%u cause=%u rc=%d",
                         unsigned(handle), unsigned(request & kReasonMask), rc);
                owner.loggedRequest_ = request;
                owner.loggedResult_ = rc;
            }
        }
        void forgetMissingPeer() {
            const auto cause = closing() ? request & kReasonMask : 0;
            owner.diagnostics_.append(millis(), DiagEvent::StaleHandle, handle, cause);
            ESP_LOGW(kBleLog, "clearing stale handle=%u cause=%u", unsigned(handle), unsigned(cause));
            owner.clearConnection();
        }
        bool anyPeer() {
            // The wrapper's peer list can retain handles if a callback was missed.
            // Confirm against GAP instead of treating each listed handle as live.
            for (const auto peer : owner.server_->getPeerDevices()) {
                if (ble_gap_conn_find(peer, nullptr) != BLE_HS_ENOTCONN) return true;
            }
            return false;
        }
        void restoreAdvertising() {
            if (!owner.allowAdvertisingRecovery_.load() || owner.advertisingBusy_.exchange(true)) return;
            auto* advertising = NimBLEDevice::getAdvertising();
            const bool active = advertising->isAdvertising();
            if (!active) {
                const bool started = advertising->start();
                if (started || !owner.advertisingFailed_) {
                    owner.diagnostics_.append(millis(), DiagEvent::AdvertisingRetry, started);
                }
                if (started) ESP_LOGI(kBleLog, "advertising recovered");
                else if (!owner.advertisingFailed_) ESP_LOGW(kBleLog, "advertising restart failed; will retry");
                owner.advertisingFailed_ = !started;
            } else {
                owner.advertisingFailed_ = false;
            }
            owner.advertisingBusy_.store(false);
        }
    } link{*this, handle, request};
    recoverBleLink(link);
    // Execute on the host task like the recovery checks, with the current
    // handle; never read RSSI from a stale peer or during an OTA pause.
    const uint32_t now = millis();
    if (!request && handle != BLE_HS_CONN_HANDLE_NONE && handle_.load() == handle
        && secure_.load() && allowAdvertisingRecovery_.load() && due(now, nextRssi_)
        && ble_hs_synced() && ble_gap_conn_find(handle, nullptr) == 0) {
        nextRssi_ = now + kRssiPeriodMs;
        int8_t dbm;
        if (ble_gap_conn_rssi(handle, &dbm) == 0) bleQuality_.sample(millis(), dbm);
    }
}

void BleLink::tick(bool allowAdvertisingRecovery) {
    const auto now = millis();
    allowAdvertisingRecovery_.store(allowAdvertisingRecovery);
    if (ready_ && due(now, nextRecovery_) && !recoveryQueued_.exchange(true)) {
        nextRecovery_ = now + kRecoveryPeriodMs;
        ble_npl_eventq_put(nimble_port_get_dflt_eventq(), &recoveryEvent_);
    }
    const auto generation = this->generation();
    if (generation != lastGeneration_) {
        incoming_.reset();
        replies_.clear();
        stateMessage_.clear();
        replyCursor_ = {};
        stateCursor_ = {};
        indicating_ = false;
        notifyBackoff_.reset();
        memoryBaselineLogged_ = memoryPressureLogged_ = false;
        lowWaterLogged_ = firstCommandLogged_ = firstReplyConfirmed_ = false;
        lastGeneration_ = generation;
    }
    if (!generation) return;
    if (!secure_.load()) {
        if (due(now, securityUntil_.load())) requestDisconnect(generation, CloseReason::SecurityTimeout);
        return;
    }
    sendOne(now, generation);
}

Receive BleLink::receive(Message& line) {
    if (!packets_ || lastGeneration_ != generation()) return Receive::Incomplete;
    Packet packet;
    while (xQueueReceive(packets_, &packet, 0) == pdTRUE) {
        if (packet.generation != lastGeneration_ || packet.generation != generation()) continue;
        const auto result = incoming_.push(packet.bytes, packet.size, packet.mtu, packet.receivedAt, line);
        if (result == Receive::Complete && !firstCommandLogged_) {
            firstCommandLogged_ = true;
            diagnostics_.append(millis(), DiagEvent::BleFirstCommand, line.size(), packet.bytes[5]);
        }
        if (result != Receive::Incomplete) return result;
    }
    return incoming_.expire(millis()) ? Receive::Bad : Receive::Incomplete;
}

void BleLink::reply(Message message, uint32_t generation) {
    if (generation && generation == this->generation() && !replies_.push(std::move(message))) {
        requestDisconnect(generation, CloseReason::ReplyOverflow);
    }
}

bool BleLink::wantsState() const {
    const auto now = millis();
    const auto session = generation();
    return session && session == lastGeneration_ && secure_.load()
        && (subscribed_.load() & BleSubscriptions::kState)
        && canStreamBle(firstReplyConfirmed_, sawWrite_.load(), now, stateOnlyAt_.load())
        && stateMessage_.empty() && replies_.empty() && !notifyBackoff_.blocked(now);
}

uint16_t BleLink::minStreamMs() const {
    const uint16_t mtu = mtu_.load();
    if (mtu < 100) return kLowMtuBleStreamMs;
    return mtu >= kFastBleMtu ? kFastStreamMs : kStandardStreamMinMs;
}

void BleLink::offerState(Message message) {
    if (!wantsState()) return;
    stateMessage_ = std::move(message);
    stateCursor_ = {};
    stateUntil_ = millis() + kFragmentMs;
    nextNotify_ = millis();
}

size_t BleLink::fragment(SendCursor& cursor, const Message& message, uint8_t* frame) {
    if (!cursor.stride) {
        cursor.stride = gattValueLimit(mtu_.load()) - kFragmentHeader;
        cursor.number = ++nextMessage_;
    }
    return writeFragment(message, cursor.number, cursor.stride, cursor.index, frame);
}

bool BleLink::advance(SendCursor& cursor, const Message& message) {
    return size_t(++cursor.index) * cursor.stride >= message.size();
}

void BleLink::noteIndicationFailure(uint32_t generation) {
    portENTER_CRITICAL(&bleQualityLock_);
    bleQuality_.indicateFailed(generation);
    portEXIT_CRITICAL(&bleQualityLock_);
}

void BleLink::noteNotificationFailure(uint32_t generation, uint32_t when, int rc,
                                      bool payloadAllocationFailed) {
    portENTER_CRITICAL(&bleQualityLock_);
    bleQuality_.notifyFailed(generation, when, rc, payloadAllocationFailed);
    portEXIT_CRITICAL(&bleQualityLock_);
}

void BleLink::logMemory(uint32_t now, DiagEvent pool, DiagEvent heap) {
    diagnostics_.append(now, pool, os_msys_num_free(), os_msys_count());
    multi_heap_info_t internal{};
    heap_caps_get_info(&internal, MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
    diagnostics_.append(now, heap, static_cast<int32_t>(internal.total_free_bytes),
                        static_cast<int32_t>(internal.largest_free_block));
}

void BleLink::sendOne(uint32_t now, uint32_t generation) {
    const auto handle = handle_.load();
    if (handle == BLE_HS_CONN_HANDLE_NONE) return;
    if (!stateMessage_.empty() && (due(now, stateUntil_) || !(subscribed_.load() & BleSubscriptions::kState)
        || (!firstReplyConfirmed_ && sawWrite_.load()))) {
        stateMessage_.clear();
    }
    if (indicating_) {
        const int status = indicationStatus_.exchange(0);
        if (status == 0 && !due(now, indicateUntil_)) return;
        if (status != 1) {
            noteIndicationFailure(generation);
            requestDisconnect(generation, status ? CloseReason::IndicationFailed : CloseReason::IndicationTimeout);
            return;
        }
        indicating_ = false;
        if (advance(replyCursor_, replies_.front())) {
            if (!firstReplyConfirmed_) {
                diagnostics_.append(now, DiagEvent::BleFirstReplyConfirmed, replyCursor_.index, now - firstReplyAt_);
                firstReplyConfirmed_ = true;
            }
            replies_.pop();
            replyCursor_ = {};
        }
    }

    uint8_t frame[kMaxGattValue];
    if (!replies_.empty()) {
        if (!(subscribed_.load() & BleSubscriptions::kResponse)) {
            requestDisconnect(generation, CloseReason::NotSubscribed);
            return;
        }
        const size_t size = fragment(replyCursor_, replies_.front(), frame);
        if (!firstReplyConfirmed_ && replyCursor_.index == 0) {
            firstReplyAt_ = now;
            diagnostics_.append(now, DiagEvent::BleFirstReply,
                                replyCursor_.stride + kFragmentHeader + 3, frame[5]);
        }
        indicationStatus_.store(0);
        if (!rsp_->indicate(frame, size, handle)) {
            noteIndicationFailure(generation);
            requestDisconnect(generation, CloseReason::IndicationFailed);
            return;
        }
        indicating_ = true;
        indicateUntil_ = now + 1500;
    } else if (!stateMessage_.empty() && due(now, nextNotify_) && !notifyBackoff_.blocked(now)) {
        const int freeBlocks = os_msys_num_free();
        if (notifyBackoff_.shouldDefer(now, freeBlocks)) {
            if (!lowWaterLogged_) {
                lowWaterLogged_ = true;
                diagnostics_.append(now, DiagEvent::BleNotifyLowWater, freeBlocks, os_msys_count());
            }
            stateMessage_.clear();
            stateCursor_ = {};
            return;
        }
        if (!memoryBaselineLogged_) {
            memoryBaselineLogged_ = true;
            logMemory(now, DiagEvent::BleMemoryBaselinePool, DiagEvent::BleMemoryBaselineHeap);
        }
        const size_t size = fragment(stateCursor_, stateMessage_, frame);
        nextNotify_ = now + (mtu_.load() >= kFastBleMtu ? 10 : 20);
        const auto result = notifyWithResult(handle, state_->getHandle(), frame, size);
        if (result.rc != 0) {
            const auto failedAt = millis();
            noteNotificationFailure(generation, failedAt, result.rc, result.payloadAllocationFailed);
            if (result.rc == BLE_HS_ENOMEM) {
                notifyBackoff_.onMemoryPressure(failedAt);
                // Don't resume old partial status after a pause. The next sample
                // starts at index zero with a new message number and fresh state.
                stateMessage_.clear();
                stateCursor_ = {};
                if (!memoryPressureLogged_) {
                    memoryPressureLogged_ = true;
                    logMemory(failedAt, DiagEvent::BleMemoryPressurePool, DiagEvent::BleMemoryPressureHeap);
                }
            }
        } else if (advance(stateCursor_, stateMessage_)) {
            stateMessage_.clear();
            notifyBackoff_.reset();
        }
    }
}

}  // namespace pm
