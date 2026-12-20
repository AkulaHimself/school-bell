#pragma once
// ============================================================================
// plan.h — модель пакета расписания (спец. §8) и локальный планировщик (§6.2).
//
// Контроллер всегда ведёт локальный план дня из bundle: события шаблонов
// (days -> weekday -> нет звонков). Арбитраж с сервером в момент события T:
//   сервер жив (heartbeat <= 30 c) -> ждать play до T+1.5 c, потом звонить локально;
//   сервер мёртв/автономия         -> звонить локально точно в T.
// Дедуп по ref и защита от повтора после ребута — см. plan.cpp.
// ============================================================================
#include <stdint.h>
#include <stddef.h>
#include <vector>

namespace plan {

constexpr int16_t NO_TEMPLATE = -1;
// звук события/команды (спец. §5.3/§8):
constexpr int SOUND_EMBEDDED = 0;  // 0 — встроенный звонок/сигнал прошивки
constexpr int SOUND_NONE = -1;     // звук не задан (bundle sound=null; play без sound_id) — только реле

struct PlanEvent {
    int32_t t;            // секунды с локальной полуночи
    char kind[16];        // lesson_start | lesson_end | break | custom
    char label[64];
    int sound_id;         // SOUND_EMBEDDED=0 — встроенный; SOUND_NONE — только реле
    bool relay;
};

struct PlanTemplate {
    int id;
    char name[64];
    std::vector<PlanEvent> events;
};

struct PlanSound {
    int id;
    char file[80];
    int size;
    char sha256[65];
    float duration;
};

struct PlanModel {
    int version = 0;
    int tz_offset_min = 180;
    int alarm_sound = SOUND_EMBEDDED;  // 0 — встроенный сигнал (спец. §8)
    std::vector<PlanSound> sounds;
    std::vector<PlanTemplate> templates;
    std::vector<std::pair<int32_t, int16_t>> days;  // yyyymmdd -> id шаблона | -1 (без звонков)
    int16_t weekday[7];  // ISO-нумерация (спец. §8): 0=пн..5=сб, 6=вс; NO_TEMPLATE — нет
};

// Разбор bundle-JSON (в PSRAM) в компактную модель + сохранение /bundle.json.
// Возвращает false при ошибке разбора (прежний пакет продолжает действовать).
bool parse_and_store(const uint8_t* data, size_t len, int* version_out);
// Загрузить ранее сохранённый bundle при старте (false — нет/битый).
bool load_from_fs();

const PlanModel* model();
int version();
// безопасные чтения из других задач (модель заменяется sync-задачей)
int alarm_sound_id();
void cache_ids(std::vector<int>& out);

// шаблон на указанные локальные сутки; NO_TEMPLATE — звонков нет
int16_t resolve_template_id(int64_t local_day_index);
const PlanTemplate* template_by_id(int16_t id);
// события текущего дня (копия под мьютексом — безопасно из любой задачи)
void today_events(std::vector<PlanEvent>& out, bool* has_day);

// --- планировщик (задача приложения) ---
void scheduler_tick();  // вызывается из app-задачи каждые SCHED_TICK_MS

// --- ref-дедуп (спец. §6.2): команда play с ref события, которое уже
// отработало сегодня, игнорируется; fallback-событие помечается «отработано»,
// чтобы не позвонить дважды ---
struct Ref {
    char date[12];  // "2024-12-09"
    int32_t t;
    int32_t eid;
};
bool is_ref_served(const Ref& r);
void mark_ref_served(const Ref& r);
// сбросить дневные состояния (при смене bundle/суток)
void reset_day_state();

// путь файла звука во flash ("/snd/3_9d1f.mp3"); false — id неизвестен пакету
bool sound_file_path(int id, char* out, size_t n);

// сколько времени до следующего события сегодня (мс; <0 — событий больше нет)
int64_t next_event_in_ms();

}  // namespace plan
