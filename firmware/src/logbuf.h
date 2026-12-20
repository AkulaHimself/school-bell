#pragma once
// ============================================================================
// logbuf.h — журнал событий контроллера (спец. §4.2).
// События копятся в RAM-очереди и персистентно в LittleFS (автономия/ребут),
// при подключении к брокеру отправляются батчами в topic {base}/node/{node}/log.
// ============================================================================
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

namespace logbuf {

// ev-коды из спецификации §4.2
constexpr const char* EV_BOOT = "boot";
constexpr const char* EV_TIME_SYNC = "time.sync";
constexpr const char* EV_BUNDLE_UPDATE = "bundle.update";
constexpr const char* EV_BUNDLE_FAIL = "bundle.fail";
constexpr const char* EV_SOUND_DOWNLOAD = "sound.download";
constexpr const char* EV_BELL_PLAY = "bell.play";
constexpr const char* EV_BELL_SKIP = "bell.skip";
constexpr const char* EV_RELAY_ON = "relay.on";
constexpr const char* EV_RELAY_OFF = "relay.off";
constexpr const char* EV_AUDIO_ON = "audio.on";
constexpr const char* EV_AUDIO_OFF = "audio.off";
constexpr const char* EV_ALARM_ON = "alarm.on";
constexpr const char* EV_ALARM_OFF = "alarm.off";
constexpr const char* EV_OFFLINE_ENTER = "offline.enter";
constexpr const char* EV_OFFLINE_EXIT = "offline.exit";
constexpr const char* EV_ERROR = "error";

// Добавить событие. data_json — готовый JSON-объект (может быть nullptr).
// Вызывается из любого контекста; блокировок не делает.
void add(const char* ev, const char* msg, bool ok, const char* data_json = nullptr);

// Попытка отправки батча (вызывается из сетевого тика; без блокировок).
// Возвращает true, если все накопленные события отправлены.
bool flush();

// Прочитать несбитые события из /log_pend.ndjson в очередь (вызывается при старте
// после монтирования LittleFS).
void init_storage();

size_t pending();
void reset();  // тестовая утилита
}  // namespace logbuf
