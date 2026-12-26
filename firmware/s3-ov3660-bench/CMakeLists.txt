cmake_minimum_required(VERSION 3.16.0)
# Build with ESP-IDF v6.0 idf.py (PlatformIO cannot embed the esp-dl model files, 2026-12-25).
set(EXTRA_COMPONENT_DIRS ${CMAKE_CURRENT_LIST_DIR}/src)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(s3_ov3660_bench)
