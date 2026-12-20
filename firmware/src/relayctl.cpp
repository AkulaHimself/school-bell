// ============================================================================
// relayctl.cpp — управление GPIO реле. Импульсы без блокировок: таймер
// завершения обрабатывается в app-задаче (tick), чтобы не мешать аудио.
// ============================================================================
#include "relayctl.h"

#include <Arduino.h>

#include "config.h"
#include "logbuf.h"
#include "net.h"

namespace relayctl {

namespace {
int s_gpio = -1;
int s_active = 1;
bool s_on = false;
int64_t s_pulse_end_ms = 0;  // 0 — импульса нет
}

void init(int gpio, int active_level) {
    s_gpio = gpio;
    s_active = active_level ? 1 : 0;
    pinMode(s_gpio, OUTPUT);
    digitalWrite(s_gpio, s_active ? LOW : HIGH);  // неактивное состояние
    s_on = false;
}

static void drive(bool energize) {
    digitalWrite(s_gpio, energize ? (s_active ? HIGH : LOW) : (s_active ? LOW : HIGH));
    s_on = energize;
}

void pulse(uint32_t ms) {
    if (s_gpio < 0) return;
    drive(true);
    s_pulse_end_ms = millis() + ms;
    logbuf::add(logbuf::EV_RELAY_ON, "импульс реле", true, nullptr);
    net::mark_status_dirty();
}

void on() {
    if (s_gpio < 0) return;
    drive(true);
    s_pulse_end_ms = 0;
    logbuf::add(logbuf::EV_RELAY_ON, "реле включено", true, nullptr);
    net::mark_status_dirty();
}

void off() {
    if (s_gpio < 0) return;
    if (s_on) {
        drive(false);
        logbuf::add(logbuf::EV_RELAY_OFF, "реле выключено", true, nullptr);
        net::mark_status_dirty();
    }
    s_pulse_end_ms = 0;
}

bool is_on() { return s_on; }
int gpio() { return s_gpio; }

void tick() {
    if (s_pulse_end_ms != 0 && (int64_t)(millis() - s_pulse_end_ms) >= 0) {
        s_pulse_end_ms = 0;
        drive(false);
        logbuf::add(logbuf::EV_RELAY_OFF, "импульс реле завершён", true, nullptr);
        net::mark_status_dirty();
    }
}

}  // namespace relayctl
