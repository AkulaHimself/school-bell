#pragma once
// ============================================================================
// otaupd.h — ArduinoOTA поверх Ethernet. Пароль из config.ota_password;
// пустая строка = OTA отключена (спец. §5.1).
// ============================================================================
namespace otaupd {

void setup(const char* password, const char* hostname);
void handle();  // вызывать регулярно из сетевой задачи
void set_password(const char* password);  // при смене config без ребута
bool enabled();

}  // namespace otaupd
