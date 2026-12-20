// ============================================================================
// storage.cpp — LittleFS, HTTP-загрузки, SHA-256 проверка звуков.
// ============================================================================
#include "storage.h"

#include <Arduino.h>
#include <HTTPClient.h>
#include <LittleFS.h>
#include <NetworkClient.h>
#include <mbedtls/sha256.h>
#include <time.h>

#include "logbuf.h"
#include "plan.h"
#include "settings.h"

namespace storage {

namespace {

int64_t s_boot_utc_ms = 0;

bool url_from_settings(char* out, size_t n) {
    const char* base = st().server_url;
    if (!base || !*base) return false;
    // убираем хвостовой '/'
    size_t len = strlen(base);
    if (len && base[len - 1] == '/') len--;
    if ((size_t)(len + 1) >= n) return false;
    memcpy(out, base, len);
    out[len] = 0;
    return true;
}

}  // namespace

bool begin_fs() {
    return LittleFS.begin(true);  // true = форматировать при первом старте
}

uint64_t fs_free_bytes() {
    if (!LittleFS.exists("/")) return 0;
    return LittleFS.totalBytes() - LittleFS.usedBytes();
}

bool read_bundle_file(std::vector<uint8_t>& out) {
    if (!LittleFS.exists("/bundle.json")) return false;
    File f = LittleFS.open("/bundle.json", FILE_READ);
    if (!f) return false;
    size_t sz = f.size();
    if (sz == 0 || sz > 2 * 1024 * 1024) {
        f.close();
        return false;
    }
    out.resize(sz);
    size_t got = f.read(out.data(), sz);
    f.close();
    return got == sz;
}

bool write_bundle_file(const uint8_t* data, size_t len) {
    File f = LittleFS.open("/bundle.json.tmp", FILE_WRITE);
    if (!f) return false;
    size_t w = f.write(data, len);
    f.close();
    if (w != len) {
        LittleFS.remove("/bundle.json.tmp");
        return false;
    }
    LittleFS.remove("/bundle.json");
    return LittleFS.rename("/bundle.json.tmp", "/bundle.json");
}

bool sound_exists(const char* fname, int expected_size) {
    char path[128];
    snprintf(path, sizeof(path), "/snd/%s", fname);
    if (!LittleFS.exists(path)) return false;
    if (expected_size > 0) {
        File f = LittleFS.open(path, FILE_READ);
        if (!f) return false;
        size_t sz = f.size();
        f.close();
        if ((int)sz != expected_size) return false;  // частичный файл — перекачаем
    }
    return true;
}

size_t sound_size(const char* fname) {
    char path[128];
    snprintf(path, sizeof(path), "/snd/%s", fname);
    if (!LittleFS.exists(path)) return 0;
    File f = LittleFS.open(path, FILE_READ);
    if (!f) return 0;
    size_t sz = f.size();
    f.close();
    return sz;
}

int cleanup_sounds(const std::vector<const char*>& keep) {
    File dir = LittleFS.open("/snd");
    if (!dir || !dir.isDirectory()) return 0;
    int removed = 0;
    File f;
    // LittleFS: next() перебирает файлы каталога
    while ((f = dir.openNextFile())) {
        String name = f.name();
        f.close();
        // имя может быть "/snd/xxx.mp3" — оставляем голое имя
        const char* base = name.c_str();
        if (strncmp(base, "/snd/", 5) == 0) base += 5;
        String s(base);
        bool found = false;
        for (const char* k : keep) {
            if (s == k) {
                found = true;
                break;
            }
        }
        if (!found) {
            char path[160];
            snprintf(path, sizeof(path), "/snd/%s", base);
            if (LittleFS.remove(path)) removed++;
        }
    }
    dir.close();
    return removed;
}

int http_get_stream(const char* path, bool (*sink)(void*, const uint8_t*, size_t), void* ctx,
                    size_t* total_len) {
    char url[256];
    if (!url_from_settings(url, sizeof(url))) return -10;
    strlcat(url, path, sizeof(url));

    NetworkClient client;
    HTTPClient http;
    http.setConnectTimeout(10000);
    http.setTimeout(30000);
    if (!http.begin(client, url)) return -11;
    String auth = "Bearer ";
    auth += st().token;
    http.addHeader("Authorization", auth);
    int code = http.GET();
    if (code != 200) {
        http.end();
        return code;
    }
    size_t total = 0;
    int rc = 200;
    NetworkClient* stream = http.getStreamPtr();
    uint8_t buf[2048];
    bool ok = true;
    while (http.connected() || stream->available()) {
        size_t avail = stream->available();
        if (avail == 0) {
            delay(2);
            continue;
        }
        int c = stream->readBytes(buf, avail > sizeof(buf) ? sizeof(buf) : avail);
        if (c <= 0) break;
        if (sink && !sink(ctx, buf, (size_t)c)) {
            ok = false;
            break;
        }
        total += (size_t)c;
    }
    http.end();
    if (total_len) *total_len = total;
    return ok ? rc : -12;
}

bool download_missing_sounds() {
    const plan::PlanModel* m = plan::model();
    if (!m || m->sounds.empty()) return true;
    bool all_ok = true;
    for (auto& s : m->sounds) {
        if (sound_exists(s.file, s.size)) continue;
        char path[192];
        snprintf(path, sizeof(path), "/api/controller/files/%s", s.file);

        // пишем во временный файл + считаем sha256
        char tmp[136];
        snprintf(tmp, sizeof(tmp), "/snd/%s.tmp", s.file);
        File f = LittleFS.open(tmp, FILE_WRITE);
        if (!f) {
            all_ok = false;
            continue;
        }
        size_t total = 0;
        int code = http_get_stream(path,
                                   [](void* ctx, const uint8_t* chunk, size_t len) -> bool {
                                       File* ff = (File*)ctx;
                                       return ff->write(chunk, len) == len;
                                   },
                                   &f, &total);
        f.close();
        if (code != 200 || total == 0) {
            LittleFS.remove(tmp);
            char msg[192];
            snprintf(msg, sizeof(msg), "GET %s: код %d", s.file, code);
            logbuf::add(logbuf::EV_SOUND_DOWNLOAD, msg, false, nullptr);
            all_ok = false;
            continue;
        }
        // проверка sha256 по содержимому файла
        File r = LittleFS.open(tmp, FILE_READ);
        if (!r) {
            LittleFS.remove(tmp);
            all_ok = false;
            continue;
        }
        mbedtls_sha256_context sha;
        mbedtls_sha256_init(&sha);
        mbedtls_sha256_starts(&sha, 0);
        uint8_t buf[2048];
        bool ok = true;
        while (r.available()) {
            int c = r.readBytes((char*)buf, sizeof(buf));
            if (c <= 0) break;
            if (mbedtls_sha256_update(&sha, buf, (size_t)c) != 0) {
                ok = false;
                break;
            }
        }
        uint8_t digest[32];
        if (ok) ok = mbedtls_sha256_finish(&sha, digest) == 0;
        mbedtls_sha256_free(&sha);
        r.close();
        char hex[65];
        for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", digest[i]);
        if (!ok || (s.sha256[0] && strcasecmp(hex, s.sha256) != 0)) {
            char msg[192];
            snprintf(msg, sizeof(msg), "sha256 %s: ожидался %.16s…, получен %.16s…", s.file,
                     s.sha256, hex);
            logbuf::add(logbuf::EV_SOUND_DOWNLOAD, msg, false, nullptr);
            LittleFS.remove(tmp);
            all_ok = false;
            continue;
        }
        // атомарная замена
        char final_path[128];
        snprintf(final_path, sizeof(final_path), "/snd/%s", s.file);
        LittleFS.remove(final_path);
        if (!LittleFS.rename(tmp, final_path)) {
            LittleFS.remove(tmp);
            all_ok = false;
            continue;
        }
        char msg[128];
        snprintf(msg, sizeof(msg), "%s (%zu байт)", s.file, total);
        logbuf::add(logbuf::EV_SOUND_DOWNLOAD, msg, true, nullptr);
    }
    return all_ok;
}

int sync_bundle(bool force, int requested_version) {
    int current = plan::version();
    if (!force && requested_version > 0 && requested_version == current) {
        return current;  // версия уже установлена
    }
    size_t total = 0;
    std::vector<uint8_t> buf;
    // сначала грузим в память, потом применяем (при неудаче прежний пакет жив)
    int code = http_get_stream(
        "/api/controller/bundle",
        [](void* ctx, const uint8_t* chunk, size_t len) -> bool {
            auto* v = (std::vector<uint8_t>*)ctx;
            v->insert(v->end(), chunk, chunk + len);
            return v->size() < 4 * 1024 * 1024;
        },
        &buf, &total);
    if (code != 200 || buf.empty()) {
        char msg[128];
        snprintf(msg, sizeof(msg), "GET bundle: код %d, байт %zu", code, total);
        logbuf::add(logbuf::EV_BUNDLE_FAIL, msg, false, nullptr);
        return -1;
    }
    int ver = 0;
    if (!plan::parse_and_store(buf.data(), buf.size(), &ver)) {
        logbuf::add(logbuf::EV_BUNDLE_FAIL, "ошибка разбора JSON пакета", false, nullptr);
        return -1;
    }
    if (!write_bundle_file(buf.data(), buf.size())) {
        logbuf::add(logbuf::EV_BUNDLE_FAIL, "ошибка записи bundle.json", false, nullptr);
        return -1;
    }
    // звуки: недостающие докачиваем, лишние удаляем (спец. §8)
    const plan::PlanModel* m = plan::model();
    std::vector<const char*> keep;
    for (auto& s : m->sounds) keep.push_back(s.file);
    cleanup_sounds(keep);
    bool sounds_ok = download_missing_sounds();

    char msg[128];
    snprintf(msg, sizeof(msg), "версия %d, звуков %u%s", ver, (unsigned)keep.size(),
             sounds_ok ? "" : ", есть недокачанные");
    logbuf::add(logbuf::EV_BUNDLE_UPDATE, msg, true, nullptr);
    return ver;
}

void set_boot_utc_ms(int64_t ms) { s_boot_utc_ms = ms; }
int64_t boot_utc_ms() { return s_boot_utc_ms; }

}  // namespace storage
