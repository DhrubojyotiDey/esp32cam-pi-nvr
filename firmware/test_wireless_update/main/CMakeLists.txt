# The clean-start code is taken from the sketch itself, so the test runs the real thing.
file(READ ${CMAKE_CURRENT_LIST_DIR}/../../esp32cam_motion/esp32cam_motion.ino INO)
string(FIND "${INO}" "//==CLEAN-BEGIN==" A)
string(FIND "${INO}" "//==CLEAN-END==" B)
math(EXPR N "${B} - ${A}")
string(SUBSTRING "${INO}" ${A} ${N} CLEAN)
file(WRITE ${CMAKE_CURRENT_BINARY_DIR}/clean.inc "${CLEAN}")
idf_component_register(SRCS main.cpp INCLUDE_DIRS . ../../common ${CMAKE_CURRENT_BINARY_DIR}
  PRIV_REQUIRES esp_http_server app_update nvs_flash esp_eth esp_netif esp_event esp_timer mbedtls esp_partition esp_app_format esp_wifi)
target_compile_definitions(${COMPONENT_LIB} PRIVATE T_VERSION="$ENV{T_VERSION}" T_BOARD="$ENV{T_BOARD}" T_MODE=$ENV{T_MODE})
