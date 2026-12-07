"""Stage high-priority audit fixes across Vendor, ODM, Product and Boot ramdisk.

Addresses confirmed bootblockers and hardening issues:
- F-01: Remove broken QTI StrongBox HAL, init service, permission and manifest entry,
  plus binaryless ghost HALs in /vendor/etc/vintf/manifest.xml.
- F-04/F-08/F-09: Purge alien OnePlus/ColorOS 16 binaries, init .rc (including
  init.SN100x.nfc.rc which chown/chmod'd /data/vendor to 0777 nfc:nfc), VINTF
  fragments, OPlus jars and OnePlus build.prop overrides from odm.img.
- F-05: Unify FBEv2 (aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized +
  metadata_encryption) and first-stage mounts across ramdisk and /vendor/etc/fstab.qcom.
- F-06: Inject ro.bpf.kver_override=5.10.239 into product/etc/build.prop for
  Android 17 bpfloader/netbpfload on kernel 4.19.325.
- F-07/F-12/F-17/F-18: Restore security.capability xattrs on QCOM QRTR/BT/GPS
  daemons, fix /vendor/{build,default}.prop mode 0600->0644, fix 12 GiB ZRAM
  typo in fstab.ramplus, remove stray '*/' in ueventd.rc, remove ColorOS
  brightness_sync, and remove Broadcom Wi-Fi APEX on QCA6390.
- F-19/F-20: Repair /odm/etc (especially /odm/etc/vintf/manifest and
  /odm/etc/vintf/manifest.xml) SELinux labels from vendor_file to
  vendor_configs_file so libvintf/hwservicemanager/keystore2 do not hit EACCES
  and discard the device VINTF manifest, and add missing firmware_file dir/lnk
  (and gatekeeper file) SELinux rules in /vendor/etc/selinux/vendor_sepolicy.cil
  so hal_keymaster_default / gatekeeper / HALs can traverse /vendor/firmware_mnt.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import build_boot_candidate as boot_tool
import patch_ext4_candidate as ext4

FBE2_DATA_FLAGS = (
    'latemount,wait,check,'
    'fileencryption=aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized,'
    'keydirectory=/metadata/vold/metadata_encryption,'
    'sysfs_path=/sys/devices/platform/soc/1d84000.ufshc,'
    'quota,reservedsize=128M,checkpoint=fs,formattable'
)
FBE2_ODE_FLAGS = 'wait,check,fileencryption=aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized,nofail'

VENDOR_DELETE_PATHS = (
    '/etc/init/android.hardware.keymaster@4.0-strongbox-service-qti.rc',
    '/bin/hw/android.hardware.keymaster@4.0-strongbox-service-qti',
    '/etc/permissions/android.hardware.strongbox_keystore.xml',
    '/bin/brightness_sync.sh',
    '/apex/com.samsung.android.wifi.broadcom.signed.apex',
    '/etc/init/vendor.samsung.hardware.biometrics.fingerprint@3.0-service.rc',
)

GHOST_VINTF_HALS = frozenset({
    'android.hardware.biometrics.fingerprint',
    'android.hardware.contexthub',
    'android.hardware.radio.deprecated',
    'vendor.qti.hardware.mwqemadapter',
    'vendor.qti.hardware.radio.qcrilhook',
    'vendor.qti.hardware.radio.qtiradio',
    'vendor.qti.hardware.radio.uim_remote_server',
    'vendor.qti.hardware.soter',
    'vendor.samsung.hardware.biometrics.fingerprint',
})

ODM_DELETE_PATHS = (
    '/bin/hw/vendor-oplus-hardware-performance-V1-service',
    '/bin/hw/vendor-oplus-hardware-power-powermonitor-V1-service',
    '/bin/hw/vendor.nxp.hardware.nfc@1.2-service',
    '/bin/hw/vendor.oplus.hardware.charger-V3-service',
    '/bin/hw/vendor.oplus.hardware.charger@1.0-service',
    '/bin/hw/vendor.oplus.hardware.lmvibrator@1.0-service',
    '/bin/hw/vendor.oplus.hardware.nfcExtns-service',
    '/bin/hw/vendor.oplus.hardware.nfc_aidl-service',
    '/bin/hw/vendor.oplus.hardware.olc2-V1-service',
    '/bin/hw/vendor.oplus.hardware.ormsHalService-aidl-service',
    '/bin/hw/vendor.oplus.hardware.stability.oplus_project-V1-service',
    '/bin/hw/vendor.oplus.hardware.thermalmntcfg@1.0-service',
    '/bin/hw/vendor.oplus.hardware.wifi-aidl-service',
    '/bin/oplus_performance.sh',
    '/etc/build.prop.bak',
    '/etc/init/init.SN100x.nfc.rc',
    '/etc/init/oplus_performance.rc',
    '/etc/init/ormsHalService-default.rc',
    '/etc/init/vendor-oplus-hardware-performance-V1-service.rc',
    '/etc/init/vendor-oplus-hardware-power-powermonitor-V1-service.rc',
    '/etc/init/vendor.nxp.hardware.nfc@1.2-service.rc',
    '/etc/init/vendor.oplus.hardware.charger-V3-service.rc',
    '/etc/init/vendor.oplus.hardware.charger@1.0-service.rc',
    '/etc/init/vendor.oplus.hardware.lmvibrator@1.0-service.rc',
    '/etc/init/vendor.oplus.hardware.nfcExtns-service.rc',
    '/etc/init/vendor.oplus.hardware.nfc_aidl-service.rc',
    '/etc/init/vendor.oplus.hardware.olc2-V1-service.rc',
    '/etc/init/vendor.oplus.hardware.stability.oplus_project-V1-service.rc',
    '/etc/init/vendor.oplus.hardware.thermalmntcfg@1.0-service.rc',
    '/etc/init/vendor.oplus.hardware.wifi-aidl-service-qcom.rc',
    '/etc/vintf/manifest/manifest_nfc_sn100t.xml',
    '/etc/vintf/manifest/manifest_oplus_charger.xml',
    '/etc/vintf/manifest/manifest_oplus_charger_aidl.xml',
    '/etc/vintf/manifest/manifest_oplus_nfcExtns.xml',
    '/etc/vintf/manifest/manifest_oplus_nfc_aidl.xml',
    '/etc/vintf/manifest/manifest_oplus_stability_project_aidl.xml',
    '/etc/vintf/manifest/manifest_oplus_thermalmntcfg.xml',
    '/etc/vintf/manifest/manifest_performance_aidl.xml',
    '/etc/vintf/manifest/manifest_powermonitor_aidl.xml',
    '/etc/vintf/manifest/ormsHalService-default.xml',
    '/etc/vintf/manifest/vendor.oplus.hardware.olc2_aidl.xml',
    '/framework/vendor.oplus.hardware.charger-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.fido.fido2ca-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.lmvibrator-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.orms-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.osense.client-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.stability.oplus_project-V1.0-java.jar',
    '/framework/vendor.oplus.hardware.thermalmntcfg-V1.0-java.jar',
)

CLEAN_ODM_BUILD_PROP = (
    '# Clean r8q ODM properties (alien OnePlus/ColorOS properties purged)\n'
    'ro.product.odm.device=r8q\n'
    'ro.product.odm.name=r8q\n'
)

CLEAN_ODM_MANIFEST = '<manifest version="2.0" type="device">\n</manifest>\n'

# Linux VFS_CAP_REVISION_2 (0x02000000) | VFS_CAP_FLAGS_EFFECTIVE (0x1)
VFS_CAP_MAGIC_REV2_EFF = 0x02000001
CAP_SETGID = 6
CAP_SETUID = 7
CAP_NET_BIND_SERVICE = 10
CAP_NET_ADMIN = 12
CAP_BLOCK_SUSPEND = 36

VENDOR_CAPABILITIES = {
    '/bin/pm-service': (CAP_NET_BIND_SERVICE,),
    '/bin/pd-mapper': (CAP_NET_BIND_SERVICE,),
    '/bin/loc_launcher': (CAP_SETGID, CAP_SETUID),
    '/bin/hw/android.hardware.bluetooth@1.0-service-qti': (CAP_NET_ADMIN, CAP_BLOCK_SUSPEND),
}

# Xiaomi FindDevice depends on vendor.xiaomi.hardware.mtdservice::IMTService,
# which does not exist on Samsung r8q; its infinite retry loop blocks
# com.android.provision (FindDeviceState.getLastSessionUserId) into ANR.
PRODUCT_DELETE_PATHS = (
    '/priv-app/MIUIFindDeviceCN/MIUIFindDeviceCN.apk',
)

# Vendor HAL domains that load TAs/firmware from /vendor/firmware_mnt/image
# (mounted with context=u:object_r:firmware_file:s0) but lack firmware_file:dir
# traversal rules in vendor_sepolicy.cil when paired with HyperOS 4 plat_sepolicy.
FIRMWARE_FILE_DIR_DOMAINS = (
    'digital_tv_fullseg',
    'hal_drm_default',
    'hal_fingerprint_default',
    'hal_gatekeeper_default',
    'hal_graphics_composer_default',
    'hal_keymaster_default',
    'hal_wifi_supplicant_default',
    'per_proxy_helper',
    'rild',
    'vendor_hal_gatekeeper_qti',
)

# Gatekeeper HALs also need firmware_file:file read rules to load gatekeeper TA.
FIRMWARE_FILE_FULL_DOMAINS = (
    'hal_gatekeeper_default',
    'vendor_hal_gatekeeper_qti',
)

# Android 17 removed legacy ION SELinux rules from plat_sepolicy; restore
# LineageOS 24.0 libion and Turnip /dev/ion fallback parity for SM8250 kernel 4.19.
ION_DEVICE_R_DOMAINS = (
    'appdomain',
    'bootanim_30_0',
    'cameraserver_30_0',
    'gpuservice_30_0',
    'mediaserver_30_0',
    'surfaceflinger_30_0',
    'system_server_30_0',
    'zygote_30_0',
)
ION_DEVICE_RW_DOMAINS = (
    'adbd_30_0',
    'hal_gatekeeper_default',
    'hal_keymaster_default',
    'tee_30_0',
    'vendor_hal_gatekeeper_qti',
)

ODM_CONFIGS_LABEL = 'u:object_r:vendor_configs_file:s0'
ODM_REQUIRED_VINTF_PATHS = (
    '/etc/vintf/manifest',
    '/etc/vintf/manifest.xml',
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode_vfs_cap_v2(caps):
    """Encode Linux security.capability xattr (struct vfs_cap_data, rev 2)."""
    mask = 0
    for cap in caps:
        if not 0 <= cap < 64:
            raise ValueError(f'Capability out of range: {cap}')
        mask |= 1 << cap
    perm_lo = mask & 0xFFFFFFFF
    perm_hi = (mask >> 32) & 0xFFFFFFFF
    return struct.pack('<5I', VFS_CAP_MAGIC_REV2_EFF, perm_lo, 0, perm_hi, 0).hex()


def clean_vendor_manifest(raw_bytes, bt_audio_version=None):
    """Strip QTI StrongBox and binaryless ghost HALs from vendor manifest.xml, and optionally register AOSP bluetooth.audio."""
    text = raw_bytes.decode('utf-8')
    # 1. Remove strongbox instance & fqname inside android.hardware.keymaster
    text = re.sub(r'^[ \t]*<instance>strongbox</instance>[ \t]*\r?\n', '', text, flags=re.M)
    text = re.sub(r'^[ \t]*<fqname>@4\.0::IKeymasterDevice/strongbox</fqname>[ \t]*\r?\n', '', text, flags=re.M)
    # 2. Remove binaryless ghost <hal> blocks
    def _drop_ghost(match):
        block = match.group(0)
        name_match = re.search(r'<name>\s*([^<\s]+)\s*</name>', block)
        if name_match and name_match.group(1) in GHOST_VINTF_HALS:
            return ''
        return block

    updated = re.sub(r'[ \t]*<hal\b[^>]*>.*?</hal>[ \t]*\r?\n?', _drop_ghost, text, flags=re.S)
    if bt_audio_version and '<name>android.hardware.bluetooth.audio</name>' not in updated:
        bt_hal_block = (
            '    <hal format="hidl">\n'
            '        <name>android.hardware.bluetooth.audio</name>\n'
            '        <transport>hwbinder</transport>\n'
            f'        <version>{bt_audio_version}</version>\n'
            '        <interface>\n'
            '            <name>IBluetoothAudioProvidersFactory</name>\n'
            '            <instance>default</instance>\n'
            '        </interface>\n'
            '    </hal>\n'
        )
        if '</manifest>' not in updated:
            raise ValueError('Missing </manifest> closing tag in vendor manifest.xml')
        updated = updated.replace('</manifest>', bt_hal_block + '</manifest>', 1)
    if '<instance>strongbox</instance>' in updated or '/strongbox</fqname>' in updated:
        raise ValueError('Failed to strip strongbox from vendor manifest.xml')
    if updated == text:
        raise ValueError('Vendor manifest.xml did not change as expected')
    return updated.encode('utf-8')


def patch_audio_policy_configuration(raw_bytes):
    """Include bluetooth_audio_policy_configuration.xml in vendor audio_policy_configuration.xml."""
    text = raw_bytes.decode('utf-8')
    if 'bluetooth_audio_policy_configuration.xml' in text:
        return raw_bytes
    anchor = '<xi:include href="r_submix_audio_policy_configuration.xml"/>'
    if anchor not in text:
        raise ValueError('Expected r_submix_audio_policy_configuration.xml include in audio_policy_configuration.xml')
    addition = (
        '<!-- Bluetooth Audio HAL -->\n'
        '        <xi:include href="bluetooth_audio_policy_configuration.xml"/>\n\n'
        '        '
    )
    updated = text.replace(anchor, addition + anchor, 1)
    return updated.encode('utf-8')


def unify_fstab_fbe2(raw_bytes):
    """Unify first-stage logical mounts (system_ext + erofs) and FBEv2 userdata."""
    lines = raw_bytes.decode('utf-8').splitlines()
    out = []
    has_product_erofs = any(l.startswith('product\t/product\terofs\t') for l in lines)
    has_sys_ext = any(l.startswith('system_ext\t/system_ext\t') for l in lines)
    userdata_updated = False
    for line in lines:
        if line.startswith('product\t/product\text4\t'):
            out.append(line)
            if not has_product_erofs:
                out.append('product\t/product\terofs\tro\twait,avb,logical,first_stage_mount')
            if not has_sys_ext:
                out.append('system_ext\t/system_ext\text4\tro\twait,avb,logical,first_stage_mount')
                out.append('system_ext\t/system_ext\terofs\tro\twait,avb,logical,first_stage_mount')
            continue
        if '/prism' in line and 'nofail,avb,first_stage_mount' in line:
            out.append(line.replace('nofail,avb,first_stage_mount', 'nofail,first_stage_mount'))
            continue
        if '/optics' in line and 'nofail,avb,first_stage_mount' in line:
            out.append(line.replace('nofail,avb,first_stage_mount', 'nofail,first_stage_mount'))
            continue
        if line.startswith('/dev/block/bootdevice/by-name/userdata\t/data\tf2fs\t'):
            parts = line.split('\t')
            if len(parts) < 5:
                raise ValueError('Unexpected userdata fstab row')
            if 'inlinecrypt' not in parts[3]:
                parts[3] = parts[3] + ',inlinecrypt'
            parts[4] = FBE2_DATA_FLAGS
            out.append('\t'.join(parts))
            userdata_updated = True
            continue
        if line.startswith('/dev/block/bootdevice/by-name/keydata\t') or line.startswith('/dev/block/bootdevice/by-name/keyrefuge\t'):
            parts = line.split('\t')
            if len(parts) >= 5:
                parts[4] = FBE2_ODE_FLAGS
                out.append('\t'.join(parts))
                continue
        out.append(line)
    if not userdata_updated:
        raise ValueError('Expected userdata f2fs entry in fstab.qcom')
    return ('\n'.join(out) + '\n').encode('utf-8')


def fix_fstab_ramplus(raw_bytes):
    text = raw_bytes.decode('utf-8')
    if 'zramsize=12147483648' not in text:
        raise ValueError('Expected 12 GiB ZRAM typo in fstab.ramplus')
    return text.replace('zramsize=12147483648', 'zramsize=2147483648', 1).encode('utf-8')


def fix_ueventd_rc(raw_bytes):
    lines = raw_bytes.decode('utf-8').splitlines()
    removed = 0
    out = []
    for line in lines:
        if line.strip() == '*/':
            removed += 1
            continue
        out.append(line)
    if removed != 1:
        raise ValueError(f'Expected 1 stray comment terminator in ueventd.rc, found {removed}')
    return ('\n'.join(out) + '\n').encode('utf-8')


def strip_brightness_sync(raw_bytes):
    text = raw_bytes.decode('utf-8')
    pattern = re.compile(
        r'\n[ \t]*service brightness_sync /vendor/bin/brightness_sync\.sh\n'
        r'(?:[ \t]+[^\n]*\n)+',
    )
    updated, count = pattern.subn('\n# Removed incompatible ColorOS brightness_sync service.\n', text)
    if count != 1:
        raise ValueError(f'Expected 1 brightness_sync service block in init.qcom.rc, found {count}')
    # Grant cnss-daemon ambient NET_BIND_SERVICE alongside NET_ADMIN so QMI/QRTR
    # binds cleanly without a conflicting file capability xattr (which fails execve
    # with -EPERM when init restricts cap_bset to NET_ADMIN).
    cnss_pat = re.compile(
        r'(service cnss-daemon /system/vendor/bin/cnss-daemon -n -l\n'
        r'(?:[ \t]+[^\n]*\n)*?[ \t]+capabilities[ \t]+)NET_ADMIN([ \t]*\n)',
    )
    updated = cnss_pat.sub(r'\1NET_ADMIN NET_BIND_SERVICE\2', updated, count=1)
    if 'mkdir /data/vendor/log 0771 system system' not in updated:
        if not updated.endswith('\n'):
            updated += '\n'
        updated += (
            '\n# Ensure /data/vendor/log/wifi exists for cnss_diag\n'
            'on post-fs-data\n'
            '    mkdir /data/vendor/log 0771 system system\n'
            '    mkdir /data/vendor/log/wifi 0770 wifi system\n'
            '    mkdir /data/vendor/biometrics 0770 system system\n'
            '    mkdir /data/vendor/biometrics/fp 0770 system system\n'
            '    mkdir /data/vendor/biometrics/fp/User_0 0770 system system\n'
            '    mkdir /data/vendor/biometrics/meta 0770 system system\n'
            '    setprop persist.vendor.sys.fp.vendor goodix\n'
            '    setprop persist.vendor.sys.fp.fod.location.X_Y 420,2024\n'
            '    setprop persist.vendor.sys.fp.fod.size.width_height 240,240\n'
            '\n# Start GTO SecureElement HAL when init.nfc.samsung.rc sets s3fwrn5 SKU\n'
            'on property:ro.boot.product.hardware.sku=s3fwrn5\n'
            '    start vendor.secure_element_hal_service-gto\n'
        )
    if 'setprop sys.usb.config mtp,adb' not in updated:
        if not updated.endswith('\n'):
            updated += '\n'
        updated += (
            '\n# Bring-up: keep ADB enabled from early boot for live logcat\n'
            'on boot\n'
            '    setprop persist.sys.usb.config mtp,adb\n'
            '    setprop sys.usb.config mtp,adb\n'
            '    setprop persist.vendor.sys.fp.vendor goodix\n'
            '    setprop persist.vendor.sys.fp.fod.location.X_Y 420,2024\n'
            '    setprop persist.vendor.sys.fp.fod.size.width_height 240,240\n'
            '    write /sys/class/sec/tsp/cmd "fod_enable,1,1,0"\n'
            '    chown system system /sys/class/lcd/panel/mask_brightness\n'
            '    chmod 0660 /sys/class/lcd/panel/mask_brightness\n'
            '    restorecon /sys/class/lcd/panel/mask_brightness\n'
            '    chown system system /sys/class/lcd/panel/mask_enable\n'
            '    chmod 0660 /sys/class/lcd/panel/mask_enable\n'
            '    restorecon /sys/class/lcd/panel/mask_enable\n'
            '    chown system system /sys/class/lcd/panel/actual_mask_brightness\n'
            '    chmod 0440 /sys/class/lcd/panel/actual_mask_brightness\n'
            '    restorecon /sys/class/lcd/panel/actual_mask_brightness\n'
            '    chown system system /sys/class/lcd/panel/power_reduce\n'
            '    chmod 0660 /sys/class/lcd/panel/power_reduce\n'
            '    restorecon /sys/class/lcd/panel/power_reduce\n'
            '    chown system system /sys/class/backlight/panel0-backlight/brightness\n'
            '    chmod 0660 /sys/class/backlight/panel0-backlight/brightness\n'
            '    restorecon /sys/class/backlight/panel0-backlight/brightness\n'
            '    chown system system /sys/class/backlight/panel0-backlight/max_brightness\n'
            '    chmod 0444 /sys/class/backlight/panel0-backlight/max_brightness\n'
            '    restorecon /sys/class/backlight/panel0-backlight/max_brightness\n'
            '\n'
            'on property:sys.boot_completed=1\n'
            '    setprop persist.sys.usb.config mtp,adb\n'
            '    setprop sys.usb.config mtp,adb\n'
        )
    return updated.encode('utf-8')


def patch_vendor_build_prop(raw_bytes):
    """Enable SkiaVK Vulkan HWUI/RenderEngine and r8q 120 Hz SurfaceFlinger tuning."""
    text = raw_bytes.decode('utf-8')
    if not text.endswith('\n'):
        text += '\n'
    for key, val in (
        ('ro.hwui.use_vulkan', 'true'),
        ('debug.hwui.renderer', 'skiavk'),
        ('debug.renderengine.backend', 'skiavkthreaded'),
        ('debug.sf.enable_advanced_sf_phase_offset', '1'),
        ('debug.sf.high_fps_early_phase_offset_ns', '-4000000'),
        ('debug.sf.high_fps_early_gl_phase_offset_ns', '-4000000'),
        ('debug.sf.high_fps_late_sf_phase_offset_ns', '-4000000'),
        ('debug.sf.high_fps_late_app_phase_offset_ns', '100000'),
        ('debug.sf.disable_backpressure', '1'),
        ('debug.sf.latch_unsignaled', '1'),
        ('ro.surface_flinger.use_content_detection_for_refresh_rate', 'true'),
        ('vendor.display.enable_optimize_refresh', '1'),
        ('persist.bluetooth.a2dp_offload.disabled', 'true'),
        ('ro.vendor.fingerprint.type', 'udfps_optical'),
        ('ro.vendor.fingerprint.screen_off_press_delay', '200'),
        ('ro.vendor.fingerprint.sensor_location', '540|2144|100'),
        ('ro.vendor.fingerprint.request_touch_event', 'true'),
        ('ro.hardware.fp.fod', 'true'),
        ('ro.hardware.fp.fod.location', 'low'),
        ('ro.vendor.localhbm.enable', 'true'),
        ('persist.vendor.sys.fp.vendor', 'goodix'),
        ('persist.vendor.sys.fp.fod.location.X_Y', '420,2024'),
        ('persist.vendor.sys.fp.fod.size.width_height', '240,240'),
    ):
        if re.search(rf'^{re.escape(key)}=.*$', text, flags=re.M):
            text = re.sub(rf'^{re.escape(key)}=.*$', f'{key}={val}', text, count=1, flags=re.M)
        else:
            text += f'{key}={val}\n'
    return text.encode('utf-8')


PRODUCT_DEVICE_FEATURES_PATHS = (
    '/etc/device_features/umi.xml',
    '/etc/device_features/pudding.xml',
)


def patch_device_features_xml(raw_bytes):
    """Align HyperOS device_features refresh rate config with r8q's [120, 60] Hz panel.

    Donor umi.xml advertises fpsList=[90, 60] and defaultFps=90, which caps
    DisplayModeDirector at 90 Hz and forces r8q's [120, 60] Hz display onto 60 Hz
    while breaking the HyperOS Settings refresh-rate selector.
    """
    text = raw_bytes.decode('utf-8')
    fps_list_pat = re.compile(
        r'([ \t]*)<integer-array\s+name="fpsList"\s*>.*?</integer-array>',
        flags=re.S,
    )
    m_list = fps_list_pat.search(text)
    if not m_list:
        raise ValueError('Expected fpsList integer-array in device_features XML')
    indent = m_list.group(1)
    fps_block = (
        f'{indent}<integer-array name="fpsList">\n'
        f'{indent}    <item>120</item>\n'
        f'{indent}    <item>60</item>\n'
        f'{indent}</integer-array>'
    )
    prefix = ''
    if not re.search(r'<bool\s+name="support_smart_fps"\s*>', text):
        prefix += f'{indent}<bool name="support_smart_fps">true</bool>\n'
    if not re.search(r'<integer\s+name="smart_fps_value"\s*>', text):
        prefix += f'{indent}<integer name="smart_fps_value">120</integer>\n'
    text = fps_list_pat.sub(lambda _: prefix + fps_block, text, count=1)

    default_fps_pat = re.compile(r'<integer\s+name="defaultFps"\s*>\d+</integer>')
    if not default_fps_pat.search(text):
        raise ValueError('Expected defaultFps integer in device_features XML')
    text = default_fps_pat.sub('<integer name="defaultFps">120</integer>', text, count=1)
    text = re.sub(
        r'<bool\s+name="support_smart_fps"\s*>(?:true|false)</bool>',
        '<bool name="support_smart_fps">true</bool>',
        text,
        count=1,
    )
    text = re.sub(
        r'<integer\s+name="smart_fps_value"\s*>\d+</integer>',
        '<integer name="smart_fps_value">120</integer>',
        text,
        count=1,
    )
    text = re.sub(
        r'<bool\s+name="support_tee_face_unlock"\s*>true</bool>',
        '<bool name="support_tee_face_unlock">false</bool>',
        text,
        count=1,
    )
    text = re.sub(
        r'<integer\s+name="fod_solution"\s*>\d+</integer>',
        '<integer name="fod_solution">1</integer>',
        text,
        count=1,
    )
    return text.encode('utf-8')


PRODUCT_R8Q_DEVICE_FEATURES_PATH = '/etc/device_features/r8q.xml'


def add_bpf_override(raw_bytes):
    text = raw_bytes.decode('utf-8')
    if not text.endswith('\n'):
        text += '\n'
    if 'ro.bpf.kver_override=' not in text:
        text += '# Android 17 bpfloader compatibility for SM8250 kernel 4.19.325 (LineageOS r8q parity)\n'
        text += 'ro.bpf.kver_override=5.10.239\n'
    for key, val in (
        ('ro.adb.secure', '0'),
        ('persist.sys.usb.config', 'mtp,adb'),
    ):
        if re.search(rf'^{re.escape(key)}=.*$', text, flags=re.M):
            text = re.sub(rf'^{re.escape(key)}=.*$', f'{key}={val}', text, count=1, flags=re.M)
        else:
            text += f'{key}={val}\n'
    return text.encode('utf-8')


def patch_vendor_sepolicy_cil(raw_bytes):
    """Grant missing firmware_file dir/lnk (and gatekeeper file), Android 17 legacy ION, cnss-daemon net_bind_service, and r8q FOD bridge rules."""
    text = raw_bytes.decode('utf-8')
    if '(type firmware_file)' not in text:
        raise ValueError('Expected firmware_file type declaration in vendor_sepolicy.cil')
    existing = set(text.splitlines())
    additions = []
    for domain in FIRMWARE_FILE_DIR_DOMAINS:
        if f'(type {domain})' not in text:
            raise ValueError(f'Expected domain type declaration in vendor_sepolicy.cil: {domain}')
        dir_rule = f'(allow {domain} firmware_file (dir (ioctl read getattr lock open watch watch_reads search)))'
        lnk_rule = f'(allow {domain} firmware_file (lnk_file (ioctl read getattr lock map open watch watch_reads)))'
        if dir_rule not in existing:
            additions.append(dir_rule)
        if domain in FIRMWARE_FILE_FULL_DOMAINS:
            file_rule = f'(allow {domain} firmware_file (file (ioctl read getattr lock map open watch watch_reads)))'
            if file_rule not in existing:
                additions.append(file_rule)
        if lnk_rule not in existing:
            additions.append(lnk_rule)
    for domain in ION_DEVICE_R_DOMAINS:
        rule = f'(allow {domain} ion_device_30_0 (chr_file (ioctl read getattr lock map open watch watch_reads)))'
        if rule not in existing:
            additions.append(rule)
    for domain in ION_DEVICE_RW_DOMAINS:
        rule = f'(allow {domain} ion_device_30_0 (chr_file (ioctl read write getattr lock append map open watch watch_reads)))'
        if rule not in existing:
            additions.append(rule)
    if '(type vendor_wcnss_service)' in text:
        cnss_cap_rule = '(allow vendor_wcnss_service self (capability (net_bind_service)))'
        if cnss_cap_rule not in existing:
            additions.append(cnss_cap_rule)
    if '(type hal_fingerprint_default)' in text:
        for rule in (
            '(allow hal_fingerprint_default input_device_30_0 (dir (read open search getattr)))',
            '(allow hal_fingerprint_default input_device_30_0 (chr_file (ioctl read open getattr)))',
            '(allow hal_fingerprint_default sysfs_leds_30_0 (dir (read open search getattr)))',
            '(allow hal_fingerprint_default sysfs_leds_30_0 (lnk_file (read getattr)))',
            '(allow hal_fingerprint_default sysfs_leds_30_0 (file (read write open getattr)))',
        ):
            if rule not in existing:
                additions.append(rule)
        for sysfs_type in ('sysfs_lcd_writable', 'vendor_sysfs_graphics'):
            if f'(type {sysfs_type})' in text:
                for rule in (
                    f'(allow hal_fingerprint_default {sysfs_type} (dir (read open search getattr)))',
                    f'(allow hal_fingerprint_default {sysfs_type} (lnk_file (read getattr)))',
                    f'(allow hal_fingerprint_default {sysfs_type} (file (read write open getattr)))',
                ):
                    if rule not in existing:
                        additions.append(rule)
    if not additions:
        return raw_bytes
    if not text.endswith('\n'):
        text += '\n'
    text += '\n'.join(additions) + '\n'
    return text.encode('utf-8')


def patch_vendor_file_contexts(raw_bytes):
    """Restore /dev/ion ion_device label and sphal labels for libion, libllvm-qgl, and libdmabufheap."""
    text = raw_bytes.decode('utf-8')
    additions = []
    if not re.search(r'^/dev/ion\s+', text, flags=re.M):
        additions.append('/dev/ion\tu:object_r:ion_device:s0')
    for lib in ('libion', 'libllvm-qgl', 'libdmabufheap'):
        if not re.search(rf'^/vendor/lib\(64\)\?/{re.escape(lib)}\\\.so\s+', text, flags=re.M):
            additions.append(rf'/vendor/lib(64)?/{lib}\.so' + '\tu:object_r:same_process_hal_file:s0')
    fp_bin_fc = r'/vendor/bin/hw/android\.hardware\.biometrics\.fingerprint-service\.samsung'
    if not re.search(rf'^{re.escape(fp_bin_fc)}\s+', text, flags=re.M):
        additions.append(fp_bin_fc + '\tu:object_r:hal_fingerprint_default_exec:s0')
    for mask_fc in (
        '/sys/devices/virtual/lcd/panel/mask_brightness',
        '/sys/devices/virtual/lcd/panel/mask_enable',
        '/sys/devices/virtual/lcd/panel/actual_mask_brightness',
        '/sys/devices/virtual/lcd/panel/power_reduce',
        '/sys/devices/.*/backlight/panel0-backlight/brightness',
        '/sys/devices/.*/backlight/panel0-backlight/max_brightness',
    ):
        if not re.search(rf'^{re.escape(mask_fc)}\s+', text, flags=re.M):
            additions.append(mask_fc + '\tu:object_r:sysfs_lcd_writable:s0')
    if not additions:
        return raw_bytes
    if not text.endswith('\n'):
        text += '\n'
    text += '\n'.join(additions) + '\n'
    return text.encode('utf-8')


def patch_vendor_property_contexts(raw_bytes):
    """Expose HyperOS fingerprint/FOD properties as vendor_public_vendor_default_prop.

    Samsung's stock vendor_property_contexts maps persist.vendor.sys.* to
    vendor_system_prop and ro.hardware.fp.* / ro.vendor.localhbm.* to
    vendor_default_prop, blocking system_server/Settings/SystemUI from reading
    persist.vendor.sys.fp.vendor, ro.hardware.fp.fod, and ro.vendor.localhbm.enable.
    """
    text = raw_bytes.decode('utf-8')
    for prefix in ('persist.vendor.sys.fp.', 'ro.hardware.fp.', 'ro.vendor.localhbm.'):
        if not re.search(rf'^{re.escape(prefix)}\s+', text, flags=re.M):
            if text and not text.endswith('\n'):
                text += '\n'
            text += f'{prefix}\tu:object_r:vendor_public_vendor_default_prop:s0\n'
    return text.encode('utf-8')


def _stage_replace(plans, plan, part, path, old_bytes, new_bytes):
    relative = f'candidate/{part}{path}'
    dest = plans / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(new_bytes)
    existing = [r for r in plan['operations'] if r['path'] == path]
    if existing:
        if len(existing) != 1 or existing[0]['op'] != 'replace':
            raise ValueError(f'Conflicting staged operation for {part}:{path}')
        existing[0]['source'] = relative
        existing[0]['sha256'] = sha(new_bytes)
    else:
        plan['operations'].append(dict(
            op='replace', path=path, old_sha256=sha(old_bytes),
            source=relative, sha256=sha(new_bytes),
        ))


def _stage_delete(plan, path, old_bytes):
    if any(r['path'] == path for r in plan['operations']):
        raise ValueError(f'Path already staged before delete: {path}')
    plan['operations'].append(dict(op='delete', path=path, old_sha256=sha(old_bytes)))


VENDOR_SECCOMP_COMPAT_SYSCALLS = (
    'mremap',
    'getrandom',
    'madvise',
    'memfd_create',
    'sched_yield',
    'eventfd2',
)


def patch_vendor_seccomp_policy(raw_bytes, companion_bytes=b'', append_missing=True):
    """Allow Android 17 bionic/scudo syscalls unconditionally in vendor Codec2 seccomp policies.

    Android 10/11 vendor Codec2 policies either omit mremap or restrict it to
    `mremap: arg3 == 3 || arg3 == 1`, causing libminijail to kill
    samsung.software.media.c2@1.0-service (`blocked syscall: mremap`) under Android 17
    bionic/scudo. That leaves android.hardware.media.c2@1.0::IComponentStore/default
    unregistered and deadlocks mediaserver -> StorageManagerService.isHevcDecoderSupported() ->
    StorageManagerService's mHandler thread at boot, preventing emulated;0 from mounting.
    """
    text = raw_bytes.decode('utf-8')
    # Relax any conditional rule (e.g., `mremap: arg3 == 3 || arg3 == 1`) to unconditional `: 1`.
    for sc in VENDOR_SECCOMP_COMPAT_SYSCALLS:
        text = re.sub(
            rf'^(\s*{re.escape(sc)}\s*:)(?!\s*1\s*(?:#.*)?$).*$',
            r'\1 1',
            text,
            flags=re.M,
        )
    if append_missing:
        combined = text + '\n' + companion_bytes.decode('utf-8') if companion_bytes else text
        missing = [
            sc for sc in VENDOR_SECCOMP_COMPAT_SYSCALLS
            if not re.search(rf'^\s*{re.escape(sc)}\s*:', combined, flags=re.M)
        ]
        if missing:
            if text and not text.endswith('\n'):
                text += '\n'
            text += '# Android 17 bionic/scudo compatibility for vendor Codec2/mediacodec\n'
            for sc in missing:
                text += f'{sc}: 1\n'
    return text.encode('utf-8')


def list_vendor_seccomp_policies(vendor_image=None):
    """Discover Codec2/mediacodec policy files (.policy and Samsung -policy) under /etc/seccomp_policy."""
    img = Path(vendor_image) if vendor_image is not None else ROOT / 'extracted/r8q/vendor.img'
    if not img.is_file():
        return []
    tool = ROOT / 'tools/image-tools/bin/debugfs'
    if not tool.is_file():
        fallback = shutil.which('debugfs')
        if not fallback:
            raise ValueError('debugfs unavailable while enumerating vendor seccomp policies')
        tool = Path(fallback)
    res = subprocess.run(
        [str(tool), '-R', 'ls -p /etc/seccomp_policy', str(img)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    policies = []
    for line in res.stdout.splitlines():
        if not line.startswith('/'):
            continue
        parts = line.split('/')
        if len(parts) < 7:
            continue
        mode_oct, name = parts[2], parts[5]
        if name in ('.', '..') or not name.endswith(('.policy', '-policy')):
            continue
        if not mode_oct.startswith('100'):  # regular file
            continue
        lower = name.lower()
        if 'c2' in lower or 'codec' in lower:
            policies.append('/etc/seccomp_policy/' + name)
    policies.sort()
    if not policies:
        raise ValueError('No Codec2/mediacodec seccomp policies found in /etc/seccomp_policy')
    return policies


RECENTS_OVERLAY_SRC = ROOT / 'patches/0008-hyperos-recents-overlay/R8qHyperOSRecentsOverlay.apk'
RECENTS_OVERLAY_DST = '/overlay/R8qHyperOSRecentsOverlay.apk'
RECENTS_OVERLAY_METADATA_FROM = '/overlay/framework-res__auto_generated_rro_vendor.apk'
RECENTS_OVERLAY_SHA256 = 'd70f1441bf7bfdb0cf45a63fb75215ad366f1f931c7a78d7053a7aa9c2eaeaa0'

FOD_OVERLAY_SRC = ROOT / 'patches/0009-hyperos-fod-overlay/R8qFodOverlay.apk'
FOD_OVERLAY_DST = '/overlay/R8qFodOverlay.apk'
FOD_OVERLAY_SHA256 = '32ef4670504ef21d4271ecaa82314d93afaf7904f71a37180753c55963746e47'


def _stage_add(plans, plan, part, path, new_bytes, metadata_from):
    target = plans / 'candidate' / part / path.lstrip('/')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(new_bytes)
    relative = 'candidate/' + part + path
    if any(r['path'] == path for r in plan['operations']):
        raise ValueError(f'Path already staged before add: {part}:{path}')
    plan['operations'].append(dict(
        op='add', path=path, metadata_from=metadata_from,
        source=relative, sha256=sha(new_bytes),
    ))


def stage(plans, reader):
    """Apply confirmed Vendor, ODM and Product audit fixes into staged JSON plans."""
    plans = Path(plans)
    summary = dict(vendor=[], odm=[], product=[])

    # 1. Vendor plan fixes
    v_plan_path = plans / 'vendor-plan.json'
    v_plan = json.loads(v_plan_path.read_text())
    for path in VENDOR_DELETE_PATHS:
        old = reader('vendor', path)
        _stage_delete(v_plan, path, old)
        summary['vendor'].append(dict(op='delete', path=path, old_sha256=sha(old)))

    bt_ver_file = plans / 'bt-audio-version.txt'
    bt_audio_version = bt_ver_file.read_text().strip() if bt_ver_file.is_file() else None
    for path, transform in (
        ('/build.prop', patch_vendor_build_prop),
        ('/etc/vintf/manifest.xml', lambda b: clean_vendor_manifest(b, bt_audio_version=bt_audio_version)),
        ('/etc/audio_policy_configuration.xml', patch_audio_policy_configuration),
        ('/etc/fstab.qcom', unify_fstab_fbe2),
        ('/etc/fstab.ramplus', fix_fstab_ramplus),
        ('/ueventd.rc', fix_ueventd_rc),
        ('/etc/selinux/vendor_sepolicy.cil', patch_vendor_sepolicy_cil),
        ('/etc/selinux/vendor_file_contexts', patch_vendor_file_contexts),
        ('/etc/selinux/vendor_property_contexts', patch_vendor_property_contexts),
    ):
        old = reader('vendor', path)
        new = transform(old)
        _stage_replace(plans, v_plan, 'vendor', path, old, new)
        summary['vendor'].append(dict(op='replace', path=path, old_sha256=sha(old), sha256=sha(new)))

    seccomp_policies = list_vendor_seccomp_policies()
    seccomp_set = set(seccomp_policies)
    for path in seccomp_policies:
        old = reader('vendor', path)
        is_ext_with_base = (
            path.endswith('-ext-policy')
            and (path[:-len('-ext-policy')] + '-base-policy') in seccomp_set
        )
        companion = b''
        if path.endswith('-base-policy'):
            ext_path = path[:-len('-base-policy')] + '-ext-policy'
            if ext_path in seccomp_set:
                companion = reader('vendor', ext_path)
        new = patch_vendor_seccomp_policy(old, companion_bytes=companion, append_missing=not is_ext_with_base)
        if new != old:
            _stage_replace(plans, v_plan, 'vendor', path, old, new)
            summary['vendor'].append(dict(op='replace', path=path, old_sha256=sha(old), sha256=sha(new)))

    # Add HyperOS Recents RRO overlay so SystemUI OverviewProxyService binds com.miui.home
    overlay_bytes = RECENTS_OVERLAY_SRC.read_bytes()
    if sha(overlay_bytes) != RECENTS_OVERLAY_SHA256:
        raise ValueError('Pinned HyperOS Recents overlay APK SHA-256 differs')
    _stage_add(plans, v_plan, 'vendor', RECENTS_OVERLAY_DST, overlay_bytes, RECENTS_OVERLAY_METADATA_FROM)
    summary['vendor'].append(dict(op='add', path=RECENTS_OVERLAY_DST, sha256=RECENTS_OVERLAY_SHA256))

    # Add HyperOS FOD RRO overlay so MiuiSystemUI renders a solid #FFFFFF circle for r8q optical Goodix GW9558
    fod_overlay_bytes = FOD_OVERLAY_SRC.read_bytes()
    if sha(fod_overlay_bytes) != FOD_OVERLAY_SHA256:
        raise ValueError('Pinned HyperOS FOD overlay APK SHA-256 differs')
    _stage_add(plans, v_plan, 'vendor', FOD_OVERLAY_DST, fod_overlay_bytes, RECENTS_OVERLAY_METADATA_FROM)
    summary['vendor'].append(dict(op='add', path=FOD_OVERLAY_DST, sha256=FOD_OVERLAY_SHA256))

    # Strip brightness_sync from the already-staged init.qcom.rc replacement
    qcom_rc_rows = [r for r in v_plan['operations'] if r['path'] == '/etc/init/hw/init.qcom.rc']
    if len(qcom_rc_rows) != 1 or qcom_rc_rows[0]['op'] != 'replace':
        raise ValueError('Expected staged init.qcom.rc replacement in vendor-plan.json')
    qcom_current = (plans / qcom_rc_rows[0]['source']).read_bytes()
    qcom_fixed = strip_brightness_sync(qcom_current)
    _stage_replace(plans, v_plan, 'vendor', '/etc/init/hw/init.qcom.rc', qcom_current, qcom_fixed)
    summary['vendor'].append(dict(op='replace', path='/etc/init/hw/init.qcom.rc',
                                  old_sha256=sha(qcom_current), sha256=sha(qcom_fixed)))
    v_plan_path.write_text(json.dumps(v_plan, indent=2) + '\n')

    # 2. ODM plan cleanup
    o_plan_path = plans / 'odm-plan.json'
    o_plan = json.loads(o_plan_path.read_text())
    for path in ODM_DELETE_PATHS:
        old = reader('odm', path)
        _stage_delete(o_plan, path, old)
        summary['odm'].append(dict(op='delete', path=path, old_sha256=sha(old)))
    for path, content in (
        ('/build.prop', CLEAN_ODM_BUILD_PROP.encode('utf-8')),
        ('/etc/build.prop', CLEAN_ODM_BUILD_PROP.encode('utf-8')),
        ('/etc/vintf/manifest.xml', CLEAN_ODM_MANIFEST.encode('utf-8')),
    ):
        old = reader('odm', path)
        _stage_replace(plans, o_plan, 'odm', path, old, content)
        summary['odm'].append(dict(op='replace', path=path, old_sha256=sha(old), sha256=sha(content)))
    o_plan_path.write_text(json.dumps(o_plan, indent=2) + '\n')

    # 3. Product BPF kernel version override + incompatible Xiaomi FindDevice removal
    p_plan_path = plans / 'product-plan.json'
    if p_plan_path.is_file():
        p_plan = json.loads(p_plan_path.read_text())
        for path in PRODUCT_DELETE_PATHS:
            old = reader('product', path)
            _stage_delete(p_plan, path, old)
            summary['product'].append(dict(op='delete', path=path, old_sha256=sha(old)))
        old_prop = reader('product', '/etc/build.prop')
        new_prop = add_bpf_override(old_prop)
        _stage_replace(plans, p_plan, 'product', '/etc/build.prop', old_prop, new_prop)
        summary['product'].append(dict(op='replace', path='/etc/build.prop',
                                       old_sha256=sha(old_prop), sha256=sha(new_prop)))
        r8q_feat = None
        for feat_path in PRODUCT_DEVICE_FEATURES_PATHS:
            old_feat = reader('product', feat_path)
            new_feat = patch_device_features_xml(old_feat)
            if feat_path == '/etc/device_features/pudding.xml':
                r8q_feat = new_feat
            if new_feat != old_feat:
                _stage_replace(plans, p_plan, 'product', feat_path, old_feat, new_feat)
                summary['product'].append(dict(op='replace', path=feat_path,
                                               old_sha256=sha(old_feat), sha256=sha(new_feat)))
        if r8q_feat is not None:
            _stage_add(
                plans, p_plan, 'product', PRODUCT_R8Q_DEVICE_FEATURES_PATH,
                r8q_feat, '/etc/device_features/pudding.xml',
            )
            summary['product'].append(dict(
                op='add', path=PRODUCT_R8Q_DEVICE_FEATURES_PATH, sha256=sha(r8q_feat),
            ))
        p_plan_path.write_text(json.dumps(p_plan, indent=2) + '\n')

    return dict(status='AUDIT_FIXES_STAGED_NOT_BOOT_TESTED', hardware_boot_confirmed=False, **summary)


def patch_boot_ramdisk_fbe2(boot_bytes):
    """Update only fstab.qcom inside a v2/newc boot image ramdisk to FBEv2."""
    parts = boot_tool.sections(boot_bytes)
    if boot_bytes[576:608] != boot_tool.boot_id(parts):
        raise ValueError('Source boot ID invalid before ramdisk FBEv2 sync')
    if not parts['tail'].startswith(b'SEANDROIDENFORCE\0') or any(parts['tail'][16:]):
        raise ValueError('Unexpected Samsung boot trailer')
    rows, tail = boot_tool.parse_cpio(parts['ramdisk'])
    matches = [r for r in rows if r['name'] == b'fstab.qcom']
    if len(matches) != 1:
        raise ValueError('Expected exactly one fstab.qcom in ramdisk')
    new_fstab = unify_fstab_fbe2(matches[0]['data'])
    rebuilt = bytearray()
    for row in rows:
        if row['name'] != b'fstab.qcom':
            rebuilt.extend(row['record'])
            continue
        header = bytearray(row['header'])
        header[54:62] = f'{len(new_fstab):08x}'.encode('ascii')
        rebuilt.extend(header)
        rebuilt.extend(row['rawname'])
        rebuilt.extend(bytes(boot_tool.align(len(rebuilt)) - len(rebuilt)))
        rebuilt.extend(new_fstab)
        rebuilt.extend(bytes(boot_tool.align(len(rebuilt)) - len(rebuilt)))
    rebuilt.extend(tail)
    parts['ramdisk'] = bytes(rebuilt)
    header = bytearray(boot_bytes[:parts['page']])
    struct.pack_into('<I', header, 16, len(rebuilt))
    header[576:608] = boot_tool.boot_id(parts)
    candidate = bytearray(header)
    for key in ('kernel', 'ramdisk', 'second', 'recovery_dtbo', 'dtb'):
        candidate.extend(parts[key])
        candidate.extend(bytes(boot_tool.align(len(candidate), parts['page']) - len(candidate)))
    candidate.extend(b'SEANDROIDENFORCE\0')
    if len(candidate) > len(boot_bytes):
        raise ValueError('FBEv2 boot candidate exceeds partition capacity')
    candidate.extend(bytes(len(boot_bytes) - len(candidate)))
    candidate = bytes(candidate)
    check = boot_tool.sections(candidate)
    if candidate[576:608] != boot_tool.boot_id(check):
        raise ValueError('Rebuilt FBEv2 boot ID mismatch')
    for key in ('kernel', 'second', 'recovery_dtbo', 'dtb'):
        if check[key] != parts[key]:
            raise ValueError('Unrelated boot section changed: ' + key)
    return candidate, dict(
        status='RAMDISK_FSTAB_FBE2_SYNCED_NOT_BOOT_TESTED',
        before_sha256=sha(boot_bytes), after_sha256=sha(candidate),
        fstab_before_sha256=sha(matches[0]['data']), fstab_after_sha256=sha(new_fstab),
    )


def repair_vendor_metadata(image, source_sha256):
    """Fix 0600 prop modes and restore missing security.capability xattrs on vendor.img."""
    image = Path(image)
    if image.is_symlink() or not image.is_file() or ext4.sha_file(image) != source_sha256:
        raise ValueError('Vendor image missing or SHA-256 differs before metadata repair')
    fixed = image.with_name('vendor-metadata-hardened.img')
    changes = []
    with tempfile.TemporaryDirectory(prefix='r8q-vendor-meta-') as tmp:
        work = Path(tmp)
        shutil.copyfile(image, fixed)
        try:
            fs = ext4.Ext4(fixed, work)
            # 1. Fix 0600 -> 0644 on /build.prop and /default.prop
            for prop_path in ('/build.prop', '/default.prop'):
                meta = fs.regular(prop_path)
                if (meta['mode'] & 0o7777) != 0o644:
                    expected = copy.deepcopy(meta)
                    expected['mode'] = (meta['mode'] & ~0o7777) | 0o644
                    fs.restore(prop_path, expected)
                    if not ext4.metadata_equal(expected, fs.stat(prop_path)):
                        raise ValueError('Failed to repair mode on ' + prop_path)
                    changes.append(dict(path=prop_path, kind='mode', before=oct(meta['mode'] & 0o7777), after='0o644'))
            # 2. Restore security.capability xattrs matching LineageOS sm8250-common/config.fs
            for bin_path, caps in sorted(VENDOR_CAPABILITIES.items()):
                meta = fs.stat(bin_path, missing_ok=True)
                if meta is None or meta['type'] != 'regular':
                    continue
                cap_hex = encode_vfs_cap_v2(caps)
                if meta['xattrs'].get('security.capability') != cap_hex:
                    expected = copy.deepcopy(meta)
                    expected['xattrs']['security.capability'] = cap_hex
                    fs.restore(bin_path, expected)
                    if not ext4.metadata_equal(expected, fs.stat(bin_path)):
                        raise ValueError('Failed to restore capability on ' + bin_path)
                    changes.append(dict(path=bin_path, kind='capability', caps=list(caps), hex=cap_hex))
            # 3. Expand vendor.img by +32 MiB so recovery APNHLOS IPA sync never hits ext4 ENOSPC
            # (after adding V@0762.10 libllvm-qgl.so/OpenCL, stock vendor sits at 100% / 7.6 MiB free).
            resize2fs = shutil.which('resize2fs')
            if not resize2fs:
                raise ValueError('resize2fs unavailable for vendor headroom expansion')
            old_size = fixed.stat().st_size
            new_size = old_size + (32 * 1024 * 1024)
            with fixed.open('r+b') as stream:
                stream.truncate(new_size)
                os.fsync(stream.fileno())
            subprocess.run([resize2fs, '-f', str(fixed)], check=True, capture_output=True, text=True, timeout=60)
            changes.append(dict(path='/', kind='resize2fs', before_bytes=old_size, after_bytes=new_size))
            check = ext4.fsck(fixed)
            after_sha = ext4.sha_file(fixed)
            with fixed.open('rb') as stream:
                os.fsync(stream.fileno())
            os.replace(fixed, image)
        finally:
            if fixed.exists():
                fixed.unlink()
    return dict(
        status='VENDOR_METADATA_HARDENED_NOT_BOOT_TESTED',
        before_sha256=source_sha256, after_sha256=after_sha,
        changes=changes, candidate_e2fsck=check, hardware_boot_confirmed=False,
    )


def _walk_ext4_tree(fs, root_path):
    """Yield canonical paths under root_path (inclusive) in breadth-first order."""
    queue = [ext4.checked_path(root_path)]
    seen = set()
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        meta = fs.stat(current)
        yield current, meta
        if meta['type'] != 'directory':
            continue
        listing = fs.command('ls -p ' + current).decode(errors='replace')
        children = []
        for line in listing.splitlines():
            parts = line.split('/')
            if len(parts) < 6:
                continue
            name = parts[5]
            if name in ('', '.', '..'):
                continue
            child = ('/' if current == '/' else current + '/') + name
            children.append(child)
        for child in sorted(children):
            queue.append(child)


def _decode_selinux_label(meta):
    raw = bytes.fromhex(meta['xattrs'].get('security.selinux', ''))
    return raw.rstrip(b'\0').decode('ascii') if raw else ''


def repair_odm_metadata(image, source_sha256):
    """Repair mislabeled /odm/etc entries (vendor_file -> vendor_configs_file) on odm.img."""
    image = Path(image)
    if image.is_symlink() or not image.is_file() or ext4.sha_file(image) != source_sha256:
        raise ValueError('ODM image missing or SHA-256 differs before metadata repair')
    fixed = image.with_name('odm-metadata-hardened.img')
    target_hex = (ODM_CONFIGS_LABEL.encode('ascii') + b'\0').hex()
    changes = []
    with tempfile.TemporaryDirectory(prefix='r8q-odm-meta-') as tmp:
        work = Path(tmp)
        shutil.copyfile(image, fixed)
        try:
            fs = ext4.Ext4(fixed, work)
            for path, meta in _walk_ext4_tree(fs, '/etc'):
                if meta['type'] not in ('directory', 'regular'):
                    continue
                current_label = _decode_selinux_label(meta)
                if current_label in (ODM_CONFIGS_LABEL, 'u:object_r:sepolicy_file:s0'):
                    continue
                expected = copy.deepcopy(meta)
                expected['xattrs']['security.selinux'] = target_hex
                fs.restore(path, expected)
                if not ext4.metadata_equal(expected, fs.stat(path)):
                    raise ValueError('Failed to repair SELinux label on odm:' + path)
                changes.append(dict(
                    path=path, kind='selinux_label',
                    before=current_label, after=ODM_CONFIGS_LABEL,
                ))
            for required in ODM_REQUIRED_VINTF_PATHS:
                verify_meta = fs.stat(required)
                if _decode_selinux_label(verify_meta) != ODM_CONFIGS_LABEL:
                    raise ValueError('Required ODM VINTF path does not have vendor_configs_file: ' + required)
            check = ext4.fsck(fixed)
            after_sha = ext4.sha_file(fixed)
            with fixed.open('rb') as stream:
                os.fsync(stream.fileno())
            os.replace(fixed, image)
        finally:
            if fixed.exists():
                fixed.unlink()
    return dict(
        status='ODM_METADATA_HARDENED_NOT_BOOT_TESTED',
        before_sha256=source_sha256, after_sha256=after_sha,
        changes=changes, candidate_e2fsck=check, hardware_boot_confirmed=False,
    )

