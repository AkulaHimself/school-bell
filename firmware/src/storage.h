#pragma once
// ============================================================================
// storage.h — хранилище: LittleFS (bundle JSON + MP3-кэш) и HTTP-загрузки
// с Authorization: Bearer <token> (спец. §7/§8). Атомарная замена: временный
// файл + rename.
// ============================================================================
#include <stdint.h>
#include <stddef.h>
#include <vector>

namespace storage {

bool begin_fs();  // монтирование LittleFS
uint64_t fs_free_bytes();

// --- bundle ---
bool read_bundle_file(std::vector<uint8_t>& out);            // /bundle.json
bool write_bundle_file(const uint8_t* data, size_t len);     // атомарно: tmp + rename
// удалить из /snd всё, что не перечислено в keep (список имён файлов)
int cleanup_sounds(const std::vector<const char*>& keep);
bool sound_exists(const char* fname, int expected_size);
size_t sound_size(const char* fname);

// --- HTTP ---
// GET {server_url}{path} с Bearer-токеном; данные потоково передаются в sink.
// Возвращает HTTP-код (200 = ок) или <0 при ошибке сети.
int http_get_stream(const char* path, bool (*sink)(void* ctx, const uint8_t* chunk, size_t len),
                    void* ctx, size_t* total_len);
// Полная синхронизация пакета: bundle уже применён в plan; докачивает недостающие
// звуки, проверяет sha256, пишет атомарно. true — все звуки на месте.
bool download_missing_sounds();
// полный цикл sync-команды (в отдельной задаче): скачать bundle, применить,
// докачать звуки, очистить илиphans. Возвращает новую версию или -1.
int sync_bundle(bool force, int requested_version);

void set_boot_utc_ms(int64_t ms);
int64_t boot_utc_ms();

}  // namespace storage
