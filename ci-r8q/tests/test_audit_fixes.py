"""Unit tests for Vendor/ODM/Product/Boot audit fixes, VNDK-30 Keymaster reorder, and G780G/G781B IPA preflight."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from p1_single_template import template
from p1r5_installer import IMMUTABLE_IPA_SEGMENTS, SYNC_IPA_FILES
from vendor_security import audit_fixes, keymaster_tee

SHELL = os.environ.get('MKSH_BINARY', shutil.which('bash'))


class Tests(unittest.TestCase):
    def test_clean_vendor_manifest_strips_strongbox_and_ghost_hals(self):
        sample = (
            '<manifest version="1.0" type="device">\n'
            '    <hal format="hidl" override="true">\n'
            '        <name>android.hardware.contexthub</name>\n'
            '        <transport>hwbinder</transport>\n'
            '        <version>1.0</version>\n'
            '    </hal>\n'
            '    <hal format="hidl" override="true">\n'
            '        <name>android.hardware.keymaster</name>\n'
            '        <transport>hwbinder</transport>\n'
            '        <version>4.0</version>\n'
            '        <interface>\n'
            '            <name>IKeymasterDevice</name>\n'
            '            <instance>default</instance>\n'
            '            <instance>strongbox</instance>\n'
            '        </interface>\n'
            '        <fqname>@4.0::IKeymasterDevice/default</fqname>\n'
            '        <fqname>@4.0::IKeymasterDevice/strongbox</fqname>\n'
            '    </hal>\n'
            '    <hal format="hidl">\n'
            '        <name>vendor.qti.hardware.soter</name>\n'
            '        <transport>hwbinder</transport>\n'
            '    </hal>\n'
            '</manifest>\n'
        ).encode('utf-8')
        cleaned = audit_fixes.clean_vendor_manifest(sample).decode('utf-8')
        self.assertIn('<instance>default</instance>', cleaned)
        self.assertIn('@4.0::IKeymasterDevice/default', cleaned)
        self.assertNotIn('strongbox', cleaned)
        self.assertNotIn('contexthub', cleaned)
        self.assertNotIn('vendor.qti.hardware.soter', cleaned)

    def test_unify_fstab_fbe2_updates_ice_and_adds_erofs_and_system_ext(self):
        sample = (
            'product\t/product\text4\tro\twait,avb,logical,first_stage_mount\n'
            '/dev/block/platform/soc/1d84000.ufshc/by-name/prism     /prism                 ext4    ro,barrier=1,discard                                 nofail,avb,first_stage_mount\n'
            '/dev/block/platform/soc/1d84000.ufshc/by-name/optics    /optics                ext4    ro,barrier=1,discard                                 nofail,avb,first_stage_mount\n'
            '/dev/block/bootdevice/by-name/userdata\t/data\tf2fs\tnoatime,nosuid,nodev\tlatemount,wait,check,fileencryption=ice,quota,reservedsize=128M,checkpoint=fs\n'
            '/dev/block/bootdevice/by-name/keydata\t/keydata\text4\tnoatime,inlinecrypt\twait,check,fileencryption=ice,nofail\n'
        ).encode('utf-8')
        updated = audit_fixes.unify_fstab_fbe2(sample).decode('utf-8')
        self.assertIn('product\t/product\terofs\t', updated)
        self.assertIn('system_ext\t/system_ext\terofs\t', updated)
        self.assertIn('inlinecrypt', updated)
        self.assertIn('fileencryption=aes-256-xts:aes-256-cts:v2+inlinecrypt_optimized', updated)
        self.assertIn('keydirectory=/metadata/vold/metadata_encryption', updated)
        self.assertNotIn('fileencryption=ice', updated)
        self.assertNotIn('nofail,avb,first_stage_mount', updated)

    def test_ramplus_ueventd_brightness_and_bpf_transforms(self):
        ramplus = audit_fixes.fix_fstab_ramplus(b'/dev/block/zram0 none swap defaults zramsize=12147483648,auto_configure\n')
        self.assertIn(b'zramsize=2147483648', ramplus)

        ueventd = audit_fixes.fix_ueventd_rc(b'/sys/class/graphics/fb0 modes 0664 system graphics\n*/\n#next\n')
        self.assertNotIn(b'*/', ueventd)

        qcom = audit_fixes.strip_brightness_sync(
            b'# end\n\n service brightness_sync /vendor/bin/brightness_sync.sh\n   class late_start\n   user root\n   seclabel u:r:system_server:s0\n\n'
            b'service cnss-daemon /system/vendor/bin/cnss-daemon -n -l\n'
            b'    class late_start\n    user system\n    group system inet net_admin wifi\n    capabilities NET_ADMIN\n\n'
            b'service next /vendor/bin/next\n'
        )
        self.assertNotIn(b'brightness_sync.sh', qcom)
        self.assertIn(b'capabilities NET_ADMIN NET_BIND_SERVICE\n', qcom)
        self.assertIn(b'mkdir /data/vendor/log/wifi 0770 wifi system\n', qcom)
        self.assertIn(b'start vendor.secure_element_hal_service-gto\n', qcom)
        self.assertIn(b'service next /vendor/bin/next', qcom)
        self.assertNotIn('/bin/cnss-daemon', audit_fixes.VENDOR_CAPABILITIES)
        self.assertIn('/priv-app/MIUIFindDeviceCN/MIUIFindDeviceCN.apk', audit_fixes.PRODUCT_DELETE_PATHS)

        prop = audit_fixes.add_bpf_override(b'ro.product.model=r8q\n')
        self.assertIn(b'ro.bpf.kver_override=5.10.239\n', prop)
        self.assertEqual(audit_fixes.add_bpf_override(prop), prop)

    def test_encode_vfs_cap_v2_matches_linux_layout(self):
        cap_hex = audit_fixes.encode_vfs_cap_v2((audit_fixes.CAP_NET_BIND_SERVICE,))
        magic, perm_lo, inh_lo, perm_hi, inh_hi = struct.unpack('<5I', bytes.fromhex(cap_hex))
        self.assertEqual(magic, 0x02000001)
        self.assertEqual(perm_lo, 1 << 10)
        self.assertEqual((inh_lo, perm_hi, inh_hi), (0, 0, 0))

        cap_bt = audit_fixes.encode_vfs_cap_v2((audit_fixes.CAP_NET_ADMIN, audit_fixes.CAP_BLOCK_SUSPEND))
        _, perm_lo, _, perm_hi, _ = struct.unpack('<5I', bytes.fromhex(cap_bt))
        self.assertEqual(perm_lo, 1 << 12)
        self.assertEqual(perm_hi, 1 << (36 - 32))

    def test_reorder_needed_vndk30_swaps_dt_needed_without_changing_size(self):
        # Construct minimal valid AArch64 ELF64 with .dynstr and .dynamic
        strtab = b'\x00libkeymaster4.so\x00libskeymaster4device.so\x00libc.so\x00'
        off_km4 = strtab.index(b'libkeymaster4.so')
        off_skm = strtab.index(b'libskeymaster4device.so')
        off_c = strtab.index(b'libc.so')
        dyn = (
            struct.pack('<QQ', 1, off_km4)
            + struct.pack('<QQ', 1, off_skm)
            + struct.pack('<QQ', 1, off_c)
            + struct.pack('<QQ', 0, 0)
        )
        ehdr_size = 64
        str_off = ehdr_size
        dyn_off = str_off + len(strtab)
        sh_off = dyn_off + len(dyn)
        ehdr = bytearray(64)
        ehdr[0:6] = b'\x7fELF\x02\x01'
        struct.pack_into('<H', ehdr, 18, 183)  # EM_AARCH64
        struct.pack_into('<Q', ehdr, 40, sh_off)
        struct.pack_into('<HH', ehdr, 58, 64, 3)  # shentsize=64, shnum=3
        sh_null = bytes(64)
        sh_str = struct.pack('<IIQQQQIIQQ', 0, 3, 0, 0, str_off, len(strtab), 0, 0, 1, 0)
        sh_dyn = struct.pack('<IIQQQQIIQQ', 0, 6, 0, 0, dyn_off, len(dyn), 1, 0, 8, 16)
        raw = bytes(ehdr) + strtab + dyn + sh_null + sh_str + sh_dyn

        patched = keymaster_tee.reorder_needed_vndk30(raw)
        self.assertEqual(len(patched), len(raw))
        t0, v0 = struct.unpack_from('<QQ', patched, dyn_off)
        t1, v1 = struct.unpack_from('<QQ', patched, dyn_off + 16)
        self.assertEqual((t0, v0, t1, v1), (1, off_skm, 1, off_km4))
        # Idempotent if already ordered
        self.assertEqual(keymaster_tee.reorder_needed_vndk30(patched), patched)

    def test_p1r5_preflight_accepts_any_authentic_r8q_apnhlos_and_stages_sync(self):
        with tempfile.TemporaryDirectory(prefix='r8q-hxl1-preflight-') as tmp:
            r = Path(tmp)
            (r / 'bin').mkdir()
            (r / 'work').mkdir()
            (r / 'stock').mkdir()
            (r / 'device').write_bytes(b'fixture')
            (r / 'mounts').write_text('')
            immut_map = dict(IMMUTABLE_IPA_SEGMENTS)
            for name in immut_map:
                (r / 'stock' / name).write_bytes(b'X' * 4096)
            for name, min_bytes in SYNC_IPA_FILES:
                (r / 'stock' / name).write_bytes(b'S' * min_bytes)
            source = template(build_label='P1r5')
            begin = source.index('STOCK_MOUNTED=0\n')
            end = source.index('ui_print "P1r5: Samsung firmware profile matches;', begin)
            end = source.index('\n', end) + 1
            guard = source[begin:end]
            guard = guard.replace('/dev/block/bootdevice/by-name/apnhlos', str(r / 'device'))
            guard = guard.replace('/proc/mounts', str(r / 'mounts')).replace('[ -b "$APNHLOS_REAL" ]', '[ -f "$APNHLOS_REAL" ]')
            header = (
                f'set -eu\nset -o pipefail\nWORK={r / "work"}\nZIPREAD={r / "bin/helper"}\n'
                'ui_print() { printf \'%s\\n\' "$*"; }\n'
                'abort() { ui_print "ERROR: $*"; exit 1; }\n'
            )
            (r / 'script').write_text(header + guard)
            (r / 'bin/mount').write_text(
                f'#!/usr/bin/env python3\nimport shutil, sys\nfrom pathlib import Path\n'
                f'r = Path({str(r)!r})\ntarget = Path(sys.argv[-1])\n'
                f'shutil.copytree(r / "stock", target / "image")\n'
                f'(r / "mounts").write_text(sys.argv[-2] + " " + str(target) + " vfat ro,relatime 0 0\\n")\n'
            )
            (r / 'bin/umount').write_text(
                f'#!/usr/bin/env python3\nimport shutil, sys\nfrom pathlib import Path\n'
                f'r = Path({str(r)!r})\ntarget = Path(sys.argv[1])\n'
                f'if (target / "image").exists(): shutil.rmtree(target / "image")\n'
                f'(r / "mounts").write_text("")\n'
            )
            (r / 'bin/sha256sum').write_text(
                f'#!/usr/bin/env python3\nimport hashlib, sys\nfrom pathlib import Path\n'
                f'm = {immut_map!r}\np = Path(sys.argv[1])\n'
                f'h = m.get(p.name, hashlib.sha256(p.read_bytes()).hexdigest())\n'
                f'print(h, str(p))\n'
            )
            (r / 'bin/helper').write_text('#!/bin/sh\nprintf "R8Q_BLOCK_IO_DIRECT_V1\\n"\n')
            for tool in ('mount', 'umount', 'sha256sum', 'helper'):
                (r / 'bin' / tool).chmod(0o755)
            res = subprocess.run(
                [SHELL, str(r / 'script')],
                env=dict(os.environ, PATH=str(r / 'bin') + os.pathsep + os.environ['PATH']),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn('device APNHLOS IPA will sync into Vendor', res.stdout)
            self.assertFalse((r / 'work').exists())

    def test_patch_vendor_sepolicy_cil_adds_firmware_file_dir_and_gatekeeper_rules(self):
        lines = ['(type firmware_file)', '(type vendor_wcnss_service)'] + [f'(type {d})' for d in audit_fixes.FIRMWARE_FILE_DIR_DOMAINS]
        lines.append('(allow hal_keymaster_default firmware_file (file (ioctl read getattr lock map open watch watch_reads)))')
        raw = ('\n'.join(lines) + '\n').encode('utf-8')
        patched = audit_fixes.patch_vendor_sepolicy_cil(raw)
        text = patched.decode('utf-8')
        self.assertIn(
            '(allow hal_keymaster_default firmware_file (dir (ioctl read getattr lock open watch watch_reads search)))',
            text,
        )
        self.assertIn(
            '(allow hal_gatekeeper_default firmware_file (dir (ioctl read getattr lock open watch watch_reads search)))',
            text,
        )
        self.assertIn(
            '(allow hal_gatekeeper_default firmware_file (file (ioctl read getattr lock map open watch watch_reads)))',
            text,
        )
        self.assertIn(
            '(allow vendor_hal_gatekeeper_qti firmware_file (file (ioctl read getattr lock map open watch watch_reads)))',
            text,
        )
        self.assertIn(
            '(allow surfaceflinger_30_0 ion_device_30_0 (chr_file (ioctl read getattr lock map open watch watch_reads)))',
            text,
        )
        self.assertIn(
            '(allow hal_keymaster_default ion_device_30_0 (chr_file (ioctl read write getattr lock append map open watch watch_reads)))',
            text,
        )
        self.assertIn(
            '(allow vendor_wcnss_service self (capability (net_bind_service)))',
            text,
        )
        # Idempotent on second call
        self.assertEqual(audit_fixes.patch_vendor_sepolicy_cil(patched), patched)

    def test_patch_vendor_file_contexts_restores_dev_ion_and_sphal_libion(self):
        raw = b'/dev/ionfd2phys u:object_r:ion_device:s0\n'
        patched = audit_fixes.patch_vendor_file_contexts(raw)
        text = patched.decode('utf-8')
        self.assertIn('/dev/ion\tu:object_r:ion_device:s0\n', text)
        self.assertIn(r'/vendor/lib(64)?/libion\.so' + '\tu:object_r:same_process_hal_file:s0\n', text)
        self.assertEqual(audit_fixes.patch_vendor_file_contexts(patched), patched)

    def test_repair_odm_metadata_fixes_vintf_and_etc_selinux_labels(self):
        mke2fs = shutil.which('mke2fs') or shutil.which('mkfs.ext4')
        debugfs = shutil.which('debugfs')
        if not mke2fs or not debugfs:
            self.skipTest('mke2fs/debugfs unavailable')
        with tempfile.TemporaryDirectory(prefix='r8q-odm-label-test-') as tmp:
            root = Path(tmp)
            src = root / 'tree'
            (src / 'etc/vintf/manifest').mkdir(parents=True)
            (src / 'etc/init').mkdir(parents=True)
            (src / 'etc/vintf/manifest.xml').write_text(audit_fixes.CLEAN_ODM_MANIFEST)
            (src / 'etc/build.prop').write_text(audit_fixes.CLEAN_ODM_BUILD_PROP)
            img = root / 'odm.img'
            with img.open('wb') as f:
                f.truncate(2 * 1024 * 1024)
            subprocess.run([mke2fs, '-q', '-t', 'ext4', '-d', str(src), str(img)], check=True)
            vendor_file_hex = (b'u:object_r:vendor_file:s0\0').hex()
            configs_file_hex = (b'u:object_r:vendor_configs_file:s0\0').hex()
            vf_blob = root / 'vf.bin'
            cf_blob = root / 'cf.bin'
            vf_blob.write_bytes(bytes.fromhex(vendor_file_hex))
            cf_blob.write_bytes(bytes.fromhex(configs_file_hex))
            for p, blob in (
                ('/etc', cf_blob),
                ('/etc/vintf', cf_blob),
                ('/etc/build.prop', cf_blob),
                ('/etc/vintf/manifest', vf_blob),
                ('/etc/vintf/manifest.xml', vf_blob),
                ('/etc/init', vf_blob),
            ):
                subprocess.run([debugfs, '-w', '-R', f'ea_set -f {blob} {p} security.selinux', str(img)], check=True, capture_output=True)
            before_sha = hashlib.sha256(img.read_bytes()).hexdigest()
            result = audit_fixes.repair_odm_metadata(img, before_sha)
            self.assertEqual(result['status'], 'ODM_METADATA_HARDENED_NOT_BOOT_TESTED')
            repaired = {c['path']: c for c in result['changes']}
            self.assertIn('/etc/vintf/manifest', repaired)
            self.assertIn('/etc/vintf/manifest.xml', repaired)
            self.assertIn('/etc/init', repaired)
            self.assertNotIn('/etc/build.prop', repaired)
            self.assertEqual(repaired['/etc/vintf/manifest.xml']['after'], audit_fixes.ODM_CONFIGS_LABEL)
            # Second pass is a no-op
            second = audit_fixes.repair_odm_metadata(img, result['after_sha256'])
            self.assertEqual(second['changes'], [])

    def test_adreno_v0762_vulkan_stack_and_props(self):
        self.assertEqual(len(keymaster_tee.ADRENO_GPU_FILES), 20)
        self.assertEqual(keymaster_tee.ADRENO_GPU_FILES[0][0], '/lib64/libllvm-glnext.so')
        self.assertEqual(keymaster_tee.ADRENO_GPU_FILES[1][0], '/lib/libllvm-glnext.so')
        self.assertEqual(len(keymaster_tee.ADRENO_GPU_ADD_FILES), 4)
        self.assertEqual(len(keymaster_tee.ADRENO_OPENCL_C2D_FILES), 8)
        self.assertIn('/lib64/libCB.so', [p for p, _, _ in keymaster_tee.ADRENO_OPENCL_C2D_FILES])
        self.assertIn('/lib64/libllvm-qgl.so', [p for p, _, _, _ in keymaster_tee.ADRENO_GPU_ADD_FILES])
        self.assertIn('/lib64/libdmabufheap.so', [p for p, _, _, _ in keymaster_tee.ADRENO_GPU_ADD_FILES])
        self.assertIn('appdomain', audit_fixes.ION_DEVICE_R_DOMAINS)

        vprop = audit_fixes.patch_vendor_build_prop(b'ro.hwui.use_vulkan=false\n').decode('utf-8')
        self.assertIn('ro.hwui.use_vulkan=true\n', vprop)
        self.assertIn('debug.hwui.renderer=skiavk\n', vprop)
        self.assertIn('debug.renderengine.backend=skiavkthreaded\n', vprop)

        pprop = audit_fixes.add_bpf_override(b'ro.product.model=r8q\n').decode('utf-8')
        self.assertNotIn('debug.flutter.renderer', pprop)
        self.assertIn('ro.adb.secure=0\n', pprop)
        self.assertIn('persist.sys.usb.config=mtp,adb\n', pprop)

        fc = audit_fixes.patch_vendor_file_contexts(b'/dev/ionfd2phys u:object_r:ion_device:s0\n').decode('utf-8')
        self.assertIn(r'/vendor/lib(64)?/libllvm-qgl\.so' + '\tu:object_r:same_process_hal_file:s0\n', fc)
        self.assertIn(r'/vendor/lib(64)?/libdmabufheap\.so' + '\tu:object_r:same_process_hal_file:s0\n', fc)

    def test_patch_vendor_seccomp_policy_and_discovery(self):
        raw = b'futex: 1\nmmap: 1\nmremap: arg3 == 3 || arg3 == 1\n'
        patched = audit_fixes.patch_vendor_seccomp_policy(raw, companion_bytes=b'getrandom: 1\n')
        text = patched.decode('utf-8')
        self.assertIn('mremap: 1\n', text)
        self.assertNotIn('arg3 == 3', text)
        self.assertIn('madvise: 1\n', text)
        self.assertNotIn('getrandom: 1\n', text)
        self.assertEqual(audit_fixes.patch_vendor_seccomp_policy(patched, companion_bytes=b'getrandom: 1\n'), patched)

        mke2fs = shutil.which('mke2fs') or shutil.which('mkfs.ext4')
        debugfs = shutil.which('debugfs')
        if not mke2fs or not debugfs:
            self.skipTest('mke2fs/debugfs unavailable')
        with tempfile.TemporaryDirectory(prefix='r8q-seccomp-test-') as tmp:
            root = Path(tmp)
            sec = root / 'tree/etc/seccomp_policy'
            sec.mkdir(parents=True)
            (sec / 'samsung.software.media.c2-base-policy').write_text('futex: 1\n')
            (sec / 'samsung.software.media.c2-ext-policy').write_text('getrandom: 1\n')
            (sec / 'mediacodec.policy').write_text('futex: 1\n')
            (sec / 'mediaextractor_sec.policy').write_text('futex: 1\n')
            img = root / 'vendor.img'
            with img.open('wb') as f:
                f.truncate(2 * 1024 * 1024)
            subprocess.run([mke2fs, '-q', '-t', 'ext4', '-d', str(root / 'tree'), str(img)], check=True)
            found = audit_fixes.list_vendor_seccomp_policies(img)
            self.assertEqual(
                found,
                [
                    '/etc/seccomp_policy/mediacodec.policy',
                    '/etc/seccomp_policy/samsung.software.media.c2-base-policy',
                    '/etc/seccomp_policy/samsung.software.media.c2-ext-policy',
                ],
            )
        self.assertTrue(audit_fixes.RECENTS_OVERLAY_SRC.is_file())
        self.assertEqual(audit_fixes.sha(audit_fixes.RECENTS_OVERLAY_SRC.read_bytes()), audit_fixes.RECENTS_OVERLAY_SHA256)
        self.assertTrue(audit_fixes.FOD_OVERLAY_SRC.is_file())
        self.assertEqual(audit_fixes.sha(audit_fixes.FOD_OVERLAY_SRC.read_bytes()), audit_fixes.FOD_OVERLAY_SHA256)

    def test_patch_device_features_and_120hz_tuning(self):
        import xml.etree.ElementTree as ET
        umi_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<features>\n'
            '    <integer-array name="fpsList">\n'
            '        <item>90</item>\n'
            '        <item>60</item>\n'
            '    </integer-array>\n'
            '    <integer name="defaultFps">90</integer>\n'
            '</features>\n'
        ).encode('utf-8')
        patched = audit_fixes.patch_device_features_xml(umi_xml).decode('utf-8')
        root = ET.fromstring(patched)
        self.assertEqual([e.text for e in root.findall('./integer-array[@name="fpsList"]/item')], ['120', '60'])
        self.assertEqual(root.find('./integer[@name="defaultFps"]').text, '120')
        self.assertEqual(root.find('./bool[@name="support_smart_fps"]').text, 'true')
        self.assertEqual(root.find('./integer[@name="smart_fps_value"]').text, '120')
        # Idempotent on pudding-style XML that already has support_smart_fps
        pudding_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<features>\n'
            '    <bool name="support_smart_fps">false</bool>\n'
            '    <integer name="smart_fps_value">90</integer>\n'
            '    <integer-array name="fpsList">\n'
            '        <item>120</item>\n'
            '        <item>60</item>\n'
            '    </integer-array>\n'
            '    <integer name="defaultFps">60</integer>\n'
            '    <bool name="support_tee_face_unlock">true</bool>\n'
            '</features>\n'
        ).encode('utf-8')
        patched_p = audit_fixes.patch_device_features_xml(pudding_xml).decode('utf-8')
        root_p = ET.fromstring(patched_p)
        self.assertEqual(root_p.find('./integer[@name="defaultFps"]').text, '120')
        self.assertEqual(root_p.find('./bool[@name="support_smart_fps"]').text, 'true')
        self.assertEqual(root_p.find('./integer[@name="smart_fps_value"]').text, '120')
        self.assertEqual(root_p.find('./bool[@name="support_tee_face_unlock"]').text, 'false')
        # SurfaceFlinger 120 Hz tuning in vendor/build.prop
        vprop = audit_fixes.patch_vendor_build_prop(
            b'debug.sf.high_fps_early_phase_offset_ns=100000\n'
            b'ro.surface_flinger.use_content_detection_for_refresh_rate=false\n'
        ).decode('utf-8')
        self.assertIn('debug.sf.high_fps_early_phase_offset_ns=-4000000\n', vprop)
        self.assertIn('debug.sf.high_fps_late_sf_phase_offset_ns=-4000000\n', vprop)
        self.assertIn('ro.surface_flinger.use_content_detection_for_refresh_rate=true\n', vprop)
        self.assertIn('persist.bluetooth.a2dp_offload.disabled=true\n', vprop)

    def test_bluetooth_audio_policy_and_manifest(self):
        import xml.etree.ElementTree as ET
        policy = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<audioPolicyConfiguration version="1.0" xmlns:xi="http://www.w3.org/2001/XInclude">\n'
            '    <modules>\n'
            '        <xi:include href="r_submix_audio_policy_configuration.xml"/>\n'
            '    </modules>\n'
            '</audioPolicyConfiguration>\n'
        ).encode('utf-8')
        patched_policy = audit_fixes.patch_audio_policy_configuration(policy).decode('utf-8')
        self.assertIn('<xi:include href="bluetooth_audio_policy_configuration.xml"/>', patched_policy)
        ET.fromstring(patched_policy)
        # Idempotent
        self.assertEqual(audit_fixes.patch_audio_policy_configuration(patched_policy.encode('utf-8')), patched_policy.encode('utf-8'))

        manifest = (
            '<manifest version="1.0" type="device">\n'
            '    <hal format="hidl">\n'
            '        <name>android.hardware.keymaster</name>\n'
            '        <instance>default</instance>\n'
            '        <instance>strongbox</instance>\n'
            '    </hal>\n'
            '</manifest>\n'
        ).encode('utf-8')
        patched_manifest = audit_fixes.clean_vendor_manifest(manifest, bt_audio_version='2.1').decode('utf-8')
        self.assertIn('<name>android.hardware.bluetooth.audio</name>', patched_manifest)
        self.assertIn('<version>2.1</version>', patched_manifest)
        ET.fromstring(patched_manifest)

    def test_fingerprint_aidl_elf_strtab_rename_and_props(self):
        # Build minimal ELF64 LE with .dynstr and .dynamic containing DT_NEEDED + DT_SONAME
        strtab = b'\x00libc++.so\x00libbase.so\x00liblog.so\x00'
        off_cpp = strtab.index(b'libc++.so')
        off_base = strtab.index(b'libbase.so')
        off_log = strtab.index(b'liblog.so')
        dyn = (
            struct.pack('<QQ', 14, off_base) +  # DT_SONAME = libbase.so
            struct.pack('<QQ', 1, off_cpp) +    # DT_NEEDED = libc++.so
            struct.pack('<QQ', 1, off_log) +    # DT_NEEDED = liblog.so
            struct.pack('<QQ', 0, 0)
        )
        ehdr = bytearray(64)
        ehdr[0:6] = b'\x7fELF\x02\x01'
        ehdr[18:20] = b'\xb7\x00'
        str_off = 64
        dyn_off = str_off + len(strtab)
        sh_off = dyn_off + len(dyn)
        struct.pack_into('<Q', ehdr, 40, sh_off)
        struct.pack_into('<HH', ehdr, 58, 64, 3)
        sh_null = bytes(64)
        sh_str = struct.pack('<IIQQQQIIQQ', 0, 3, 0, 0, str_off, len(strtab), 0, 0, 1, 0)
        sh_dyn = struct.pack('<IIQQQQIIQQ', 0, 6, 0, 0, dyn_off, len(dyn), 1, 0, 8, 16)
        raw = bytes(ehdr) + strtab + dyn + sh_null + sh_str + sh_dyn
        patched = keymaster_tee.patch_elf_dt_strtab(raw, keymaster_tee.FP_AIDL_STRTAB_RENAMES)
        self.assertEqual(len(patched), len(raw))
        self.assertIn(b'libf++.so\x00', patched)
        self.assertIn(b'libfbas.so\x00', patched)
        self.assertIn(b'liblog.so\x00', patched)
        self.assertNotIn(b'libc++.so\x00', patched)
        self.assertNotIn(b'libbase.so\x00', patched)

        vprop = audit_fixes.patch_vendor_build_prop(b'ro.vendor.test=1\n').decode('utf-8')
        self.assertIn('ro.vendor.fingerprint.type=udfps_optical\n', vprop)
        self.assertIn('ro.vendor.fingerprint.sensor_location=540|2144|100\n', vprop)
        self.assertIn('ro.hardware.fp.fod=true\n', vprop)
        fc = audit_fixes.patch_vendor_file_contexts(b'/dev/ion\tu:object_r:ion_device:s0\n').decode('utf-8')
        self.assertIn(r'/vendor/bin/hw/android\.hardware\.biometrics\.fingerprint-service\.samsung', fc)
        self.assertIn('u:object_r:hal_fingerprint_default_exec:s0', fc)
        pc = audit_fixes.patch_vendor_property_contexts(b'persist.vendor.sys.\tu:object_r:vendor_system_prop:s0\n').decode('utf-8')
        self.assertIn('persist.vendor.sys.fp.\tu:object_r:vendor_public_vendor_default_prop:s0\n', pc)
        self.assertIn('ro.hardware.fp.\tu:object_r:vendor_public_vendor_default_prop:s0\n', pc)

        init_rc = audit_fixes.strip_brightness_sync(
            b'\nservice brightness_sync /vendor/bin/brightness_sync.sh\n    class main\n'
        ).decode('utf-8')
        self.assertIn('mkdir /data/vendor/biometrics/fp/User_0 0770 system system\n', init_rc)

        # Verify patch_elf_rodata_cstr replaces standalone C string in SHT_PROGBITS (.rodata)
        # while ignoring path suffixes like /vendor/lib64/libbauthserver.so
        rodata = b'/vendor/lib64/libbauthserver.so\x00libbauthserver.so\x00libsfp_sensor.so\x00'
        ehdr_ro = bytearray(64)
        ehdr_ro[0:6] = b'\x7fELF\x02\x01'
        ehdr_ro[18:20] = b'\xb7\x00'
        ro_off = 64
        sh_ro_off = ro_off + len(rodata)
        struct.pack_into('<Q', ehdr_ro, 40, sh_ro_off)
        struct.pack_into('<HH', ehdr_ro, 58, 64, 2)
        sh_ro = struct.pack('<IIQQQQIIQQ', 0, 1, 0x2, 0, ro_off, len(rodata), 0, 0, 1, 0)
        raw_ro = bytes(ehdr_ro) + rodata + bytes(64) + sh_ro
        patched_ro = keymaster_tee.patch_elf_rodata_cstr(raw_ro, 'libbauthserver.so', 'libfbas.so')
        self.assertEqual(len(patched_ro), len(raw_ro))
        self.assertIn(b'/vendor/lib64/libbauthserver.so\x00libfbas.so\x00\x00\x00\x00\x00\x00\x00\x00libsfp_sensor.so\x00', patched_ro)


if __name__ == '__main__':
    unittest.main()
