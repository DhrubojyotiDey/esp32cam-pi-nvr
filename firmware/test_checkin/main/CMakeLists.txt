idf_component_register(SRCS main.cpp INCLUDE_DIRS . ../../common
  PRIV_REQUIRES esp_http_server app_update nvs_flash esp_eth esp_netif esp_event esp_timer mbedtls esp_partition esp_app_format esp_wifi)
