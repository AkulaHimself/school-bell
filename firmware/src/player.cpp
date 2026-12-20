// ============================================================================
// player.cpp — задача декодирования MP3.
//
// Декодер: AudioGeneratorMP3 (libmad) из ESP8266Audio. Вывод — собственный
// AudioOutput-синк, который кладёт mono-сэмплы в общий поток audio::stream_push
// с естественным backpressure (ConsumeSample=false, пока буфер полон — генератор
// повторит тот же сэмпл на следующем loop()).
// I2S здесь не открывается: единственный владелец порта — модуль audio.
// ============================================================================
#include "player.h"

#include <Arduino.h>
#include <LittleFS.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <esp_heap_caps.h>

#include "ESP8266Audio.h"

#include "audio.h"
#include "config.h"
#include "logbuf.h"
#include "plan.h"
#include "settings.h"

// встроенные звуки — включать ровно в один .cpp (спец. требования проекта)
#include "embedded_sounds.h"

namespace player {

namespace {

// --- AudioOutput-синк в общий поток ---
class StreamSink : public AudioOutput {
   public:
    explicit StreamSink(int volume_pct) : vol_(volume_pct < 0 ? 100 : volume_pct) {}
    bool SetRate(int hz) override {
        // файлы кэша конвертируются сервером в config.audio_rate; на несовпадение
        // не рассчитываем — частота I2S не меняется (один источник за раз)
        return true;
    }
    bool SetChannels(int chan) override {
        mono_ = (chan == 1);
        return true;
    }
    bool begin() override { return true; }
    bool stop() override { return true; }

    bool ConsumeSample(int16_t sample[2]) override {
        int16_t mono = mono_ ? sample[0] : (int16_t)(((int32_t)sample[0] + sample[1]) >> 1);
        // громкость применяется ещё раз в писателе I2S? Нет: писатель применяет
        // audio::volume ко ВСЕМУ выводу; play.volume передаём в общий уровень.
        // Здесь пишем сырые сэмплы.
        (void)vol_;
        return audio::stream_push(&mono, 1) == 1;
    }

   private:
    int vol_;
    bool mono_ = true;
};

// --- команда плееру ---
enum class Cmd : uint8_t { PLAY_BELL, ALARM_ON, ALARM_OFF, STOP };
struct CmdMsg {
    Cmd cmd;
    int sound_id;
    int volume;
};

QueueHandle_t s_queue = nullptr;
TaskHandle_t s_task = nullptr;
volatile State s_state = State::IDLE;
char s_source[96] = "";

// разрешения: буферы libmad в PSRAM (декодеру нужно ~24 КБ)
void* s_mad_buf = nullptr;
constexpr int kMadBufSize = AudioGeneratorMP3::preAllocSize();

void set_source(const char* s) {
    strlcpy(s_source, s, sizeof(s_source));
}

bool sound_file_path(int sound_id, char* out, size_t n) {
    // путь по id из пакета; false — файла нет (или нет пакета)
    if (sound_id <= 0) return false;
    return plan::sound_file_path(sound_id, out, n);
}

// одно «проигрывание» из источника; возвращает, когда звук закончился
void play_source(AudioFileSource* src, StreamSink* sink, bool loop_forever) {
    AudioGeneratorMP3 gen(s_mad_buf, kMadBufSize);
    if (!gen.begin(src, sink)) {
        gen.stop();
        return;
    }
    for (;;) {
        esp_task_wdt_reset();
        if (!gen.isRunning()) break;  // конец файла
        if (!gen.loop()) break;       // ошибка декодирования
        if (s_state == State::IDLE) break;
        // новая команда в очереди прерывает текущее воспроизведение
        // (спец. §6.1: новое play заменяет текущее)
        if (uxQueueMessagesWaiting(s_queue) > 0) break;
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    gen.stop();
}

void player_task(void*) {
    esp_task_wdt_add(nullptr);
    CmdMsg msg;
    for (;;) {
        esp_task_wdt_reset();
        if (xQueueReceive(s_queue, &msg, pdMS_TO_TICKS(200)) != pdTRUE) continue;

        switch (msg.cmd) {
            case Cmd::STOP: {
                if (s_state != State::IDLE) {
                    s_state = State::IDLE;  // play_source увидит и выйдет
                    set_source("");
                }
                break;
            }
            case Cmd::PLAY_BELL: {
                s_state = State::BELL;
                char path[96];
                AudioFileSource* src = nullptr;
                if (sound_file_path(msg.sound_id, path, sizeof(path))) {
                    src = new AudioFileSourceFS(LittleFS, path);
                    set_source(path);
                } else {
                    src = new AudioFileSourcePROGMEM(BELL_FALLBACK_MP3, BELL_FALLBACK_MP3_LEN);
                    set_source("embedded:bell");
                }
                StreamSink* sink = new StreamSink(msg.volume);
                play_source(src, sink, false);
                delete sink;
                delete src;
                if (s_state == State::BELL) {
                    s_state = State::IDLE;
                    set_source("");
                }
                break;
            }
            case Cmd::ALARM_ON: {
                s_state = State::ALARM;
                set_source("embedded:alarm");
                // крутиться до ALARM_OFF/STOP; выход также при появлении новой
                // команды в очереди (иначе внешняя очередь не обработается)
                while (s_state == State::ALARM && uxQueueMessagesWaiting(s_queue) == 0) {
                    esp_task_wdt_reset();
                    char path[96];
                    AudioFileSource* src;
                    if (sound_file_path(msg.sound_id, path, sizeof(path))) {
                        src = new AudioFileSourceFS(LittleFS, path);
                        set_source(path);
                    } else {
                        src = new AudioFileSourcePROGMEM(ALARM_FALLBACK_MP3,
                                                         ALARM_FALLBACK_MP3_LEN);
                        set_source("embedded:alarm");
                    }
                    StreamSink* sink = new StreamSink(msg.volume);
                    play_source(src, sink, true);
                    delete sink;
                    delete src;
                }
                break;
            }
            case Cmd::ALARM_OFF: {
                if (s_state == State::ALARM) {
                    s_state = State::IDLE;
                    set_source("");
                }
                break;
            }
        }
    }
}

void send(Cmd c, int id = 0, int vol = 100) {
    if (!s_queue) return;
    CmdMsg m{c, id, vol};
    xQueueSend(s_queue, &m, 0);
}

}  // namespace

// ---- публичный API ----

bool init_task() {
    if (s_task) return true;
    s_queue = xQueueCreate(8, sizeof(CmdMsg));
    if (!s_queue) return false;
    s_mad_buf = heap_caps_malloc(kMadBufSize, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!s_mad_buf) s_mad_buf = malloc(kMadBufSize);
    return xTaskCreatePinnedToCore(player_task, "mp3", 8192, nullptr,
                                   configMAX_PRIORITIES - 3, &s_task, 1) == pdPASS;
}

void play_bell(int sound_id, int volume_pct) {
    send(Cmd::PLAY_BELL, sound_id, volume_pct);
}

void alarm_on(int sound_id) { send(Cmd::ALARM_ON, sound_id, -1); }
void alarm_off() { send(Cmd::ALARM_OFF); }
void stop() { send(Cmd::STOP); }

State state() { return s_state; }
bool busy() { return s_state != State::IDLE; }
const char* current_source() { return s_source; }

}  // namespace player
