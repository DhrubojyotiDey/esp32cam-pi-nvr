# ARDUINO_COMPONENTS = a folder that holds the Arduino core as "arduino". CAMERA_HEADERS = the include folder of the Arduino core libraries.
cmake_minimum_required(VERSION 3.16)
set(COMPONENTS main)
set(EXTRA_COMPONENT_DIRS $ENV{ARDUINO_COMPONENTS})
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(starter_test)
