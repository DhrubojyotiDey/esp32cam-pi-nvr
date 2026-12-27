// Reads JPEGs from standard input (4 bytes length, then the picture), prints one digit per picture:
// 0 whole, 1 damaged, 2 unknown. Built and fed by run_test.py. With a number as argument: checks each that many times
// and prints the time per picture. With "filter": one after the other as from a camera, 0 sent, 1 held back.
#include "../common/jpeg_check.h"
#include <chrono>
#include <stdio.h>
#include <stdlib.h>
#include <vector>

int main(int argc, char **argv) {
  static PictureFilter f;
  JpegCheck &c = f.jpeg;
  const bool filter = argc > 1 && !strcmp(argv[1], "filter");
  int times = argc > 1 && !filter ? atoi(argv[1]) : 1, count = 0;
  double us = 0;
  uint8_t l[4];
  while (fread(l, 1, 4, stdin) == 4) {
    size_t n = l[0] | l[1] << 8 | l[2] << 16 | (size_t)l[3] << 24;
    std::vector<uint8_t> v(n);                  // exactly as long as the picture, so that a sanitizer sees any step too far
    if (fread(v.data(), 1, n, stdin) != n) return 1;
    auto t = std::chrono::steady_clock::now();
    int r = 0;
    if (filter) r = !f.good(v.data(), n);
    else for (int i = 0; i < times; i++) r = c.check(v.data(), n);
    us += std::chrono::duration<double, std::micro>(std::chrono::steady_clock::now() - t).count() / times;
    count++;
    if (times == 1) putchar('0' + r);
  }
  if (times > 1) printf("%.0f us per picture", us / count);
  if (filter) printf(" %u", (unsigned)f.checked);
  putchar('\n');
}
