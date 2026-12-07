#ifndef DM_H
#define DM_H
#include <stdint.h>
#include <stddef.h>
#include <android/log.h>
#include <time.h>

static inline long long dm_now_ms(void){ struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return (long long)ts.tv_sec*1000 + ts.tv_nsec/1000000; }

#define DM_TAG "DmRender"
void dm_logf(int prio, const char *fmt, ...);
#define LOGI(...) dm_logf(ANDROID_LOG_INFO,  __VA_ARGS__)
#define LOGW(...) dm_logf(ANDROID_LOG_WARN,  __VA_ARGS__)
#define LOGE(...) dm_logf(ANDROID_LOG_ERROR, __VA_ARGS__)

/* GOT 改写：把 lib 中导入符号 name 的 GOT 槽改成 repl，返回原地址（未找到返回 NULL） */
void *dm_patch_got(const char *soname, const char *name, void *repl);
/* 在已加载的库里按名字找导出符号 */
void *dm_dlsym_in(const char *soname, const char *name);
/* 等某个 so 被加载 */
int dm_wait_loaded(const char *soname, int timeout_ms);

void dm_gl_init(void);
void dm_gl_draw(int w, int h);
void dm_win_draw(void *bits, int w, int h, int stride, int format);
#endif
