/*
 * R8Q Optical UDFPS / HyperOS FOD Touch Bridge (staged as /vendor/lib64/libfbas.so)
 *
 * Loaded directly as a DT_NEEDED dependency of android.hardware.biometrics.fingerprint-service.samsung
 * (forwarding to the real LineageOS libbase.so staged as /vendor/lib64/libfb00.so), so it is
 * immune to kernel AT_SECURE=1 LD_PRELOAD stripping across SELinux domain transitions.
 *
 * HyperOS SystemUI (MiuiGxzwManager) does not invoke AOSP AIDL ISession::onPointerDown,
 * so Samsung's Goodix GW9558 HAL (libbauthserver.so) never receives SEM_REQUEST_TOUCH_EVENT
 * and stalls in preenroll_flag=1.
 *
 * This bridge:
 *  1. Observes Session/bauth lifecycle logs via RTLD_NEXT interposition of
 *     __android_log_write and __android_log_buf_write.
 *  2. Resolves ss_fingerprint_request from libbauthserver.so via dlopen(RTLD_NOLOAD).
 *  3. Monitors sec_touchscreen (/dev/input/event*) for touches inside the r8q optical
 *     sensor zone (540, 2144, radius ~120 px) only while a session is active.
 *  4. Toggles Samsung /sys/class/lcd/panel/mask_brightness (HBM) and forwards
 *     SEM_REQUEST_TOUCH_EVENT (2=down, 1=up) directly into libbauthserver.so.
 */
#define _GNU_SOURCE
#include <android/log.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define LOG_TAG "R8Q_FOD_BRIDGE"
#define SEM_REQUEST_TOUCH_EVENT 22
#define MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/mask_brightness"

/* Samsung Galaxy S20 FE (r8q) optical Goodix GW9558 sensor center (540, 2144), r=100 (+margin) */
#define FOD_X_MIN 420
#define FOD_X_MAX 660
#define FOD_Y_MIN 2024
#define FOD_Y_MAX 2264

typedef int (*request_fn)(uint32_t, char*, uint32_t, char*, uint32_t, uint32_t);
typedef int (*log_write_fn)(int, const char*, const char*);
typedef int (*log_buf_write_fn)(int, int, const char*, const char*);

static log_write_fn g_real_log_write = NULL;
static log_buf_write_fn g_real_log_buf_write = NULL;
static request_fn g_real_request = NULL;

static atomic_int g_fp_active = 0;
static atomic_int g_finger_down = 0;

static void bridge_log(int prio, const char* msg) {
    if (!g_real_log_write) {
        g_real_log_write = (log_write_fn)dlsym(RTLD_NEXT, "__android_log_write");
    }
    if (g_real_log_write) {
        g_real_log_write(prio, LOG_TAG, msg);
    }
}

static void set_mask_brightness(int enable) {
    int fd = open(MASK_BRIGHTNESS_PATH, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        char buf[96];
        snprintf(buf, sizeof(buf), "mask_brightness open(%d) failed errno=%d", enable, errno);
        bridge_log(ANDROID_LOG_WARN, buf);
        return;
    }
    const char* val = enable ? "1" : "0";
    ssize_t wr = write(fd, val, 1);
    (void)wr;
    close(fd);
}

static void send_finger_up(void) {
    if (atomic_exchange(&g_finger_down, 0) == 1) {
        if (g_real_request) {
            int rc = g_real_request(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 1);
            char buf[96];
            snprintf(buf, sizeof(buf), "finger UP -> SEM_REQUEST_TOUCH_EVENT(1) rc=%d", rc);
            bridge_log(ANDROID_LOG_INFO, buf);
        }
        set_mask_brightness(0);
    }
}

static void send_finger_down(void) {
    if (atomic_exchange(&g_finger_down, 1) == 0) {
        set_mask_brightness(1);
        usleep(40000); /* 40 ms for OLED HBM mask ramp */
        if (g_real_request) {
            int rc = g_real_request(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 2);
            char buf[96];
            snprintf(buf, sizeof(buf), "finger DOWN -> SEM_REQUEST_TOUCH_EVENT(2) rc=%d", rc);
            bridge_log(ANDROID_LOG_INFO, buf);
        }
    }
}

static void observe_log_line(const char* tag, const char* text) {
    if (!text) {
        return;
    }
    if (strcmp(text, "enroll") == 0 || strcmp(text, "authenticate") == 0) {
        if (atomic_exchange(&g_fp_active, 1) == 0) {
            bridge_log(ANDROID_LOG_INFO, "FP session active=1 (session)");
        }
    } else if (strcmp(text, "cancel") == 0 || strcmp(text, "revokeChallenge") == 0) {
        if (atomic_exchange(&g_fp_active, 0) == 1) {
            bridge_log(ANDROID_LOG_INFO, "FP session active=0 (cancel)");
        }
        send_finger_up();
    } else if (tag && strcmp(tag, "bauth_FPBAuthService") == 0) {
        if (strstr(text, "preenroll_flag : 1") != NULL) {
            if (atomic_exchange(&g_fp_active, 1) == 0) {
                bridge_log(ANDROID_LOG_INFO, "FP session active=1 (bauth preenroll)");
            }
        }
    }
}

int __android_log_write(int prio, const char* tag, const char* text) {
    if (!g_real_log_write) {
        g_real_log_write = (log_write_fn)dlsym(RTLD_NEXT, "__android_log_write");
    }
    if (!tag || strcmp(tag, LOG_TAG) != 0) {
        observe_log_line(tag, text);
    }
    return g_real_log_write ? g_real_log_write(prio, tag, text) : 0;
}

int __android_log_buf_write(int bufID, int prio, const char* tag, const char* text) {
    if (!g_real_log_buf_write) {
        g_real_log_buf_write = (log_buf_write_fn)dlsym(RTLD_NEXT, "__android_log_buf_write");
    }
    if (!tag || strcmp(tag, LOG_TAG) != 0) {
        observe_log_line(tag, text);
    }
    return g_real_log_buf_write ? g_real_log_buf_write(bufID, prio, tag, text) : 0;
}

static int open_touchscreen(void) {
    char path[64];
    char name[128];
    for (int i = 0; i < 32; i++) {
        snprintf(path, sizeof(path), "/dev/input/event%d", i);
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            continue;
        }
        memset(name, 0, sizeof(name));
        if (ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name) >= 0) {
            if (strstr(name, "sec_touchscreen") != NULL) {
                char buf[160];
                snprintf(buf, sizeof(buf), "Opened touchscreen %s (%s)", path, name);
                bridge_log(ANDROID_LOG_INFO, buf);
                return fd;
            }
        }
        close(fd);
    }
    return -1;
}

static void resolve_bauth_request(void) {
    for (int retry = 0; retry < 60 && !g_real_request; retry++) {
        void* h = dlopen("libbauthserver.so", RTLD_NOLOAD | RTLD_LAZY);
        if (h) {
            g_real_request = (request_fn)dlsym(h, "ss_fingerprint_request");
            if (g_real_request) {
                bridge_log(ANDROID_LOG_INFO, "Resolved ss_fingerprint_request from libbauthserver.so");
                return;
            }
        }
        usleep(250000);
    }
    bridge_log(ANDROID_LOG_ERROR, "Timed out resolving ss_fingerprint_request");
}

static void* touch_monitor_thread(void* arg) {
    (void)arg;
    resolve_bauth_request();

    int fd = -1;
    for (int retry = 0; retry < 30 && fd < 0; retry++) {
        fd = open_touchscreen();
        if (fd < 0) {
            sleep(1);
        }
    }
    if (fd < 0) {
        char buf[96];
        snprintf(buf, sizeof(buf), "Failed to open sec_touchscreen (errno=%d)", errno);
        bridge_log(ANDROID_LOG_ERROR, buf);
        return NULL;
    }

    int cur_x = -1;
    int cur_y = -1;
    int touching = 0;
    struct input_event ev;

    while (1) {
        ssize_t n = read(fd, &ev, sizeof(ev));
        if (n != (ssize_t)sizeof(ev)) {
            if (n < 0 && errno == EINTR) {
                continue;
            }
            usleep(100000);
            continue;
        }
        if (ev.type == EV_ABS) {
            if (ev.code == ABS_MT_POSITION_X) {
                cur_x = ev.value;
            } else if (ev.code == ABS_MT_POSITION_Y) {
                cur_y = ev.value;
            } else if (ev.code == ABS_MT_TRACKING_ID) {
                touching = (ev.value >= 0);
            }
        } else if (ev.type == EV_KEY && ev.code == BTN_TOUCH) {
            touching = (ev.value != 0);
        } else if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
            int active = atomic_load(&g_fp_active);
            int in_zone = touching &&
                          cur_x >= FOD_X_MIN && cur_x <= FOD_X_MAX &&
                          cur_y >= FOD_Y_MIN && cur_y <= FOD_Y_MAX;
            if (active && in_zone) {
                send_finger_down();
            } else {
                send_finger_up();
            }
        }
    }
    close(fd);
    return NULL;
}

__attribute__((constructor))
static void fod_bridge_init(void) {
    pthread_t tid;
    if (pthread_create(&tid, NULL, touch_monitor_thread, NULL) == 0) {
        pthread_detach(tid);
        bridge_log(ANDROID_LOG_INFO, "r8q FOD touch bridge initialized (DT_NEEDED)");
    } else {
        bridge_log(ANDROID_LOG_ERROR, "Failed to start FOD touch monitor thread");
    }
}
