/*
 * R8Q Optical UDFPS / HyperOS FOD Touch & Calibrated HBM Bridge v7
 * Staged as /vendor/lib64/libfbas.so (DT_NEEDED by android.hardware.biometrics.fingerprint-service.samsung,
 * forwarding to real LineageOS libbase.so at /vendor/lib64/libfb00.so).
 *
 * Calibrated for Samsung Galaxy S20 FE (r8q) S6E3FC3 + Goodix GW9558:
 *  - Center (540, 2144), sensor radius 100 px, hit radius 150 px (multi-touch slot-aware)
 *  - Calibrated optical HBM level 319 (~525 nits, matching goodix,rb="525,215,-1,FFFFFF" and
 *    dsi_panel_set_fod_hbm) + ACL off (/sys/class/lcd/panel/power_reduce=0)
 *  - 150 ms settle delay so S6E3FC3 Smooth Dimming (0x28) reaches stable emission before
 *    SEM_REQUEST_TOUCH_EVENT(2) triggers the GW9558 exposure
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
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/system_properties.h>
#include <unistd.h>

#define LOG_TAG "R8Q_FOD_BRIDGE"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

#define SEM_REQUEST_TOUCH_EVENT 22
#define MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/mask_brightness"
#define MASK_ENABLE_PATH "/sys/class/lcd/panel/mask_enable"
#define ACL_PATH "/sys/class/lcd/panel/power_reduce"
#define BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/brightness"
#define MAX_BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/max_brightness"

/* Samsung Galaxy S20 FE (r8q) optical Goodix GW9558 geometry */
#define FOD_CENTER_X 540
#define FOD_CENTER_Y 2144
#define FOD_HIT_RADIUS 150
#define DEFAULT_FOD_BL 319
#define DEFAULT_SETTLE_MS 150
#define MAX_SLOTS 10

typedef int (*request_fn)(uint32_t, char*, uint32_t, char*, uint32_t, uint32_t);

static request_fn g_real_request = NULL;
static atomic_int g_finger_down = 0;
static int g_saved_bl = -1;
static int g_saved_acl = -1;

static int get_prop_int(const char* name, int def_val) {
    char buf[PROP_VALUE_MAX];
    int len = __system_property_get(name, buf);
    if (len <= 0) {
        return def_val;
    }
    char* end = NULL;
    long v = strtol(buf, &end, 10);
    if (end == buf || v <= 0 || v > 10000) {
        return def_val;
    }
    return (int)v;
}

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
        if (g_saved_acl >= 0) {
            write_sysfs_int(ACL_PATH, g_saved_acl);
            g_saved_acl = -1;
        }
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
        int cur_acl = read_sysfs_int(ACL_PATH);
        int req_bl = get_prop_int("persist.vendor.sys.fp.fod.bl", DEFAULT_FOD_BL);
        int settle_ms = get_prop_int("persist.vendor.sys.fp.fod.delay", DEFAULT_SETTLE_MS);

        if (cur_bl > 0) {
            g_saved_bl = cur_bl;
        }
        if (cur_acl >= 0) {
            g_saved_acl = cur_acl;
        }

        int target_bl = req_bl;
        if (cur_bl > target_bl) {
            target_bl = cur_bl;
        }
        if (max_bl > 0 && target_bl > max_bl) {
            target_bl = max_bl;
        }

        write_sysfs(ACL_PATH, "0");
        write_sysfs_int(BACKLIGHT_PATH, target_bl);
        write_sysfs_int(MASK_BRIGHTNESS_PATH, target_bl);
        write_sysfs(MASK_ENABLE_PATH, "1");
        usleep((useconds_t)settle_ms * 1000U);

        request_fn req = get_bauth_request();
        if (req) {
            int rc = req(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 2);
            LOGI("finger DOWN (%d,%d) bl=%d->%d acl=%d->0 wait=%dms -> SEM_REQUEST_TOUCH_EVENT(2) rc=%d",
                 x, y, cur_bl, target_bl, cur_acl, settle_ms, rc);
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

    struct {
        int id;
        int x;
        int y;
    } slots[MAX_SLOTS];
    for (int i = 0; i < MAX_SLOTS; i++) {
        slots[i].id = -1;
        slots[i].x = -1;
        slots[i].y = -1;
    }
    int cur_slot = 0;
    struct input_event ev;
    const long long r2 = (long long)FOD_HIT_RADIUS * (long long)FOD_HIT_RADIUS;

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
            if (ev.code == ABS_MT_SLOT) {
                if (ev.value >= 0 && ev.value < MAX_SLOTS) {
                    cur_slot = ev.value;
                }
            } else if (ev.code == ABS_MT_TRACKING_ID) {
                slots[cur_slot].id = ev.value;
            } else if (ev.code == ABS_MT_POSITION_X) {
                slots[cur_slot].x = ev.value;
            } else if (ev.code == ABS_MT_POSITION_Y) {
                slots[cur_slot].y = ev.value;
            }
        } else if (ev.type == EV_KEY && ev.code == BTN_TOUCH && ev.value == 0) {
            for (int i = 0; i < MAX_SLOTS; i++) {
                slots[i].id = -1;
            }
        } else if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
            int hit_x = -1;
            int hit_y = -1;
            for (int i = 0; i < MAX_SLOTS; i++) {
                if (slots[i].id < 0) {
                    continue;
                }
                long long dx = (long long)slots[i].x - FOD_CENTER_X;
                long long dy = (long long)slots[i].y - FOD_CENTER_Y;
                if (dx * dx + dy * dy <= r2) {
                    hit_x = slots[i].x;
                    hit_y = slots[i].y;
                    break;
                }
            }
            if (hit_x >= 0) {
                send_finger_down(hit_x, hit_y);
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
        LOGI("r8q FOD touch+HBM bridge initialized (v7: bl=319, acl=0, settle=150ms)");
    } else {
        LOGE("Failed to start FOD touch monitor thread");
    }
}
