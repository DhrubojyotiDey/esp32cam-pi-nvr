set(parts)
if(DEFINED ENV{CAMERA_PARTS})            # else src/idf_component.yml adds them
    set(parts esp32-camera esp_new_jpeg)
    if(NOT "$ENV{CAMERA_DETECT}" STREQUAL "0")
        list(APPEND parts esp-dl human_face_detect pedestrian_detect)
    endif()
endif()
idf_component_register(SRCS "main.cpp" "watchdog.c" INCLUDE_DIRS "." PRIV_REQUIRES ${parts} esp_wifi esp_netif esp_event nvs_flash esp_http_server esp_timer esp_psram esp_http_client app_update esp_app_format mbedtls esp_hal_wdt)
# main.cpp counts what the camera's interrupts report, see __wrap_ll_cam_send_event there.
target_link_options(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=ll_cam_send_event")
