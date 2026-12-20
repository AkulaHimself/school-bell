#pragma once
// ============================================================================
// timectl.h — системное время: SNTP + DS3231 + локальное время.
//
// Правила (спец. §6.3):
//  - при загрузке, если SNTP ещё не синхронизирован, системное время берётся
//    с DS3231 (RTC хранит UTC; локальное = UTC + tz_offset_min);
//  - после каждой успешной синхронизации SNTP в RTC записывается
//    скорректированное время (выполняется в контексте задачи, не в колбэке lwIP);
//  - локальное время = UTC + tz_offset_min (переходы DST делает сервер,
//    перепубликовывая config).
// ============================================================================
#include <stdint.h>
#include <stddef.h>

namespace timectl {

// --- инициализация: Wire на пинах настроек, поиск DS3231, время с RTC ---
void init(int sda, int scl);

// --- DS3231 ---
bool rtc_present();          // модуль отвечает по I2C
bool rtc_time_valid();       // OSF=0 — кварц не останавливался, время достоверно
int64_t rtc_utc_ms();        // время RTC в UTC (разрешение 1 с)
int32_t rtc_offset_ms();     // системное время - время RTC (мс); INT32_MIN если нет RTC

// --- SNTP ---
void sntp_start(const char* server);
void sntp_restart(const char* server);  // при смене сервера в config
bool sntp_synced();                     // успешно после загрузки
void sntp_poll();                       // вызывает запись в RTC после синхронизации

// --- системное время ---
int64_t now_ms();                // UTC epoch, мс
void set_system_ms(int64_t ms);  // например от config.server_time_ms до SNTP

// --- локальное время (UTC + tz_offset_min) ---
int tz_offset_min();
void set_tz_offset_min(int m);

int64_t local_day_index();   // номер суток с 1970-01-01 в локальном времени
int32_t local_secs_of_day(); // секунды с локальной полуночи [0..86399]
int local_weekday(int64_t day_index);  // 0=воскресенье .. 6=суббота
int local_weekday_iso(int64_t day_index);  // ISO (спец. §8): 0=понедельник..6=воскресенье
void local_date_str(int64_t day_index, char* out, size_t n);  // "2024-12-09"

// UTC-момент (мс) события с локальным временем t сек на указанные сутки
int64_t event_utc_ms(int64_t day_index, int32_t t_sec);

}  // namespace timectl
