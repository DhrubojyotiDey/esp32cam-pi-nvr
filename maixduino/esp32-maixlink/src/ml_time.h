/* Seconds since a stamp, for uptime stamps taken by other tasks (maixlink-6).
 * A stamp can be a little newer than a "now" read earlier by the caller; that counts as 0 s ago, never as
 * 4 billion seconds (the maixlink-5 restart loop of 2027-01-02). A stamp of 0 means "never". */
#pragma once
#include <stdint.h>
static inline uint32_t ml_stamp(uint32_t up_s) { return up_s ? up_s : 1; }
static inline uint32_t ml_since(uint32_t now, uint32_t stamp)
{
    if (!stamp) return now;                       /* never: as long as the board runs */
    return (int32_t)(now - stamp) < 0 ? 0 : now - stamp;
}
