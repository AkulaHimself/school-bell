// ============================================================================
// otaupd.cpp — ArduinoOTA (порт 3232, два app-слота в таблице разделов).
// ============================================================================
#include "otaupd.h"

#include <ArduinoOTA.h>

namespace otaupd {

namespace {
bool s_enabled = false;
}

void setup(const char* password, const char* hostname) {
    set_password(password);
    if (hostname && *hostname) ArduinoOTA.setHostname(hostname);
    ArduinoOTA.onStart([]() {
        // OTA может перезаписать LittleFS — ничего специально не делаем,
        // но выводим в журнал консоли
        Serial.println("[ota] обновление началось");
    });
    ArduinoOTA.onEnd([]() { Serial.println("[ota] обновление завершено, перезагрузка"); });
    ArduinoOTA.onProgress([](unsigned progress, unsigned total) {
        static unsigned last = 0;
        unsigned pct = total ? (progress * 100 / total) : 0;
        if (pct != last && (pct % 10 == 0)) {
            last = pct;
            Serial.printf("[ota] %u%%\n", pct);
        }
    });
    ArduinoOTA.onError([](ota_error_t err) {
        Serial.printf("[ota] ошибка %u\n", (unsigned)err);
    });
    ArduinoOTA.begin();
}

void set_password(const char* password) {
    if (password && *password) {
        ArduinoOTA.setPassword(password);
        s_enabled = true;
    } else {
        ArduinoOTA.setPassword(nullptr);  // отключение по паролю
        s_enabled = false;
    }
}

void handle() {
    if (s_enabled) ArduinoOTA.handle();
}

bool enabled() { return s_enabled; }

}  // namespace otaupd
