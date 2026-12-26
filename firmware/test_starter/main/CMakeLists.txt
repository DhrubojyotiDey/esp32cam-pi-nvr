idf_component_register(SRCS main.cpp INCLUDE_DIRS . ../../camera_starter $ENV{CAMERA_HEADERS}/espressif__esp32-camera/driver/include $ENV{CAMERA_HEADERS}/espressif__esp32-camera/conversions/include $ENV{CAMERA_HEADERS}/espressif__esp_jpeg/include
  PRIV_REQUIRES arduino esp_wifi esp_http_server app_update nvs_flash esp_eth esp_netif esp_event esp_timer mbedtls esp_partition esp_app_format spi_flash driver)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wno-missing-field-initializers)
