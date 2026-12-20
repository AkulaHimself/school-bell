#pragma once
// ============================================================================
// cmds.h — команды сервера (спец. §5): config, sync, play, stop, alarm,
// relay, audio, restart. Неизвестные поля/типы игнорируются. Каждая команда
// (кроме config без cmd_id) подтверждается ack (§4.3).
// ============================================================================
#include <stdint.h>
#include <stddef.h>

namespace cmds {

void handle(const char* cmd_type, const uint8_t* payload, size_t len);

// точный старт play (спец. §5.3): app-задача спрашивает «пора?» и запускает
bool pending_play_due(int64_t now_ms);
void fire_pending_play();

bool init_sync_task();  // создать очередь и задачу HTTP-загрузок (ядро 0)
void sync_worker_task_entry(void*);  // для xTaskCreate (см. init_sync_task)

}  // namespace cmds
