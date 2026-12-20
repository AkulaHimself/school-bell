#pragma once
// ============================================================================
// settings.h — постоянные настройки в NVS (узел/токен/сервер/MQTT/сеть/пины)
// и «конфигурация сервера» (MQTT `config`, спец. §5.1), тоже сохраняемая в NVS,
// чтобы автономный старт использовал последние известные значения.
// ============================================================================
#include <stdint.h>
#include <stddef.h>

// Постоянные (задаются консолью, спец. §7), namespace "sb"
struct Settings {
    char node[33];          // schoolbell/node/{node} — идентификатор корпуса
    char token[64];         // Bearer-токен корпуса для HTTP (buildings.token)
    char server_url[160];   // например http://10.1.1.5:8000
    char mqtt_host[64];
    uint16_t mqtt_port;
    char mqtt_user[64];
    char mqtt_pass[64];
    char mqtt_base[48];     // базовый префикс топиков (по умолчанию schoolbell)
    bool dhcp;
    uint32_t ip, gw, mask;  // статический адрес (порядок байт esp32: v4())
    int i2s_bck, i2s_ws, i2s_din;
    int i2c_sda, i2c_scl;
    int relay_gpio;
    int relay_active;       // 0/1 — активный уровень реле
};

// Конфигурация от сервера (MQTT config, спец. §5.1), namespace "svc"
struct SvcConfig {
    char ntp[64];
    int tz_offset_min;
    int volume;             // 0..100
    bool relay_enabled;
    int relay_ms;
    int status_interval;    // с
    int pre_roll_ms;
    char ota_password[64];
    int audio_port;
    int audio_rate;         // Гц
};

// ---- доступ ----
Settings& st();
SvcConfig& svc();

bool settings_nvs_begin();       // NVS.begin
bool settings_load();            // значения по умолчанию -> NVS (если есть)
bool settings_save();            // Settings -> NVS
bool svc_load();
bool svc_save();                 // SvcConfig -> NVS (JSON-строка)

uint32_t boot_count();           // счётчик загрузок (NVS "boot", uint32)
