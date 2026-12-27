// The last resort is a watchdog in the part of the chip that is always on. It needs no working program: if nobody feeds
// it for the given time it resets the chip, also when starting or restarting hangs. In C because its header is C only.
#include "hal/wdt_hal.h"
#include "soc/rtc.h"

static wdt_hal_context_t s_dog = RWDT_HAL_CONTEXT_DEFAULT();

void dog_start(int seconds)
{
    const uint32_t second = rtc_clk_slow_freq_get_hz();
    wdt_hal_init(&s_dog, WDT_RWDT, 0, false);
    wdt_hal_write_protect_disable(&s_dog);
    wdt_hal_config_stage(&s_dog, WDT_STAGE0, seconds * second, WDT_STAGE_ACTION_RESET_SYSTEM);
    wdt_hal_config_stage(&s_dog, WDT_STAGE1, 10 * second, WDT_STAGE_ACTION_RESET_RTC);    // if that was not enough
    wdt_hal_enable(&s_dog);
    wdt_hal_write_protect_enable(&s_dog);
}

void dog_feed(void)
{
    wdt_hal_write_protect_disable(&s_dog);
    wdt_hal_feed(&s_dog);
    wdt_hal_write_protect_enable(&s_dog);
}
