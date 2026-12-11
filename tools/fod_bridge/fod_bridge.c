/*
 * R8Q Optical UDFPS / HyperOS FOD Touch, Session-Gated HBM & BAuth Wrapper v10
 * Staged as /vendor/lib64/libfbas.so (DT_NEEDED + dlopen target of
 * android.hardware.biometrics.fingerprint-service.samsung, forwarding libbase
 * via DT_NEEDED /vendor/lib64/libfb00.so and forwarding ss_fingerprint_* to
 * Samsung's real /vendor/lib64/libbauthserver.so).
 *
 * Key guarantees:
 *  1. Session-gated HBM & touch events: touchscreen hits at (540, 2144) ONLY
 *     engage panel HBM / send SEM_REQUEST_TOUCH_EVENT(2) while an active
 *     enroll or authenticate session is running (zero screen flash in PIN pad,
 *     keyboard, or regular apps).
 *  2. Full 800-nit S6E3FC3 HBM (bl=486, ACL=0, 150ms optical settle) with
 *     clean restore on finger UP, session end, cancel, or error.
 *  3. Direct vtable-verified FPBAuthService state inspection on ENROLLING
 *     callbacks to log exact TrustZone percentage, quality bitmask, and
 *     BAuth_Enroll_Final results alongside live panel brightness.
 *  4. Ensures /data/vendor/biometrics/fp/User_<gid> exists before active-group
 *     selection.
 */
#define _GNU_SOURCE
#include <android/log.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/system_properties.h>
#include <unistd.h>

#define LOG_TAG "R8Q_FOD_BRIDGE"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

#define FOD_EXPORT __attribute__((visibility("default")))

#define SEM_REQUEST_TOUCH_EVENT 22
#define MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/mask_brightness"
#define MASK_ENABLE_PATH "/sys/class/lcd/panel/mask_enable"
#define ACTUAL_MASK_BRIGHTNESS_PATH "/sys/class/lcd/panel/actual_mask_brightness"
#define ACL_PATH "/sys/class/lcd/panel/power_reduce"
#define BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/brightness"
#define MAX_BACKLIGHT_PATH "/sys/class/backlight/panel0-backlight/max_brightness"

/* Samsung Galaxy S20 FE (r8q) optical Goodix GW9558 geometry */
#define FOD_CENTER_X 540
#define FOD_CENTER_Y 2144
#define FOD_HIT_RADIUS 150
#define DEFAULT_FOD_BL 486
#define DEFAULT_SETTLE_MS 150
#define MAX_SLOTS 10

/* Verified offsets inside r8q libbauthserver.so android::FPBAuthService */
#define FP_OFF_QUALITY 0x2ea6240UL
#define FP_OFF_PERCENTAGE 0x2ea677cUL
#define FP_OFF_FIELD4 0x2ea6780UL
#define FP_OFF_FIELD8 0x2ea6784UL
#define FP_OFF_CAPTURED 0x2ea6788UL
#define FP_OFF_FINAL_R0 0x2ea67b8UL
#define FP_OFF_FINAL_R1 0x2ea67bcUL

enum {
    FP_MODE_IDLE = 0,
    FP_MODE_ENROLL = 1,
    FP_MODE_AUTH = 2,
};

/* AOSP <hardware/fingerprint.h> ABI matching 64-bit libbauthserver.so (88 bytes) */
typedef struct __attribute__((__packed__)) {
    uint8_t version;
    uint64_t challenge;
    uint64_t user_id;
    uint64_t authenticator_id;
    uint32_t authenticator_type;
    uint64_t timestamp;
    uint8_t hmac[32];
} hw_auth_token_t;

typedef struct {
    uint32_t gid;
    uint32_t fid;
} fingerprint_finger_id_t;

enum {
    FP_MSG_ERROR = -1,
    FP_MSG_ACQUIRED = 1,
    FP_MSG_TEMPLATE_ENROLLING = 3,
    FP_MSG_TEMPLATE_REMOVED = 4,
    FP_MSG_AUTHENTICATED = 5,
    FP_MSG_TEMPLATE_ENUMERATING = 6,
};

typedef struct {
    int32_t type;
    union {
        int32_t error;
        struct {
            int32_t acquired_info;
        } acquired;
        struct {
            fingerprint_finger_id_t finger;
            uint32_t samples_remaining;
            uint64_t msg;
        } enroll;
        struct {
            fingerprint_finger_id_t finger;
            uint32_t remaining_templates;
        } enumerated;
        struct {
            fingerprint_finger_id_t finger;
            uint32_t remaining_templates;
        } removed;
        struct {
            fingerprint_finger_id_t finger;
            hw_auth_token_t hat;
        } authenticated;
    } data;
} fingerprint_msg_t;

typedef void (*fp_notify_fn)(const fingerprint_msg_t* msg);

typedef struct {
    void* handle;
    int (*open)(const char* id);
    int (*close)(void);
    int (*set_notify)(fp_notify_fn notify);
    uint64_t (*pre_enroll)(void);
    int (*enroll)(const hw_auth_token_t* hat, uint32_t gid, uint32_t timeout_sec);
    int (*post_enroll)(void);
    uint64_t (*get_auth_id)(void);
    int (*cancel)(void);
    int (*enumerate)(void);
    int (*remove)(uint32_t gid, uint32_t fid);
    int (*set_active_group)(uint32_t gid, const char* store_path);
    int (*authenticate)(uint64_t operation_id, uint32_t gid);
    int (*request)(uint32_t cmd, char* in_buf, uint32_t in_len,
                   char* out_buf, uint32_t out_len, uint32_t param);
} bauth_table_t;

static pthread_mutex_t g_bauth_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_hbm_lock = PTHREAD_MUTEX_INITIALIZER;
static bauth_table_t g_bauth;
static fp_notify_fn g_framework_notify = NULL;

static atomic_int g_fp_mode = FP_MODE_IDLE;
static atomic_int g_finger_down = 0;
static int g_saved_bl = -1;
static int g_saved_acl = -1;

static int ensure_bauth_loaded(void) {
    pthread_mutex_lock(&g_bauth_lock);
    if (g_bauth.handle != NULL) {
        pthread_mutex_unlock(&g_bauth_lock);
        return 1;
    }
    void* h = dlopen("libbauthserver.so", RTLD_NOW);
    if (!h) {
        LOGE("dlopen(libbauthserver.so) failed: %s", dlerror());
        pthread_mutex_unlock(&g_bauth_lock);
        return 0;
    }
    g_bauth.open = (int (*)(const char*))dlsym(h, "ss_fingerprint_open");
    g_bauth.close = (int (*)(void))dlsym(h, "ss_fingerprint_close");
    g_bauth.set_notify = (int (*)(fp_notify_fn))dlsym(h, "ss_set_notify_callback");
    g_bauth.pre_enroll = (uint64_t (*)(void))dlsym(h, "ss_fingerprint_pre_enroll");
    g_bauth.enroll = (int (*)(const hw_auth_token_t*, uint32_t, uint32_t))dlsym(h, "ss_fingerprint_enroll");
    g_bauth.post_enroll = (int (*)(void))dlsym(h, "ss_fingerprint_post_enroll");
    g_bauth.get_auth_id = (uint64_t (*)(void))dlsym(h, "ss_fingerprint_get_auth_id");
    g_bauth.cancel = (int (*)(void))dlsym(h, "ss_fingerprint_cancel");
    g_bauth.enumerate = (int (*)(void))dlsym(h, "ss_fingerprint_enumerate");
    g_bauth.remove = (int (*)(uint32_t, uint32_t))dlsym(h, "ss_fingerprint_remove");
    g_bauth.set_active_group = (int (*)(uint32_t, const char*))dlsym(h, "ss_fingerprint_set_active_group");
    g_bauth.authenticate = (int (*)(uint64_t, uint32_t))dlsym(h, "ss_fingerprint_authenticate");
    g_bauth.request = (int (*)(uint32_t, char*, uint32_t, char*, uint32_t, uint32_t))dlsym(h, "ss_fingerprint_request");

    if (!g_bauth.open || !g_bauth.set_notify || !g_bauth.enroll ||
        !g_bauth.authenticate || !g_bauth.cancel || !g_bauth.request) {
        LOGE("Missing required symbols in libbauthserver.so");
        dlclose(h);
        memset(&g_bauth, 0, sizeof(g_bauth));
        pthread_mutex_unlock(&g_bauth_lock);
        return 0;
    }
    g_bauth.handle = h;
    LOGI("Loaded real libbauthserver.so dispatch table");
    pthread_mutex_unlock(&g_bauth_lock);
    return 1;
}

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

static const uint8_t* resolve_fp_bauth_service(void) {
    if (!g_bauth.handle) {
        return NULL;
    }
    void* const* gptr = (void* const*)dlsym(g_bauth.handle, "_ZN7android15gFPBAuthServiceE");
    const uint8_t* vtv_fp = (const uint8_t*)dlsym(g_bauth.handle, "_ZTVN7android14FPBAuthServiceE");
    const uint8_t* vtv_ba = (const uint8_t*)dlsym(g_bauth.handle, "_ZTVN7android12BAuthServiceE");
    if (!gptr || !*gptr || !vtv_fp) {
        return NULL;
    }
    const uint8_t* expected_fp_vptr = vtv_fp + 16;
    const uint8_t* expected_ba_vptr = vtv_ba ? (vtv_ba + 16) : NULL;
    const uint8_t* obj = (const uint8_t*)(*gptr);
    const uint8_t* obj_vptr = *(const uint8_t* const*)obj;
    if (obj_vptr == expected_fp_vptr) {
        return obj;
    }
    if (expected_ba_vptr && obj_vptr == expected_ba_vptr) {
        const uint8_t* sub = *(const uint8_t* const*)(obj + 24);
        if (sub && *(const uint8_t* const*)sub == expected_fp_vptr) {
            return sub;
        }
    }
    return NULL;
}

static void send_finger_up(void) {
    pthread_mutex_lock(&g_hbm_lock);
    if (atomic_exchange(&g_finger_down, 0) == 1) {
        if (ensure_bauth_loaded() && g_bauth.request) {
            int rc = g_bauth.request(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 1);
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
    pthread_mutex_unlock(&g_hbm_lock);
}

static void send_finger_down(int x, int y) {
    pthread_mutex_lock(&g_hbm_lock);
    int mode = atomic_load(&g_fp_mode);
    if (mode == FP_MODE_IDLE) {
        pthread_mutex_unlock(&g_hbm_lock);
        return;
    }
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
        pthread_mutex_unlock(&g_hbm_lock);

        usleep((useconds_t)settle_ms * 1000U);

        pthread_mutex_lock(&g_hbm_lock);
        if (atomic_load(&g_finger_down) == 1 && atomic_load(&g_fp_mode) != FP_MODE_IDLE) {
            int bl_now = read_sysfs_int(BACKLIGHT_PATH);
            int acl_now = read_sysfs_int(ACL_PATH);
            if (ensure_bauth_loaded() && g_bauth.request) {
                int rc = g_bauth.request(SEM_REQUEST_TOUCH_EVENT, NULL, 0, NULL, 0, 2);
                LOGI("finger DOWN (%d,%d) mode=%d bl=%d->%d(now=%d,max=%d) acl=%d->%d wait=%dms -> SEM_REQUEST_TOUCH_EVENT(2) rc=%d",
                     x, y, mode, cur_bl, target_bl, bl_now, max_bl, cur_acl, acl_now, settle_ms, rc);
            }
        }
        pthread_mutex_unlock(&g_hbm_lock);
        return;
    }
    pthread_mutex_unlock(&g_hbm_lock);
}

static void bridge_notify_callback(const fingerprint_msg_t* msg) {
    if (!msg) {
        return;
    }
    switch (msg->type) {
        case FP_MSG_ERROR:
            LOGI("notify ERROR code=%d", msg->data.error);
            atomic_store(&g_fp_mode, FP_MODE_IDLE);
            send_finger_up();
            break;
        case FP_MSG_ACQUIRED:
            LOGI("notify ACQUIRED info=%d", msg->data.acquired.acquired_info);
            break;
        case FP_MSG_TEMPLATE_ENROLLING: {
            int bl_now = read_sysfs_int(BACKLIGHT_PATH);
            const uint8_t* fp = resolve_fp_bauth_service();
            if (fp) {
                uint32_t qual = *(const uint32_t*)(fp + FP_OFF_QUALITY);
                uint32_t pct = *(const uint32_t*)(fp + FP_OFF_PERCENTAGE);
                uint32_t f4 = *(const uint32_t*)(fp + FP_OFF_FIELD4);
                uint32_t f8 = *(const uint32_t*)(fp + FP_OFF_FIELD8);
                uint32_t cap = *(const uint32_t*)(fp + FP_OFF_CAPTURED);
                uint32_t fin0 = *(const uint32_t*)(fp + FP_OFF_FINAL_R0);
                uint32_t fin1 = *(const uint32_t*)(fp + FP_OFF_FINAL_R1);
                LOGI("notify ENROLLING gid=%u fid=%u rem=%u bl=%d qual=0x%x pct=%u f4=%u f8=%u cap=%u fin=(%u,%u)",
                     msg->data.enroll.finger.gid,
                     msg->data.enroll.finger.fid,
                     msg->data.enroll.samples_remaining,
                     bl_now, qual, pct, f4, f8, cap, fin0, fin1);
            } else {
                LOGI("notify ENROLLING gid=%u fid=%u rem=%u bl=%d fp=null",
                     msg->data.enroll.finger.gid,
                     msg->data.enroll.finger.fid,
                     msg->data.enroll.samples_remaining,
                     bl_now);
            }
            if (msg->data.enroll.samples_remaining == 0) {
                atomic_store(&g_fp_mode, FP_MODE_IDLE);
                send_finger_up();
            }
            break;
        }
        case FP_MSG_AUTHENTICATED:
            LOGI("notify AUTHENTICATED gid=%u fid=%u",
                 msg->data.authenticated.finger.gid,
                 msg->data.authenticated.finger.fid);
            if (msg->data.authenticated.finger.fid != 0) {
                atomic_store(&g_fp_mode, FP_MODE_IDLE);
                send_finger_up();
            }
            break;
        case FP_MSG_TEMPLATE_REMOVED:
            LOGI("notify REMOVED gid=%u fid=%u rem=%u",
                 msg->data.removed.finger.gid,
                 msg->data.removed.finger.fid,
                 msg->data.removed.remaining_templates);
            break;
        case FP_MSG_TEMPLATE_ENUMERATING:
            LOGI("notify ENUMERATING gid=%u fid=%u rem=%u",
                 msg->data.enumerated.finger.gid,
                 msg->data.enumerated.finger.fid,
                 msg->data.enumerated.remaining_templates);
            break;
        default:
            LOGI("notify type=%d", msg->type);
            break;
    }
    if (g_framework_notify) {
        g_framework_notify(msg);
    }
}

static void ensure_store_dirs(const char* store_path) {
    (void)mkdir("/data/vendor/biometrics", 0770);
    (void)mkdir("/data/vendor/biometrics/fp", 0770);
    (void)mkdir("/data/vendor/biometrics/meta", 0770);
    if (!store_path || !*store_path) {
        return;
    }
    char clean[256];
    snprintf(clean, sizeof(clean), "%s", store_path);
    size_t len = strlen(clean);
    while (len > 1 && clean[len - 1] == '/') {
        clean[--len] = '\0';
    }
    if (mkdir(clean, 0770) == 0) {
        LOGI("Created fingerprint store dir %s", clean);
    }
}

/* --- Exported ss_fingerprint_* C wrappers for LegacyHAL --- */

FOD_EXPORT int ss_fingerprint_open(const char* id) {
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    int rc = g_bauth.open(id);
    LOGI("ss_fingerprint_open -> %d", rc);
    return rc;
}

FOD_EXPORT int ss_fingerprint_close(void) {
    atomic_store(&g_fp_mode, FP_MODE_IDLE);
    send_finger_up();
    if (!ensure_bauth_loaded() || !g_bauth.close) {
        return -1;
    }
    return g_bauth.close();
}

FOD_EXPORT int ss_set_notify_callback(fp_notify_fn notify) {
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    g_framework_notify = notify;
    int rc = g_bauth.set_notify(bridge_notify_callback);
    LOGI("ss_set_notify_callback -> %d", rc);
    return rc;
}

FOD_EXPORT uint64_t ss_fingerprint_pre_enroll(void) {
    if (!ensure_bauth_loaded() || !g_bauth.pre_enroll) {
        return 0;
    }
    return g_bauth.pre_enroll();
}

FOD_EXPORT int ss_fingerprint_enroll(const hw_auth_token_t* hat, uint32_t gid, uint32_t timeout_sec) {
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    int rc = g_bauth.enroll(hat, gid, timeout_sec);
    if (rc == 0) {
        atomic_store(&g_fp_mode, FP_MODE_ENROLL);
    }
    LOGI("ss_fingerprint_enroll(gid=%u, timeout=%u, hat_ver=%u, has_ch=%d) -> %d",
         gid, timeout_sec, hat ? (unsigned)hat->version : 255U,
         (hat && hat->challenge != 0) ? 1 : 0, rc);
    return rc;
}

FOD_EXPORT int ss_fingerprint_post_enroll(void) {
    atomic_store(&g_fp_mode, FP_MODE_IDLE);
    send_finger_up();
    if (!ensure_bauth_loaded() || !g_bauth.post_enroll) {
        return 0;
    }
    int rc = g_bauth.post_enroll();
    LOGI("ss_fingerprint_post_enroll -> %d", rc);
    return rc;
}

FOD_EXPORT uint64_t ss_fingerprint_get_auth_id(void) {
    if (!ensure_bauth_loaded() || !g_bauth.get_auth_id) {
        return 0;
    }
    return g_bauth.get_auth_id();
}

FOD_EXPORT int ss_fingerprint_cancel(void) {
    atomic_store(&g_fp_mode, FP_MODE_IDLE);
    send_finger_up();
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    int rc = g_bauth.cancel();
    LOGI("ss_fingerprint_cancel -> %d", rc);
    return rc;
}

FOD_EXPORT int ss_fingerprint_enumerate(void) {
    if (!ensure_bauth_loaded() || !g_bauth.enumerate) {
        return -1;
    }
    return g_bauth.enumerate();
}

FOD_EXPORT int ss_fingerprint_remove(uint32_t gid, uint32_t fid) {
    if (!ensure_bauth_loaded() || !g_bauth.remove) {
        return -1;
    }
    return g_bauth.remove(gid, fid);
}

FOD_EXPORT int ss_fingerprint_set_active_group(uint32_t gid, const char* store_path) {
    ensure_store_dirs(store_path);
    if (!ensure_bauth_loaded() || !g_bauth.set_active_group) {
        return -1;
    }
    int rc = g_bauth.set_active_group(gid, store_path);
    LOGI("ss_fingerprint_set_active_group(gid=%u, path=%s) -> %d",
         gid, store_path ? store_path : "(null)", rc);
    return rc;
}

FOD_EXPORT int ss_fingerprint_authenticate(uint64_t operation_id, uint32_t gid) {
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    int rc = g_bauth.authenticate(operation_id, gid);
    if (rc == 0) {
        atomic_store(&g_fp_mode, FP_MODE_AUTH);
    }
    LOGI("ss_fingerprint_authenticate(gid=%u) -> %d", gid, rc);
    return rc;
}

FOD_EXPORT int ss_fingerprint_request(uint32_t cmd, char* in_buf, uint32_t in_len,
                                      char* out_buf, uint32_t out_len, uint32_t param) {
    if (!ensure_bauth_loaded()) {
        return -1;
    }
    return g_bauth.request(cmd, in_buf, in_len, out_buf, out_len, param);
}

static int open_touchscreen(int* last_errno) {
    char path[64];
    char name[128];
    *last_errno = 0;
    for (int i = 0; i < 32; i++) {
        snprintf(path, sizeof(path), "/dev/input/event%d", i);
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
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

static void eval_slots(const int ids[MAX_SLOTS], const int xs[MAX_SLOTS],
                       const int ys[MAX_SLOTS], long long r2) {
    int hit_x = -1;
    int hit_y = -1;
    for (int i = 0; i < MAX_SLOTS; i++) {
        if (ids[i] < 0) {
            continue;
        }
        long long dx = (long long)xs[i] - FOD_CENTER_X;
        long long dy = (long long)ys[i] - FOD_CENTER_Y;
        if (dx * dx + dy * dy <= r2) {
            hit_x = xs[i];
            hit_y = ys[i];
            break;
        }
    }
    if (atomic_load(&g_fp_mode) == FP_MODE_IDLE) {
        if (atomic_load(&g_finger_down) == 1) {
            send_finger_up();
        }
        return;
    }
    if (hit_x >= 0) {
        send_finger_down(hit_x, hit_y);
    } else {
        send_finger_up();
    }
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

    int slot_id[MAX_SLOTS];
    int slot_x[MAX_SLOTS];
    int slot_y[MAX_SLOTS];
    for (int i = 0; i < MAX_SLOTS; i++) {
        slot_id[i] = -1;
        slot_x[i] = -1;
        slot_y[i] = -1;
    }
    int cur_slot = 0;
    const long long r2 = (long long)FOD_HIT_RADIUS * (long long)FOD_HIT_RADIUS;
    struct pollfd pfd;
    pfd.fd = fd;
    pfd.events = POLLIN;

    while (1) {
        int timeout_ms = (atomic_load(&g_fp_mode) != FP_MODE_IDLE ||
                          atomic_load(&g_finger_down) == 1) ? 50 : 2000;
        int pr = poll(&pfd, 1, timeout_ms);
        if (pr == 0) {
            eval_slots(slot_id, slot_x, slot_y, r2);
            continue;
        }
        if (pr < 0) {
            if (errno == EINTR) {
                continue;
            }
            usleep(100000);
            continue;
        }
        struct input_event ev[32];
        ssize_t n = read(fd, ev, sizeof(ev));
        if (n <= 0) {
            continue;
        }
        size_t cnt = (size_t)n / sizeof(ev[0]);
        for (size_t k = 0; k < cnt; k++) {
            if (ev[k].type == EV_ABS) {
                if (ev[k].code == ABS_MT_SLOT) {
                    if (ev[k].value >= 0 && ev[k].value < MAX_SLOTS) {
                        cur_slot = ev[k].value;
                    }
                } else if (ev[k].code == ABS_MT_TRACKING_ID) {
                    slot_id[cur_slot] = ev[k].value;
                } else if (ev[k].code == ABS_MT_POSITION_X) {
                    slot_x[cur_slot] = ev[k].value;
                } else if (ev[k].code == ABS_MT_POSITION_Y) {
                    slot_y[cur_slot] = ev[k].value;
                }
            } else if (ev[k].type == EV_KEY && ev[k].code == BTN_TOUCH && ev[k].value == 0) {
                for (int i = 0; i < MAX_SLOTS; i++) {
                    slot_id[i] = -1;
                }
            } else if (ev[k].type == EV_SYN && ev[k].code == SYN_REPORT) {
                eval_slots(slot_id, slot_x, slot_y, r2);
            }
        }
    }
    close(fd);
    return NULL;
}

__attribute__((constructor))
static void fod_bridge_init(void) {
    _Static_assert(sizeof(fingerprint_msg_t) == 88, "fingerprint_msg_t must be 88 bytes on LP64");
    pthread_t tid;
    if (pthread_create(&tid, NULL, touch_monitor_thread, NULL) == 0) {
        pthread_detach(tid);
        LOGI("r8q FOD session-gated bridge initialized (v10: bl=486, fp_inspect=on)");
    } else {
        LOGE("Failed to start FOD touch monitor thread");
    }
}
