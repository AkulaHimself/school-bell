// ============================================================================
// main.cpp — школьный звонок, контроллер LilyGO T-ETH-Lite ESP32-S3.
//
// Распределение по ядрам (проектная архитектура):
//   ядро 0 (сеть): net_tick (MQTT/статус/журнал/OTA), sync_worker (HTTP),
//                  rtp_rx (приём UDP)
//   ядро 1 (приложение): app_tick (планировщик/реле/аудио-роутер/play),
//                  mp3 (декодирование), i2s_writer (вывод), console
// Ориентация lwIP: ядро 0 (CONFIG_LWIP_TCPIP_TASK_AFFINITY_CPU0).
//
// Watchdog: CONFIG_ESP_TASK_WDT_PANIC=y (sdkconfig ядра) — зависшая задача,
// добавленная в TWDT, вызывает перезагрузку. Все наши долгоживущие задачи
// добавлены в TWDT и сбрасываются в каждом витке. Дополнительно задача-
// супервизор следит за счётчиками активности (на случай «живого» зависания
// без блокировки).
// ============================================================================
#include <Arduino.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include "audio.h"
#include "cmds.h"
#include "config.h"
#include "console.h"
#include "logbuf.h"
#include "net.h"
#include "otaupd.h"
#include "plan.h"
#include "player.h"
#include "relayctl.h"
#include "rtp.h"
#include "settings.h"
#include "storage.h"
#include "tasksup.h"
#include "timectl.h"

// --- счётчики активности задач для супервизора (определение) ---
volatile uint32_t g_seq_net = 0;
volatile uint32_t g_seq_app = 0;
volatile uint32_t g_seq_console = 0;

// --- сетевая задача (ядро 0) ---
static void net_task(void*) {
    esp_task_wdt_add(nullptr);
    for (;;) {
        esp_task_wdt_reset();
        supervise_touch_net();
        net::tick();
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

// --- задача приложения (ядро 1) ---
static void app_task(void*) {
    esp_task_wdt_add(nullptr);
    for (;;) {
        esp_task_wdt_reset();
        supervise_touch_app();
        plan::scheduler_tick();
        relayctl::tick();
        audio::tick();
        if (cmds::pending_play_due(timectl::now_ms())) {
            cmds::fire_pending_play();
        }
        vTaskDelay(pdMS_TO_TICKS(SCHED_TICK_MS));
    }
}

// --- супервизор: перезагрузка при «тихом» зависании (без TWDT-блокировки) ---
static void supervisor_task(void*) {
    esp_task_wdt_add(nullptr);
    uint32_t last_net = 0, last_app = 0, last_console = 0;
    int misses = 0;
    for (;;) {
        esp_task_wdt_reset();
        vTaskDelay(pdMS_TO_TICKS(5000));
        bool stuck_net = g_seq_net == last_net;
        bool stuck_app = g_seq_app == last_app;
        bool stuck_console = g_seq_console == last_console;
        last_net = g_seq_net;
        last_app = g_seq_app;
        last_console = g_seq_console;
        // console может быть не запущена? — задача всегда запущена, это ок
        if (stuck_net || stuck_app || stuck_console) {
            if (++misses >= 3) {
                // 15 с без прогресса хотя бы одной задачи — перезагрузка
                Serial.println("[supervisor] зависание задач, перезагрузка");
                delay(100);
                ESP.restart();
            }
        } else {
            misses = 0;
        }
    }
}

void setup() {
    Serial.begin(115200);       // USB CDC (если подключен native USB)
    Serial0.begin(115200);      // UART0 — USB-UART мост платы (логи/консоль)
    delay(200);
    Serial.println();
    Serial0.println();

    // 1. NVS + настройки
    settings_nvs_begin();
    settings_load();
    Serial.printf("Школьный звонок fw %s, загрузка #%lu, node=%s\n", FW_VERSION,
                  (unsigned long)boot_count(), st().node[0] ? st().node : "(не задан)");
    Serial0.printf("Школьный звонок fw %s, загрузка #%lu\n", FW_VERSION,
                   (unsigned long)boot_count());

    // 2. хранилище (bundle/звуки/журнал)
    storage::begin_fs();
    logbuf::init_storage();

    // 3. время: DS3231 + системные часы с RTC (если SNTP ещё не синхронизирован)
    timectl::init(st().i2c_sda, st().i2c_scl);
    storage::set_boot_utc_ms(timectl::now_ms());

    // 4. журнал: старт
    {
        char data[96];
        snprintf(data, sizeof(data), "{\"fw\":\"%s\"}", FW_VERSION);
        logbuf::add(logbuf::EV_BOOT, "контроллер запущен", true, data);
    }

    // 5. пакет расписания из flash
    plan::load_from_fs();

    // 6. аудио (I2S), плеер, RTP-задача
    if (!audio::init(st().i2s_bck, st().i2s_ws, st().i2s_din, svc().audio_rate)) {
        Serial.println("[audio] ошибка инициализации I2S");
    }
    player::init_task();
    rtp::init_task();

    // 7. реле
    relayctl::init(st().relay_gpio, st().relay_active);

    // 8. Ethernet (статический IP, если настроен) + MQTT
    net::eth_begin();
    net::mqtt_begin();

    // 9. OTA (пароль из config; пустой = отключена)
    otaupd::setup(svc().ota_password, st().node[0] ? st().node : "schoolbell");

    // 10. задачи
    cmds::init_sync_task();
    console::init_task();

    xTaskCreatePinnedToCore(net_task, "net", 8192, nullptr, configMAX_PRIORITIES - 3, nullptr, 0);
    xTaskCreatePinnedToCore(app_task, "app", 8192, nullptr, configMAX_PRIORITIES - 3, nullptr, 1);
    xTaskCreatePinnedToCore(supervisor_task, "supervisor", 3072, nullptr,
                            configMAX_PRIORITIES - 7, nullptr, 0);

    // loopTask не используется — переводим его в спящий режим
    vTaskSuspend(NULL);
}

void loop() {
    // недостижимо: loopTask приостановлен в setup()
    vTaskDelay(portMAX_DELAY);
}
