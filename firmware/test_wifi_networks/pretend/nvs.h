// The camera's settings memory, kept in a map.
#pragma once
#include <map>
#include <string>
#include <string.h>
#include <stdint.h>
typedef int esp_err_t; typedef int nvs_handle_t;
enum { ESP_OK = 0, ESP_FAIL = -1 }; enum { NVS_READONLY, NVS_READWRITE };
inline std::map<std::string, std::string> flash; inline std::string nvs_space; inline int nvs_writes;
inline esp_err_t nvs_open(const char* n, int mode, nvs_handle_t* h) {
  nvs_space = std::string(n) + "/"; *h = 1;
  if (mode == NVS_READWRITE) return ESP_OK;
  auto i = flash.lower_bound(nvs_space);
  return i != flash.end() && !i->first.compare(0, nvs_space.size(), nvs_space) ? ESP_OK : ESP_FAIL;
}
inline void nvs_close(nvs_handle_t) {}
inline esp_err_t nvs_commit(nvs_handle_t) { return ESP_OK; }
inline esp_err_t nvs_get_blob(nvs_handle_t, const char* k, void* out, size_t* n) {
  auto i = flash.find(nvs_space + k);
  if (i == flash.end() || i->second.size() > *n) return ESP_FAIL;
  memcpy(out, i->second.data(), *n = i->second.size());
  return ESP_OK;
}
inline esp_err_t nvs_set_blob(nvs_handle_t, const char* k, const void* v, size_t n) { flash[nvs_space + k] = std::string((const char*)v, n); nvs_writes++; return ESP_OK; }
inline esp_err_t nvs_get_str(nvs_handle_t h, const char* k, char* out, size_t* n) { return nvs_get_blob(h, k, out, n); }
inline esp_err_t nvs_set_str(nvs_handle_t h, const char* k, const char* v) { return nvs_set_blob(h, k, v, strlen(v) + 1); }
