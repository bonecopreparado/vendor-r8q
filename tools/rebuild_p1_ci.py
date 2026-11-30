"""Reconstruct the reviewed P1 images from pinned public archives in a clean CI.

This program creates offline regular files only. It never talks to a phone.
The final images are an experimental boot-test candidate, not a stable ROM.
"""
from pathlib import Path
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SELINUX_COMMIT = '6423998bc7b154da7f9fe726cfda9ace774dfa94'
PREFIX_SHA = 'a2715d01320391a9dbd2bee3d24a30c1ab45ba5770409f895f4997421eb0d439'
BOOT_SHA = '4283ccbecbf3087bbd520dce1e50e5e449b1f70c4d959e8ee7f24b3ebfde9301'
DTBO_SHA = '3d78f213d52a5d4875b634c4ea914d04dea678bfd70dd81625d6c9f056b60468'
DTBO_SOURCE_SHA = 'eb48bb18ccc54005a16fce07084040441af458a3f9baf96ee81047381a9f5c80'
SOURCE_MODULE = ROOT/'tools/download_verified.py'
WORK = ROOT/'reports/p1/ci-build'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2)+'\n')


def select_build_label(requested, omit_optional_mappings):
    label=requested or ('P1r1' if omit_optional_mappings else 'P1')
    if label not in ('P1','P1r1','P1r2','P1r4','P1r5'):
        raise ValueError('Unsupported build label')
    if (label!='P1') != bool(omit_optional_mappings):
        raise ValueError('Build label does not match optional mapping policy')
    return label


def run(script, *arguments):
    print('STEP:', script, flush=True)
    subprocess.run([sys.executable, str(ROOT/script)]+list(map(str, arguments)),
                   cwd=ROOT, check=True)


def source_specifications():
    spec = importlib.util.spec_from_file_location('pinned_p1_sources', SOURCE_MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SOURCES


def verify_named_file(path, expected_sha, expected_size=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Missing regular input: '+str(path))
    if expected_size is not None and path.stat().st_size != expected_size:
        raise ValueError('Input size differs: '+str(path))
    if digest(path) != expected_sha:
        raise ValueError('Input hash differs: '+str(path))


def repair_rebuilt_vendor_labels(image, work, audit_fixes=False):
    """Chain the content/tree proof to an independently checked metadata repair."""
    import copy
    import package_vendor_security as package
    from vendor_security.image_labels import repair
    image, work = Path(image), Path(work)
    original_report = work/'vendor-build.json'
    before = json.loads(original_report.read_text())['output_sha256']
    verify_named_file(image, before)
    targets = None
    if audit_fixes:
        audit_report = json.loads((work/'audit-fixes.json').read_text())
        audit_replacements = {
            r['path'].lstrip('/'): r
            for r in audit_report.get('vendor', [])
            if r.get('op') == 'replace'
        }
        required_patched = ('etc/selinux/vendor_sepolicy.cil', 'etc/selinux/vendor_file_contexts')
        for rel in required_patched:
            if rel not in audit_replacements:
                raise ValueError(f'Expected audit-patched /{rel} entry in audit-fixes.json')
        targets = copy.deepcopy(package.profile()['labels'])
        matched = set()
        for spec in targets:
            row = audit_replacements.get(spec['path'])
            if row is not None:
                if spec['sha256'] != row['old_sha256']:
                    raise ValueError(f'Audit {spec["path"]} base SHA256 differs from pinned profile')
                spec['sha256'] = row['sha256']
                matched.add(spec['path'])
        if not set(required_patched) <= matched:
            raise ValueError('Expected vendor_sepolicy.cil and vendor_file_contexts targets in profile.json')
    fixed = image.with_name('vendor-security-labels-fixed.img')
    result = repair(image, fixed, before, targets=targets)
    # Only the just-built intermediate is replaced; extracted source images
    # and the original content/tree proof remain preserved.
    os.replace(fixed, image)
    verify_named_file(image, result['candidate_sha256'])
    result['repair_input_preserved_until_verified_replacement'] = result.pop('source_preserved')
    result['extracted_source_images_preserved'] = True
    result['prelabel_build_report_sha256'] = digest(original_report)
    result['prelabel_intermediate_replaced_after_verification'] = True
    write_json(work/'vendor-label-repair.json', result)
    return result


def padded_dtbo(source, destination):
    verify_named_file(source, DTBO_SOURCE_SHA, 4783195)
    data = source.read_bytes()+bytes(10485760-source.stat().st_size)
    if hashlib.sha256(data).hexdigest() != DTBO_SHA:
        raise ValueError('DTBO padded identity differs')
    with destination.open('xb') as stream:
        stream.write(data)


def prepare_compiler_provenance():
    """Bind the verifier to this CI's binaries and the reviewed source commit."""
    actual = subprocess.check_output(
        ['git','-C',str(ROOT/'.deps/selinux'),'rev-parse','HEAD'], text=True).strip()
    if actual != SELINUX_COMMIT:
        raise ValueError('Modern compiler was not built from the reviewed source')
    folder = ROOT/'tools/selinux-modern'
    folder.mkdir(parents=True, exist_ok=False)
    for name in ('secilc-host','check-policy-caps'):
        source = ROOT/'build'/name
        if not source.is_file() or source.is_symlink():
            raise ValueError('Build the modern compiler/checker first')
        shutil.copy2(source, folder/name)
    run_id = os.environ.get('GITHUB_RUN_ID','offline')
    repository = os.environ.get('GITHUB_REPOSITORY','bonecopreparado/vendor-r8q')
    provenance = dict(source_repository='https://github.com/SELinuxProject/selinux',
        source_commit=actual,
        build_workflow_run='https://github.com/'+repository+'/actions/runs/'+run_id,
        secilc_host_sha256=digest(folder/'secilc-host'),
        cap_checker_sha256=digest(folder/'check-policy-caps'),
        source_scope='Built in this workflow from the reviewed source; no expiring artifact is used')
    write_json(folder/'PROVENANCE.json', provenance)
    write_json(WORK/'compiler-provenance.json', provenance)


def independent_super(image_path, report_path):
    """Read back through the unchanged third-party LP implementation."""
    reference = ROOT/'tools/lineage-reference'
    provenance=json.loads((reference/'lp-source.json').read_text())
    verify_named_file(reference/'lp.py',provenance['sha256'])
    package = WORK/'lineage-package/extract_utils'
    package.mkdir(parents=True)
    (package/'__init__.py').write_text('')
    for name in ('lp.py','utils.py'):
        shutil.copyfile(reference/name, package/name)
    sys.path.insert(0,str(package.parent))
    from extract_utils.lp import LpImage
    report = json.loads(report_path.read_text())
    expected = {row['name']:row for row in report['embedded_sources']}
    rows = []
    class HashSink:
        def __init__(self): self.sha=hashlib.sha256(); self.bytes=0
        def write(self, data): self.sha.update(data);self.bytes+=len(data);return len(data)
    with image_path.open('rb') as stream:
        image = LpImage(stream)
        if set(image.get_partition_names()) != set(expected):
            raise ValueError('Independent LP partition set differs')
        for name in image.get_partition_names():
            part = image.find_partition(name);sink = HashSink()
            extents = image._LpImage__extents[part.first_extent_index:part.first_extent_index+part.num_extents]
            for extent in extents:
                if extent.target_type != 0: raise ValueError('Unexpected nonlinear extent')
                image._write_extent_to_file(extent,sink)
            row=dict(name=name,bytes=sink.bytes,sha256=sink.sha.hexdigest())
            if row['bytes']!=expected[name]['bytes'] or row['sha256']!=expected[name]['sha256']:
                raise ValueError('Independent LP readback differs: '+name)
            rows.append(row)
    write_json(WORK/'super-independent-readback.json',dict(
        status='INDEPENDENT_SUPER_HASHES_MATCH_NOT_BOOT_TESTED',partitions=rows,
        reader_provenance=json.loads((reference/'lp-source.json').read_text()),
        super_image_sha256=digest(image_path)))


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--legacy-kernel-symlinks',action='store_true')
    ap.add_argument('--keymaster-lineage-ota', type=Path)
    ap.add_argument('--boot-trace', action='store_true', help='Add bounded init milestones to the system log')
    ap.add_argument('--audit-fixes', action='store_true', help='Apply confirmed Vendor/ODM/Product/Boot audit fixes')
    ap.add_argument('--discard-downloads',action='store_true',
                    help='CI only: delete the two verified downloaded archives after source image verification')
    ap.add_argument('--host-tools',type=Path,
                    help='Reviewed official otatools directory containing bin/checkvintf and lib64')
    ap.add_argument('--discard-intermediate-images',action='store_true',
                    help='CI only: remove four derived partition files after their exact bytes are verified in super')
    ap.add_argument('--minimum-free-gib',type=int,default=32)
    ap.add_argument('--omit-optional-mappings',action='store_true',
                    help='P1r1 experiment: remove only system_ext/product SELinux mapping files')
    ap.add_argument('--build-label',choices=('P1','P1r1','P1r2','P1r4','P1r5'),
                    help='Package revision; must agree with the selected mapping policy')
    ap.add_argument('--kernel-image',type=Path)
    ap.add_argument('--kernel-summary',type=Path)
    ap.add_argument('--diagnostic-probe-dir',type=Path)
    args=ap.parse_args()
    build_label=select_build_label(args.build_label,args.omit_optional_mappings)
    current_kernel=None
    if build_label in ('P1r4','P1r5'):
        if not all((args.kernel_image,args.kernel_summary,args.diagnostic_probe_dir,args.host_tools,args.legacy_kernel_symlinks)):
            raise ValueError('P1r4 requires a linked SUSFS kernel, trusted summary, native diagnostic build, VINTF tools and legacy symlink mode')
        sys.path.insert(0,str(ROOT/'tools/kernel_nflog/susfs22'))
        import verify_linked
        for path,limit in ((args.kernel_image,64*1024**2),(args.kernel_summary,1024**2)):
            if path.is_symlink()or not path.is_file()or not 0<path.stat().st_size<=limit:
                raise ValueError('Invalid P1r4 kernel input')
            if not path.resolve().is_relative_to(ROOT):
                raise ValueError('P1r4 kernel inputs must stay inside the build checkout')
        current_kernel=json.loads(args.kernel_summary.read_text())
        verify_linked.verify(args.kernel_image.read_bytes(),current_kernel)
        if not args.diagnostic_probe_dir.resolve().is_relative_to(ROOT):
            raise ValueError('Native diagnostic build must stay inside the checkout')
        from package_bootdiag_v5 import validate_probe
        validate_probe(args.diagnostic_probe_dir)
    elif any((args.kernel_image,args.kernel_summary,args.diagnostic_probe_dir)):
        raise ValueError('Current kernel/diagnostic inputs require the explicit P1r4 profile')
    for path in (ROOT/'extracted/r8q',ROOT/'extracted/hyperos',ROOT/'candidates/p0',ROOT/'candidates/p1',WORK,ROOT/'tools/selinux-modern'):
        if path.exists() or path.is_symlink():
            raise ValueError('Use a clean checkout; preserving prior work: '+str(path))
    if not 24 <= args.minimum_free_gib <= 128:
        raise ValueError('Minimum free-space bound must be between 24 and 128 GiB')
    if shutil.disk_usage(ROOT).free < args.minimum_free_gib*1024**3:
        raise ValueError('Insufficient build space; use a clean runner with at least '+str(args.minimum_free_gib)+' GiB free')
    for name in ('mkfs.erofs','dump.erofs','fsck.erofs'):
        binary=ROOT/'tools/image-tools/root/usr/bin'/name
        if not binary.is_file() or not os.access(binary,os.X_OK):
            raise ValueError('Missing required EROFS tool before downloading sources: '+name)
    for name in ('debugfs','e2fsck'):
        binary=ROOT/'tools/image-tools/bin'/name
        if not (binary.is_file() and os.access(binary,os.X_OK)) and not shutil.which(name):
            raise ValueError('Missing required ext4 tool before downloading sources: '+name)
    verify_named_file(ROOT/'reports/device/super-first-1MiB.bin', PREFIX_SHA, 1048576)
    for path in ('originals','extracted','candidates','reports/r8q','reports/hyperos'):
        (ROOT/path).mkdir(parents=True,exist_ok=True)
    WORK.mkdir(parents=True)
    prepare_compiler_provenance()
    sources=source_specifications()
    for key,row in sources.items():
        destination=ROOT/'originals'/row['name']
        if destination.exists():verify_named_file(destination,row['sha256'],row['size'])
        else:run('tools/download_verified.py',key)
    run('tools/reconstruct_r8q.py')
    run('tools/unpack_hyperos.py')
    reviewed=json.loads((ROOT/'reports/composition-proposed.json').read_text())
    for row in reviewed['partitions']:
        verify_named_file(ROOT/row['file'],row['sha256'],row['bytes'])
    write_json(WORK/'verified-sources.json',dict(sources=sources,
        filesystem_sources=reviewed['partitions'],all_source_images_verified=True))
    if args.discard_downloads:
        for row in sources.values():
            (ROOT/'originals'/row['name']).unlink()
    # These donor-only images are not R8Q hardware support and are not embedded.
    # hyperos vendor.img is kept briefly only to extract the verified SM8250 VNDK-30
    # Adreno 650 V@0762.10 GPU stack in keymaster_tee.stage(), then immediately unlinked.
    for name in ('odm.img','boot.img'):
        (ROOT/'extracted/hyperos'/name).unlink()
    run('tools/build_boot_candidate.py')
    boot=ROOT/'candidates/p0/boot-r8q-hyperos-p0.img'
    verify_named_file(boot,BOOT_SHA,67108864)
    boot_digest=BOOT_SHA
    kernel_inputs=None
    kernel_repack=None
    if build_label in ('P1r4','P1r5'):
        import repack_verified
        original_boot=boot
        candidate,kernel_repack=repack_verified.repack(boot.read_bytes(),args.kernel_image.read_bytes(),current_kernel)
        if args.audit_fixes:
            from vendor_security import audit_fixes
            candidate, ramdisk_fbe2 = audit_fixes.patch_boot_ramdisk_fbe2(candidate)
            kernel_repack['candidate_boot_sha256'] = ramdisk_fbe2['after_sha256']
            kernel_repack['ramdisk_fbe2'] = ramdisk_fbe2
            write_json(WORK/'ramdisk-fbe2.json', ramdisk_fbe2)
        boot=ROOT/'candidates/p0'/('boot-r8q-hyperos-'+build_label.lower()+'.img')
        with boot.open('xb')as stream:stream.write(candidate)
        boot_digest=kernel_repack['candidate_boot_sha256']
        verify_named_file(boot,boot_digest,67108864)
        kernel_inputs=dict(source_boot_file=str(original_boot.relative_to(ROOT)),
            kernel_file=str(args.kernel_image.resolve().relative_to(ROOT)),
            summary_file=str(args.kernel_summary.resolve().relative_to(ROOT)))
        write_json(WORK/'kernel-repack.json',kernel_repack)
    padded_dtbo(ROOT/'extracted/r8q/dtbo.img',ROOT/'candidates/p0/dtbo-r8q-p0.img')
    variant_args=['--omit-optional-mappings'] if args.omit_optional_mappings else []
    run('tools/prepare_p1_plans.py',*variant_args)
    plans=ROOT/'patches/0007-policy-integration';out=ROOT/'candidates/p1';out.mkdir()
    diagnostic_stage=None
    if build_label in ('P1r4','P1r5'):
        staged=ROOT/'patches/0008-boot-fixes'
        run('tools/display_group/prepare_image_plans.py','--plans',plans,'--output',staged,
            '--diagnostic-probe-dir',args.diagnostic_probe_dir)
        plans=staged
        diagnostic_stage=json.loads((staged/'STAGING-RESULT.json').read_text())
        if not diagnostic_stage.get('diagnostics'):
            raise ValueError('P1r4 diagnostic staging evidence missing')
    firmware_stage=None
    if build_label=='P1r5':
        from vendor_security.full_rom import stage
        target=ROOT/'patches/0009-p1r5-security'
        firmware_stage=stage(plans,target)
        plans=target
    erofs_parts=('system','system_ext','product') if args.omit_optional_mappings else ('system','system_ext')
    # Recreate the exact previously shipped system with the stock writer once,
    # bind the logged NID to a path, then discard only this derived baseline.
    if args.legacy_kernel_symlinks:
        baseline=ROOT/'candidates/system-stock-baseline.img'
        baseline_report=WORK/'system-stock-baseline.json'
        run('tools/rebuild_erofs_candidate.py','--source',ROOT/'extracted/hyperos/system.img',
            '--plan',plans/'system-plan.json','--output',baseline,'--report',baseline_report)
        verify_named_file(baseline,'c591be3f417b43c6b9734c3385ceea507c11ba2c27e0a5d5e853ef8a22addc72')
        old=json.loads(baseline_report.read_text())
        if not any(row['nid']==32610047 for row in old['legacy_symlink_issues']):
            raise ValueError('Logged symlink NID was not reproduced in the exact P1r2 system')
        print('EXACT P1r2 LEGACY SYMLINK FAILURE:',json.dumps(old['legacy_symlink_issues']),flush=True)
        baseline.unlink()
    if args.boot_trace:
        from boot_trace import stage
        from prepare_p1_plans import read
        write_json(WORK/'boot-trace.json', stage(plans, read))
    hyperos_vendor = ROOT/'extracted/hyperos/vendor.img'
    if args.keymaster_lineage_ota:
        if build_label != 'P1r5':
            raise ValueError('Samsung Keymaster replacement requires the reviewed P1r5 profile')
        from vendor_security.keymaster_tee import stage
        from prepare_p1_plans import read
        erofs = ROOT/'tools/image-tools/bin/dump.erofs'
        write_json(WORK/'keymaster-tee.json',
                   stage(plans, args.keymaster_lineage_ota, read, erofs, hyperos_vendor=hyperos_vendor))
    if hyperos_vendor.exists():
        hyperos_vendor.unlink()
    if args.audit_fixes:
        from vendor_security import audit_fixes
        from prepare_p1_plans import read
        write_json(WORK/'audit-fixes.json', audit_fixes.stage(plans, read))
    for part in erofs_parts:
        run('tools/rebuild_erofs_candidate.py','--source',ROOT/'extracted/hyperos'/(part+'.img'),
            '--plan',plans/(part+'-plan.json'),'--output',out/(part+'.img'),
            '--report',WORK/(part+'-build.json'),*(['--legacy-kernel-symlinks'] if args.legacy_kernel_symlinks else []))
    for part in ('vendor','odm'):
        report=WORK/(part+'-build.json')
        run('tools/patch_ext4_candidate.py','--source',ROOT/'extracted/r8q'/(part+'.img'),
            '--plan',plans/(part+'-plan.json'),'--output',out/(part+'.img'),'--report',report)
        run('tools/verify_ext4_tree_diff.py','--before',ROOT/'extracted/r8q'/(part+'.img'),
            '--after',out/(part+'.img'),'--build-report',report,'--report',WORK/(part+'-tree-diff.json'))
    vendor_label_repair = repair_rebuilt_vendor_labels(out/'vendor.img', WORK, audit_fixes=args.audit_fixes) if build_label in ('P1r4','P1r5') else None
    if args.audit_fixes and vendor_label_repair is not None:
        from vendor_security import audit_fixes
        meta_repair = audit_fixes.repair_vendor_metadata(out/'vendor.img', vendor_label_repair['candidate_sha256'])
        vendor_label_repair['candidate_sha256'] = meta_repair['after_sha256']
        write_json(WORK/'vendor-metadata-repair.json', meta_repair)
    if args.audit_fixes:
        from vendor_security import audit_fixes
        odm_before = json.loads((WORK/'odm-build.json').read_text())['output_sha256']
        odm_meta_repair = audit_fixes.repair_odm_metadata(out/'odm.img', odm_before)
        write_json(WORK/'odm-metadata-repair.json', odm_meta_repair)
    vendor_firmware=None
    if build_label=='P1r5':
        from vendor_security.full_rom import inspect
        vendor_firmware=inspect(out/'vendor.img')
        if vendor_firmware['image_sha256']!=vendor_label_repair['candidate_sha256']:
            raise ValueError('Firmware proof is not bound to the repaired Vendor')
        write_json(WORK/'vendor-firmware.json',vendor_firmware)
    product=out/'product.img' if args.omit_optional_mappings else ROOT/'extracted/hyperos/product.img'
    policy_args = list(variant_args) + (['--audit-fixes'] if args.audit_fixes else [])
    run('tools/verify_p1_policy.py','--checker',ROOT/'build/check-contexts','--require-checker',
        '--product',product,'--output',WORK/'policy',*policy_args)
    policy=json.loads((WORK/'policy/result.json').read_text())
    if policy['status']!='ACTUAL_P1_CIL_CAPABILITIES_AND_CONTEXTS_PASSED_HOST_ONLY' or policy['contexts']['invalid']:
        raise ValueError('Actual rebuilt policy/context checks did not pass')
    if args.host_tools:
        host=args.host_tools.resolve();pin=json.loads((ROOT/'ci-r8q/pins/official-otatools.json').read_text())
        verify_named_file(host/'bin/checkvintf',pin['checkvintf_sha256'])
        link=ROOT/'tools/p1-host/aosp';link.parent.mkdir(parents=True,exist_ok=False);link.symlink_to(host,target_is_directory=True)
        kernel_args=['--kernel-image',args.kernel_image,'--kernel-summary',args.kernel_summary]if build_label in ('P1r4','P1r5')else[]
        run('tools/verify_p1_vintf.py','--product',product,'--output',WORK/'vintf',*kernel_args)
    composition=dict(reviewed)
    composition['partitions']=[dict(row)for row in reviewed['partitions']]
    for row in composition['partitions']:
        if row['partition']=='product' and not args.omit_optional_mappings:continue
        image=out/(row['partition']+'.img')
        row.update(file=str(image.relative_to(ROOT)),bytes=image.stat().st_size,sha256=digest(image),source='P1 reconstructed current build')
    omitted=[]
    if args.omit_optional_mappings:
        for part in ('system_ext','product'):
            rows=json.loads((plans/(part+'-plan.json')).read_text())['operations']
            removed=[dict(partition=part,path=r['path'],old_sha256=r['old_sha256']) for r in rows
                     if r['op']=='delete' and r['path'].startswith('/etc/selinux/mapping/')]
            if not removed:raise ValueError('Optional mapping removal evidence missing: '+part)
            omitted+=removed
    composition.update(status='P1_REBUILT_HOST_CHECKED_NOT_BOOT_TESTED',boot_confirmed=False,
                       build_label=build_label,omitted_optional_mappings=omitted,
                       vendor_label_repair=vendor_label_repair,
                       vendor_firmware=vendor_firmware,firmware_stage=firmware_stage)
    plan=WORK/'composition.json';write_json(plan,composition)
    super_image=out/'super-r8q-hyperos-p1.img';super_report=WORK/'super-build.json'
    run('tools/build_super_p1.py','--plan',plan,'--output',super_image,'--report',super_report)
    independent_super(super_image,super_report)
    images=[dict(partition='super',file=str(super_image.relative_to(ROOT)),bytes=super_image.stat().st_size,sha256=digest(super_image)),
            dict(partition='boot',file=str(boot.relative_to(ROOT)),bytes=67108864,sha256=boot_digest),
            dict(partition='dtbo',file='candidates/p0/dtbo-r8q-p0.img',bytes=10485760,sha256=DTBO_SHA)]
    write_json(WORK/'package-images.json',dict(name='HyperOS4-R8Q-'+build_label,
        build_label=build_label,omitted_optional_mappings=omitted,
        kernel_repack=kernel_repack,kernel_repack_inputs=kernel_inputs,
        vendor_label_repair=vendor_label_repair,vendor_firmware=vendor_firmware,
        firmware_stage=firmware_stage,
        diagnostic_stage=diagnostic_stage,
        diagnostic_probe_dir=str(args.diagnostic_probe_dir.resolve().relative_to(ROOT))if build_label in ('P1r4','P1r5')else None,
        status='EXPERIMENTAL_BOOT_TEST_NOT_STABLE',boot_confirmed=False,images=images,
        limits=['Host kernel/FCM4/HAL compatibility findings remain; no stable ROM claim.',
                'Raw ext4/LP hashes are computed per build because filesystem bookkeeping timestamps may differ.']))
    if args.discard_intermediate_images:
        removed=[]
        for row in composition['partitions']:
            if row['partition']=='product' and not args.omit_optional_mappings:continue
            image=ROOT/row['file']
            verify_named_file(image,row['sha256'],row['bytes'])
            image.unlink()
            removed.append(dict(file=row['file'],sha256=row['sha256'],bytes=row['bytes'],
                                recovery='Verified logical partition '+row['partition']+' in '+str(super_image.relative_to(ROOT))))
        write_json(WORK/'intermediate-cleanup.json',dict(removed=removed,original_source_images_removed=False,
                   reason='Free temporary space for gzip staging and final single ZIP; verified bytes retained in super'))
    print('P1 reconstruction and readback finished. Images ready for the separate single-ZIP packager.',flush=True)


if __name__=='__main__':main()
