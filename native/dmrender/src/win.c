#include <string.h>
#include <stdint.h>
#include <time.h>
#include "dm.h"

/* 软件渲染路径：直接往 ANativeWindow 缓冲里涂一条红色条带 */
void dm_win_draw(void *bits, int w, int h, int stride, int format) {
    if (!bits || w <= 0 || h <= 0) return;
    int bw = w / 3, bh = h / 14;
    if (bh < 4) bh = 4;
    int x0 = (int)((double)(dm_now_ms() % 8000) / 8000.0 * (w - bw));
    int y0 = h / 22;
    for (int y = y0; y < y0 + bh && y < h; y++) {
        for (int x = x0; x < x0 + bw && x < w; x++) {
            if (format == 1 || format == 2) {           /* RGBA_8888 / RGBX_8888 */
                uint8_t *p = (uint8_t *)bits + (size_t)y * stride * 4 + (size_t)x * 4;
                p[0] = 255; p[1] = 40; p[2] = 40; p[3] = 255;
            } else if (format == 4) {                   /* RGB_565 */
                uint16_t *p = (uint16_t *)bits + (size_t)y * (stride / 2) + x;
                *p = 0xF800;
            }
        }
    }
}
