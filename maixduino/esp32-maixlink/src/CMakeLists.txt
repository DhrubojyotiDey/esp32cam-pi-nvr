# k210_app.bin is the K210 camera program (maixduino/maixcam.py and maixlink.py) packed by tools/make_k210_bundle.py.
# It is made again whenever one of those files changes.
set(MAIXDUINO_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../..")
set(K210_FILES "${MAIXDUINO_DIR}/maixcam.py" "${MAIXDUINO_DIR}/maixlink.py")   # = BUNDLE in make_k210_bundle.py
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${K210_FILES} "${CMAKE_CURRENT_SOURCE_DIR}/../tools/make_k210_bundle.py")
if(NOT CMAKE_BUILD_EARLY_EXPANSION)    # not during ESP-IDF's first pass, which only reads the requirements
    idf_build_get_property(python PYTHON)
    if(NOT python)
        set(python python3)
    endif()
    execute_process(COMMAND ${python} "${CMAKE_CURRENT_SOURCE_DIR}/../tools/make_k210_bundle.py"
                            "${MAIXDUINO_DIR}" "${CMAKE_CURRENT_SOURCE_DIR}/k210_app.bin"
                    RESULT_VARIABLE BUNDLE_RC)
    if(NOT BUNDLE_RC EQUAL 0)
        message(FATAL_ERROR "make_k210_bundle.py failed")
    endif()
endif()
idf_component_register(SRCS "main.c" "ota.c" "k210app.c" "wn_glue.cpp"
                       INCLUDE_DIRS "."
                       PRIV_REQUIRES driver vfs esp_wifi esp_netif esp_event nvs_flash esp_http_server app_update
                                     esp_timer mbedtls esp_app_format lwip
                       EMBED_FILES "k210_app.bin")
