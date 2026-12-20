// ============================================================================
// net.cpp — Ethernet + MQTT + телеметрия + автономный режим.
//
// Автономный режим (спец. §6.3): вход — LWT сервера {"online":false}
// (немедленно), отсутствие heartbeat дольше 30 с ИЛИ потеря связи с брокером;
// выход — heartbeat с online:true получен. Переходы логируются, статус — retained.
//
// Heartbeat-контроль: если часы контроллера синхронизированы — сравниваем ts
// из payload с локальным временем (retained после простоя сервера честно
// «протухает»); пока часы не синхронизированы — считаем возраст от момента
// приёма (лучше, чем ничего).
// ============================================================================
#include "net.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <ETH.h>
#include <esp_task_wdt.h>
#include <esp_sntp.h>
#include <mqtt_client.h>
#include <Network.h>

#include <LittleFS.h>
#include <WiFi.h>  // WiFi.onEvent / ARDUINO_EVENT_ETH_* (как в примерах LilyGO)

#include "audio.h"
#include "cmds.h"
#include "config.h"
#include "logbuf.h"
#include "otaupd.h"
#include "plan.h"
#include "relayctl.h"
#include "settings.h"
#include "storage.h"
#include "timectl.h"

namespace net {

namespace {

volatile NetMqttState s_mqtt_state = NetMqttState::INIT;
volatile bool s_eth_link = false;
volatile bool s_eth_got_ip = false;
esp_mqtt_client_handle_t s_mqtt = nullptr;
char s_topic_status[96] = "";
char s_topic_log[96] = "";
char s_topic_ack[96] = "";
char s_topic_cmd_prefix[96] = "";
char s_topic_hb[96] = "";

// heartbeat (спец. §3): {"online":true,"ts":...,"version":N} каждые 10 с;
// LWT сервера {"online":false} — «сервер остановился», offline немедленно
int64_t s_hb_ts_ms = 0;       // ts из payload
int64_t s_hb_recv_ms = 0;     // локальное время приёма
int64_t s_hb_mono_ms = 0;     // millis() при приёма
bool s_hb_ever = false;
volatile bool s_hb_online = true;  // последний heartbeat с online:true? (MQTT-задача/тик)

// автономный режим
bool s_offline = false;

// статус
bool s_status_dirty = true;
int64_t s_last_status_ms = 0;

// отложенный рестарт
int64_t s_restart_at_ms = 0;

// IP хранится как строка: обновляется в колбэке события, читается в тике
char s_ip[16] = "";

void build_topics() {
    snprintf(s_topic_status, sizeof(s_topic_status), "%s/node/%s/status", st().mqtt_base,
             st().node);
    snprintf(s_topic_log, sizeof(s_topic_log), "%s/node/%s/log", st().mqtt_base, st().node);
    snprintf(s_topic_ack, sizeof(s_topic_ack), "%s/node/%s/ack", st().mqtt_base, st().node);
    snprintf(s_topic_cmd_prefix, sizeof(s_topic_cmd_prefix), "%s/cmd/%s/", st().mqtt_base,
             st().node);
    snprintf(s_topic_hb, sizeof(s_topic_hb), "%s/heartbeat", st().mqtt_base);
}

// --- статус-JSON (спец. §4.1) ---
void build_status(char* buf, size_t n) {
    JsonDocument doc;
    doc["online"] = s_mqtt_state == NetMqttState::CONNECTED;
    doc["node"] = st().node;
    doc["fw"] = FW_VERSION;
    doc["boot"] = boot_count();
    doc["ip"] = s_ip;
    doc["uptime"] = millis() / 1000;
    doc["heap"] = (uint32_t)ESP.getFreeHeap();
    float t = temperatureRead();
    doc["temp"] = roundf(t * 10.0f) / 10.0f;
    doc["link"] = s_eth_link;
    doc["rtc"] = timectl::rtc_present() && timectl::rtc_time_valid();
    int32_t off = timectl::rtc_offset_ms();
    if (off != INT32_MIN) doc["rtc_offset_ms"] = off;
    doc["time_synced"] = timectl::sntp_synced();
    doc["relay"] = relayctl::is_on();
    doc["playing"] = audio::mode_str();
    doc["bundle"] = plan::version();
    doc["volume"] = svc().volume;
    JsonArray ids = doc["cache_ids"].to<JsonArray>();
    std::vector<int> cids;
    plan::cache_ids(cids);
    for (int id : cids) ids.add(id);
    doc["cache_free"] = (uint32_t)storage::fs_free_bytes();
    doc["offline"] = s_offline;
    serializeJson(doc, buf, n);
}

// --- обработка входящих сообщений ---
void on_message(const char* topic, const uint8_t* payload, size_t len) {
    if (strncmp(topic, s_topic_cmd_prefix, strlen(s_topic_cmd_prefix)) == 0) {
        const char* cmd = topic + strlen(s_topic_cmd_prefix);
        cmds::handle(cmd, payload, len);
        return;
    }
    if (strcmp(topic, s_topic_hb) == 0) {
        JsonDocument doc;
        if (deserializeJson(doc, payload, len) == DeserializationError::Ok) {
            // LWT сервера {"online":false} — «сервер остановился» (спец. §3):
            // сразу считаем сервер мёртвым; у такого сообщения нет ts,
            // момент последнего сердцебиения не обновляется
            bool online = doc["online"].isNull() ? true : (bool)doc["online"];
            if (online && !doc["ts"].isNull()) {
                s_hb_online = true;
                s_hb_ts_ms = doc["ts"] | (long long)0;
                s_hb_recv_ms = timectl::now_ms();
                s_hb_mono_ms = millis();
                s_hb_ever = true;
            } else {
                s_hb_online = false;
            }
        }
        return;
    }
    // прочие топики (чужие команды и т.п.) — игнорируем (спец. §5)
}

void mqtt_event(void* handler_args, esp_event_base_t base, int32_t event_id, void* event_data) {
    esp_mqtt_event_handle_t ev = (esp_mqtt_event_handle_t)event_data;
    switch ((esp_mqtt_event_id_t)event_id) {
        case MQTT_EVENT_CONNECTED: {
            s_mqtt_state = NetMqttState::CONNECTED;
            // подписки (спец. §1): heartbeat + собственные команды
            esp_mqtt_client_subscribe(s_mqtt, s_topic_hb, 1);
            char cmd_topic[112];
            snprintf(cmd_topic, sizeof(cmd_topic), "%s/cmd/%s/#", st().mqtt_base, st().node);
            esp_mqtt_client_subscribe(s_mqtt, cmd_topic, 1);
            // статус online retained сразу — перекрывает LWT
            s_status_dirty = true;
            s_last_status_ms = 0;
            break;
        }
        case MQTT_EVENT_DISCONNECTED:
            s_mqtt_state = NetMqttState::DISCONNECTED;
            break;
        case MQTT_EVENT_DATA: {
            // длинные сообщения приходят по кускам; наши (heartbeat/команды) — < 4 КБ
            if (ev->current_data_offset == 0 && ev->total_data_len == ev->data_len) {
                char topic[160];
                size_t tl = ev->topic_len < sizeof(topic) - 1 ? ev->topic_len : sizeof(topic) - 1;
                memcpy(topic, ev->topic, tl);
                topic[tl] = 0;
                on_message(topic, (const uint8_t*)ev->data, ev->data_len);
            }
            break;
        }
        case MQTT_EVENT_SUBSCRIBED:
        case MQTT_EVENT_PUBLISHED:
        case MQTT_EVENT_BEFORE_CONNECT:
            break;
        default:
            break;
    }
}

// --- события Ethernet (пример LilyGO: через WiFi.onEvent) ---
void eth_event(WiFiEvent_t event, WiFiEventInfo_t info) {
    switch (event) {
        case ARDUINO_EVENT_ETH_START:
            ETH.setHostname(st().node[0] ? st().node : "schoolbell");
            break;
        case ARDUINO_EVENT_ETH_CONNECTED:
            s_eth_link = true;
            break;
        case ARDUINO_EVENT_ETH_GOT_IP:
            s_eth_got_ip = true;
            strlcpy(s_ip, ETH.localIP().toString().c_str(), sizeof(s_ip));
            s_status_dirty = true;
            // SNTP стартует при появлении сети
            timectl::sntp_start(svc().ntp);
            if (!s_mqtt) mqtt_begin();
            break;
        case ARDUINO_EVENT_ETH_DISCONNECTED:
            s_eth_link = false;
            s_status_dirty = true;
            break;
        case ARDUINO_EVENT_ETH_STOP:
            s_eth_link = false;
            s_eth_got_ip = false;
            break;
        default:
            break;
    }
}

void set_offline(bool v) {
    if (s_offline == v) return;
    s_offline = v;
    if (v) {
        logbuf::add(logbuf::EV_OFFLINE_ENTER, "переход в автономный режим", true, nullptr);
    } else {
        logbuf::add(logbuf::EV_OFFLINE_EXIT, "выход из автономного режима", true, nullptr);
    }
    s_status_dirty = true;
}

}  // namespace

// ---- публичный API ----

void eth_begin() {
    WiFi.onEvent(eth_event);
    // сигнатура ядра 3.x (пример LilyGO MQTTClient): phy, addr, cs, irq, rst,
    // spi_host, sclk, miso, mosi
    ETH.begin(ETH_PHY_W5500, ETH_ADDR, ETH_CS_PIN, ETH_INT_PIN, ETH_RST_PIN, SPI3_HOST,
              ETH_SCLK_PIN, ETH_MISO_PIN, ETH_MOSI_PIN);
    // статический адрес — ПОСЛЕ begin (как в примере StaticIPAddress);
    // DNS = шлюз (иначе SNTP-имя не разрешится при статике)
    if (!st().dhcp) {
        IPAddress ip(st().ip), gw(st().gw), mask(st().mask), dns(st().gw);
        ETH.config(ip, gw, mask, dns);
    }
}

bool eth_link() { return s_eth_link; }
bool eth_got_ip() { return s_eth_got_ip; }
String ip_str() { return String(s_ip); }

void mqtt_begin() {
    if (s_mqtt) return;
    if (!st().node[0]) return;  // без node топики не определены — не подключаемся
    build_topics();

    char uri[192];
    snprintf(uri, sizeof(uri), "mqtt://%s:%u", st().mqtt_host, st().mqtt_port);

    esp_mqtt_client_config_t cfg = {};
    cfg.broker.address.uri = uri;
    cfg.credentials.username = st().mqtt_user[0] ? st().mqtt_user : nullptr;
    cfg.credentials.authentication.password = st().mqtt_pass[0] ? st().mqtt_pass : nullptr;
    cfg.credentials.client_id = st().node;
    cfg.session.last_will.topic = s_topic_status;
    cfg.session.last_will.msg = "{\"online\":false}";
    cfg.session.last_will.msg_len = (int)strlen("{\"online\":false}");
    cfg.session.last_will.qos = 1;
    cfg.session.last_will.retain = 1;
    cfg.session.keepalive = MQTT_KEEPALIVE_S;
    cfg.buffer.size = MQTT_BUFFER_SIZE;
    cfg.buffer.out_size = MQTT_OUT_BUFFER_SIZE;
    cfg.task.stack_size = 6144;
    cfg.network.reconnect_timeout_ms = 5000;

    s_mqtt = esp_mqtt_client_init(&cfg);
    esp_mqtt_client_register_event(s_mqtt, MQTT_EVENT_ANY, mqtt_event, nullptr);
    s_mqtt_state = NetMqttState::CONNECTING;
    esp_mqtt_client_start(s_mqtt);
}

NetMqttState mqtt_state() { return s_mqtt_state; }

bool server_alive() {
    // явный «сервер остановился» (LWT {"online":false}) — offline немедленно (§3)
    if (s_hb_ever && !s_hb_online) return false;
    if (!s_hb_ever) return false;
    if (timectl::sntp_synced()) {
        // часы точны: считаем возраст по содержимому heartbeat (retained честно
        // отражает простой сервера)
        return (timectl::now_ms() - s_hb_ts_ms) <= HEARTBEAT_TIMEOUT_MS;
    }
    // часы не синхронизированы: возраст от момента приёма
    return (millis() - s_hb_mono_ms) <= HEARTBEAT_TIMEOUT_MS;
}

int64_t last_hb_ts_ms() { return s_hb_ts_ms; }
int64_t last_hb_local_ms() { return s_hb_recv_ms; }

bool publish_status(const char* json, size_t len) {
    if (!s_mqtt || s_mqtt_state != NetMqttState::CONNECTED) return false;
    return esp_mqtt_client_publish(s_mqtt, s_topic_status, json, (int)len, 1, 1) >= 0;
}

bool publish_log(const char* json, size_t len) {
    if (!s_mqtt || s_mqtt_state != NetMqttState::CONNECTED) return false;
    return esp_mqtt_client_publish(s_mqtt, s_topic_log, json, (int)len, 1, 0) >= 0;
}

bool publish_ack(const char* json, size_t len) {
    if (!s_mqtt || s_mqtt_state != NetMqttState::CONNECTED) return false;
    return esp_mqtt_client_publish(s_mqtt, s_topic_ack, json, (int)len, 1, 0) >= 0;
}

void mark_status_dirty() { s_status_dirty = true; }

void schedule_restart(int delay_ms) { s_restart_at_ms = millis() + delay_ms; }

void tick() {
    esp_task_wdt_reset();

    // --- отложенный рестарт ---
    if (s_restart_at_ms != 0 && (int64_t)(millis() - s_restart_at_ms) >= 0) {
        s_restart_at_ms = 0;
        ESP.restart();
    }

    // --- OTA ---
    otaupd::handle();

    // --- SNTP: после синхронизации обновить RTC (см. timectl::sntp_poll) ---
    timectl::sntp_poll();

    // --- автономный режим (спец. §6.3) ---
    bool connected = s_mqtt_state == NetMqttState::CONNECTED;
    bool alive = connected && server_alive();
    if (!alive && (s_hb_ever || (int64_t)(millis() / 1000) > HEARTBEAT_TIMEOUT_MS / 1000)) {
        set_offline(true);
    } else if (alive) {
        set_offline(false);
    }

    // --- статус: по таймеру status_interval и при изменениях ---
    int64_t now = millis();
    int interval = svc().status_interval > 2 ? svc().status_interval : DEFAULT_STATUS_INTERVAL;
    if (s_status_dirty || (connected && now - s_last_status_ms >= (int64_t)interval * 1000)) {
        static char buf[1600];
        build_status(buf, sizeof(buf));
        if (publish_status(buf, strlen(buf))) {
            s_status_dirty = false;
            s_last_status_ms = now;
        }
    }

    // --- журнал: батчи при подключении ---
    logbuf::flush();
}

// доступ к состоянию из модулей-помощников (для build_status)
}  // namespace net
