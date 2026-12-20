// ============================================================================
// timectl.cpp — SNTP (lwIP), драйвер DS3231, арифметика локального времени.
// ============================================================================
#include "timectl.h"

#include <Arduino.h>
#include <Wire.h>
#include <esp_sntp.h>
#include <sys/time.h>
#include <time.h>

#include "logbuf.h"
#include "settings.h"

namespace {

constexpr uint8_t DS3231_ADDR = 0x68;
constexpr uint8_t REG_TIME = 0x00;     // 7 байт BCD: сек,мин,час,день_нед,дата,месяц,год
constexpr uint8_t REG_STATUS = 0x0F;   // bit7 OSF — кварц останавливался
constexpr uint8_t REG_TEMP = 0x11;

bool s_rtc_ok = false;
bool s_synced = false;         // SNTP успешно после загрузки
bool s_rtc_write_pending = false;  // колбэк SNTP -> задача (I2C нельзя в контексте lwIP)
char s_ntp_server[64] = "";

// BCD <-> bin
uint8_t bcd2bin(uint8_t v) { return (v & 0x0F) + (v >> 4) * 10; }
uint8_t bin2bcd(uint8_t v) { return ((v / 10) << 4) | (v % 10); }

// Чтение/запись 7 регистров времени. Возвращает false при ошибке I2C.
bool rtc_read_regs(uint8_t* r) {
    Wire.beginTransmission(DS3231_ADDR);
    Wire.write(REG_TIME);
    if (Wire.endTransmission(false) != 0) return false;
    if (Wire.requestFrom((int)DS3231_ADDR, 7) != 7) return false;
    for (int i = 0; i < 7; i++) r[i] = Wire.read();
    return true;
}

bool rtc_write_regs(const uint8_t* r) {
    Wire.beginTransmission(DS3231_ADDR);
    Wire.write(REG_TIME);
    for (int i = 0; i < 7; i++) Wire.write(r[i]);
    if (Wire.endTransmission() != 0) return false;
    // сбросить OSF (пишем 0 в статус)
    Wire.beginTransmission(DS3231_ADDR);
    Wire.write(REG_STATUS);
    Wire.write(0x00);
    return Wire.endTransmission() == 0;
}

// дней с 1970-01-01 -> год/месяц/день (алгоритм civil_from_days, H. Hinnant)
void civil_from_days(int64_t z, int64_t* y, unsigned* m, unsigned* d) {
    z += 719468;
    int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    unsigned doe = (unsigned)(z - era * 146097);                                  // [0, 146096]
    unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;         // [0, 399]
    int64_t yr = yoe + era * 400;
    unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);                       // [0, 365]
    unsigned mp = (5 * doy + 2) / 153;                                            // [0, 11]
    unsigned dd = doy - (153 * mp + 2) / 5 + 1;                                   // [1, 31]
    unsigned mm = mp + (mp < 10 ? 3 : -9);                                        // [1, 12]
    *y = yr + (mm <= 2);
    *m = mm;
    *d = dd;
}

// SNTP-колбэк: выполняется в контексте lwIP — только флаг, I2C позже.
void sntp_sync_cb(struct timeval* tv) {
    (void)tv;
    s_synced = true;
    s_rtc_write_pending = true;
}

}  // namespace

namespace timectl {

void init(int sda, int scl) {
    Wire.begin(sda, scl, 100000);
    Wire.setTimeOut(50);
    // поиск DS3231: пытаемся прочитать статус
    Wire.beginTransmission(DS3231_ADDR);
    Wire.write(REG_STATUS);
    if (Wire.endTransmission() == 0) {
        Wire.requestFrom((int)DS3231_ADDR, 1);
        if (Wire.available()) {
            Wire.read();
            s_rtc_ok = true;
        }
    }
    if (s_rtc_ok) {
        // время с RTC — если ещё не синхронизированы (спец. §6.3)
        struct timeval tv;
        gettimeofday(&tv, nullptr);
        int64_t sys_ms = (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
        if (sys_ms < 1700000000000LL) {  // до 2023 года = часы не установлены
            int64_t rtc_ms = rtc_utc_ms();
            if (rtc_ms > 1700000000000LL) {
                tv.tv_sec = rtc_ms / 1000;
                tv.tv_usec = (rtc_ms % 1000) * 1000;
                settimeofday(&tv, nullptr);
            }
        }
    }
}

bool rtc_present() { return s_rtc_ok; }

bool rtc_time_valid() {
    if (!s_rtc_ok) return false;
    Wire.beginTransmission(DS3231_ADDR);
    Wire.write(REG_STATUS);
    if (Wire.endTransmission(false) != 0) return false;
    if (Wire.requestFrom((int)DS3231_ADDR, 1) != 1) return false;
    uint8_t st = Wire.read();
    return (st & 0x80) == 0;  // OSF = 0
}

int64_t rtc_utc_ms() {
    if (!s_rtc_ok) return 0;
    uint8_t r[7];
    if (!rtc_read_regs(r)) return 0;
    int sec = bcd2bin(r[0] & 0x7F), min = bcd2bin(r[1] & 0x7F), hour = bcd2bin(r[2] & 0x3F);
    int mday = bcd2bin(r[4] & 0x3F), mon = bcd2bin(r[5] & 0x1F), year = bcd2bin(r[6]);
    if (r[5] & 0x80) year += 100;  // вековой бит: 2000-2099
    // days_from_civil (обратно civil_from_days)
    int64_t y = 2000 + year;
    y -= mon <= 2;
    int64_t era = (y >= 0 ? y : y - 399) / 400;
    unsigned yoe = (unsigned)(y - era * 400);
    unsigned doy = (153 * (mon + (mon > 2 ? -3 : 9)) + 2) / 5 + mday - 1;
    unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    int64_t days = era * 146097 + (int64_t)doe - 719468;
    return ((days * 86400LL) + hour * 3600LL + min * 60LL + sec) * 1000LL;
}

bool rtc_write_utc_ms(int64_t ms) {
    if (!s_rtc_ok) return false;
    int64_t secs = ms / 1000;
    int64_t days = secs / 86400;
    int32_t sod = secs % 86400;
    int64_t y;
    unsigned m, d;
    civil_from_days(days, &y, &m, &d);
    uint8_t r[7];
    r[0] = bin2bcd(sod % 60);
    r[1] = bin2bcd((sod / 60) % 60);
    r[2] = bin2bcd(sod / 3600);
    r[3] = bin2bcd(local_weekday(days) + 1);  // DS3231: 1..7 (1=пн)
    r[4] = bin2bcd(d);
    uint8_t cent = 0;
    int yy = (int)(y - 2000);
    if (yy >= 100) { yy -= 100; cent = 0x80; }  // 2100+ не поддерживаем, но корректно
    r[5] = bin2bcd(m) | cent;
    r[6] = bin2bcd(yy);
    return rtc_write_regs(r);
}

int32_t rtc_offset_ms() {
    if (!s_rtc_ok) return INT32_MIN;
    int64_t rtc = rtc_utc_ms();
    if (rtc == 0) return INT32_MIN;
    int64_t diff = now_ms() - rtc;
    if (diff > INT32_MAX) diff = INT32_MAX;
    if (diff < INT32_MIN) diff = INT32_MIN;
    return (int32_t)diff;
}

void sntp_start(const char* server) {
    if (esp_sntp_enabled()) esp_sntp_stop();  // идемпотентность (GOT_IP может прийти повторно)
    if (!server || !*server) server = "pool.ntp.org";
    strlcpy(s_ntp_server, server, sizeof(s_ntp_server));
    sntp_set_sync_interval(3600000);  // повторная синхронизация раз в час
    esp_sntp_set_time_sync_notification_cb(sntp_sync_cb);
    esp_sntp_setoperatingmode(SNTP_OPMODE_POLL);
    esp_sntp_setservername(0, s_ntp_server);
    esp_sntp_init();
}

void sntp_restart(const char* server) {
    if (esp_sntp_enabled()) esp_sntp_stop();
    sntp_start(server);
}

bool sntp_synced() { return s_synced; }

void sntp_poll() {
    // из сетевого тика: если SNTP только что синхронизировался — пишем RTC и логируем
    if (s_rtc_write_pending) {
        s_rtc_write_pending = false;
        char data[96];
        snprintf(data, sizeof(data), "{\"ntp\":\"%.48s\"}", s_ntp_server);
        if (rtc_write_utc_ms(now_ms())) {
            logbuf::add(logbuf::EV_TIME_SYNC, "SNTP ок, RTC обновлён", true, data);
        } else {
            logbuf::add(logbuf::EV_TIME_SYNC, "SNTP ок, ошибка записи RTC", false, data);
        }
    }
}

int64_t now_ms() {
    struct timeval tv;
    gettimeofday(&tv, nullptr);
    return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

void set_system_ms(int64_t ms) {
    struct timeval tv;
    tv.tv_sec = ms / 1000;
    tv.tv_usec = (ms % 1000) * 1000;
    settimeofday(&tv, nullptr);
}

int tz_offset_min() { return svc().tz_offset_min; }
void set_tz_offset_min(int m) { svc().tz_offset_min = m; }

int64_t local_day_index() { return (now_ms() / 1000 + (int64_t)tz_offset_min() * 60) / 86400; }

int32_t local_secs_of_day() {
    int64_t x = now_ms() / 1000 + (int64_t)tz_offset_min() * 60;
    return (int32_t)(x % 86400);
}

int local_weekday(int64_t day_index) {
    // 1970-01-01 = четверг (dow 4 при 0=вс)
    return (int)((day_index + 4) % 7);
}

int local_weekday_iso(int64_t day_index) {
    // ISO-8601 (как date.weekday() в Python): 0=пн .. 6=вс
    return (local_weekday(day_index) + 6) % 7;
}

void local_date_str(int64_t day_index, char* out, size_t n) {
    int64_t y;
    unsigned m, d;
    civil_from_days(day_index, &y, &m, &d);
    snprintf(out, n, "%lld-%02u-%02u", (long long)y, m, d);
}

int64_t event_utc_ms(int64_t day_index, int32_t t_sec) {
    int64_t local_s = day_index * 86400LL + t_sec - (int64_t)tz_offset_min() * 60;
    return local_s * 1000LL;
}

}  // namespace timectl
