/*
 * R8Q Optical UDFPS / HyperOS FOD Touch & HBM Bridge (staged as /vendor/lib64/libfbas.so)
 *
 * Loaded directly as DT_NEEDED by android.hardware.biometrics.fingerprint-service.samsung
 * (forwarding to real LineageOS libbase.so staged at /vendor/lib64/libfb00.so).
 */
#define _GNU_SOURCE
#include <android/log.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define LOG_TAG "R8Q_FOD_BRIDGE"
#define SEM_REQUEST_TOUCH_EVENT 22
#define MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/mask_brightness"
#define MASK_ENABLE_PATH "/sys/class/lcd/panel/mask_enable"

/* Samsung Galaxy S20 FE (r8q) optical Goodix GW9558 sensor center (540, 2144), r=100 (+margin) */
#define FOD_X_MIN 420
#define FOD_X_MAX 660
#define FOD_Y_MIN 2024
#define FOD_Y_MAX 2264

struct r8q_log_message {
    size_t struct_size;
    int32_t buffer_id;
    int32_t priority;
    const char* tag;
    const char* file;
    uint32_t line;
    const char* message;
};

typedef int (*request_fn)(uint32_t, char*, uint32_t, char*, uint32_t, uint32_t);
typedef int (*log_write_fn)(int, const char*, const char*);
typedef int (*log_buf_write_fn)(int, int, const char*, const char*);
typedef void (*write_logger_data_fn)(const struct r8q_log_message*);

static log_write_fn g_real_log_write = NULL;
static log_buf_write_fn g_real_log_buf_write = NULL;
static write_logger_data_fn g_real_write_logger_data = NULL;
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

static void write_sysfs(const char* path, const char* val) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        char buf[160];
        snprintf(buf, sizeof(buf), "sysfs open %s failed errno=%d", path, errno);
        bridge_log(ANDROID_LOG_WARN, buf);
        return;
    }
    ssize_t wr = write(fd, val, strlen(val));
    if (wr < 0) {
        char buf[160];
        snprintf(buf, sizeof(buf), "sysfs write %s=%s failed errno=%d", path, val, errno);
        bridge_log(ANDROID_LOG_WARN, buf);
    }
    close(fd);
}

static request_fn get_bauth_request(void) {
    if (g_real_request) {
        return g_real_request;
    }
    void* h = dlopen("libbauthserver.so", RTLD_NOLOAD | RTLD_LAZY);
    if (!h) {
        h = dlopen("libbauthserver.so", RTLD_LAZY);
    }
    if (h) {
        g_real_request = (request_fn)dlsym(h, "ss_fingerprint_request");
        if (g_real_request) {
            bridge_log(ANDROID_LOG_INFO, "Resolved ss_fingerprint_request from libbauthserver.so");
        }
    }
    return g_real_request;
}

static void send_finger_up(void) {
    if (atomic_exchange(&g_finger_down, 0) == 1) {
        request_fn req = get_bauth_request();
        if (req) {
            int rc = req(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 1);
            char buf[96];
            snprintf(buf, sizeof(buf), "finger UP -> SEM_REQUEST_TOUCH_EVENT(1) rc=%d", rc);
            bridge_log(ANDROID_LOG_INFO, buf);
        }
        write_sysfs(MASK_ENABLE_PATH, "0");
    }
}

static void send_finger_down(void) {
    if (atomic_exchange(&g_finger_down, 1) == 0) {
        write_sysfs(MASK_BRIGHTNESS_PATH, "319");
        write_sysfs(MASK_ENABLE_PATH, "1");
        usleep(45000); /* allow next DSI kickoff to enter BACKLIGHT_FINGERMASK_ON HBM */
        request_fn req = get_bauth_request();
        if (req) {
            int rc = req(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 2);
            char buf[96];
            snprintf(buf, sizeof(buf), "finger DOWN -> SEM_REQUEST_TOUCH_EVENT(2) rc=%d", rc);
            bridge_log(ANDROID_LOG_INFO, buf);
        } else {
            bridge_log(ANDROID_LOG_WARN, "finger DOWN but ss_fingerprint_request is NULL");
        }
    }
}

static void observe_log_line(const char* tag, const char* text) {
    if (!text) {
        return;
    }
    if (strcmp(text, "enroll") == 0 || strcmp(text, "authenticate") == 0) {
        if (atomic_exchange(&g_fp_active, 1) == 0) {
            char buf[96];
            snprintf(buf, sizeof(buf), "FP session active=1 (%s)", text);
            bridge_log(ANDROID_LOG_INFO, buf);
        }
    } else if (strcmp(text, "cancel") == 0 || strcmp(text, "revokeChallenge") == 0 ||
               strcmp(text, "close") == 0) {
        if (atomic_exchange(&g_fp_active, 0) == 1) {
            char buf[96];
            snprintf(buf, sizeof(buf), "FP session active=0 (%s)", text);
            bridge_log(ANDROID_LOG_INFO, buf);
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

void __android_log_write_logger_data(const struct r8q_log_message* log_message) {
    if (!g_real_write_logger_data) {
        g_real_write_logger_data = (write_logger_data_fn)dlsym(RTLD_NEXT, "__android_log_write_logger_data");
    }
    if (log_message && log_message->message) {
        if (!log_message->tag || strcmp(log_message->tag, LOG_TAG) != 0) {
            observe_log_line(log_message->tag, log_message->message);
        }
    }
    if (g_real_write_logger_data) {
        g_real_write_logger_data(log_message);
    } else if (log_message && log_message->message) {
        __android_log_write(log_message->priority, log_message->tag ? log_message->tag : "fp", log_message->message);
    }
}

int __android_log_print(int prio, const char* tag, const char* fmt, ...) {
    char buf[512];
    if (fmt) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(buf, sizeof(buf), fmt, ap);
        va_end(ap);
    } else {
        buf[0] = '\0';
    }
    if (!tag || strcmp(tag, LOG_TAG) != 0) {
        observe_log_line(tag, buf);
    }
    return __android_log_write(prio, tag, buf);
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

static void* touch_monitor_thread(void* arg) {
    (void)arg;
    int fd = -1;
    int last_err = 0;
    while (fd < 0) {
        fd = open_touchscreen(&last_err);
        if (fd < 0) {
            char buf[96];
            snprintf(buf, sizeof(buf), "Waiting for sec_touchscreen (last_errno=%d)", last_err);
            bridge_log(ANDROID_LOG_WARN, buf);
            sleep(5);
        }
    }

    int cur_x = -1;
    int cur_y = -1;
    int touching = 0;
    int last_in_zone = 0;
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
            if (in_zone && !last_in_zone) {
                char buf[128];
                snprintf(buf, sizeof(buf), "FOD zone touch (%d,%d) active=%d req=%d",
                         cur_x, cur_y, active, get_bauth_request() != NULL ? 1 : 0);
                bridge_log(ANDROID_LOG_INFO, buf);
            }
            last_in_zone = in_zone;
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
        bridge_log(ANDROID_LOG_INFO, "r8q FOD touch+HBM bridge initialized (v3)");
    } else {
        bridge_log(ANDROID_LOG_ERROR, "Failed to start FOD touch monitor thread");
    }
}
