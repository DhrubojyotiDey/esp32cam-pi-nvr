#pragma once
#include <assert.h>
typedef int* SemaphoreHandle_t;
inline SemaphoreHandle_t xSemaphoreCreateMutex() { static int taken; taken = 0; return &taken; }
inline void xSemaphoreTake(SemaphoreHandle_t s, unsigned) { assert(!*s); *s = 1; }      // a second take would hang the camera
inline void xSemaphoreGive(SemaphoreHandle_t s) { assert(*s); *s = 0; }
