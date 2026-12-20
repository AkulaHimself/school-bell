#pragma once
// ============================================================================
// audio.h — единственный владелец порта I2S (PCM5102A, mono 22050 Гц).
//
// Архитектура: все источники (MP3-плеер, RTP) кладут mono s16 сэмплы в один
// потоковый буфер; задача-писатель вычитывает их, применяет цифровую громкость
// и пишет в I2S (раскладывая в стерео — PCM5102A ожидает полный I2S-кадр).
// Такой поток не пересыхает никогда: при отсутствии данных выводится тишина.
//
// Роутер режимов (спец. §6.1): alarm > play (звонок) > live.
// ============================================================================
#include <stdint.h>
#include <stddef.h>

#include "rtp.h"

namespace audio {

enum class Mode : uint8_t { IDLE, BELL, LIVE, ALARM };

bool init(int bck, int ws, int din, int rate_hz);
void tick();  // роутер: переходы режимов (вызов из задачи приложения)

Mode mode();
const char* mode_str();  // idle | bell | live | alarm (для status.playing)

int volume();
void set_volume(int v);  // 0..100, применяется ко всему выводу (цифровое усиление)

int rate_hz();
void set_rate(int hz);   // переконфигурация I2S (новый config.audio_rate / RTP-сессия)

// --- поток сэмплов (используют источники) ---
// Записать mono s16 сэмплы. Возвращает число записанных; при переполнении
// источник должен подождать/повторить (естественный backpressure).
size_t stream_push(const int16_t* samples, size_t count);
// Очистить поток (смена источника — устаревшие данные выбрасываются).
void stream_reset();

// --- роутер: команды плеера/звонков ---
// Звонок: sound_id 0 = встроенный запасной звонок. volume_pct<0 = svc().volume.
// Возвращает false, если занято тревогой (игнорировать команду).
bool play_bell(int sound_id, int volume_pct);
void stop_bell();  // останавливает только звонок (не тревогу, не live)
// Тревога: цикл до alarm_off. sound_id 0 = встроенная тревога.
bool alarm_on(int sound_id);
void alarm_off();
// live-сессия: принимает параметры аудиокоманды (спец. §5.7).
// Во время звонка сессия стартует (приём пакетов), но звучит после звонка
// (не более AUDIO_BELL_LIVE_MAX_WAIT_MS) — реализует §6.1.
bool live_start(const rtp::SessionParams& p);
void live_stop();

}  // namespace audio
