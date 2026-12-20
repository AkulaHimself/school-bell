#pragma once
// ============================================================================
// player.h — декодер MP3 (ESP8266Audio) в единый аудио-поток.
// Звонок (однократно) и тревога (по кругу). sound_id из пакета либо встроенный
// запасной MP3, если файла во flash нет (спец. §5.3/§5.5).
// ============================================================================
#include <stdint.h>

namespace player {

enum class State : uint8_t { IDLE, BELL, ALARM };

bool init_task();  // создать задачу декодирования и PSRAM-буфер libmad

// запустить декодирование в задаче плеера; возврат немедленный
// sound_id 0 или отсутствующий файл -> встроенный звонок BELL_FALLBACK_MP3
// volume_pct 0..100 (передаётся в сэмпл-синк; суммируется в audio::stream_push)
void play_bell(int sound_id, int volume_pct);
void alarm_on(int sound_id);  // цикл до alarm_off; 0 -> ALARM_FALLBACK_MP3
void alarm_off();
void stop();                  // остановить всё

State state();
bool busy();
// путь к файлу последнего проигрывания ("" если встроенный), для журнала
const char* current_source();

}  // namespace player
