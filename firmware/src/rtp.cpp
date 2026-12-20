// ============================================================================
// rtp.cpp — задача приёма RTP + jitter-буфер + подкачка в аудио-поток.
//
// Конвейер:
//   recvfrom (ядро 0) -> проверка RTP (v2, PT=96, ssrc) -> jitter-кольцо
//   -> при открытых «воротах» и достаточном наполнении -> audio::stream_push
//      с темпом реального времени (20 мс порции).
//
// Порядок пакетов: по sequence. Пропуск (потеря UDP) -> вставка тишины на
// время пропущенных кадров. Опоздавший пакет (seq < ожидаемого) — отбрасывается.
// ============================================================================
#include "rtp.h"

#include <Arduino.h>
#include <lwip/sockets.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <lwip/inet.h>
#include <lwip/ip_addr.h>
#include <lwip/igmp.h>

#include "audio.h"
#include "config.h"
#include "logbuf.h"

namespace rtp {

namespace {

constexpr size_t RTP_HEADER_LEN = 12;
constexpr size_t MAX_PAYLOAD = 1600;  // больше 882 байт кадра с запасом

TaskHandle_t s_task = nullptr;
int s_sock = -1;
volatile bool s_active = false;
volatile bool s_finished = false;  // завершилась сама
volatile bool s_gate = false;
char s_session[40] = "";

SessionParams s_params;

// --- статистика буфера наполнения ---
volatile uint32_t s_packets = 0;
int64_t s_last_packet_ms = 0;
int64_t s_first_packet_ms = 0;
bool s_started = false;        // воспроизведение начато
bool s_draining = false;       // после опустошения ждём повторного наполнения
uint32_t s_buffered_bytes = 0; // байт PCM в буфере (оценка)
uint16_t s_expected_seq = 0;
bool s_have_seq = false;
uint32_t s_ssrc = 0;

// jitter-кольцо (байты PCM payload)
uint8_t* s_ring = nullptr;
size_t s_ring_cap = RTP_JITTER_RING_BYTES;
size_t s_ring_head = 0, s_ring_tail = 0, s_ring_used = 0;

void ring_reset() {
    s_ring_head = s_ring_tail = s_ring_used = 0;
    s_buffered_bytes = 0;
}

bool ring_push(const uint8_t* data, size_t n) {
    if (n > s_ring_cap - s_ring_used) return false;  // переполнение — кадр целиком
    for (size_t i = 0; i < n; i++) {
        s_ring[s_ring_head] = data[i];
        s_ring_head = (s_ring_head + 1) % s_ring_cap;
    }
    s_ring_used += n;
    return true;
}

size_t ring_pop(uint8_t* out, size_t n) {
    size_t take = n < s_ring_used ? n : s_ring_used;
    for (size_t i = 0; i < take; i++) {
        out[i] = s_ring[s_ring_tail];
        s_ring_tail = (s_ring_tail + 1) % s_ring_cap;
    }
    s_ring_used -= take;
    return take;
}

void ring_silence(size_t n) {
    // вставка тишины на место потерянных кадров
    static uint8_t zeros[MAX_PAYLOAD];
    memset(zeros, 0, sizeof(zeros));
    while (n) {
        size_t chunk = n > sizeof(zeros) ? sizeof(zeros) : n;
        if (!ring_push(zeros, chunk)) return;
        n -= chunk;
    }
}

// обработать один payload-кадр с учётом sequence-пропусков
void handle_payload(const uint8_t* payload, size_t len, uint16_t seq) {
    if (!s_have_seq) {
        s_have_seq = true;
        s_expected_seq = (uint16_t)(seq + 1);
        ring_push(payload, len);
        s_buffered_bytes += len;
        return;
    }
    uint16_t diff = (uint16_t)(seq - s_expected_seq);
    if (diff == 0) {
        // обычный случай: кадр ровно следующий
        ring_push(payload, len);
        s_buffered_bytes += len;
        s_expected_seq = (uint16_t)(seq + 1);
        return;
    }
    if (diff < 0x8000) {
        // потеряно (diff) кадров -> вставляем тишину на их длительность
        size_t frame_bytes = (size_t)s_params.rate / 25;  // 20 мс = rate/50 сэмплов
        size_t lost_bytes = (size_t)diff * frame_bytes;
        ring_silence(lost_bytes);
        s_buffered_bytes += lost_bytes;
        ring_push(payload, len);
        s_buffered_bytes += len;
        s_expected_seq = (uint16_t)(seq + 1);
        return;
    }
    // опоздавший (дублирующий) пакет — отбрасываем
}

// --- задача приёма ---
void rx_task(void*) {
    esp_task_wdt_add(nullptr);
    uint8_t buf[MAX_PAYLOAD + 128];
    static int16_t outbuf[512];

    for (;;) {
        esp_task_wdt_reset();

        if (!s_active) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }

        // --- приём с коротким таймаутом, чтобы проверять завершение сессии ---
        struct timeval tv = {0, 100000};  // 100 мс
        setsockopt(s_sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        int len = recvfrom(s_sock, buf, sizeof(buf), 0, nullptr, nullptr);
        int64_t now = millis();
        if (len >= (int)(RTP_HEADER_LEN + 1)) {
            uint8_t v = buf[0] >> 6;
            uint8_t pt = buf[1] & 0x7F;
            uint16_t seq = ((uint16_t)buf[2] << 8) | buf[3];
            uint32_t ssrc = ((uint32_t)buf[8] << 24) | ((uint32_t)buf[9] << 16) |
                            ((uint32_t)buf[10] << 8) | buf[11];
            size_t csrc_len = (buf[0] & 0x0F) * 4;
            bool ext = (buf[0] & 0x10) != 0;
            if (v == 2 && !ext && csrc_len == 0 && pt == RTP_PAYLOAD_TYPE &&
                ssrc == s_ssrc) {
                size_t off = RTP_HEADER_LEN + csrc_len;
                if (len > (int)(off + 1)) {
                    // padding?
                    if (buf[0] & 0x20) {
                        size_t pad = buf[len - 1];
                        if ((int)pad < len - off) len -= pad;
                    }
                    // пакеты считаем всегда (сессия жива, даже пока «ворота»
                    // закрыты на время звонка/тревоги)
                    if (s_first_packet_ms == 0) s_first_packet_ms = now;
                    s_last_packet_ms = now;
                    s_packets = s_packets + 1;  // без ++ на volatile (deprecated)
                    if (s_gate) {
                        handle_payload(buf + off, len - off, seq);
                    }
                }
            }
        }

        // --- тайм-аут сессии: 1500 мс без пакетов (спец. §5.7) ---
        if (s_last_packet_ms != 0 && now - s_last_packet_ms > RTP_IDLE_STOP_MS) {
            s_finished = true;
            s_active = false;  // роутер подберёт и закроет
            continue;
        }

        // --- подкачка в аудио-поток ---
        if (s_gate && s_ring_used > 0) {
            size_t frame_bytes = (size_t)s_params.rate / 25;  // 20 мс кадра в байтах
            if (!s_started) {
                bool enough = s_buffered_bytes >= frame_bytes * (RTP_START_FILL_MS / 20);
                bool timeout = s_first_packet_ms != 0 &&
                               now - s_first_packet_ms > RTP_START_TIMEOUT_MS;
                if (enough || timeout) {
                    s_started = true;
                    s_draining = false;
                }
            } else if (s_draining) {
                if (s_buffered_bytes >= frame_bytes * (RTP_REFILL_MS / 20)) {
                    s_draining = false;
                }
            }

            if (s_started && !s_draining) {
                // выгружаем порции по 20 мс с темпом реального времени
                size_t popped = ring_pop((uint8_t*)outbuf, sizeof(outbuf));
                if (popped) {
                    audio::stream_push(outbuf, popped / sizeof(int16_t));
                    // оценка оставшегося буфера (защита от underflow при
                    // расхождении оценки после переполнений кольца)
                    s_buffered_bytes = s_buffered_bytes > popped ? s_buffered_bytes - popped : 0;
                }
                if (s_ring_used == 0) {
                    s_draining = true;  // опустошение — тишина до повторного наполнения
                }
                // темп: кадр 20 мс
                vTaskDelay(pdMS_TO_TICKS(20));
            } else {
                vTaskDelay(pdMS_TO_TICKS(10));
            }
        } else {
            if (!s_gate && s_ring_used > 0) ring_reset();
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
}

bool open_socket() {
    s_sock = lwip_socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s_sock < 0) return false;
    int reuse = 1;
    setsockopt(s_sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = lwip_htons((uint16_t)s_params.port);
    addr.sin_addr.s_addr = IPADDR_ANY;
    if (lwip_bind(s_sock, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
        lwip_close(s_sock);
        s_sock = -1;
        return false;
    }
    if (s_params.group[0]) {
        // multicast: присоединяемся к группе (IGMP)
        ip4_addr_t group, ifaddr;
        if (!ip4addr_aton(s_params.group, &group)) {
            lwip_close(s_sock);
            s_sock = -1;
            return false;
        }
        ip4_addr_set_any(&ifaddr);  // любой интерфейс
        if (igmp_joingroup(&ifaddr, &group) != ERR_OK) {
            lwip_close(s_sock);
            s_sock = -1;
            return false;
        }
    }
    return true;
}

void close_socket() {
    if (s_sock >= 0) {
        lwip_close(s_sock);
        s_sock = -1;
    }
}

}  // namespace

// ---- публичный API ----

bool start(const SessionParams& p) {
    stop();
    s_params = p;
    if (s_params.rate <= 0) s_params.rate = AUDIO_DEFAULT_RATE;
    if (s_params.port <= 0) s_params.port = RTP_DEFAULT_PORT;
    s_ssrc = p.ssrc;
    s_finished = false;
    s_have_seq = false;
    s_started = false;
    s_draining = false;
    s_packets = 0;
    s_last_packet_ms = 0;
    s_first_packet_ms = 0;
    if (!s_ring) s_ring = (uint8_t*)malloc(s_ring_cap);
    if (!s_ring) return false;
    ring_reset();
    if (!open_socket()) return false;
    s_active = true;
    strlcpy(s_session, p.session, sizeof(s_session));
    return true;
}

void stop() {
    s_active = false;
    s_finished = false;
    s_gate = false;
    close_socket();
    if (s_ring) s_ring_used = 0;
}

bool active() { return s_active; }
bool finished() { return s_finished; }
const char* session_id() { return s_session; }
uint32_t packets_received() { return s_packets; }

void set_gate(bool open) { s_gate = open; }

void gate_open_fresh() {
    ring_reset();
    s_have_seq = false;
    s_started = false;
    s_draining = false;
    s_first_packet_ms = 0;
    s_last_packet_ms = 0;
    s_gate = true;
    audio::stream_reset();
}

void init_task() {
    if (s_task) return;
    xTaskCreatePinnedToCore(rx_task, "rtp_rx", 4096, nullptr, configMAX_PRIORITIES - 4,
                            &s_task, 0);
}

}  // namespace rtp
