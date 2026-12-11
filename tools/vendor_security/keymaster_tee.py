"""Stage the official r8q Samsung Keymaster & Gatekeeper backends with legacy crypto.

Preserves the donor VNDK-30 Keymaster service binary (reordering only its
DT_NEEDED entries so libskeymaster4device.so loads before libkeymaster4.so)
to avoid introducing C++14 sized-delete (_ZdlPvm) symbols absent from the
VNDK-30 libc++.so namespace, and stages the shimmed gatekeeper.mdfpp.so
alongside libskeymaster4device.so, libkeymaster_helper.so and libcrypto-v33.so.
"""
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import zipfile

from reconstruct_r8q import reconstruct

OTA_SHA = 'd4773d97b03bdc8bbaf0ce47ffbe3f0367b5490c73267200fcd6d49bab83603a'
OTA_BYTES = 1372276173
VENDOR_SHA = None
BIN = '/bin/hw/android.hardware.keymaster@4.0-service'
BIN_ORIGINAL_SHA = '64f724c3b12f0e69fdd63f5c4559335fcdb446891122cfca56144a421ce41aea'
HELPER = '/lib64/libkeymaster_helper.so'
DEVICE = '/lib64/libskeymaster4device.so'
GATEKEEPER = '/lib64/hw/gatekeeper.mdfpp.so'
GATEKEEPER_ORIGINAL_SHA = 'b1ce07db8ddb55ffc9014b46e8c36c8bc6154d14b813eba94a7e34e02e989997'
CRYPTO = '/lib64/libcrypto-v33.so'
LIBION64 = '/lib64/libion.so'
LIBION32 = '/lib/libion.so'
LIBION_ALLOWED_DEPS = frozenset({'liblog.so', 'libc++.so', 'libc.so', 'libm.so', 'libdl.so'})
LIBION_REQUIRED_EXPORTS = frozenset({'ion_open', 'ion_close', 'ion_alloc_fd'})
# path, original vendor SHA (None for a new file), official payload SHA (None = verified via OTA+ABI)
FILES = (
    (DEVICE, '88a56de610b1d663293329b1adff087fd22f272fa67a152f8e7fd5b50b2e32f9',
     '17c0e86f03028dc32c73986674d5c4dfd5b0365c8604e0b849af7b1efb1a44ff'),
    (HELPER, '79cf5c1d0fc80d94e9bf52e3583ef56e8b13218d5643657a0a100094c59f9fd6',
     'a37e1d1ba4094e4c2d16948a328750f37b85d3480bf0a88ca209a638e2826ffc'),
    (GATEKEEPER, GATEKEEPER_ORIGINAL_SHA, None),
    (CRYPTO, None, '1e61f1c75fdd40b3054eb18d45500eb204f46ec684598c97df659d06f9c0d4d6'),
)
LIBION_FILES = (
    (LIBION64, b'\x7fELF\x02\x01', b'\xb7\x00', '/lib64/libgralloccore.so', '/system/lib64/libion.so'),
    (LIBION32, b'\x7fELF\x01\x01', b'\x28\x00', '/lib/libgralloccore.so', '/system/lib/libion.so'),
)
# Adreno 650 GPU/Vulkan driver stack: when hyperos_vendor (umi SM8250 VNDK-30) is
# provided, stages Qualcomm V@0762.10 (Vulkan 1.3, LHMOD-v1-GAME) which fixes
# HyperOS 4 com.miui.home Flutter Impeller Vulkan vkEndCommandBuffer crashes;
# otherwise falls back to LineageOS 24.0 V@0502.11.5.
ADRENO_GPU_FILES = (
    ('/lib64/libllvm-glnext.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib/libllvm-glnext.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib64/hw/vulkan.adreno.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/eglSubDriverAndroid.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/libEGL_adreno.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/libGLESv1_CM_adreno.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/libGLESv2_adreno.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/libq3dtools_adreno.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/egl/libq3dtools_esx.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/libadreno_utils.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/libgsl.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib/hw/vulkan.adreno.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/eglSubDriverAndroid.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/libEGL_adreno.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/libGLESv1_CM_adreno.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/libGLESv2_adreno.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/libq3dtools_adreno.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/egl/libq3dtools_esx.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/libadreno_utils.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/libgsl.so', b'\x7fELF\x01\x01', b'\x28\x00'),
)
# Additional VNDK-30 libraries required by Qualcomm V@0762.10 (libllvm-qgl.so is
# loaded by libllvm-glnext.so; libdmabufheap.so is needed by libgsl.so).
ADRENO_GPU_ADD_FILES = (
    ('/lib64/libllvm-qgl.so', b'\x7fELF\x02\x01', b'\xb7\x00', '/lib64/libllvm-glnext.so'),
    ('/lib/libllvm-qgl.so', b'\x7fELF\x01\x01', b'\x28\x00', '/lib/libllvm-glnext.so'),
    ('/lib64/libdmabufheap.so', b'\x7fELF\x02\x01', b'\xb7\x00', '/lib64/libllvm-glnext.so'),
    ('/lib/libdmabufheap.so', b'\x7fELF\x01\x01', b'\x28\x00', '/lib/libllvm-glnext.so'),
)
# OpenCL and C2D libraries directly linked against libgsl.so; must match V@0762.10
# libgsl.so ABI so camera.provider@4.0 (com.qti.node.gpu.so -> libOpenCL -> libCB)
# and snap_utility_64 do not SIGSEGV in cl_a6x_is_opencl_supported.
ADRENO_OPENCL_C2D_FILES = (
    ('/lib64/libCB.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/libOpenCL.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/libC2D2.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib64/libc2d30_bltlib.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib/libCB.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/libOpenCL.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/libC2D2.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib/libc2d30_bltlib.so', b'\x7fELF\x01\x01', b'\x28\x00'),
)
ADRENO_VULKAN_1_3_XML = '/etc/permissions/android.hardware.vulkan.version-1_3.xml'
ADRENO_VULKAN_1_1_XML = '/etc/permissions/android.hardware.vulkan.version-1_1.xml'
DMABUFHEAP_REQUIRED_EXPORTS = frozenset({'CreateDmabufHeapBufferAllocator', 'DmabufHeapAlloc'})

# AOSP Bluetooth Audio HIDL HAL from donor umi SM8250 VNDK-30 vendor.
# Stock Samsung r8q vendor only ships vendor.samsung.hardware.bluetooth.audio@2.1
# and omits AOSP android.hardware.bluetooth.audio, leaving Android 17
# com.android.bluetooth with "GetHalTransport: HAL Transport: UNKNOWN".
BT_AUDIO_SERVICE_PATH = '/bin/hw/android.hardware.audio.service'
BT_AUDIO_REPLACE_FILES = (
    ('/lib/hw/audio.bluetooth.default.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib64/hw/audio.bluetooth.default.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
    ('/lib/libbluetooth_audio_session.so', b'\x7fELF\x01\x01', b'\x28\x00'),
    ('/lib64/libbluetooth_audio_session.so', b'\x7fELF\x02\x01', b'\xb7\x00'),
)
BT_AUDIO_CANDIDATE_VERSIONS = ('2.1', '2.0')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reorder_needed_vndk30(data, first_lib='libskeymaster4device.so', second_lib='libkeymaster4.so'):
    """Swap two DT_NEEDED entries in an ELF64 LE binary so first_lib precedes second_lib."""
    if len(data) < 64 or data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\x00':
        raise ValueError('Expected AArch64 ELF64 binary')
    shoff = struct.unpack_from('<Q', data, 40)[0]
    shentsize, shnum = struct.unpack_from('<HH', data, 58)
    if shentsize < 64 or shoff + shentsize * shnum > len(data):
        raise ValueError('Invalid ELF section header table')
    dyn_hdr = None
    for i in range(shnum):
        hdr = struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize)
        if hdr[1] == 6:  # SHT_DYNAMIC
            dyn_hdr = hdr
            break
    if dyn_hdr is None:
        raise ValueError('Missing SHT_DYNAMIC section')
    _, _, _, _, dyn_off, dyn_size, str_idx, _, _, _ = dyn_hdr
    _, _, _, _, str_off, str_size, _, _, _, _ = struct.unpack_from('<IIQQQQIIQQ', data, shoff + str_idx * shentsize)
    strtab = data[str_off:str_off + str_size]
    pos_first = pos_second = None
    val_first = val_second = None
    for off in range(0, dyn_size, 16):
        d_tag, d_val = struct.unpack_from('<QQ', data, dyn_off + off)
        if d_tag != 1:  # DT_NEEDED
            continue
        end = strtab.index(b'\x00', d_val)
        name = strtab[d_val:end].decode('ascii')
        if name == first_lib:
            pos_first, val_first = dyn_off + off, d_val
        elif name == second_lib:
            pos_second, val_second = dyn_off + off, d_val
    if pos_first is None or pos_second is None:
        raise ValueError(f'Missing DT_NEEDED pair ({first_lib}, {second_lib})')
    if pos_first < pos_second:
        return data
    patched = bytearray(data)
    struct.pack_into('<Q', patched, pos_second + 8, val_first)
    struct.pack_into('<Q', patched, pos_first + 8, val_second)
    return bytes(patched)


FP_AIDL_STRTAB_RENAMES = {
    'libc++.so': 'libf++.so',
    'libbase.so': 'libfbas.so',
}
FP_AIDL_ELF_FILES = (
    ('/bin/hw/android.hardware.biometrics.fingerprint-service.samsung',
     '/bin/hw/android.hardware.biometrics.fingerprint-service.samsung',
     '/bin/hw/vendor.samsung.hardware.biometrics.fingerprint@3.0-service'),
    ('/lib64/android.hardware.biometrics.fingerprint-V4-ndk.so',
     '/lib64/android.hardware.biometrics.fingerprint-V4-ndk.so',
     '/lib64/libbauthserver.so'),
    ('/lib64/android.hardware.biometrics.common-V4-ndk.so',
     '/lib64/android.hardware.biometrics.common-V4-ndk.so',
     '/lib64/libbauthserver.so'),
    ('/lib64/android.hardware.biometrics.common.util.so',
     '/lib64/android.hardware.biometrics.common.util.so',
     '/lib64/libbauthserver.so'),
    ('/lib64/android.hardware.keymaster-V4-ndk.so',
     '/lib64/android.hardware.keymaster-V4-ndk.so',
     '/lib64/libbauthserver.so'),
    ('/lib64/libc++.so', '/lib64/libf++.so', '/lib64/libbauthserver.so'),
    ('/lib64/libbase.so', '/lib64/libfbas.so', '/lib64/libbauthserver.so'),
)
FP_AIDL_ALLOWED_SYSTEM_DEPS = frozenset({
    'libc.so', 'libm.so', 'libdl.so', 'liblog.so',
    'libbinder_ndk.so', 'libhardware.so',
})
FP_AIDL_CONFIG_FILES = (
    ('/etc/init/android.hardware.biometrics.fingerprint-service.samsung.rc',
     '/etc/init/vendor.samsung.hardware.biometrics.fingerprint@3.0-service.rc'),
    ('/etc/vintf/manifest/android.hardware.biometrics.fingerprint-service.samsung.xml',
     '/etc/vintf/manifest/manifest.xml'),
    ('/etc/permissions/android.hardware.fingerprint.xml',
     '/etc/permissions/android.hardware.bluetooth.xml'),
)


def patch_elf_dt_strtab(data, replacements):
    """Rename same-length DT_NEEDED / DT_SONAME entries in-place inside ELF64 LE .dynstr."""
    if len(data) < 64 or data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\x00':
        raise ValueError('Expected AArch64 ELF64 binary')
    for old_name, new_name in replacements.items():
        if len(old_name.encode('ascii')) != len(new_name.encode('ascii')):
            raise ValueError(f'DT_STRTAB rename length mismatch: {old_name!r} -> {new_name!r}')
    shoff = struct.unpack_from('<Q', data, 40)[0]
    shentsize, shnum = struct.unpack_from('<HH', data, 58)
    if shentsize < 64 or shoff + shentsize * shnum > len(data):
        raise ValueError('Invalid ELF section header table')
    dyn_hdr = None
    for i in range(shnum):
        hdr = struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize)
        if hdr[1] == 6:  # SHT_DYNAMIC
            dyn_hdr = hdr
            break
    if dyn_hdr is None:
        raise ValueError('Missing SHT_DYNAMIC section')
    _, _, _, _, dyn_off, dyn_size, str_idx, _, _, _ = dyn_hdr
    _, _, _, _, str_off, str_size, _, _, _, _ = struct.unpack_from('<IIQQQQIIQQ', data, shoff + str_idx * shentsize)
    patched = bytearray(data)
    for off in range(0, dyn_size, 16):
        d_tag, d_val = struct.unpack_from('<QQ', data, dyn_off + off)
        if d_tag not in (1, 14):  # DT_NEEDED, DT_SONAME
            continue
        if d_val >= str_size:
            continue
        end = data.index(b'\x00', str_off + d_val, str_off + str_size)
        name = data[str_off + d_val:end].decode('ascii')
        if name in replacements:
            new_bytes = replacements[name].encode('ascii')
            patched[str_off + d_val:end] = new_bytes
    return bytes(patched)


FP_BRIDGE_REQUIRED_EXPORTS = frozenset({
    'ss_fingerprint_open',
    'ss_fingerprint_close',
    'ss_set_notify_callback',
    'ss_fingerprint_pre_enroll',
    'ss_fingerprint_enroll',
    'ss_fingerprint_post_enroll',
    'ss_fingerprint_get_auth_id',
    'ss_fingerprint_cancel',
    'ss_fingerprint_enumerate',
    'ss_fingerprint_remove',
    'ss_fingerprint_set_active_group',
    'ss_fingerprint_authenticate',
    'ss_fingerprint_request',
    'BAuth_Enroll_Do',
    'BAuth_Enroll_Final',
})


def patch_elf_rodata_cstr(data, old_str, new_str):
    """Replace a standalone NUL-terminated C string in ELF64 allocatable non-exec SHT_PROGBITS (.rodata)."""
    if len(data) < 64 or data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\x00':
        raise ValueError('Expected AArch64 ELF64 binary')
    old_b = old_str.encode('ascii')
    new_b = new_str.encode('ascii')
    if not new_b or len(new_b) > len(old_b):
        raise ValueError(f'Invalid rodata replacement length: {old_str!r} -> {new_str!r}')
    shoff = struct.unpack_from('<Q', data, 40)[0]
    shentsize, shnum = struct.unpack_from('<HH', data, 58)
    if shentsize < 64 or shoff + shentsize * shnum > len(data):
        raise ValueError('Invalid ELF section header table')
    needle = old_b + b'\x00'
    hits = []
    for i in range(shnum):
        _, sh_type, sh_flags, _, sh_off, sh_size, _, _, _, _ = struct.unpack_from(
            '<IIQQQQIIQQ', data, shoff + i * shentsize
        )
        # SHT_PROGBITS (1), SHF_ALLOC (0x2), not SHF_EXECINSTR (0x4)
        if sh_type != 1 or not (sh_flags & 0x2) or (sh_flags & 0x4) or sh_size == 0:
            continue
        end_off = sh_off + sh_size
        pos = sh_off
        while True:
            idx = data.find(needle, pos, end_off)
            if idx < 0:
                break
            if idx == sh_off or data[idx - 1] == 0:
                hits.append(idx)
            pos = idx + 1
    if len(hits) != 1:
        raise ValueError(f'Expected exactly 1 standalone rodata literal {old_str!r}, found {len(hits)}')
    patched = bytearray(data)
    hit = hits[0]
    patched[hit:hit + len(needle)] = new_b + (b'\x00' * (len(needle) - len(new_b)))
    return bytes(patched)


def elf(path):
    dynamic = subprocess.check_output(['readelf', '-dW', str(path)], text=True)
    symbols = subprocess.check_output(['readelf', '--dyn-syms', '--wide', str(path)], text=True)
    linked = [line.split('[')[-1].split(']')[0] for line in dynamic.splitlines() if '(NEEDED)' in line]
    imports, exports = set(), set()
    for line in symbols.splitlines():
        words = line.split()
        if len(words) >= 8 and words[0].endswith(':'):
            name = words[7].split('@', 1)[0]
            if words[6] == 'UND' and words[4] == 'GLOBAL':
                imports.add(name)
            elif words[6] != 'UND' and words[4] in ('GLOBAL', 'WEAK'):
                exports.add(name)
    return linked, imports, exports


def stage(plans, archive, reader, erofs, hyperos_vendor=None):
    archive = Path(archive)
    hyperos_vendor = Path(hyperos_vendor) if hyperos_vendor is not None else None
    if archive.is_symlink() or archive.stat().st_size != OTA_BYTES:
        raise ValueError('Unexpected official r8q OTA size')
    with archive.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != OTA_SHA:
            raise ValueError('Official r8q OTA SHA-256 mismatch')
    plan_path = plans / 'vendor-plan.json'
    plan = json.loads(plan_path.read_text())
    local = {}
    recorded_files = []
    metadata_sources = {}
    system_libion_files = []
    with tempfile.TemporaryDirectory(prefix='r8q-keymaster-') as temp:
        work = Path(temp)
        with zipfile.ZipFile(archive) as source:
            vendor = reconstruct(source, 'vendor', work, prefix='')
        vendor_sha = vendor['sha256']
        if VENDOR_SHA and vendor_sha != VENDOR_SHA:
            raise ValueError('Reconstructed Lineage Vendor SHA-256 mismatch')

        if any(row['path'] == BIN for row in plan['operations']):
            raise ValueError('Vendor path already staged: ' + BIN)
        old_bin = reader('vendor', BIN)
        if sha(old_bin) != BIN_ORIGINAL_SHA:
            raise ValueError('Unexpected port baseline: ' + BIN)
        (work / ('old-' + Path(BIN).name)).write_bytes(old_bin)
        new_bin = reorder_needed_vndk30(old_bin)
        local[BIN] = new_bin
        (work / Path(BIN).name).write_bytes(new_bin)
        recorded_files.append((BIN, BIN_ORIGINAL_SHA, sha(new_bin)))

        for path, original, digest in FILES:
            if any(row['path'] == path for row in plan['operations']):
                raise ValueError('Vendor path already staged: ' + path)
            if original:
                old = reader('vendor', path)
                if sha(old) != original:
                    raise ValueError('Unexpected port baseline: ' + path)
                (work / ('old-' + Path(path).name)).write_bytes(old)
            data = subprocess.check_output([str(erofs), '--cat', '--path=' + path, str(work / 'vendor.img')],
                                           timeout=30)
            actual_sha = sha(data)
            if (digest is not None and actual_sha != digest) or data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\x00':
                raise ValueError('Official AArch64 payload identity differs: ' + path)
            local[path] = data
            (work / Path(path).name).write_bytes(data)
            recorded_files.append((path, original, actual_sha))
            if original is None:
                metadata_sources[path] = HELPER

        def inspect(path, prefix=''):
            return elf(work / (prefix + Path(path).name))

        new_deps, new_imports, _ = inspect(BIN)
        old_deps, old_imports, _ = inspect(BIN, 'old-')
        if set(new_deps) != set(old_deps) or new_deps.index(Path(DEVICE).name) >= new_deps.index('libkeymaster4.so'):
            raise ValueError('The reviewed Samsung service dependency order changed')
        if new_imports != old_imports or '_ZdlPvm' in new_imports:
            raise ValueError('VNDK-30 Keymaster service must not introduce new platform symbols')
        for path in (HELPER, DEVICE, GATEKEEPER):
            old_deps_lib, old_imports_lib, _ = inspect(path, 'old-')
            new_deps_lib, new_imports_lib, _ = inspect(path)
            if (new_deps_lib != [Path(CRYPTO).name if lib == 'libcrypto.so' else lib for lib in old_deps_lib]
                or not new_imports_lib <= old_imports_lib):
                raise ValueError('Unexpected Keymaster/Gatekeeper backend ABI change: ' + path)
        (work / 'libcrypto.so').write_bytes(reader('system', '/system/lib64/libcrypto.so'))
        if ('sk_delete' not in inspect(HELPER, 'old-')[1] or
            'sk_delete' in elf(work / 'libcrypto.so')[2] or
            'sk_delete' not in inspect(CRYPTO)[2]):
            raise ValueError('Expected legacy crypto mismatch was not reproduced')

        # Stage real legacy libion.so (kernel 4.19 /dev/ion) from the same verified LineageOS 24.0
        # Vendor image because Android 17 replaced system libion.so with a no-op stub returning -1.
        s_plan_path = plans / 'system-plan.json'
        s_plan = json.loads(s_plan_path.read_text()) if s_plan_path.is_file() else None
        for idx, (path, elf_ident, elf_machine, meta_src, sys_path) in enumerate(LIBION_FILES):
            if any(row['path'] == path for row in plan['operations']):
                raise ValueError('Vendor path already staged: ' + path)
            data = subprocess.check_output([str(erofs), '--cat', '--path=' + path, str(work / 'vendor.img')],
                                           timeout=30)
            if data[:6] != elf_ident or data[18:20] != elf_machine or b'/dev/ion' not in data:
                raise ValueError('Official legacy libion payload invalid or stubbed: ' + path)
            probe = work / f'libion-{idx}.so'
            probe.write_bytes(data)
            ion_deps, _, ion_exports = elf(probe)
            if ('liblog.so' not in ion_deps
                or not set(ion_deps) <= LIBION_ALLOWED_DEPS
                or not LIBION_REQUIRED_EXPORTS <= ion_exports):
                raise ValueError(
                    f'Unexpected legacy libion ABI/dependencies: {path} '
                    f'deps={ion_deps} missing={sorted(LIBION_REQUIRED_EXPORTS - ion_exports)}'
                )
            actual_sha = sha(data)
            local[path] = data
            metadata_sources[path] = meta_src
            recorded_files.append((path, None, actual_sha))
            # If the Android 17 system image ships a stub libion.so, replace it too so
            # both vendor/sphal and system namespaces get the real legacy implementation.
            if s_plan is not None:
                try:
                    old_sys = reader('system', sys_path)
                except (subprocess.CalledProcessError, ValueError, FileNotFoundError):
                    old_sys = None
                if old_sys is not None and b'/dev/ion' not in old_sys:
                    if any(row['path'] == sys_path for row in s_plan['operations']):
                        raise ValueError('System path already staged: ' + sys_path)
                    rel_sys = 'candidate/system' + sys_path
                    dest_sys = plans / rel_sys
                    dest_sys.parent.mkdir(parents=True, exist_ok=True)
                    dest_sys.write_bytes(data)
                    s_plan['operations'].append(dict(
                        op='replace', path=sys_path, old_sha256=sha(old_sys),
                        source=rel_sys, sha256=actual_sha,
                    ))
                    system_libion_files.append(dict(path=sys_path, old_sha256=sha(old_sys), sha256=actual_sha))
        if s_plan is not None and system_libion_files:
            s_plan_path.write_text(json.dumps(s_plan, indent=2) + '\n')

        # Stage Adreno 650 GPU/Vulkan stack: prefer verified umi SM8250 VNDK-30
        # Qualcomm V@0762.10 (Vulkan 1.3) when hyperos_vendor is provided; otherwise
        # fall back to LineageOS 24.0 V@0502.11.5.
        use_umi_gpu = hyperos_vendor is not None and hyperos_vendor.is_file()
        gpu_source = hyperos_vendor if use_umi_gpu else (work / 'vendor.img')
        adreno_gpu_version = 'V@0762.10' if use_umi_gpu else 'V@0502.11.5'
        gpu_replace_files = (ADRENO_GPU_FILES + ADRENO_OPENCL_C2D_FILES) if use_umi_gpu else ADRENO_GPU_FILES
        for idx, (path, elf_ident, elf_machine) in enumerate(gpu_replace_files):
            if any(row['path'] == path for row in plan['operations']):
                raise ValueError('Vendor path already staged: ' + path)
            old_gpu = reader('vendor', path)
            data = subprocess.check_output([str(erofs), '--cat', '--path=' + path, str(gpu_source)],
                                           timeout=30)
            if data[:6] != elf_ident or data[18:20] != elf_machine:
                raise ValueError('Adreno GPU payload ELF header mismatch: ' + path)
            new_probe = work / f'gpu-new-{idx}.so'
            new_probe.write_bytes(data)
            new_deps_gpu, new_imports_gpu, _ = elf(new_probe)
            if use_umi_gpu:
                if '_ZdlPvm' in new_imports_gpu or '_ZdaPvm' in new_imports_gpu:
                    raise ValueError('VNDK-30 Adreno GPU payload introduces non-VNDK30 delete symbol: ' + path)
                if path == '/lib64/egl/libGLESv2_adreno.so' and b'V@0762.10' not in data:
                    raise ValueError('Expected Qualcomm V@0762.10 identity in umi libGLESv2_adreno.so')
            else:
                old_probe = work / f'gpu-old-{idx}.so'
                old_probe.write_bytes(old_gpu)
                old_deps_gpu, _, _ = elf(old_probe)
                if set(new_deps_gpu) != set(old_deps_gpu):
                    raise ValueError(
                        f'Unexpected Adreno GPU DT_NEEDED change for {path}: '
                        f'old={sorted(old_deps_gpu)} new={sorted(new_deps_gpu)}'
                    )
            local[path] = data
            recorded_files.append((path, sha(old_gpu), sha(data)))

        if use_umi_gpu:
            for idx, (path, elf_ident, elf_machine, meta_src) in enumerate(ADRENO_GPU_ADD_FILES):
                if any(row['path'] == path for row in plan['operations']):
                    raise ValueError('Vendor path already staged: ' + path)
                data = subprocess.check_output([str(erofs), '--cat', '--path=' + path, str(gpu_source)],
                                               timeout=30)
                if data[:6] != elf_ident or data[18:20] != elf_machine:
                    raise ValueError('Adreno GPU add-on ELF header mismatch: ' + path)
                probe = work / f'gpu-add-{idx}.so'
                probe.write_bytes(data)
                _, add_imports, add_exports = elf(probe)
                if '_ZdlPvm' in add_imports or '_ZdaPvm' in add_imports:
                    raise ValueError('VNDK-30 GPU add-on introduces non-VNDK30 delete symbol: ' + path)
                if path.endswith('/libdmabufheap.so') and not DMABUFHEAP_REQUIRED_EXPORTS <= add_exports:
                    raise ValueError('libdmabufheap.so missing required allocator exports: ' + path)
                local[path] = data
                metadata_sources[path] = meta_src
                recorded_files.append((path, None, sha(data)))

            vk13_xml = subprocess.check_output(
                [str(erofs), '--cat', '--path=' + ADRENO_VULKAN_1_3_XML, str(gpu_source)],
                timeout=30,
            )
            if b'android.hardware.vulkan.version' not in vk13_xml or b'4206592' not in vk13_xml:
                raise ValueError('Unexpected Vulkan 1.3 permission XML in umi vendor')
            local[ADRENO_VULKAN_1_3_XML] = vk13_xml
            metadata_sources[ADRENO_VULKAN_1_3_XML] = ADRENO_VULKAN_1_1_XML
            recorded_files.append((ADRENO_VULKAN_1_3_XML, None, sha(vk13_xml)))

            # Stage AOSP Bluetooth Audio HIDL HAL (2.1 or 2.0) from donor umi VNDK-30 vendor.
            def _erofs_cat_optional(img, path):
                try:
                    out = subprocess.check_output(
                        [str(erofs), '--cat', '--path=' + path, str(img)],
                        stderr=subprocess.DEVNULL, timeout=30,
                    )
                except subprocess.CalledProcessError:
                    return None
                return out if out else None

            bt_audio_version = None
            for cand_ver in BT_AUDIO_CANDIDATE_VERSIONS:
                cand_32 = f'/lib/hw/android.hardware.bluetooth.audio@{cand_ver}-impl.so'
                impl32 = _erofs_cat_optional(gpu_source, cand_32)
                if impl32 is None:
                    continue
                if impl32[:6] != b'\x7fELF\x01\x01' or impl32[18:20] != b'\x28\x00':
                    raise ValueError(f'Unexpected ELF header for BT audio HAL: {cand_32} (len={len(impl32)})')
                probe = work / f'bt-audio-impl32-{cand_ver}.so'
                probe.write_bytes(impl32)
                _, bt_imports, _ = elf(probe)
                if '_ZdlPvm' in bt_imports or '_ZdaPvm' in bt_imports:
                    raise ValueError('VNDK-30 BT audio HAL introduces non-VNDK30 delete symbol: ' + cand_32)
                bt_audio_version = cand_ver
                local[cand_32] = impl32
                metadata_sources[cand_32] = '/lib/hw/audio.bluetooth.default.so'
                recorded_files.append((cand_32, None, sha(impl32)))
                cand_64 = f'/lib64/hw/android.hardware.bluetooth.audio@{cand_ver}-impl.so'
                impl64 = _erofs_cat_optional(gpu_source, cand_64)
                if impl64 is not None:
                    if impl64[:6] != b'\x7fELF\x02\x01' or impl64[18:20] != b'\xb7\x00':
                        raise ValueError('Unexpected ELF64 header for BT audio HAL: ' + cand_64)
                    probe64 = work / f'bt-audio-impl64-{cand_ver}.so'
                    probe64.write_bytes(impl64)
                    _, bt64_imports, _ = elf(probe64)
                    if '_ZdlPvm' in bt64_imports or '_ZdaPvm' in bt64_imports:
                        raise ValueError('VNDK-30 BT audio HAL introduces non-VNDK30 delete symbol: ' + cand_64)
                    local[cand_64] = impl64
                    metadata_sources[cand_64] = '/lib64/hw/audio.bluetooth.default.so'
                    recorded_files.append((cand_64, None, sha(impl64)))
                for iface_dir, ident, mach, meta_src in (
                    ('/lib', b'\x7fELF\x01\x01', b'\x28\x00', '/lib/libbluetooth_audio_session.so'),
                    ('/lib64', b'\x7fELF\x02\x01', b'\xb7\x00', '/lib64/libbluetooth_audio_session.so'),
                ):
                    iface_path = f'{iface_dir}/android.hardware.bluetooth.audio@{cand_ver}.so'
                    iface_bytes = _erofs_cat_optional(gpu_source, iface_path)
                    if iface_bytes is None:
                        continue
                    if iface_bytes[:6] != ident or iface_bytes[18:20] != mach:
                        raise ValueError('Unexpected ELF header for BT audio interface lib: ' + iface_path)
                    local[iface_path] = iface_bytes
                    metadata_sources[iface_path] = meta_src
                    recorded_files.append((iface_path, None, sha(iface_bytes)))
                break

            if bt_audio_version is None:
                raise ValueError('Donor umi vendor missing android.hardware.bluetooth.audio@2.{0,1}-impl.so')

            for idx, (path, elf_ident, elf_machine) in enumerate(BT_AUDIO_REPLACE_FILES):
                if any(row['path'] == path for row in plan['operations']):
                    raise ValueError('Vendor path already staged: ' + path)
                old_bt = reader('vendor', path)
                new_bt = _erofs_cat_optional(gpu_source, path)
                if new_bt is None:
                    continue
                if new_bt[:6] != elf_ident or new_bt[18:20] != elf_machine:
                    raise ValueError('Unexpected ELF header for BT audio lib: ' + path)
                bt_probe = work / f'bt-audio-rep-{idx}.so'
                bt_probe.write_bytes(new_bt)
                _, bt_rep_imports, _ = elf(bt_probe)
                if '_ZdlPvm' in bt_rep_imports or '_ZdaPvm' in bt_rep_imports:
                    raise ValueError('VNDK-30 BT audio lib introduces non-VNDK30 delete symbol: ' + path)
                local[path] = new_bt
                recorded_files.append((path, sha(old_bt), sha(new_bt)))

            old_audio_svc = reader('vendor', BT_AUDIO_SERVICE_PATH)
            if b'android.hardware.bluetooth.audio' not in old_audio_svc:
                new_audio_svc = subprocess.check_output(
                    [str(erofs), '--cat', '--path=' + BT_AUDIO_SERVICE_PATH, str(gpu_source)],
                    timeout=30,
                )
                if new_audio_svc[:6] != old_audio_svc[:6] or new_audio_svc[18:20] != old_audio_svc[18:20]:
                    raise ValueError('Donor android.hardware.audio.service ELF ABI mismatch')
                if b'android.hardware.bluetooth.audio' not in new_audio_svc:
                    raise ValueError('Donor android.hardware.audio.service does not reference AOSP bluetooth.audio')
                svc_probe = work / 'audio-service-new'
                svc_probe.write_bytes(new_audio_svc)
                _, svc_imports, _ = elf(svc_probe)
                if '_ZdlPvm' in svc_imports or '_ZdaPvm' in svc_imports:
                    raise ValueError('Donor android.hardware.audio.service introduces non-VNDK30 delete symbol')
                local[BT_AUDIO_SERVICE_PATH] = new_audio_svc
                recorded_files.append((BT_AUDIO_SERVICE_PATH, sha(old_audio_svc), sha(new_audio_svc)))
            (plans / 'bt-audio-version.txt').write_text(bt_audio_version + '\n')
        else:
            bt_audio_version = None

        # Stage LineageOS 24.0 Samsung AIDL fingerprint service (wraps Samsung's
        # libbauthserver.so for Goodix GW9558 UDFPS). Isolate its Android 16/17
        # libc++.so (_ZdlPvm) and libbase.so under same-length aliases libf++.so
        # and libfbas.so so VNDK-30 vendor HALs remain untouched.
        fp_elf_deps = {}
        for idx, (src_path, dst_path, meta_src) in enumerate(FP_AIDL_ELF_FILES):
            if any(row['path'] == dst_path for row in plan['operations']) or dst_path in local:
                raise ValueError('Vendor path already staged: ' + dst_path)
            raw_elf = subprocess.check_output(
                [str(erofs), '--cat', '--path=' + src_path, str(work / 'vendor.img')],
                timeout=30,
            )
            if not raw_elf or raw_elf[:6] != b'\x7fELF\x02\x01' or raw_elf[18:20] != b'\xb7\x00':
                raise ValueError('Unexpected LineageOS fingerprint ELF payload: ' + src_path)
            patched_elf = patch_elf_dt_strtab(raw_elf, FP_AIDL_STRTAB_RENAMES)
            probe = work / f'fp-aidl-{idx}.elf'
            probe.write_bytes(patched_elf)
            deps, _, exports = elf(probe)
            if 'libc++.so' in deps or 'libbase.so' in deps:
                raise ValueError(f'Unisolated VNDK-36 dep remaining in {dst_path}: {deps}')
            if dst_path == '/lib64/libf++.so' and '_ZdlPvm' not in exports:
                raise ValueError('libf++.so missing expected _ZdlPvm export')
            fp_elf_deps[dst_path] = deps
            local[dst_path] = patched_elf
            metadata_sources[dst_path] = meta_src
            recorded_files.append((dst_path, None, sha(patched_elf)))

        staged_fp_libs = {Path(p).name for p in fp_elf_deps if p.startswith('/lib64/')}
        allowed_fp_deps = FP_AIDL_ALLOWED_SYSTEM_DEPS | staged_fp_libs
        for dst_path, deps in fp_elf_deps.items():
            missing_deps = [d for d in deps if d not in allowed_fp_deps]
            if missing_deps:
                raise ValueError(f'Missing transitive DT_NEEDED for {dst_path}: {missing_deps}')

        fod_bridge_src = Path(__file__).resolve().parents[2] / 'build' / 'libfod_bridge.so'
        fod_bridge_staged = False
        if fod_bridge_src.is_file():
            bridge_bytes = fod_bridge_src.read_bytes()
            if bridge_bytes[:6] != b'\x7fELF\x02\x01' or bridge_bytes[18:20] != b'\xb7\x00':
                raise ValueError('Unexpected ELF64 header for libfod_bridge.so')
            _, _, bridge_exports = elf(fod_bridge_src)
            missing_bridge_exports = sorted(FP_BRIDGE_REQUIRED_EXPORTS - bridge_exports)
            if missing_bridge_exports:
                raise ValueError(f'libfod_bridge.so missing wrapper exports: {missing_bridge_exports}')
            # Move LineageOS real libbase.so from /lib64/libfbas.so -> /lib64/libfb00.so (updating SONAME),
            # place libfod_bridge.so (SONAME=libfbas.so, DT_NEEDED=libfb00.so) at /lib64/libfbas.so,
            # and redirect LegacyHAL::openHal dlopen("libbauthserver.so") -> dlopen("libfbas.so") so
            # session-gated ss_fingerprint_* wrappers intercept enroll/authenticate/cancel/notify cleanly.
            fp_svc_dst = '/bin/hw/android.hardware.biometrics.fingerprint-service.samsung'
            patched_fp_svc = patch_elf_rodata_cstr(local[fp_svc_dst], 'libbauthserver.so', 'libfbas.so')
            local[fp_svc_dst] = patched_fp_svc
            real_libbase = patch_elf_dt_strtab(local.pop('/lib64/libfbas.so'), {'libfbas.so': 'libfb00.so'})
            local['/lib64/libfb00.so'] = real_libbase
            metadata_sources['/lib64/libfb00.so'] = '/lib64/libbauthserver.so'
            local['/lib64/libfbas.so'] = bridge_bytes
            metadata_sources['/lib64/libfbas.so'] = '/lib64/libbauthserver.so'
            updated_records = []
            for p, o, s in recorded_files:
                if p == '/lib64/libfbas.so':
                    updated_records.append(('/lib64/libfb00.so', None, sha(real_libbase)))
                elif p == fp_svc_dst:
                    updated_records.append((fp_svc_dst, o, sha(patched_fp_svc)))
                else:
                    updated_records.append((p, o, s))
            recorded_files = updated_records
            recorded_files.append(('/lib64/libfbas.so', None, sha(bridge_bytes)))
            fod_bridge_staged = True

        for cfg_path, meta_src in FP_AIDL_CONFIG_FILES:
            if any(row['path'] == cfg_path for row in plan['operations']) or cfg_path in local:
                raise ValueError('Vendor path already staged: ' + cfg_path)
            cfg_bytes = subprocess.check_output(
                [str(erofs), '--cat', '--path=' + cfg_path, str(work / 'vendor.img')],
                timeout=30,
            )
            if not cfg_bytes:
                raise ValueError('Missing LineageOS fingerprint config: ' + cfg_path)
            local[cfg_path] = cfg_bytes
            metadata_sources[cfg_path] = meta_src
            recorded_files.append((cfg_path, None, sha(cfg_bytes)))

    for path, original, digest in recorded_files:
        relative = 'candidate/vendor' + path
        destination = plans / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('xb') as stream:
            stream.write(local[path])
        change = dict(path=path, source=relative, sha256=digest)
        if original:
            change.update(op='replace', old_sha256=original)
        else:
            change.update(op='add', metadata_from=metadata_sources[path])
        plan['operations'].append(change)
    plan_path.write_text(json.dumps(plan, indent=2) + '\n')
    return dict(ota_sha256=OTA_SHA, vendor_sha256=vendor_sha, resolved_legacy_symbol='sk_delete',
                vndk30_native_service_preserved=True, gatekeeper_shimmed=True,
                legacy_libion_staged=True,
                adreno_gpu_updated=True,
                adreno_gpu_version=adreno_gpu_version,
                bt_audio_staged=bool(bt_audio_version),
                bt_audio_version=bt_audio_version,
                fingerprint_aidl_staged=True,
                fod_bridge_staged=fod_bridge_staged,
                fingerprint_elf_deps=fp_elf_deps,
                system_libion_files=system_libion_files,
                files=[dict(path=path, old_sha256=old, sha256=new) for path, old, new in recorded_files])

