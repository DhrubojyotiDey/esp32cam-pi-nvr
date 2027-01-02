/* C side of wn_glue.cpp: several saved Wi-Fi networks (firmware/common/wifi_networks.h). */
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_http_server.h"
#ifdef __cplusplus
extern "C" {
#endif
void mlw_begin(const char *id, bool (*hold)(void));     /* after NVS, before esp_wifi_start; hold = stay put (update on trial) */
void mlw_tick(uint32_t ms);                             /* several times a second, from one task; ms since the start */
void mlw_scan_done(void);                               /* WIFI_EVENT_SCAN_DONE */
void mlw_on_ip(void);                                   /* IP_EVENT_STA_GOT_IP */
void mlw_on_lost(uint8_t reason);                       /* WIFI_EVENT_STA_DISCONNECTED */
void mlw_pi_seen(void);                                 /* the hub was reached */
int mlw_count(void);                                    /* saved networks */
bool mlw_online(void);
uint32_t mlw_patience_ms(void);                         /* how long the module may stay offline while it tries them all */
bool mlw_link(int *rssi, int *channel);
void mlw_register(httpd_handle_t server, bool (*from_pi)(httpd_req_t *));   /* GET and POST /wifi, 2 handlers */
#ifdef __cplusplus
}
#endif
