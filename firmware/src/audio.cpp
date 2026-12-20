// ============================================================================
// audio.cpp — владелец I2S: задача-писатель + цифровая громкость + роутер.
//
// I2S: новый драйвер IDF5 (driver/i2s_std.h), мастер, 16 бит, стерео-слоты
// (mono-сэмпл дублируется в L и R — PCM5102A ожидает стандартный I2S-кадр).
// Частота фиксируется для всех источников (спец. §10): MP3 кэша и RTP оба
// 22050 Гц; если сервер сменит audio_rate — I2S переконфигурируется здесь.
// ============================================================================
#include "audio.h"

#include <Arduino.h>
#include <driver/i2s_std.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/stream_buffer.h>
#include <freertos/task.h>

#include "config.h"
#include "logbuf.h"
#include "net.h"
#include "player.h"
#include "rtp.h"
#include "settings.h"

namespace audio {

namespace {

i2s_chan_handle_t s_chan = nullptr;
StreamBufferHandle_t s_stream = nullptr;  // mono s16
TaskHandle_t s_writer_task = nullptr;
volatile int s_rate = AUDIO_DEFAULT_RATE;
volatile int s_volume = 80;  // применяемая громкость (может быть временной от play)
volatile int s_cfg_volume = 80;
Mode s_mode = Mode::IDLE;

// --- переходные состояния роутера ---
bool s_live_session = false;          // RTP-сессия активна (приём пакетов)
bool s_live_audible = false;          // сессия «слышна» (режим LIVE)
bool s_pending_live = false;          // ждём конца звонка, чтобы открыть звук live
int64_t s_bell_start_ms = 0;
bool s_bell_from_router = false;      // текущий звонок запущен роутером (play_bell)

// --- задача-писатель I2S ---
void writer_task(void*) {
    esp_task_wdt_add(nullptr);
    static int16_t mono[512];
    static int16_t stereo[1024];
    for (;;) {
        esp_task_wdt_reset();
        size_t n = xStreamBufferReceive(s_stream, mono, sizeof(mono), pdMS_TO_TICKS(20));
        int32_t g = ((int32_t)s_volume * 256) / 100;  // фиксированная точка 8.8
        size_t frames;
        if (n == 0) {
            // тишина — держим DAC «тёплым» и поддерживаем такт
            frames = 256;
            memset(mono, 0, frames * sizeof(int16_t));
        } else {
            frames = n / sizeof(int16_t);
        }
        size_t out = 0;
        for (size_t i = 0; i < frames; i++) {
            int32_t v = ((int32_t)mono[i] * g) >> 8;
            if (v > 32767) v = 32767;
            if (v < -32768) v = -32768;
            stereo[out++] = (int16_t)v;  // L
            stereo[out++] = (int16_t)v;  // R
        }
        if (s_chan) {
            size_t written = 0;
            i2s_channel_write(s_chan, stereo, out * sizeof(int16_t), &written, pdMS_TO_TICKS(200));
        }
    }
}

bool i2s_reconfigure(int hz) {
    if (!s_chan) return false;
    i2s_channel_disable(s_chan);
    i2s_std_clk_config_t clk = I2S_STD_CLK_DEFAULT_CONFIG((uint32_t)hz);
    // MCLK не нужен (PCM5102A может работать без него)
    clk.mclk_multiple = I2S_MCLK_MULTIPLE_256;
    if (i2s_channel_reconfig_std_clock(s_chan, &clk) != ESP_OK) return false;
    return i2s_channel_enable(s_chan) == ESP_OK;
}

void route_mark_dirty() { net::mark_status_dirty(); }

}  // namespace

// ---- публичный API ----

bool init(int bck, int ws, int din, int rate_hz_) {
    s_rate = rate_hz_;
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;  // при underrun драйвер сам шлёт нули
    if (i2s_new_channel(&chan_cfg, &s_chan, nullptr) != ESP_OK) return false;

    i2s_std_config_t std_cfg = {};
    std_cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG((uint32_t)rate_hz_);
    std_cfg.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;
    std_cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
    std_cfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;  // PCM5102A без MCLK
    std_cfg.gpio_cfg.bclk = (gpio_num_t)bck;
    std_cfg.gpio_cfg.ws = (gpio_num_t)ws;
    std_cfg.gpio_cfg.dout = (gpio_num_t)din;
    std_cfg.gpio_cfg.din = I2S_GPIO_UNUSED;
    std_cfg.gpio_cfg.invert_flags.mclk_inv = false;
    std_cfg.gpio_cfg.invert_flags.bclk_inv = false;
    std_cfg.gpio_cfg.invert_flags.ws_inv = false;
    if (i2s_channel_init_std_mode(s_chan, &std_cfg) != ESP_OK) return false;
    if (i2s_channel_enable(s_chan) != ESP_OK) return false;

    s_stream = xStreamBufferCreate(AUDIO_STREAM_BUF_BYTES, sizeof(int16_t));
    s_volume = s_cfg_volume = svc().volume;

    if (xTaskCreatePinnedToCore(writer_task, "i2s_writer", 4096, nullptr,
                                configMAX_PRIORITIES - 5, &s_writer_task, 1) != pdPASS) {
        return false;
    }
    return true;
}

Mode mode() { return s_mode; }

const char* mode_str() {
    switch (s_mode) {
        case Mode::BELL: return "bell";
        case Mode::LIVE: return "live";
        case Mode::ALARM: return "alarm";
        default: return "idle";
    }
}

int volume() { return s_volume; }

void set_volume(int v) {
    if (v < 0) v = 0;
    if (v > AUDIO_VOLUME_MAX) v = AUDIO_VOLUME_MAX;
    s_cfg_volume = v;
    s_volume = v;
    route_mark_dirty();
}

int rate_hz() { return s_rate; }

void set_rate(int hz) {
    if (hz <= 8000 || hz > 96000) hz = AUDIO_DEFAULT_RATE;
    if (hz != s_rate) {
        s_rate = hz;
        i2s_reconfigure(hz);
    }
}

size_t stream_push(const int16_t* samples, size_t count) {
    if (!s_stream) return 0;
    return xStreamBufferSend(s_stream, samples, count * sizeof(int16_t), 0) / sizeof(int16_t);
}

void stream_reset() {
    if (!s_stream) return;
    // писатель блокируется максимум на 20 мс — несколько попыток гарантированно
    // попадут в «бодрствование»
    for (int i = 0; i < 4 && xStreamBufferReset(s_stream) != pdPASS; i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

// ---- роутер ----

bool play_bell(int sound_id, int volume_pct) {
    if (s_mode == Mode::ALARM) return false;  // тревога не прерывается (спец. §6.1)
    // звонок приостанавливает live, устаревшие пакеты выбрасываются при возобновлении
    if (s_live_session) {
        rtp::set_gate(false);
        s_live_audible = false;
        s_pending_live = true;
    }
    int vol = volume_pct >= 0 ? volume_pct : s_cfg_volume;
    s_volume = vol;
    stream_reset();
    s_bell_start_ms = millis();
    s_bell_from_router = true;
    s_mode = Mode::BELL;
    player::play_bell(sound_id, vol);
    route_mark_dirty();
    return true;
}

void stop_bell() {
    if (s_mode == Mode::ALARM) return;  // тревогу снимает только alarm off
    if (s_mode == Mode::BELL) {
        player::stop();
        s_mode = Mode::IDLE;
        s_bell_from_router = false;
        // возврат громкости к конфигу (play.volume был временным)
        s_volume = s_cfg_volume;
        // возобновить live, если сессия ждёт
        if (s_pending_live && s_live_session) {
            s_pending_live = false;
            rtp::gate_open_fresh();
            s_live_audible = true;
            s_mode = Mode::LIVE;
        }
        route_mark_dirty();
    }
}

bool alarm_on(int sound_id) {
    // тревога высшего приоритета: глушим и звонок, и live (сессия сохраняется)
    if (s_live_session) {
        rtp::set_gate(false);
        s_live_audible = false;
    }
    if (s_mode == Mode::BELL) {
        player::stop();
        s_bell_from_router = false;
    }
    s_pending_live = false;  // решится в alarm_off
    s_mode = Mode::ALARM;
    stream_reset();
    player::alarm_on(sound_id);
    logbuf::add(logbuf::EV_ALARM_ON, "тревога включена", true, nullptr);
    route_mark_dirty();
    return true;
}

void alarm_off() {
    if (s_mode != Mode::ALARM) return;
    player::alarm_off();
    s_mode = Mode::IDLE;
    // возобновление live, если сессия ещё активна (спец. §6.1)
    if (s_live_session) {
        rtp::gate_open_fresh();
        s_live_audible = true;
        s_mode = Mode::LIVE;
    }
    logbuf::add(logbuf::EV_ALARM_OFF, "тревога выключена", true, nullptr);
    route_mark_dirty();
}

bool live_start(const rtp::SessionParams& p) {
    if (s_mode == Mode::ALARM) return false;  // при тревоге запоминает cmds, не запускает
    if (s_mode == Mode::BELL) {
        // приём начинается сразу, звук — после звонка (не более 10 с, §6.1)
        s_pending_live = true;
        rtp::start(p);
        rtp::set_gate(false);
        s_live_session = true;
        s_live_audible = false;
        return true;
    }
    rtp::start(p);
    rtp::set_gate(true);
    s_live_session = true;
    s_live_audible = true;
    s_mode = Mode::LIVE;
    route_mark_dirty();
    return true;
}

void live_stop() {
    bool was = s_live_session;
    rtp::stop();
    s_live_session = false;
    s_live_audible = false;
    s_pending_live = false;
    if (s_mode == Mode::LIVE) {
        s_mode = Mode::IDLE;
        route_mark_dirty();
    }
    if (was) {
        logbuf::add(logbuf::EV_AUDIO_OFF, "live-сессия закрыта", true, nullptr);
        route_mark_dirty();
    }
}

void tick() {
    // 1) звонок во время ожидания live дольше лимита → live всё равно стартует
    if (s_mode == Mode::BELL && s_pending_live &&
        millis() - s_bell_start_ms > AUDIO_BELL_LIVE_MAX_WAIT_MS) {
        player::stop();
        s_bell_from_router = false;
        s_pending_live = false;
        rtp::gate_open_fresh();
        s_live_audible = true;
        s_mode = s_live_session ? Mode::LIVE : Mode::IDLE;
        route_mark_dirty();
    }
    // 2) звонок закончился сам
    if (s_mode == Mode::BELL && s_bell_from_router && !player::busy()) {
        s_bell_from_router = false;
        if (s_pending_live && s_live_session) {
            s_pending_live = false;
            rtp::gate_open_fresh();  // устаревшие пакеты выбрасываются
            s_live_audible = true;
            s_mode = Mode::LIVE;
        } else {
            s_mode = Mode::IDLE;
        }
        // возврат громкости к конфигу (play.volume был временным)
        s_volume = s_cfg_volume;
        route_mark_dirty();
    }
    // 3) live-сессия закрылась сама (1500 мс без пакетов, §5.7)
    if (s_mode == Mode::LIVE && s_live_session && rtp::finished()) {
        rtp::stop();
        s_live_session = false;
        s_live_audible = false;
        s_mode = Mode::IDLE;
        logbuf::add(logbuf::EV_AUDIO_OFF, "нет RTP-пакетов 1500 мс", true, nullptr);
        route_mark_dirty();
    }
}

}  // namespace audio
