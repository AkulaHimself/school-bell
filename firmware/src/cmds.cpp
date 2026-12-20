// ============================================================================
// cmds.cpp — обработка команд сервера + ack (спец. §4.3/§5).
//
// Правило запуска play по `at` (спец. §5.3): δ = at − локальное время приёма.
// Часы синхронизированы и −250 ≤ δ ≤ +1000 мс → точный старт таймером в `at`;
// иначе → немедленно. start_ms в ack: запланированный at (таймер) или
// фактический момент запуска (немедленно).
//
// sync и play с отложенным стартом выполняются в задаче приложения/синхронизации,
// чтобы не блокировать обработку MQTT.
// ============================================================================
#include "cmds.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/task.h>

#include "audio.h"
#include "config.h"
#include "logbuf.h"
#include "net.h"
#include "otaupd.h"
#include "plan.h"
#include "relayctl.h"
#include "rtp.h"
#include "settings.h"
#include "storage.h"
#include "timectl.h"

namespace cmds {

namespace {

// --- очередь отложенных действий для sync-задачи ---
enum class Req : uint8_t { SYNC };
struct SyncReq {
    Req req;
    bool force;
    int version;
    char cmd_id[36];
    char type[12];
};
QueueHandle_t s_sync_queue = nullptr;

void ack(const char* cmd_id, const char* type, bool ok, const char* error = nullptr) {
    if (!cmd_id || !*cmd_id) return;
    JsonDocument doc;
    doc["cmd_id"] = cmd_id;
    doc["type"] = type;
    doc["ok"] = ok;
    if (!ok && error) doc["error"] = error;
    char buf[320];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    net::publish_ack(buf, n);
}

void ack_play(const char* cmd_id, bool ok, int64_t delta_ms, int64_t start_ms,
              const char* error = nullptr) {
    if (!cmd_id || !*cmd_id) return;
    JsonDocument doc;
    doc["cmd_id"] = cmd_id;
    doc["type"] = "play";
    doc["ok"] = ok;
    if (ok) {
        doc["delta_ms"] = (long long)delta_ms;
        doc["start_ms"] = (long long)start_ms;
    }
    if (!ok && error) doc["error"] = error;
    char buf[320];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    net::publish_ack(buf, n);
}

// --- отложенный play (точный старт в `at`) — выполняет app-задача ---
struct PendingPlay {
    bool active;
    int64_t at_ms;
    int sound_id;
    int volume;      // -1 = svc().volume
    bool relay;
    int relay_ms;
    char cmd_id[36];
    char label[64];
    plan::Ref ref;
};
PendingPlay s_pending_play = {};

}  // namespace

// ---- публичный API для app-задачи ----
bool pending_play_due(int64_t now_ms) {
    return s_pending_play.active && now_ms >= s_pending_play.at_ms;
}

void fire_pending_play() {
    if (!s_pending_play.active) return;
    // sound_id < 0 — звука нет (только реле); 0 — встроенный звонок (§5.3)
    bool ok = s_pending_play.sound_id >= plan::SOUND_EMBEDDED
                  ? audio::play_bell(s_pending_play.sound_id, s_pending_play.volume)
                  : true;
    if (ok && s_pending_play.relay && svc().relay_enabled) {
        relayctl::pulse((uint32_t)(s_pending_play.relay_ms > 0 ? s_pending_play.relay_ms
                                                              : svc().relay_ms));
    }
    char data[224];
    snprintf(data, sizeof(data),
             "{\"id\":%d,\"src\":\"server\",\"start_ms\":%lld,\"ref_date\":\"%s\",\"ref_t\":%d}",
             s_pending_play.sound_id, (long long)s_pending_play.at_ms, s_pending_play.ref.date,
             (int)s_pending_play.ref.t);
    logbuf::add(logbuf::EV_BELL_PLAY, s_pending_play.label, ok, data);
    plan::mark_ref_served(s_pending_play.ref);
    s_pending_play.active = false;
}

namespace {

// --- конфигурация узла (спец. §5.1) ---
void handle_config(JsonDocument& doc) {
    bool changed = false;
    // tz_offset_min: пересчёт локального времени
    if (doc["tz_offset_min"].is<int>()) {
        int tz = doc["tz_offset_min"];
        if (tz != timectl::tz_offset_min()) {
            timectl::set_tz_offset_min(tz);
            plan::reset_day_state();
            changed = true;
        }
    }
    if (doc["ntp"].is<const char*>()) {
        const char* ntp = doc["ntp"];
        if (ntp && strcmp(ntp, svc().ntp) != 0) {
            strlcpy(svc().ntp, ntp, sizeof(svc().ntp));
            if (net::eth_got_ip()) timectl::sntp_restart(svc().ntp);
            changed = true;
        }
    }
    if (doc["volume"].is<int>()) {
        int v = doc["volume"];
        if (v >= 0 && v <= AUDIO_VOLUME_MAX && v != svc().volume) {
            audio::set_volume(v);
            changed = true;
        }
    }
    if (doc["relay_enabled"].is<bool>()) {
        svc().relay_enabled = doc["relay_enabled"];
        changed = true;
    }
    if (doc["relay_ms"].is<int>()) {
        int ms = doc["relay_ms"];
        if (ms >= 0 && ms <= 60000) svc().relay_ms = ms;
        changed = true;
    }
    if (doc["status_interval"].is<int>()) {
        int si = doc["status_interval"];
        if (si >= 2 && si <= 3600) svc().status_interval = si;
        changed = true;
    }
    if (doc["pre_roll_ms"].is<int>()) {
        int pr = doc["pre_roll_ms"];
        if (pr >= 0 && pr <= 5000) svc().pre_roll_ms = pr;
        changed = true;
    }
    if (doc["ota_password"].is<const char*>()) {
        strlcpy(svc().ota_password, doc["ota_password"] | "", sizeof(svc().ota_password));
        otaupd::set_password(svc().ota_password);
        changed = true;
    }
    if (doc["audio_port"].is<int>()) {
        int p = doc["audio_port"];
        if (p > 0 && p < 65536) svc().audio_port = p;
        changed = true;
    }
    if (doc["audio_rate"].is<int>()) {
        int r = doc["audio_rate"];
        if (r >= 8000 && r <= 96000) {
            svc().audio_rate = r;
            audio::set_rate(r);  // одна частота для всех источников (спец. §10)
        }
        changed = true;
    }
    // server_time_ms: подстраховка до первой синхронизации SNTP
    if (doc["server_time_ms"].is<long long>()) {
        if (!timectl::sntp_synced()) {
            long long t = doc["server_time_ms"];
            timectl::set_system_ms((int64_t)t);
        }
    }
    if (changed) svc_save();

    // bundle_version из config: если отличается — сами подтягиваем пакет
    if (doc["bundle_version"].is<int>()) {
        int want = doc["bundle_version"];
        if (want > 0 && want != plan::version() && s_sync_queue) {
            SyncReq req{};
            req.req = Req::SYNC;
            req.force = false;
            req.version = want;
            req.cmd_id[0] = 0;
            strlcpy(req.type, "sync", sizeof(req.type));
            xQueueSend(s_sync_queue, &req, 0);
        }
    }
    net::mark_status_dirty();
}

// --- play (спец. §5.3) ---
void handle_play(JsonDocument& doc, const char* cmd_id) {
    int64_t at = doc["at"] | (long long)timectl::now_ms();
    // sound_id: 0 — встроенный звонок; поле отсутствует — звука нет (только реле)
    bool has_sound = doc["sound_id"].is<int>();
    int sound_id = has_sound ? (int)doc["sound_id"] : plan::SOUND_NONE;
    int volume = doc["volume"].is<int>() ? (int)doc["volume"] : -1;  // -1 = svc().volume
    bool relay = doc["relay"] | false;
    int relay_ms = doc["relay_ms"] | svc().relay_ms;
    strlcpy(s_pending_play.label, doc["label"] | "", sizeof(s_pending_play.label));

    // ref-дедуп: событие уже отработало сегодня — команда игнорируется (§6.2)
    plan::Ref ref;
    ref.date[0] = 0;
    ref.t = -1;
    ref.eid = 0;
    bool has_ref = false;
    if (doc["ref"].is<JsonObject>()) {
        JsonObject r = doc["ref"];
        strlcpy(ref.date, r["date"] | "", sizeof(ref.date));
        ref.t = r["t"] | -1;
        ref.eid = r["eid"] | 0;
        has_ref = ref.date[0] && ref.t >= 0;
        if (has_ref && plan::is_ref_served(ref)) {
            ack_play(cmd_id, false, 0, 0, "событие уже отработано (дубликат ref)");
            char data[160];
            snprintf(data, sizeof(data), "{\"ref\":{\"date\":\"%s\",\"t\":%d}}", ref.date,
                     (int)ref.t);
            logbuf::add(logbuf::EV_BELL_SKIP, "дубликат ref, игнорируется", true, data);
            return;
        }
    }

    if (audio::mode() == audio::Mode::ALARM) {
        ack_play(cmd_id, false, 0, 0, "занято тревогой");
        return;
    }

    int64_t now = timectl::now_ms();
    int64_t delta = at - now;  // «at − локальное время в момент получения»

    bool synced = timectl::sntp_synced();
    bool precise = synced && delta >= -250 && delta <= 1000;

    if (precise) {
        // точный запуск таймером в `at` (спец. §5.3)
        s_pending_play.active = true;
        s_pending_play.at_ms = at;
        s_pending_play.sound_id = sound_id;
        s_pending_play.volume = volume;
        s_pending_play.relay = relay;
        s_pending_play.relay_ms = relay_ms;
        s_pending_play.ref = ref;
        strlcpy(s_pending_play.cmd_id, cmd_id, sizeof(s_pending_play.cmd_id));
        if (has_ref) plan::mark_ref_served(ref);  // fallback больше не нужен
        ack_play(cmd_id, true, delta, at);
    } else {
        // запуск немедленно
        bool ok = sound_id >= plan::SOUND_EMBEDDED ? audio::play_bell(sound_id, volume) : true;
        if (ok && relay && svc().relay_enabled) {
            relayctl::pulse((uint32_t)(relay_ms > 0 ? relay_ms : svc().relay_ms));
        }
        if (has_ref) {
            plan::mark_ref_served(ref);
        }
        char data[224];
        snprintf(data, sizeof(data), "{\"id\":%d,\"src\":\"server\",\"immediate\":true}",
                 (int)sound_id);
        logbuf::add(logbuf::EV_BELL_PLAY, s_pending_play.label, ok, data);
        ack_play(cmd_id, ok, delta, timectl::now_ms(), ok ? nullptr : "audio busy");
    }
}

}  // namespace

// ---- диспетчер ----

void handle(const char* cmd_type, const uint8_t* payload, size_t len) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, payload, len);
    if (err) return;  // неизвестный формат — игнорируем

    const char* cmd_id = doc["cmd_id"] | "";

    if (strcmp(cmd_type, "config") == 0) {
        handle_config(doc);  // у config нет cmd_id — ack не отправляется
        return;
    }
    if (strcmp(cmd_type, "sync") == 0) {
        int version = doc["version"] | 0;
        bool force = doc["force"] | false;
        ack(cmd_id, "sync", true);
        SyncReq req{};
        req.req = Req::SYNC;
        req.force = force;
        req.version = version;
        strlcpy(req.cmd_id, cmd_id, sizeof(req.cmd_id));
        strlcpy(req.type, "sync", sizeof(req.type));
        if (s_sync_queue) xQueueSend(s_sync_queue, &req, 0);
        return;
    }
    if (strcmp(cmd_type, "play") == 0) {
        handle_play(doc, cmd_id);
        return;
    }
    if (strcmp(cmd_type, "stop") == 0) {
        audio::stop_bell();  // тревогу не трогает (спец. §5.4)
        ack(cmd_id, "stop", true);
        return;
    }
    if (strcmp(cmd_type, "alarm") == 0) {
        const char* state = doc["state"] | "";
        if (strcmp(state, "on") == 0) {
            // без sound_id или 0 — встроенный сигнал тревоги (спец. §5.5)
            int id = doc["sound_id"].is<int>() ? (int)doc["sound_id"] : plan::SOUND_EMBEDDED;
            audio::alarm_on(id);
            ack(cmd_id, "alarm", true);
        } else if (strcmp(state, "off") == 0) {
            audio::alarm_off();
            ack(cmd_id, "alarm", true);
        } else {
            ack(cmd_id, "alarm", false, "неизвестное state");
        }
        return;
    }
    if (strcmp(cmd_type, "relay") == 0) {
        const char* state = doc["state"] | "";
        int ms = doc["ms"] | svc().relay_ms;
        if (strcmp(state, "pulse") == 0) {
            relayctl::pulse((uint32_t)(ms > 0 ? ms : svc().relay_ms));
            ack(cmd_id, "relay", true);
        } else if (strcmp(state, "on") == 0) {
            relayctl::on();
            ack(cmd_id, "relay", true);
        } else if (strcmp(state, "off") == 0) {
            relayctl::off();
            ack(cmd_id, "relay", true);
        } else {
            ack(cmd_id, "relay", false, "неизвестное state");
        }
        return;
    }
    if (strcmp(cmd_type, "audio") == 0) {
        const char* state = doc["state"] | "";
        if (strcmp(state, "on") == 0) {
            rtp::SessionParams p;
            memset(&p, 0, sizeof(p));
            strlcpy(p.session, doc["session"] | "", sizeof(p.session));
            const char* mode = doc["mode"] | "unicast";
            p.group[0] = 0;
            if (strcmp(mode, "multicast") == 0) {
                strlcpy(p.group, doc["group"] | "", sizeof(p.group));
            }
            p.port = doc["port"] | svc().audio_port;
            p.rate = doc["rate"] | svc().audio_rate;
            p.ssrc = doc["ssrc"] | 0;
            if (audio::mode() == audio::Mode::ALARM) {
                // спец. §6.1: при тревоге сессия игнорируется (ack даём, старт не делаем)
                ack(cmd_id, "audio", true, nullptr);
                logbuf::add(logbuf::EV_AUDIO_ON, "live отклонён: активна тревога", true, nullptr);
                return;
            }
            bool ok = audio::live_start(p);
            if (ok) logbuf::add(logbuf::EV_AUDIO_ON, "live-сессия открыта", true, nullptr);
            ack(cmd_id, "audio", ok, ok ? nullptr : "не удалось открыть порт");
        } else if (strcmp(state, "off") == 0) {
            audio::live_stop();
            ack(cmd_id, "audio", true);
        } else {
            ack(cmd_id, "audio", false, "неизвестное state");
        }
        return;
    }
    if (strcmp(cmd_type, "restart") == 0) {
        ack(cmd_id, "restart", true);
        net::schedule_restart(500);  // спец. §5.8: перезагрузка через ~500 мс
        return;
    }
    // неизвестный тип команды — игнорируем (обратная совместимость, спец. §5)
}

// ---- sync-задача (HTTP-загрузки не в контексте MQTT) ----

void sync_worker_task_entry(void*) {
    esp_task_wdt_add(nullptr);
    SyncReq req;
    for (;;) {
        esp_task_wdt_reset();
        if (xQueueReceive(s_sync_queue, &req, pdMS_TO_TICKS(1000)) != pdTRUE) continue;
        if (req.req == Req::SYNC) {
            int ver = storage::sync_bundle(req.force, req.version);
            if (ver > 0) {
                // после применения пакета обновить статус (bundle/cache_ids)
                net::mark_status_dirty();
            }
            // ack отправлен при приёме команды; результат — через status.bundle
        }
    }
}

bool init_sync_task() {
    s_sync_queue = xQueueCreate(4, sizeof(SyncReq));
    if (!s_sync_queue) return false;
    return xTaskCreatePinnedToCore(sync_worker_task_entry, "sync_worker", 8192, nullptr,
                                   configMAX_PRIORITIES - 4, nullptr, 0) == pdPASS;
}

}  // namespace cmds
