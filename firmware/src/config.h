#pragma once
// ============================================================================
// config.h — константы времени компиляции: пины по умолчанию, лимиты, версия.
// Пины внешней периферии (I2S/I2C/реле) на плате LilyGO T-ETH-Lite ESP32-S3
// НЕ фиксированы производителем — они на разъёмах, их выбирает монтажник.
// Значения ниже — настройки по умолчанию; их можно переопределить
// через консоль (`set pins ...`) и сохранить в NVS. См. README.md.
//
// Занятые GPIO на этой плате (нельзя использовать):
//   9,10,11,12,13,14 — Ethernet W5500 (CS,SCLK,MISO,MOSI,INT,RST)
//   5,6,7,42         — слот SD (MISO,MOSI,SCLK,CS) — не используется, но разведён
//   19,20            — USB D-/D+ (на разъёме платы)
//   43,44            — UART0 TX/RX (USB-UART мост на USB-C)
//   26..32           — внутренняя flash
//   35,36,37         — PSRAM OPI (модуль N16R8)
//   0,3,45,46        — strapping-пины
//   1,2              — по умолчанию отданы I2C (также используются примером LilyGO)
//
// На внешних разъёмах платы доступны: IO0..IO8, IO15..IO18, IO21, IO38..IO48
// (кроме перечисленных выше) — проверено по схеме T-ETH-Lite-ESP32S3.
// ============================================================================

#define FW_VERSION "1.0.0"

// ---- I2S -> PCM5102A (по умолчанию; меняется командой `set pins i2s <bck> <ws> <din>`) ----
// IO39/IO40/IO41 идут подряд на разъёме P3 (пины 7,8,9) — удобно для 3-проводного монтажа.
#define DEFAULT_I2S_BCK_PIN   40
#define DEFAULT_I2S_WS_PIN    41
#define DEFAULT_I2S_DIN_PIN   39

// ---- I2C -> DS3231 (по умолчанию; `set pins i2c <sda> <scl>`) ----
// Официальный пример LilyGO (examples/WireExample) для этой платы использует SDA=1, SCL=2.
#define DEFAULT_I2C_SDA_PIN   1
#define DEFAULT_I2C_SCL_PIN   2

// ---- Реле (по умолчанию; `set pins relay <gpio> <0|1>`) ----
#define DEFAULT_RELAY_GPIO    17
#define DEFAULT_RELAY_ACTIVE  1   // активный уровень: 1 = высокое напряжение включает катушку

// ---- Ethernet W5500 (фиксировано разводкой LilyGO T-ETH-Lite ESP32-S3) ----
// Источник: Xinyuan-LilyGO/LilyGO-T-ETH-Series, examples/MQTTClient/utilities.h,
// блок LILYGO_T_ETH_LITE_ESP32S3. Менять нельзя — пины разведены на плате.
#define ETH_CS_PIN    9
#define ETH_SCLK_PIN  10
#define ETH_MISO_PIN  11
#define ETH_MOSI_PIN  12
#define ETH_INT_PIN   13
#define ETH_RST_PIN   14
#define ETH_ADDR      1
// слот SD (не используется; пины не трогаем, чтобы не конфликтовать при карте)
#define SD_MISO_PIN   5
#define SD_MOSI_PIN   6
#define SD_SCLK_PIN   7
#define SD_CS_PIN     42

// ---- Аудио ----
#define AUDIO_DEFAULT_RATE     22050  // Гц; переконфигурируется из config.audio_rate
#define AUDIO_STREAM_BUF_BYTES (48 * 1024)  // буфер между источниками и I2S (~1.1 с при 22050/mono/s16)
#define AUDIO_VOLUME_MAX       100
// Лимит «дождаться конца звонка» перед стартом live (спец. §6.1)
#define AUDIO_BELL_LIVE_MAX_WAIT_MS 10000

// ---- RTP (спец. §9) ----
#define RTP_DEFAULT_PORT        5004
#define RTP_JITTER_RING_BYTES   (64 * 1024) // кольцевой буфер пакетов (~3.6 с 882-байтных кадров)
#define RTP_START_FILL_MS       80   // старт воспроизведения при накоплении >= 80 мс
#define RTP_START_TIMEOUT_MS    250  // ...или через 250 мс после первого пакета
#define RTP_REFILL_MS           60   // после опустошения ждать >= 60 мс
#define RTP_IDLE_STOP_MS        1500 // нет пакетов 1500 мс -> конец сессии
#define RTP_PAYLOAD_TYPE        96   // PCM s16le mono

// ---- Сеть / MQTT ----
#define DEFAULT_MQTT_PORT       1883
#define MQTT_BUFFER_SIZE        4096 // входящие (retained config < 1 KB, запас)
#define MQTT_OUT_BUFFER_SIZE    8192 // исходящие (батч журнала до ~4 KB)
#define MQTT_KEEPALIVE_S        30
#define HEARTBEAT_TIMEOUT_MS    30000 // нет heartbeat 30 с -> сервер «мёртв» (спец. §3)

// ---- Планировщик (спец. §6.2) ----
#define SCHED_SERVER_WAIT_MS    1500  // ждать команду play после T
#define SCHED_BOOT_SKIP_MS      1000  // события старше (загрузка - 1 c) не выполняются
#define SCHED_TICK_MS           200

// ---- Телеметрия ----
#define DEFAULT_STATUS_INTERVAL 30    // с, переконфигурируется config.status_interval
#define DEFAULT_PRE_ROLL_MS     250
#define LOG_BATCH_MAX           20    // событий в одном publish
#define LOG_FILE_MAX_BYTES      (192 * 1024) // предел файла персистентного журнала
#define LOG_RAM_MAX             120   // предел очереди несбитых событий

// ---- Реле ----
#define DEFAULT_RELAY_MS        800   // длительность импульса по умолчанию

// ---- Встроенный запасной звук ----
// Значения полей проигрывателя для файла «звонок отсутствует во flash».
// embedded_sounds.h включается ровно в один .cpp (audio_player.cpp).
