cmake_minimum_required(VERSION 3.16.0)
# Build with ESP-IDF v6.0 idf.py (PlatformIO cannot embed the esp-dl model files, 2026-12-25).
# CAMERA_PARTS: folder with Espressif's camera, JPEG and detection code when the component manager is off, as on the Pi
# (pi/install_builder.sh). Without it, idf.py downloads them.
set(EXTRA_COMPONENT_DIRS ${CMAKE_CURRENT_LIST_DIR}/src $ENV{CAMERA_PARTS})
set(COMPONENTS src)                      # only what the firmware uses, not all of ESP-IDF
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(s3_ov3660_bench)
