//==CLEAN-BEGIN==
// True when the running system came over Wi-Fi. Each wireless update raises a counter in "otadata"; an upload by USB
// always sets it back to 1. It stays raised when the board went back to the old version.
static bool updated_by_wifi(const esp_partition_t* part) {
  for (int i = 0; i < 2; i++) {
    esp_ota_select_entry_t e;
    if (esp_partition_read(part, i * 4096, &e, sizeof(e)) != ESP_OK || e.ota_seq == 0xFFFFFFFF) continue;
    if (e.ota_seq > 1 && e.crc == crc32_le(0xFFFFFFFF, (const uint8_t*)&e.ota_seq, 4)) return true;
  }
  return false;
}

// Erases everything the board remembers (Wi-Fi, pairing, settings) once after each upload by USB.
// How it notices an upload: uploading always rewrites the small "otadata" area of the flash, which only wireless
// updates use besides. A note left at its end survives restarts and power cuts but not an upload. The note also names the
// firmware, for tools that write only the program itself.
struct UploadNote { uint32_t magic; uint8_t app[24]; uint32_t cleaned; };

static void clean_after_upload() {
  const esp_partition_t* part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_OTA, NULL);
  if (!part) { Serial.println("no otadata area: old settings are kept after an upload"); return; }
  if (updated_by_wifi(part)) return;
  const size_t sector = part->size - 4096, at = part->size - 256, first = offsetof(UploadNote, cleaned);
  UploadNote want, have;
  want.magic = 0x544F4E55;
  memcpy(want.app, esp_app_get_description()->app_elf_sha256, sizeof(want.app));
  want.cleaned = 0x4E41454C;
  if (esp_partition_read(part, at, &have, sizeof(have)) != ESP_OK) return;
  if (!memcmp(&have, &want, sizeof(want))) return;           // normal restart

  // Leave the note first and check it: if it could not be kept, the board would forget its Wi-Fi at every start.
  if (memcmp(&have, &want, first) || have.cleaned != 0xFFFFFFFF) {
    bool blank = true;
    for (size_t i = 0; i < sizeof(have); i++) if (((uint8_t*)&have)[i] != 0xFF) blank = false;
    if (!blank) esp_partition_erase_range(part, sector, 4096);
    esp_partition_write(part, at, &want, first);
    if (esp_partition_read(part, at, &have, sizeof(have)) != ESP_OK || memcmp(&have, &want, first)) {
      Serial.println("could not leave the upload note: old settings are kept");
      return;
    }
  }
  nvs_flash_deinit();
  esp_err_t e = nvs_flash_erase();
  if (e == ESP_OK) e = nvs_flash_init();
  if (e == ESP_OK) e = esp_partition_write(part, at + first, &want.cleaned, sizeof(want.cleaned));
  if (e == ESP_OK) Serial.println("New upload: saved Wi-Fi, pairing and settings erased");
  else Serial.printf("Clean start failed (%s), trying again at the next start\n", esp_err_to_name(e));
}
