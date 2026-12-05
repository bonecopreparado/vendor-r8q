/*
 * R8Q Optical UDFPS / HyperOS FOD Touch & HBM Bridge v4 (staged as /vendor/lib64/libfbas.so)
 *
 * Loaded directly as DT_NEEDED by android.hardware.biometrics.fingerprint-service.samsung
 * (forwarding to real LineageOS libbase.so staged at /vendor/lib64/libfb00.so).
 *
 * Uses direct liblog (__android_log_print) with ZERO RTLD_NEXT interposition so logging
 * and touch forwarding are 100% reliable on Android Bionic.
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
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

#define SEM_REQUEST_TOUCH_EVENT 22
#define MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/mask_brightness"
#define MASK_ENABLE_PATH "/sys/class/lcd/panel/mask_enable"
#define ACTUAL_MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/actual_mask_brightness"
#define BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/brightness"
#define MAX_BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/max_brightness"

/* Samsung Galaxy S20 FE (r8q) optical Goodix GW9558 sensor center (540, 2144), r=100 */
#define FOD_X_MIN 440
#define FOD_X_MAX 640
#define FOD_Y_MIN 2044
#define FOD_Y_MAX 2244

typedef int (*request_fn)(uint32_t, char*, uint32_t, char*, uint32_t, uint32_t);

static request_fn g_real_request = NULL;
static atomic_int g_finger_down = 0;
static int g_saved_bl = -1;

static void write_sysfs(const char* path, const char* val) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        LOGW("sysfs open %s failed errno=%d", path, errno);
        return;
    }
    ssize_t wr = write(fd, val, strlen(val));
    if (wr < 0) {
        LOGW("sysfs write %s=%s failed errno=%d", path, val, errno);
    }
    close(fd);
}

static void write_sysfs_int(const char* path, int val) {
    char buf[32];
    snprintf(buf, sizeof(buf), "%d", val);
    write_sysfs(path, buf);
}

static int read_sysfs_int(const char* path) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return -errno;
    }
    char buf[32];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) {
        return -1;
    }
    buf[n] = '\0';
    int val = 0;
    if (sscanf(buf, "%d", &val) != 1) {
        return -1;
    }
    return val;
}

static request_fn get_bauth_request(void) {
    if (g_real_request) {
        return g_real_request;
    }
    void* h = dlopen("libbauthserver.so", RTLD_NOLOAD | RTLD_LAZY);
    if (h) {
        g_real_request = (request_fn)dlsym(h, "ss_fingerprint_request");
        if (g_real_request) {
            LOGI("Resolved ss_fingerprint_request from libbauthserver.so");
        }
    }
    return g_real_request;
}

static void send_finger_up(void) {
    if (atomic_exchange(&g_finger_down, 0) == 1) {
        request_fn req = get_bauth_request();
        if (req) {
            int rc = req(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 1);
            LOGI("finger UP -> SEM_REQUEST_TOUCH_EVENT(1) rc=%d", rc);
        }
        write_sysfs(MASK_ENABLE_PATH, "0");
        write_sysfs(MASK_BRIGHTNESS_PATH, "0");
        if (g_saved_bl > 0) {
            write_sysfs_int(BACKLIGHT_PATH, g_saved_bl);
            g_saved_bl = -1;
        }
    }
}

static void send_finger_down(int x, int y) {
    if (atomic_exchange(&g_finger_down, 1) == 0) {
        int cur_bl = read_sysfs_int(BACKLIGHT_PATH);
        int max_bl = read_sysfs_int(MAX_BACKLIGHT_PATH);
        if (cur_bl > 0) {
            g_saved_bl = cur_bl;
        }
        int target_bl = (max_bl > 0) ? max_bl : 319;
        write_sysfs_int(BACKLIGHT_PATH, target_bl);
        write_sysfs(MASK_BRIGHTNESS_PATH, "319");
        write_sysfs(MASK_ENABLE_PATH, "1");
        usleep(35000); /* allow panel DCS backlight update to reach peak HBM */
        request_fn req = get_bauth_request();
        if (req) {
            int rc = req(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 2);
            LOGI("finger DOWN (%d,%d) bl=%d->%d (max=%d) -> SEM_REQUEST_TOUCH_EVENT(2) rc=%d",
                 x, y, cur_bl, target_bl, max_bl, rc);
        } else {
            LOGW("finger DOWN (%d,%d) bl=%d->%d but ss_fingerprint_request is NULL",
                 x, y, cur_bl, target_bl);
        }
    }
}

static int open_touchscreen(int* last_errno) {
    char path[64];
    char name[128];
    *last_errno = 0;
    for (int i = 0; i < 32; i++) {
        snprintf(path, sizeof(path), "/dev/input/event%d", i);
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            if (errno != ENOENT) {
                *last_errno = errno;
            }
            continue;
        }
        memset(name, 0, sizeof(name));
        if (ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name) >= 0) {
            if (strstr(name, "sec_touchscreen") != NULL) {
                LOGI("Opened touchscreen %s (%s)", path, name);
                return fd;
            }
        }
        close(fd);
    }
    return -1;
}

static void* touch_monitor_thread(void* arg) {
    (void)arg;
    int fd = -1;
    int last_err = 0;
    while (fd < 0) {
        fd = open_touchscreen(&last_err);
        if (fd < 0) {
            LOGW("Waiting for sec_touchscreen (last_errno=%d)", last_err);
            sleep(5);
        }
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
            int in_zone = touching &&
                          cur_x >= FOD_X_MIN && cur_x <= FOD_X_MAX &&
                          cur_y >= FOD_Y_MIN && cur_y <= FOD_Y_MAX;
            if (in_zone) {
                send_finger_down(cur_x, cur_y);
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
        LOGI("r8q FOD touch+HBM bridge initialized (v6)");
    } else {
        LOGE("Failed to start FOD touch monitor thread");
    }
}
