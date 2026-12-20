// ============================================================================
// console.cpp — команды provisioning (спец. §7):
//   help / show / set node|token|server|mqtt|ip|dhcp|pins|volume / save / reboot
// Читаются оба порта: Serial (USB CDC) и Serial0 (UART0, 115200).
// `set` меняет настройки в RAM; `save` записывает их в NVS.
// ============================================================================
#include "console.h"

#include <Arduino.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <IPAddress.h>

#include "config.h"
#include "logbuf.h"
#include "plan.h"
#include "settings.h"
#include "tasksup.h"

namespace console {

namespace {

// --- чтение строки из потока с эхом ---
bool read_line(Stream& s, char* buf, size_t n) {
    static char line[300];
    static size_t len = 0;
    while (s.available()) {
        int c = s.read();
        if (c < 0) break;
        if (c == '\r') continue;
        if (c == '\n') {
            if (len == 0) continue;
            line[len] = 0;
            len = 0;
            strlcpy(buf, line, n);
            return true;
        }
        if (c == 8 || c == 127) {  // backspace
            if (len > 0) len--;
            continue;
        }
        if (len < sizeof(line) - 1) line[len++] = (char)c;
    }
    return false;
}

void print_help(Stream& out) {
    out.println("Команды (спец. §7):");
    out.println("  help                    — эта справка");
    out.println("  show                    — текущие настройки");
    out.println("  set node <id>           — идентификатор корпуса (a-z0-9_-)");
    out.println("  set token <hex32>       — Bearer-токен корпуса");
    out.println("  set server <url>        — http://10.1.1.5:8000");
    out.println("  set mqtt <host> <port> [user pass]");
    out.println("  set base <prefix>       — база топиков (по умолчанию schoolbell)");
    out.println("  set ip <ip> <mask> <gw> — статический адрес");
    out.println("  set dhcp on             — DHCP");
    out.println("  set pins i2s <bck> <ws> <din>");
    out.println("  set pins i2c <sda> <scl>");
    out.println("  set pins relay <gpio> <0|1>");
    out.println("  set volume <0..100>");
    out.println("  save                    — записать настройки в NVS");
    out.println("  reboot                  — перезагрузка");
}

void print_show(Stream& out) {
    Settings& s = st();
    SvcConfig& v = svc();
    out.printf("node:        %s\n", s.node);
    out.printf("token:       %s%s\n", s.token[0] ? "" : "(не задан)",
               s.token[0] ? s.token : "");
    out.printf("server:      %s\n", s.server_url);
    out.printf("mqtt:        %s %u %s %s\n", s.mqtt_host, s.mqtt_port, s.mqtt_user,
               s.mqtt_pass[0] ? "(пароль задан)" : "(без пароля)");
    out.printf("mqtt_base:   %s\n", s.mqtt_base);
    out.printf("ip:          %s\n", s.dhcp ? "dhcp"
                                       : (IPAddress(s.ip).toString() + " " +
                                          IPAddress(s.mask).toString() + " " +
                                          IPAddress(s.gw).toString())
                                             .c_str());
    out.printf("pins i2s:    bck=%d ws=%d din=%d\n", s.i2s_bck, s.i2s_ws, s.i2s_din);
    out.printf("pins i2c:    sda=%d scl=%d\n", s.i2c_sda, s.i2c_scl);
    out.printf("pins relay:  gpio=%d active=%d\n", s.relay_gpio, s.relay_active);
    out.printf("volume:      %d\n", v.volume);
    out.printf("fw:          %s, загрузка #%lu\n", FW_VERSION, (unsigned long)boot_count());
    out.printf("bundle:      %d\n", plan::version());
}

// разбор строки на аргументы (разделитель — пробелы)
int split(char* s, char** argv, int max) {
    int argc = 0;
    char* p = strtok(s, " ");
    while (p && argc < max) {
        argv[argc++] = p;
        p = strtok(nullptr, " ");
    }
    return argc;
}

bool valid_node(const char* s) {
    size_t n = strlen(s);
    if (n == 0 || n > 32) return false;
    for (size_t i = 0; i < n; i++) {
        char c = s[i];
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-'))
            return false;
    }
    return true;
}

void handle_line(char* line, Stream& out) {
    char* argv[8];
    int argc = split(line, argv, 8);
    if (argc == 0) return;

    if (strcmp(argv[0], "help") == 0) {
        print_help(out);
        return;
    }
    if (strcmp(argv[0], "show") == 0) {
        print_show(out);
        return;
    }
    if (strcmp(argv[0], "save") == 0) {
        out.println(settings_save() ? "сохранено в NVS" : "ошибка записи NVS");
        return;
    }
    if (strcmp(argv[0], "reboot") == 0) {
        out.println("перезагрузка...");
        out.flush();
        delay(100);
        ESP.restart();
        return;
    }
    if (strcmp(argv[0], "set") == 0 && argc >= 2) {
        Settings& s = st();
        SvcConfig& v = svc();
        const char* key = argv[1];
        if (strcmp(key, "node") == 0 && argc == 3) {
            if (!valid_node(argv[2])) {
                out.println("node: 1..32 символов [a-z0-9_-]");
                return;
            }
            strlcpy(s.node, argv[2], sizeof(s.node));
            out.println("node задан (применится после save+reboot)");
            return;
        }
        if (strcmp(key, "token") == 0 && argc == 3) {
            strlcpy(s.token, argv[2], sizeof(s.token));
            out.println("token задан");
            return;
        }
        if (strcmp(key, "server") == 0 && argc == 3) {
            strlcpy(s.server_url, argv[2], sizeof(s.server_url));
            out.println("server задан");
            return;
        }
        if (strcmp(key, "mqtt") == 0) {
            if (argc < 3) {
                out.println("set mqtt <host> <port> [user pass]");
                return;
            }
            strlcpy(s.mqtt_host, argv[2], sizeof(s.mqtt_host));
            if (argc >= 4) s.mqtt_port = (uint16_t)atoi(argv[3]);
            if (argc >= 5) strlcpy(s.mqtt_user, argv[4], sizeof(s.mqtt_user));
            if (argc >= 6) strlcpy(s.mqtt_pass, argv[5], sizeof(s.mqtt_pass));
            out.println("mqtt задан");
            return;
        }
        if (strcmp(key, "base") == 0 && argc == 3) {
            strlcpy(s.mqtt_base, argv[2], sizeof(s.mqtt_base));
            out.println("mqtt_base задан");
            return;
        }
        if (strcmp(key, "ip") == 0 && argc == 5) {
            IPAddress ip, mask, gw;
            if (ip.fromString(argv[2]) && mask.fromString(argv[3]) && gw.fromString(argv[4])) {
                s.dhcp = false;
                s.ip = (uint32_t)ip;
                s.mask = (uint32_t)mask;
                s.gw = (uint32_t)gw;
                out.println("статический IP задан");
            } else {
                out.println("формат: set ip 10.1.1.21 255.255.255.0 10.1.1.1");
            }
            return;
        }
        if (strcmp(key, "dhcp") == 0 && argc == 3) {
            s.dhcp = strcmp(argv[2], "on") == 0;
            out.println(s.dhcp ? "dhcp on" : "dhcp off (используйте set ip)");
            return;
        }
        if (strcmp(key, "pins") == 0 && argc >= 3) {
            const char* what = argv[2];
            if (strcmp(what, "i2s") == 0 && argc == 6) {
                s.i2s_bck = atoi(argv[3]);
                s.i2s_ws = atoi(argv[4]);
                s.i2s_din = atoi(argv[5]);
                out.println("пины I2S заданы (применятся после save+reboot)");
                return;
            }
            if (strcmp(what, "i2c") == 0 && argc == 5) {
                s.i2c_sda = atoi(argv[3]);
                s.i2c_scl = atoi(argv[4]);
                out.println("пины I2C заданы (применятся после save+reboot)");
                return;
            }
            if (strcmp(what, "relay") == 0 && argc == 5) {
                s.relay_gpio = atoi(argv[3]);
                s.relay_active = atoi(argv[4]);
                out.println("пин реле задан (применится после save+reboot)");
                return;
            }
        }
        if (strcmp(key, "volume") == 0 && argc == 3) {
            int vol = atoi(argv[2]);
            if (vol >= 0 && vol <= AUDIO_VOLUME_MAX) {
                v.volume = vol;
                out.printf("volume=%d (применится после save/reboot)\n", vol);
            } else {
                out.println("volume: 0..100");
            }
            return;
        }
        out.println("неизвестная set-команда, см. help");
        return;
    }
    out.println("неизвестная команда, см. help");
}

void console_task(void*) {
    esp_task_wdt_add(nullptr);
    char line[300];
    Serial.println("Консоль provisioning (help — справка). 115200 8N1.");
    Serial0.println("Консоль provisioning (help — справка). 115200 8N1.");
    for (;;) {
        esp_task_wdt_reset();
        supervise_touch_console();
        // USB CDC
        if (read_line(Serial, line, sizeof(line))) {
            Serial.print("> ");
            Serial.println(line);
            handle_line(line, Serial);
        }
        // UART0 (USB-UART мост на плате)
        if (read_line(Serial0, line, sizeof(line))) {
            Serial0.print("> ");
            Serial0.println(line);
            handle_line(line, Serial0);
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

}  // namespace

void init_task() {
    xTaskCreatePinnedToCore(console_task, "console", 4096, nullptr, configMAX_PRIORITIES - 6,
                            nullptr, 1);
}

}  // namespace console
