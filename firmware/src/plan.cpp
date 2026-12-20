// ============================================================================
// plan.cpp — разбор bundle (ArduinoJson c PSRAM-аллокатором), разрешение
// шаблона дня и конечный автомат событий локального планировщика (§6.2).
// ============================================================================
#include "plan.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <LittleFS.h>
#include <algorithm>
#include <esp_heap_caps.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

#include "audio.h"
#include "config.h"
#include "logbuf.h"
#include "net.h"
#include "relayctl.h"
#include "settings.h"
#include "storage.h"
#include "timectl.h"

namespace plan {

namespace {

// --- аллокатор PSRAM: bundle может быть большим (400 дней + шаблоны) ---
class PsramAllocator : public ArduinoJson::Allocator {
   public:
    void* allocate(size_t size) override {
        return heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    void deallocate(void* p) override { heap_caps_free(p); }
    void* reallocate(void* p, size_t size) override {
        return heap_caps_realloc(p, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
};
PsramAllocator s_psram_alloc;

PlanModel s_model;
SemaphoreHandle_t s_mutex = nullptr;
int64_t s_resolved_day = INT64_MIN;  // для какого дня разрешён шаблон
int16_t s_today_tid = NO_TEMPLATE;
bool s_today_exists = false;
// КОПИЯ событий сегодняшнего шаблона (снимок под мьютексом): планировщик
// работает с копией, чтобы не читать модель во время её замены sync-задачей
std::vector<PlanEvent> s_today;

// состояние событий на сегодня
enum class EvState : uint8_t { PENDING, WAITING, FIRED, SKIPPED };
std::vector<EvState> s_states;
std::vector<int64_t> s_deadlines;
int64_t s_states_day = INT64_MIN;

// ref-дедуп: mark/is served по (дата, t). eid сервера может не совпадать
// с локальными индексами событий, поэтому уникальность — (date, t).
struct ServedRef {
    char date[12];
    int32_t t;
    int32_t eid;
};
std::vector<ServedRef> s_served;

void ensure_mutex() {
    if (!s_mutex) s_mutex = xSemaphoreCreateMutex();
}

// запись календаря на сутки: true — найдена (в т.ч. -1 = «без звонков»)
bool day_entry(const PlanModel& m, int64_t day_index, int16_t* out_tid) {
    char date[12];
    timectl::local_date_str(day_index, date, sizeof(date));
    int y, mo, d;
    if (sscanf(date, "%d-%d-%d", &y, &mo, &d) != 3) return false;
    int32_t ymd = (int32_t)y * 10000 + mo * 100 + d;
    for (auto& e : m.days) {
        if (e.first == ymd) {
            *out_tid = e.second;
            return true;
        }
    }
    return false;
}

void resolve_today() {
    int64_t day = timectl::local_day_index();
    int16_t tid = NO_TEMPLATE;
    bool exists = false;
    std::vector<PlanEvent> events;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        if (!s_model.templates.empty()) {
            if (day_entry(s_model, day, &tid)) {
                exists = true;
            } else {
                // weekday в bundle — ISO-нумерация: 0=пн..6=вс (спец. §8)
                tid = s_model.weekday[timectl::local_weekday_iso(day)];
                exists = (tid != NO_TEMPLATE);
            }
        }
        if (exists && tid != NO_TEMPLATE) {
            for (auto& t : s_model.templates) {
                if (t.id == tid) {
                    events = t.events;
                    break;
                }
            }
        }
        xSemaphoreGive(s_mutex);
    }
    s_resolved_day = day;
    s_today_tid = tid;
    s_today_exists = exists;
    s_today = std::move(events);
}

const PlanTemplate* today_template() {
    if (s_resolved_day != timectl::local_day_index()) resolve_today();
    if (s_today_tid == NO_TEMPLATE) return nullptr;
    return template_by_id(s_today_tid);
}

// локальный запуск события: звук + импульс реле (спец. §6.2)
void fire_local(const PlanEvent& ev, const char* reason) {
    char data[192];
    if (ev.relay && svc().relay_enabled) relayctl::pulse(svc().relay_ms);
    if (ev.sound_id == plan::SOUND_NONE) {
        // bundle sound=null — только реле (спец. §8)
        snprintf(data, sizeof(data), "{\"reason\":\"%s\",\"relay\":true}", reason);
        logbuf::add(logbuf::EV_BELL_PLAY, ev.label, true, data);
        return;
    }
    audio::play_bell(ev.sound_id, -1);  // 0 = встроенный звонок (спец. §8); громкость из svc
    snprintf(data, sizeof(data), "{\"id\":%d,\"reason\":\"%s\",\"src\":\"local\"}",
             (int)ev.sound_id, reason);
    logbuf::add(logbuf::EV_BELL_PLAY, ev.label, true, data);
}

}  // namespace

// ---- публичный API ----

bool parse_and_store(const uint8_t* data, size_t len, int* version_out) {
    ensure_mutex();
    JsonDocument doc(&s_psram_alloc);
    DeserializationError err = deserializeJson(doc, data, len);
    if (err) return false;
    int ver = doc["version"] | 0;
    if (ver <= 0) return false;

    PlanModel m;
    m.version = ver;
    m.tz_offset_min = doc["tz_offset_min"] | 180;
    m.alarm_sound = doc["alarm_sound"].isNull() ? SOUND_EMBEDDED : (doc["alarm_sound"] | SOUND_EMBEDDED);
    for (int i = 0; i < 7; i++) m.weekday[i] = NO_TEMPLATE;
    JsonObject wd = doc["weekday"].as<JsonObject>();
    if (wd) {
        for (JsonPair kv : wd) {
            int idx = atoi(kv.key().c_str());
            if (idx < 0 || idx > 6) continue;
            if (kv.value().isNull()) continue;
            m.weekday[idx] = (int16_t)(kv.value() | 0);
        }
    }
    if (doc["sounds"].is<JsonArray>()) {
        for (JsonObject s : doc["sounds"].as<JsonArray>()) {
            PlanSound ps;
            ps.id = s["id"] | 0;
            strlcpy(ps.file, s["file"] | "", sizeof(ps.file));
            ps.size = s["size"] | 0;
            strlcpy(ps.sha256, s["sha256"] | "", sizeof(ps.sha256));
            ps.duration = s["duration"] | 0.0f;
            if (ps.id > 0 && ps.file[0]) m.sounds.push_back(ps);
        }
    }
    if (doc["templates"].is<JsonArray>()) {
        JsonArray templates = doc["templates"].as<JsonArray>();
        for (JsonObject t : templates) {
            PlanTemplate pt;
            pt.id = t["id"] | 0;
            strlcpy(pt.name, t["name"] | "", sizeof(pt.name));
            if (t["events"].is<JsonArray>()) {
                JsonArray events = t["events"].as<JsonArray>();
                for (JsonObject e : events) {
                    PlanEvent pe;
                    pe.t = e["t"] | -1;
                    if (pe.t < 0 || pe.t >= 86400) continue;
                    strlcpy(pe.kind, e["kind"] | "custom", sizeof(pe.kind));
                    strlcpy(pe.label, e["label"] | "", sizeof(pe.label));
                    // sound: 0 — встроенный звонок; null — только реле (спец. §8)
                    pe.sound_id =
                        e["sound"].isNull() ? SOUND_NONE : (e["sound"] | SOUND_EMBEDDED);
                    pe.relay = e["relay"] | false;
                    pt.events.push_back(pe);
                }
            }
            std::sort(pt.events.begin(), pt.events.end(),
                      [](const PlanEvent& a, const PlanEvent& b) { return a.t < b.t; });
            m.templates.push_back(pt);
        }
    }
    if (doc["days"].is<JsonObject>()) {
        for (JsonPair kv : doc["days"].as<JsonObject>()) {
            int y, mo, d;
            if (sscanf(kv.key().c_str(), "%d-%d-%d", &y, &mo, &d) != 3) continue;
            int16_t tid = kv.value().isNull() ? NO_TEMPLATE : (int16_t)(kv.value() | 0);
            m.days.push_back({(int32_t)y * 10000 + mo * 100 + d, tid});
        }
    }

    // tz_offset_min из пакета применяется сразу (спец. §8)
    timectl::set_tz_offset_min(m.tz_offset_min);

    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(500)) == pdTRUE) {
        s_model = std::move(m);
        xSemaphoreGive(s_mutex);
    }
    resolve_today();
    s_states_day = INT64_MIN;  // планировщик пересоздаст состояния
    if (version_out) *version_out = ver;
    return true;
}

bool load_from_fs() {
    std::vector<uint8_t> buf;
    if (!storage::read_bundle_file(buf)) return false;
    int ver = 0;
    return parse_and_store(buf.data(), buf.size(), &ver);
}

const PlanModel* model() { return &s_model; }
int version() { return s_model.version; }

int16_t resolve_template_id(int64_t day_index) {
    PlanModel m;
    ensure_mutex();
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        m = s_model;
        xSemaphoreGive(s_mutex);
    }
    int16_t tid = NO_TEMPLATE;
    if (!m.templates.empty()) {
        if (!day_entry(m, day_index, &tid)) {
            // ISO-нумерация weekday (спец. §8): 0=пн..6=вс
            tid = m.weekday[timectl::local_weekday_iso(day_index)];
        }
    }
    return tid;
}

const PlanTemplate* template_by_id(int16_t id) {
    ensure_mutex();
    for (auto& t : s_model.templates) {
        if (t.id == id) return &t;
    }
    return nullptr;
}

bool is_ref_served(const Ref& r) {
    ensure_mutex();
    for (auto& s : s_served) {
        if (s.t == r.t && strcmp(s.date, r.date) == 0) return true;
    }
    return false;
}

void mark_ref_served(const Ref& r) {
    ensure_mutex();
    for (auto& s : s_served) {
        if (s.t == r.t && strcmp(s.date, r.date) == 0) return;
    }
    ServedRef s;
    strlcpy(s.date, r.date, sizeof(s.date));
    s.t = r.t;
    s.eid = r.eid;
    s_served.push_back(s);
}

void reset_day_state() {
    ensure_mutex();
    s_served.clear();
    s_states.clear();
    s_deadlines.clear();
    s_states_day = INT64_MIN;
    s_resolved_day = INT64_MIN;
}

bool sound_file_path(int id, char* out, size_t n) {
    ensure_mutex();
    for (auto& s : s_model.sounds) {
        if (s.id == id) {
            snprintf(out, n, "/snd/%s", s.file);
            return LittleFS.exists(out);
        }
    }
    return false;
}

int64_t next_event_in_ms() {
    const PlanTemplate* t = today_template();
    if (!t) return -1;
    int64_t now = timectl::now_ms();
    int64_t day = timectl::local_day_index();
    int64_t best = -1;
    for (auto& ev : t->events) {
        int64_t T = timectl::event_utc_ms(day, ev.t);
        if (T > now && (best < 0 || T - now < best)) best = T - now;
    }
    return best;
}

void scheduler_tick() {
    ensure_mutex();
    int64_t day = timectl::local_day_index();

    if (s_resolved_day != day) resolve_today();

    const std::vector<PlanEvent>* t = nullptr;
    if (s_today_tid != NO_TEMPLATE && s_today_exists) t = &s_today;

    if (s_states_day != day) {
        // новый день или сменён bundle: пересоздаём состояния
        s_served.clear();
        s_states.clear();
        s_deadlines.clear();
        if (t) {
            s_states.assign(t->size(), EvState::PENDING);
            s_deadlines.assign(t->size(), 0);
        }
        s_states_day = day;
        if (!t) return;
    }
    if (!t || s_states.size() != t->size()) return;

    int64_t now = timectl::now_ms();
    int64_t boot_ms = storage::boot_utc_ms();
    bool server_alive = net::server_alive();
    char today[12];
    timectl::local_date_str(day, today, sizeof(today));

    for (size_t i = 0; i < t->size(); i++) {
        const PlanEvent& ev = (*t)[i];
        int64_t T = timectl::event_utc_ms(day, ev.t);
        switch (s_states[i]) {
            case EvState::PENDING: {
                // защита от повтора после ребута (спец. §6.2)
                if (T + SCHED_BOOT_SKIP_MS < boot_ms) {
                    s_states[i] = EvState::SKIPPED;
                    char data[96];
                    snprintf(data, sizeof(data), "{\"t\":%d,\"reason\":\"boot\"}", (int)ev.t);
                    logbuf::add(logbuf::EV_BELL_SKIP, ev.label, true, data);
                    break;
                }
                if (T <= now) {
                    Ref r;
                    strlcpy(r.date, today, sizeof(r.date));
                    r.t = ev.t;
                    r.eid = 0;
                    if (is_ref_served(r)) {
                        // сервер уже прислал play с этим ref (команда пришла до T)
                        s_states[i] = EvState::FIRED;
                    } else if (server_alive) {
                        // сервер жив: ждём play до T + 1.5 c (спец. §6.2)
                        s_states[i] = EvState::WAITING;
                        s_deadlines[i] = T + SCHED_SERVER_WAIT_MS;
                    } else {
                        // сервер мёртв/автономия: звоним локально точно в T
                        s_states[i] = EvState::FIRED;
                        mark_ref_served(r);
                        fire_local(ev, "offline");
                    }
                }
                break;
            }
            case EvState::WAITING: {
                Ref r;
                strlcpy(r.date, today, sizeof(r.date));
                r.t = ev.t;
                r.eid = 0;
                if (is_ref_served(r)) {
                    s_states[i] = EvState::FIRED;  // команда сервера пришла вовремя
                } else if (now >= s_deadlines[i]) {
                    s_states[i] = EvState::FIRED;
                    mark_ref_served(r);
                    fire_local(ev, "no_server_cmd");
                }
                break;
            }
            default:
                break;
        }
    }
}

int alarm_sound_id() {
    ensure_mutex();
    int id = SOUND_EMBEDDED;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        id = s_model.alarm_sound;
        xSemaphoreGive(s_mutex);
    }
    return id;
}

void cache_ids(std::vector<int>& out) {
    ensure_mutex();
    out.clear();
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        for (auto& s : s_model.sounds) {
            char path[96];
            snprintf(path, sizeof(path), "/snd/%s", s.file);
            if (LittleFS.exists(path)) out.push_back(s.id);
        }
        xSemaphoreGive(s_mutex);
    }
}

void today_events(std::vector<PlanEvent>& out, bool* has_day) {
    ensure_mutex();
    if (s_resolved_day != timectl::local_day_index()) resolve_today();
    out = s_today;
    if (has_day) *has_day = s_today_tid != NO_TEMPLATE;
}

}  // namespace plan
