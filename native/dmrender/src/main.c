#define _GNU_SOURCE
#include <pthread.h>
#include <stdio.h>
#include <stdarg.h>
#include <time.h>
#include <unistd.h>
#include <dlfcn.h>
#include <string.h>
#include <android/native_window.h>
#include <EGL/egl.h>
#include <jni.h>
#include "dm.h"

int dm_toast(const char *msg);
static void toast_async(const char *msg);

static EGLBoolean (*real_swap)(EGLDisplay, EGLSurface) = NULL;
static int (*real_lock)(ANativeWindow *, ANativeWindow_Buffer *) = NULL;
static int (*real_unlock)(ANativeWindow *) = NULL;
static volatile int swaps = 0, locks = 0, gl_fail = 0;
static FILE *logf_ = NULL;
static pthread_once_t log_once = PTHREAD_ONCE_INIT;

static void log_open(void) {
    const char *paths[] = {
        "/storage/emulated/0/Android/data/com.trim.media/files/dmrender.log",
        "/sdcard/Android/data/com.trim.media/files/dmrender.log",
        NULL
    };
    for (int i = 0; paths[i]; i++) {
        logf_ = fopen(paths[i], "a");
        if (logf_) break;
    }
}

void dm_logf(int prio, const char *fmt, ...) {
    char buf[1024];
    va_list ap; va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    __android_log_print(prio, DM_TAG, "%s", buf);
    pthread_once(&log_once, log_open);
    if (logf_) {
        struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
        fprintf(logf_, "%lld.%03ld %c %s\n", (long long)ts.tv_sec, ts.tv_nsec / 1000000,
                prio == ANDROID_LOG_ERROR ? 'E' : (prio == ANDROID_LOG_WARN ? 'W' : 'I'), buf);
        fflush(logf_);
    }
}

static EGLBoolean hook_swap(EGLDisplay dpy, EGLSurface surf) {
    if (__sync_add_and_fetch(&swaps, 1) <= 3 || swaps % 120 == 0)
        LOGI("eglSwapBuffers #%d surf=%p", swaps, (void *)surf);
    EGLint w = 0, h = 0;
    if (eglQuerySurface(dpy, surf, EGL_WIDTH, &w) && eglQuerySurface(dpy, surf, EGL_HEIGHT, &h) && w > 0 && h > 0) {
        dm_gl_draw(w, h);
    } else if (__sync_add_and_fetch(&gl_fail, 1) <= 3) {
        LOGW("eglQuerySurface failed for surf=%p", (void *)surf);
    }
    return real_swap ? real_swap(dpy, surf) : EGL_TRUE;
}

static int hook_lock(ANativeWindow *win, ANativeWindow_Buffer *buf) {
    int rc = real_lock ? real_lock(win, buf) : -1;
    if (rc == 0 && buf && buf->bits) {
        if (__sync_add_and_fetch(&locks, 1) <= 3 || locks % 120 == 0)
            LOGI("ANativeWindow_lock #%d %dx%d stride=%d fmt=%d", locks, buf->width, buf->height, buf->stride, buf->format);
        dm_win_draw(buf->bits, buf->width, buf->height, buf->stride, buf->format);
    }
    return rc;
}

static int hook_unlock(ANativeWindow *win) { return real_unlock ? real_unlock(win) : 0; }

static void *dm_thread(void *arg) {
    (void)arg;
    LOGI("dmrender loaded pid=%d", getpid());
    if (!dm_wait_loaded("libijksdl.so", 180000)) { LOGE("libijksdl.so never loaded (180s), player may be exo-only"); return NULL; }
    LOGI("libijksdl.so loaded, patching");
    void *o;
    o = dm_patch_got("libijksdl.so", "eglSwapBuffers", (void *)hook_swap);
    if (o) { real_swap = (EGLBoolean (*)(EGLDisplay, EGLSurface))o; LOGI("hook eglSwapBuffers ok orig=%p", o); }
    else LOGE("hook eglSwapBuffers FAILED");
    const char *extra[] = {"eglSwapBuffersWithDamageKHR", "eglSwapBuffersWithDamageEXT", NULL};
    for (int i = 0; extra[i]; i++) {
        void *oe = dm_patch_got("libijksdl.so", extra[i], (void *)hook_swap);
        LOGI("hook %s -> %p", extra[i], oe);
    }
    o = dm_patch_got("libijksdl.so", "ANativeWindow_lock", (void *)hook_lock);
    if (o) { real_lock = (int (*)(ANativeWindow *, ANativeWindow_Buffer *))o; LOGI("hook ANativeWindow_lock ok orig=%p", o); }
    else LOGE("hook ANativeWindow_lock FAILED");
    o = dm_patch_got("libijksdl.so", "ANativeWindow_unlockAndPost", (void *)hook_unlock);
    if (o) { real_unlock = (int (*)(ANativeWindow *))o; LOGI("hook unlockAndPost ok orig=%p", o); }
    else LOGE("hook unlockAndPost FAILED");
    toast_async("dmrender hook 完成");
    return NULL;
}

/* 用 Toast 告诉用户「库已注入」，无需 logcat 也能判断 */
static JavaVM *g_vm = NULL;

int dm_toast(const char *msg) {
    if (!g_vm) {
        JavaVM *vms[1]; jsize n = 0;
        if (JNI_GetCreatedJavaVMs(vms, 1, &n) != JNI_OK || n < 1) return 0;
        g_vm = vms[0];
    }
    JNIEnv *env = NULL;
    int attached = 0;
    if ((*g_vm)->GetEnv(g_vm, (void **)&env, JNI_VERSION_1_6) != JNI_OK) {
        if ((*g_vm)->AttachCurrentThread(g_vm, &env, NULL) != JNI_OK) return 0;
        attached = 1;
    }
    int ok = 0;
    jclass at = (*env)->FindClass(env, "android/app/ActivityThread");
    jobject app = NULL;
    if (at) {
        jmethodID cur = (*env)->GetStaticMethodID(env, at, "currentApplication", "()Landroid/app/Application;");
        if (cur) app = (*env)->CallStaticObjectMethod(env, at, cur);
    }
    jclass tc = (*env)->FindClass(env, "android/widget/Toast");
    if (app && tc) {
        jmethodID mk = (*env)->GetStaticMethodID(env, tc, "makeText",
            "(Landroid/content/Context;Ljava/lang/CharSequence;I)Landroid/widget/Toast;");
        if (mk) {
            jstring js = (*env)->NewStringUTF(env, msg);
            jobject toast = (*env)->CallStaticObjectMethod(env, tc, mk, app, js, (jint)1);
            if (toast) {
                jclass tcl = (*env)->GetObjectClass(env, toast);
                jmethodID show = (*env)->GetMethodID(env, tcl, "show", "()V");
                if (show) { (*env)->CallVoidMethod(env, toast, show); ok = 1; }
            }
        }
    }
    if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
    if (attached) (*g_vm)->DetachCurrentThread(g_vm);
    return ok;
}

/* 反复重试：App 启动早期 currentApplication 可能还是 null */
static void *toast_thread(void *arg) {
    const char *msg = (const char *)arg;
    for (int i = 0; i < 20; i++) {
        if (dm_toast(msg)) return NULL;
        sleep(2);
    }
    return NULL;
}

static void toast_async(const char *msg) {
    pthread_t t;
    if (pthread_create(&t, NULL, toast_thread, (void *)msg) == 0) pthread_detach(t);
}

__attribute__((constructor)) static void dm_ctor(void) {
    pthread_t th;
    if (pthread_create(&th, NULL, dm_thread, NULL) == 0) pthread_detach(th);
    else LOGE("pthread_create failed");
    toast_async("dmrender 已注入（探针）");
}
