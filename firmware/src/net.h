#pragma once
// ============================================================================
// net.h — Ethernet (W5500), MQTT (esp-mqtt, QoS1, LWT), телеметрия.
//
// Топики (спец. §1):
//   {base}/heartbeat                — подписка, контроль «живости» сервера
//   {base}/node/{node}/status       — публикация retained + LWT {"online":false}
//   {base}/node/{node}/log          — батчи журнала
//   {base}/node/{node}/ack          — подтверждения команд
//   {base}/cmd/{node}/#             — команды сервера
// ============================================================================
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <Arduino.h>  // String (ip_str)

namespace net {

enum class NetMqttState : uint8_t { INIT, CONNECTING, CONNECTED, DISCONNECTED };

// --- Ethernet ---
void eth_begin();            // ETH.begin + статический IP (если задан)
bool eth_link();             // физическое соединение
bool eth_got_ip();
String ip_str();

// --- MQTT ---
void mqtt_begin();           // инициализация клиента (старт при появлении IP)
NetMqttState mqtt_state();
bool server_alive();         // heartbeat свежий (спец. §3)
int64_t last_hb_ts_ms();     // ts из последнего heartbeat
int64_t last_hb_local_ms();  // момент приёма (локальные часы)

// --- публикация ---
bool publish_status(const char* json, size_t len);   // retained QoS1
bool publish_log(const char* json, size_t len);      // QoS1
bool publish_ack(const char* json, size_t len);      // QoS1

void mark_status_dirty();  // «статус изменился» — публикация в ближайшем тике

// --- жизненный цикл (вызов из сетевой задачи) ---
void tick();  // OTA, статус-таймер, offline-переходы, журнал, рестарт

// отложенная перезагрузка (команда restart: ack, затем ~500 мс, спец. §5.8)
void schedule_restart(int delay_ms);

}  // namespace net
