// ============================================================================
// settings.cpp — загрузка/сохранение настроек в NVS
// ============================================================================
#include "settings.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <nvs.h>
#include <nvs_flash.h>

#include "config.h"

static Settings s_st;
static SvcConfig s_svc;
static uint32_t s_boot = 0;
static bool s_nvs_ok = false;

Settings& st() { return s_st; }
SvcConfig& svc() { return s_svc; }
uint32_t boot_count() { return s_boot; }

static void set_defaults() {
    memset(&s_st, 0, sizeof(s_st));
    memset(&s_svc, 0, sizeof(s_svc));
    strncpy(s_st.mqtt_base, "schoolbell", sizeof(s_st.mqtt_base) - 1);
    s_st.mqtt_port = DEFAULT_MQTT_PORT;
    s_st.dhcp = true;
    s_st.i2s_bck = DEFAULT_I2S_BCK_PIN;
    s_st.i2s_ws = DEFAULT_I2S_WS_PIN;
    s_st.i2s_din = DEFAULT_I2S_DIN_PIN;
    s_st.i2c_sda = DEFAULT_I2C_SDA_PIN;
    s_st.i2c_scl = DEFAULT_I2C_SCL_PIN;
    s_st.relay_gpio = DEFAULT_RELAY_GPIO;
    s_st.relay_active = DEFAULT_RELAY_ACTIVE;

    strncpy(s_svc.ntp, "pool.ntp.org", sizeof(s_svc.ntp) - 1);
    s_svc.tz_offset_min = 180;      // MSK до получения config от сервера
    s_svc.volume = 80;
    s_svc.relay_enabled = true;
    s_svc.relay_ms = DEFAULT_RELAY_MS;
    s_svc.status_interval = DEFAULT_STATUS_INTERVAL;
    s_svc.pre_roll_ms = DEFAULT_PRE_ROLL_MS;
    s_svc.ota_password[0] = 0;
    s_svc.audio_port = RTP_DEFAULT_PORT;
    s_svc.audio_rate = AUDIO_DEFAULT_RATE;
}

bool settings_nvs_begin() {
    // NVS может быть в неконсистентном состоянии после смены таблицы разделов
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        err = nvs_flash_init();
    }
    s_nvs_ok = (err == ESP_OK);
    return s_nvs_ok;
}

bool settings_load() {
    set_defaults();
    if (!s_nvs_ok) return false;

    nvs_handle_t h;
    if (nvs_open("sb", NVS_READONLY, &h) == ESP_OK) {
        size_t len;
        char buf[200];
        auto get_str = [&](const char* key, char* dst, size_t dstlen) -> bool {
            len = sizeof(buf) - 1;
            if (nvs_get_str(h, key, buf, &len) == ESP_OK) {
                strncpy(dst, buf, dstlen - 1);
                dst[dstlen - 1] = 0;
                return true;
            }
            return false;
        };
        get_str("node", s_st.node, sizeof(s_st.node));
        get_str("token", s_st.token, sizeof(s_st.token));
        get_str("server", s_st.server_url, sizeof(s_st.server_url));
        get_str("mqtt_host", s_st.mqtt_host, sizeof(s_st.mqtt_host));
        get_str("mqtt_user", s_st.mqtt_user, sizeof(s_st.mqtt_user));
        get_str("mqtt_pass", s_st.mqtt_pass, sizeof(s_st.mqtt_pass));
        get_str("base", s_st.mqtt_base, sizeof(s_st.mqtt_base));
        uint8_t dhcp = 0;
        if (nvs_get_u8(h, "dhcp", &dhcp) == ESP_OK) s_st.dhcp = dhcp != 0;
        nvs_get_u32(h, "ip", &s_st.ip);
        nvs_get_u32(h, "gw", &s_st.gw);
        nvs_get_u32(h, "mask", &s_st.mask);
        nvs_get_i32(h, "i2s_bck", (int32_t*)&s_st.i2s_bck);
        nvs_get_i32(h, "i2s_ws", (int32_t*)&s_st.i2s_ws);
        nvs_get_i32(h, "i2s_din", (int32_t*)&s_st.i2s_din);
        nvs_get_i32(h, "i2c_sda", (int32_t*)&s_st.i2c_sda);
        nvs_get_i32(h, "i2c_scl", (int32_t*)&s_st.i2c_scl);
        nvs_get_i32(h, "relay_gpio", (int32_t*)&s_st.relay_gpio);
        nvs_get_i32(h, "relay_active", (int32_t*)&s_st.relay_active);
        nvs_close(h);
    }

    if (nvs_open("svc", NVS_READONLY, &h) == ESP_OK) {
        size_t len = 0;
        if (nvs_get_str(h, "svc", nullptr, &len) == ESP_OK && len < 2048) {
            char* buf = (char*)malloc(len);
            if (buf) {
                if (nvs_get_str(h, "svc", buf, &len) == ESP_OK) {
                    JsonDocument doc;
                    if (deserializeJson(doc, buf) == DeserializationError::Ok) {
                        strlcpy(s_svc.ntp, doc["ntp"] | s_svc.ntp, sizeof(s_svc.ntp));
                        s_svc.tz_offset_min = doc["tz"] | s_svc.tz_offset_min;
                        s_svc.volume = doc["vol"] | s_svc.volume;
                        s_svc.relay_enabled = doc["rel"] | s_svc.relay_enabled;
                        s_svc.relay_ms = doc["relms"] | s_svc.relay_ms;
                        s_svc.status_interval = doc["si"] | s_svc.status_interval;
                        s_svc.pre_roll_ms = doc["pr"] | s_svc.pre_roll_ms;
                        strlcpy(s_svc.ota_password, doc["ota"] | "", sizeof(s_svc.ota_password));
                        s_svc.audio_port = doc["aport"] | s_svc.audio_port;
                        s_svc.audio_rate = doc["arate"] | s_svc.audio_rate;
                    }
                }
                free(buf);
            }
        }
        nvs_close(h);
    }

    // счётчик загрузок
    nvs_handle_t hb;
    if (nvs_open("bootc", NVS_READWRITE, &hb) == ESP_OK) {
        nvs_get_u32(hb, "boot", &s_boot);
        s_boot++;
        nvs_set_u32(hb, "boot", s_boot);
        nvs_commit(hb);
        nvs_close(hb);
    }
    return true;
}

bool settings_save() {
    if (!s_nvs_ok) return false;
    nvs_handle_t h;
    bool ok = (nvs_open("sb", NVS_READWRITE, &h) == ESP_OK);
    if (ok) {
        nvs_set_str(h, "node", s_st.node);
        nvs_set_str(h, "token", s_st.token);
        nvs_set_str(h, "server", s_st.server_url);
        nvs_set_str(h, "mqtt_host", s_st.mqtt_host);
        nvs_set_str(h, "mqtt_user", s_st.mqtt_user);
        nvs_set_str(h, "mqtt_pass", s_st.mqtt_pass);
        nvs_set_str(h, "base", s_st.mqtt_base);
        nvs_set_u8(h, "dhcp", s_st.dhcp ? 1 : 0);
        nvs_set_u32(h, "ip", s_st.ip);
        nvs_set_u32(h, "gw", s_st.gw);
        nvs_set_u32(h, "mask", s_st.mask);
        nvs_set_i32(h, "i2s_bck", (int32_t)s_st.i2s_bck);
        nvs_set_i32(h, "i2s_ws", (int32_t)s_st.i2s_ws);
        nvs_set_i32(h, "i2s_din", (int32_t)s_st.i2s_din);
        nvs_set_i32(h, "i2c_sda", (int32_t)s_st.i2c_sda);
        nvs_set_i32(h, "i2c_scl", (int32_t)s_st.i2c_scl);
        nvs_set_i32(h, "relay_gpio", (int32_t)s_st.relay_gpio);
        nvs_set_i32(h, "relay_active", (int32_t)s_st.relay_active);
        ok = (nvs_commit(h) == ESP_OK);
        nvs_close(h);
    }
    return ok;
}

bool svc_save() {
    if (!s_nvs_ok) return false;
    JsonDocument doc;
    doc["ntp"] = s_svc.ntp;
    doc["tz"] = s_svc.tz_offset_min;
    doc["vol"] = s_svc.volume;
    doc["rel"] = s_svc.relay_enabled;
    doc["relms"] = s_svc.relay_ms;
    doc["si"] = s_svc.status_interval;
    doc["pr"] = s_svc.pre_roll_ms;
    doc["ota"] = s_svc.ota_password;
    doc["aport"] = s_svc.audio_port;
    doc["arate"] = s_svc.audio_rate;
    char buf[512];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    nvs_handle_t h;
    bool ok = (nvs_open("svc", NVS_READWRITE, &h) == ESP_OK);
    if (ok) {
        nvs_set_str(h, "svc", buf);
        ok = (nvs_commit(h) == ESP_OK);
        nvs_close(h);
    }
    (void)n;
    return ok;
}
