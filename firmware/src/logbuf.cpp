// ============================================================================
// logbuf.cpp — очередь событий журнала + персистентность + батч-отправка.
//
// Дизайн: каждое событие — одна JSON-строка. Очередь несбитых событий
// хранится в RAM (кольцевой FIFO) и зеркалируется в файл /log_pend.ndjson:
//  - при добавлении событие дописывается в конец файла;
//  - после успешной отправки батча файл переписывается остатком очереди.
// Файл ограничен LOG_FILE_MAX_BYTES: при переполнении старая половина
// отбрасывается (журнал — не критичные данные).
// ============================================================================
#include "logbuf.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <LittleFS.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

#include "config.h"
#include "net.h"
#include "timectl.h"

namespace logbuf {
void init_storage();
}

namespace {

SemaphoreHandle_t s_mutex = nullptr;
char** s_queue = nullptr;   // кольцевой FIFO из json-строк
size_t s_count = 0, s_cap = 0, s_head = 0;

void ensure_init() {
    if (s_mutex) return;
    s_mutex = xSemaphoreCreateMutex();
    s_cap = LOG_RAM_MAX;
    s_queue = (char**)calloc(s_cap, sizeof(char*));
}

bool q_push(char* json) {  // принимает владение строкой
    ensure_init();
    bool ok = false;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        size_t idx = (s_head + s_count) % s_cap;
        if (s_count < s_cap) {
            s_queue[idx] = json;
            s_count++;
            ok = true;
        } else {
            // переполнение: выбрасываем самое старое
            free(s_queue[s_head]);
            s_queue[s_head] = json;
            s_head = (s_head + 1) % s_cap;
        }
        xSemaphoreGive(s_mutex);
    }
    if (!ok) free(json);
    return ok;
}

// Сохранить очередь целиком в файл (перезапись после успешной отправки).
void persist_queue_to_file() {
    ensure_init();
    // снимаем копию очереди под мьютексом
    size_t n = 0;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        n = s_count;
        xSemaphoreGive(s_mutex);
    }
    if (n == 0) {
        LittleFS.remove("/log_pend.ndjson");
        return;
    }
    // копируем по индексам
    char** copy = (char**)malloc(n * sizeof(char*));
    if (!copy) return;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        for (size_t i = 0; i < n && i < s_count; i++) {
            copy[i] = s_queue[(s_head + i) % s_cap];
        }
        xSemaphoreGive(s_mutex);
        File f = LittleFS.open("/log_pend.ndjson", FILE_WRITE);
        if (f) {
            for (size_t i = 0; i < n; i++) f.println(copy[i]);
            f.close();
        }
    } else {
        free(copy);
        return;
    }
    free(copy);
}

void persist_line(const char* line) {
    if (!LittleFS.exists("/log_pend.ndjson")) {
        // создадим пустой файл
        File nf = LittleFS.open("/log_pend.ndjson", FILE_WRITE);
        if (nf) nf.close();
    }
    File f = LittleFS.open("/log_pend.ndjson", FILE_READ);
    if (f && f.size() > LOG_FILE_MAX_BYTES) {
        // отбрасываем старую половину файла
        size_t sz = f.size();
        size_t keep = LOG_FILE_MAX_BYTES / 2;
        char* buf = (char*)malloc(keep);
        if (buf && f.seek(sz - keep)) {
            // выровнять на начало строки
            int c;
            while ((c = f.read()) >= 0 && c != '\n') {}
            size_t n = f.readBytes(buf, keep);
            f.close();
            File w = LittleFS.open("/log_pend.ndjson", FILE_WRITE);
            if (w) {
                w.write((uint8_t*)buf, n);
                w.close();
            }
        } else {
            f.close();
            LittleFS.remove("/log_pend.ndjson");
        }
        free(buf);
        f = LittleFS.open("/log_pend.ndjson", FILE_APPEND);
    }
    if (f) {
        f.close();
        f = LittleFS.open("/log_pend.ndjson", FILE_APPEND);
    }
    if (f) {
        f.println(line);
        f.close();
    }
}

void load_pending_file() {
    if (!LittleFS.exists("/log_pend.ndjson")) return;
    File f = LittleFS.open("/log_pend.ndjson", FILE_READ);
    if (!f) return;
    char line[640];
    while (f.available()) {
        int len = f.readBytesUntil('\n', line, sizeof(line) - 1);
        if (len <= 1) continue;
        line[len] = 0;
        // оборванные при сбое записи строки не валидны — пропускаем
        JsonDocument doc;
        if (deserializeJson(doc, line) != DeserializationError::Ok) continue;
        if (!doc["ev"].is<const char*>()) continue;
        q_push(strdup(line));
    }
    f.close();
}

}  // namespace

namespace logbuf {

void init_storage() {
    ensure_init();
    load_pending_file();
}

void add(const char* ev, const char* msg, bool ok, const char* data_json) {
    JsonDocument doc;
    doc["ts"] = (long long)timectl::now_ms();
    doc["ev"] = ev;
    doc["msg"] = msg ? msg : "";
    doc["ok"] = ok;
    if (data_json && *data_json) {
        JsonDocument d2;
        if (deserializeJson(d2, data_json) == DeserializationError::Ok) {
            doc["data"] = d2.as<JsonObject>();
        }
    }
    char* line = (char*)malloc(640);
    if (!line) return;
    size_t n = serializeJson(doc, line, 640);
    if (n >= 639) {  // не влезло — жертвуем msg
        doc.remove("msg");
        n = serializeJson(doc, line, 640);
    }
    (void)n;
    q_push(line);
    persist_line(line);
}

bool flush() {
    if (net::mqtt_state() != net::NetMqttState::CONNECTED) return false;
    ensure_init();

    // снимем «слепок» первых LOG_BATCH_MAX событий (не снимая с очереди)
    char* snap[LOG_BATCH_MAX];
    size_t n = 0;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        n = s_count < LOG_BATCH_MAX ? s_count : LOG_BATCH_MAX;
        for (size_t i = 0; i < n; i++) snap[i] = s_queue[(s_head + i) % s_cap];
        xSemaphoreGive(s_mutex);
    } else {
        return false;
    }
    if (n == 0) return true;

    JsonDocument batch;
    JsonArray arr = batch["events"].to<JsonArray>();
    // набираем батч, следя чтобы сериализованный размер не превысил
    // выходной буфер MQTT (иначе publish не пройдёт и очередь зависнет)
    size_t sent = 0;
    for (size_t i = 0; i < n; i++) {
        JsonDocument doc;
        if (deserializeJson(doc, snap[i]) != DeserializationError::Ok) continue;
        arr.add(doc.as<JsonObject>());
        sent++;
        if (measureJson(batch) > 7000) {
            sent--;
            arr.remove(sent);
            break;
        }
    }
    if (sent == 0) {
        // события не валидны — снимем их с очереди, чтобы не застрять
        if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
            size_t drop = (s_count < n) ? s_count : n;
            for (size_t i = 0; i < drop; i++) {
                free(s_queue[s_head]);
                s_head = (s_head + 1) % s_cap;
                s_count--;
            }
            xSemaphoreGive(s_mutex);
        }
        persist_queue_to_file();
        return true;
    }
    char* buf = (char*)malloc(12288);
    if (!buf) return false;
    size_t len = serializeJson(batch, buf, 12288);
    bool ok = false;
    if (len < 12288) ok = net::publish_log(buf, len);
    free(buf);

    if (!ok) return false;  // события остаются в очереди, попробуем позже

    // успешно: снять отправленные с очереди и переписать файл остатком
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(200)) == pdTRUE) {
        size_t drop = (s_count < sent) ? s_count : sent;
        for (size_t i = 0; i < drop; i++) {
            free(s_queue[s_head]);
            s_head = (s_head + 1) % s_cap;
            s_count--;
        }
        xSemaphoreGive(s_mutex);
    }
    persist_queue_to_file();
    return true;
}

size_t pending() {
    ensure_init();
    size_t n = 0;
    if (xSemaphoreTake(s_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        n = s_count;
        xSemaphoreGive(s_mutex);
    }
    return n;
}

void reset() {
    ensure_init();
    if (xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE) {
        for (size_t i = 0; i < s_count; i++) free(s_queue[(s_head + i) % s_cap]);
        s_count = 0;
        xSemaphoreGive(s_mutex);
    }
    LittleFS.remove("/log_pend.ndjson");
}

}  // namespace logbuf
