#pragma once
// ============================================================================
// tasksup.h — счётчики активности задач для супервизора (main.cpp).
// Задачи «отмечаются о жизни» в каждом витке; супервизор перезагружает
// контроллер, если счётчик какой-то задачи не меняется 15 с подряд
// (дубль-защита к esp_task_wdt: ловит зависания без блокировки ОС).
// ============================================================================
#include <stdint.h>

extern volatile uint32_t g_seq_net;
extern volatile uint32_t g_seq_app;
extern volatile uint32_t g_seq_console;

// C++20: ++ над volatile устарел — читаем, инкрементируем, пишем обратно
inline void supervise_touch_net() { g_seq_net = g_seq_net + 1; }
inline void supervise_touch_app() { g_seq_app = g_seq_app + 1; }
inline void supervise_touch_console() { g_seq_console = g_seq_console + 1; }
