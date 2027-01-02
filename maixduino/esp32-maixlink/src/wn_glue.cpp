/* Several saved Wi-Fi networks for maixlink, from firmware/common/wifi_networks.h (shared with the ESP32 cameras).
 *
 * wifi_networks.h is C++; this file gives it the radio (as the S3 firmware does) and offers plain C functions to
 * main.c. The networks live in NVS "wifinets"; NVS "wifi" (ssid, pass) keeps the last one that worked, which is
 * where provision.py and the "WIFI" serial command have always put the one network. Passwords are never printed.
 */
#include "wifi_networks.h"
#include "esp_wifi.h"
#include "wn_glue.h"

static volatile bool s_scan_done = false;
static bool (*s_hold)(void) = nullptr;

static void radio_join(const WnNet &net, const WnSeen *ap)
{
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(100));                  /* until the old connection is gone */
    wifi_config_t wc = {};
    memcpy(wc.sta.ssid, net.ssid, strlen(net.ssid));             /* 32 characters have no room for an end */
    memcpy(wc.sta.password, net.pass, strlen(net.pass));
    wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    wc.sta.pmf_cfg.capable = true;
    if (ap) { wc.sta.bssid_set = true; memcpy(wc.sta.bssid, ap->bssid, 6); wc.sta.channel = ap->channel; }
    const esp_err_t e = esp_wifi_set_config(WIFI_IF_STA, &wc);
    memset(&wc, 0, sizeof wc);
    if (e != ESP_OK) printf("WIFI set_config: %s\n", esp_err_to_name(e));
    esp_wifi_connect();
}
static void radio_again(void) { esp_wifi_connect(); }
static bool radio_scan(void)
{
    s_scan_done = false;
    return esp_wifi_scan_start(nullptr, false) == ESP_OK;
}
static int radio_scanned(WnSeen *out, int max)
{
    if (!s_scan_done) return -1;
    wifi_ap_record_t ap;
    int n = 0;                                       /* one by one, strongest first */
    while (n < max && esp_wifi_scan_get_ap_record(&ap) == ESP_OK) {
        out[n] = {};
        strlcpy(out[n].ssid, (const char *)ap.ssid, sizeof out[n].ssid);
        out[n].rssi = ap.rssi; out[n].channel = ap.primary; out[n].open = ap.authmode == WIFI_AUTH_OPEN;
        memcpy(out[n].bssid, ap.bssid, 6);
        n++;
    }
    esp_wifi_clear_ap_list();
    return n;
}
static bool radio_link(WnLink *out)
{
    wifi_ap_record_t ap;
    if (esp_wifi_sta_get_ap_info(&ap) != ESP_OK) return false;
    out->rssi = ap.rssi; out->channel = ap.primary;
    memcpy(out->bssid, ap.bssid, 6);
    return true;
}
static bool radio_paired(void) { return true; }   /* maixlink always has a hub address (built in, or saved by /pair or HUB) */
static bool radio_hold(void) { return s_hold && s_hold(); }

extern "C" {
void mlw_begin(const char *id, bool (*hold)(void))
{
    s_hold = hold;
    wn_begin({radio_join, radio_again, radio_scan, radio_scanned, radio_link, radio_paired, radio_hold}, id);
}
void mlw_tick(uint32_t ms) { wn_tick(ms); }
void mlw_scan_done(void) { s_scan_done = true; }
void mlw_on_ip(void) { wn_on_ip(); }
void mlw_on_lost(uint8_t reason) { wn_on_lost(reason); }
void mlw_pi_seen(void) { wn_pi_seen(); }
int mlw_count(void) { return wn.n; }
bool mlw_online(void) { return wn_is_online(); }
uint32_t mlw_patience_ms(void) { return wn_patience_ms(); }
bool mlw_link(int *rssi, int *channel)
{
    WnLink l;
    if (!radio_link(&l)) return false;
    *rssi = l.rssi; *channel = l.channel;
    return true;
}
void mlw_register(httpd_handle_t server, bool (*from_pi)(httpd_req_t *)) { wn_register(server, from_pi); }
}
