/* Host test of ml_time.h: cc -I../src test_ml_time.c -o /tmp/t && /tmp/t
 * The maixlink-5 restart loop (2027-01-02): a stamp one second newer than "now" gave 4294967295 s. */
#include <assert.h>
#include <stdio.h>
#include "ml_time.h"

int main(void)
{
    assert(ml_since(10, 11) == 0);              /* stamp newer than now: 0, the case of 2027-01-02 */
    assert(ml_since(10, 12) == 0);
    assert(ml_since(10, 10) == 0);
    assert(ml_since(10, 4) == 6);
    assert(ml_since(300, 1) == 299);
    assert(ml_since(7, 0) == 7);                /* never: as long as the board runs */
    assert(ml_stamp(0) == 1 && ml_stamp(5) == 5 && ml_stamp(6) == 6);   /* no more "| 1" (6 became 7) */
    /* the rule of ctl_task: restart only after the limit, never because of a fresh stamp */
    for (uint32_t now = 1; now < 100000; now++)
        for (uint32_t d = 0; d < 3; d++) assert(ml_since(now, ml_stamp(now + d)) < 30);
    assert(ml_since(0x80000010u, 0x7ffffff0u) == 0x20);
    puts("ml_time: all passed");
    return 0;
}
