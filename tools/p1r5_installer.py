"""Specialize the full-ROM writer for baked R2 firmware, dynamic r8q APNHLOS sync and direct readback."""
from pathlib import Path
from package_vendor_security import profile

# Immutable Qualcomm SM8250 IPA code segments (byte-identical across G781B and G780G revisions).
IMMUTABLE_IPA_SEGMENTS = (
    ('ipa_fws.b00', '6140bd155996ed6134a8d2403ae1f911554a2dfee71b82568bff5bbf90d84c22'),
    ('ipa_fws.b02', '75042a4ebd0835080c016bb9e22be738db863005bfbd57e230f654122e9ec1e1'),
    ('ipa_fws.b03', '14024088f436ebd24b097cb113b2177e12c939efdac0211d560c7cc498611507'),
    ('ipa_fws.b04', '08a996d4efe3ac0d4e4d8948d2a6bcc24fda5138c2e196f9568245fbafee62a3'),
)

# Per-firmware signed IPA files synced from read-only APNHLOS when device firmware != baked G781BXXSIHYJ2.
SYNC_IPA_FILES = (
    ('ipa_fws.b01', 4096),
    ('ipa_fws.mdt', 4096),
    ('ipa_uc.b00', 100),
    ('ipa_uc.b01', 4096),
    ('ipa_uc.b02', 4096),
    ('ipa_uc.mdt', 4096),
)


def _vendor_extent(root):
    root = Path(root)
    for rel in ('reports/p1/ci-build/super-build.json', 'reports/p1/super-build.json'):
        path = root / rel
        if path.is_file():
            import json
            report = json.loads(path.read_text())
            for item in report.get('embedded_sources', ()):
                if item.get('name') == 'vendor':
                    return int(item['physical_offset']), int(item['bytes'])
    return 0, 0


def upgrade(script, root=None):
    rows='\n'.join(r['name']+' '+r['sha256']for r in profile()['stock'])
    rows_immut='\n'.join(name+' '+digest for name,digest in IMMUTABLE_IPA_SEGMENTS)
    rows_sync='\n'.join(name+' '+str(min_bytes) for name,min_bytes in SYNC_IPA_FILES)
    vendor_offset, vendor_bytes = _vendor_extent(root or Path(__file__).resolve().parents[1])
    anchor='ui_print "Single ZIP: native 64-bit stored-member reader is ready."\n'
    if script.count(anchor)!=1:raise ValueError('Native bootstrap anchor changed')
    guard='''STOCK_MOUNTED=0
VENDOR_SYNC_MOUNTED=0
VENDOR_DM=""
IPA_SYNC_NEEDED=0
p1r5_cleanup() {
    result=$?
    trap - EXIT HUP INT TERM
    if [ "$VENDOR_SYNC_MOUNTED" = 1 ]; then
        umount "$WORK/vendor-sync" || { ui_print "ERROR: temporary vendor sync mount could not be released."; result=1; }
    fi
    if [ -n "$VENDOR_DM" ]; then
        "$ZIPREAD" --dm-unmap "$VENDOR_DM" 2>/dev/null || true
    fi
    if [ "$STOCK_MOUNTED" = 1 ]; then
        umount "$WORK/stock-fw" || { ui_print "ERROR: temporary read-only firmware mount could not be released."; result=1; }
    fi
    for name in zipread probe flush-check payload.rows stock.rows immut.rows sync.spec apnhlos-sync.rows direct-probe vendor-dm dd.err; do rm -f "$WORK/$name" || result=1; done
    if [ -d "$WORK/apnhlos-sync" ]; then rm -rf "$WORK/apnhlos-sync" || result=1; fi
    if [ -d "$WORK/vendor-sync" ]; then rmdir "$WORK/vendor-sync" 2>/dev/null || result=1; fi
    if [ -d "$WORK/stock-fw" ]; then rmdir "$WORK/stock-fw" 2>/dev/null || result=1; fi
    rmdir "$WORK" 2>/dev/null || result=1
    exit "$result"
}
trap p1r5_cleanup EXIT
trap 'exit 1' HUP INT TERM
for tool in mount mkdir; do command -v "$tool" >/dev/null 2>&1 || abort "Missing recovery tool: $tool. Nothing was written."; done
[ "$("$ZIPREAD" --block-io-version)" = R8Q_BLOCK_IO_DIRECT_V1 ] || abort "Expected production direct-I/O helper. Nothing was written."
APNHLOS_REAL="$(readlink -f /dev/block/bootdevice/by-name/apnhlos)" || abort "Cannot resolve APNHLOS. Nothing was written."
[ -b "$APNHLOS_REAL" ] || abort "APNHLOS block device unavailable. Nothing was written."
mkdir "$WORK/stock-fw" || abort "Cannot create temporary firmware mount. Nothing was written."
mount -t vfat -o ro "$APNHLOS_REAL" "$WORK/stock-fw" || abort "Cannot read stock firmware. Nothing was written."
STOCK_MOUNTED=1
stock_row="$(awk -v p="$WORK/stock-fw" '$2==p {print $1,$3,$4;n++} END {if(n!=1)exit 1}' /proc/mounts)" || abort "Cannot verify firmware mount. Nothing was written."
set -- $stock_row
[ "$#" -eq 3 ] && [ "$(readlink -f "$1")" = "$APNHLOS_REAL" ] && [ "$2" = vfat ] || abort "Unexpected firmware mount. Nothing was written."
case ",$3," in *,ro,*) ;; *) abort "Stock firmware must remain read-only. Nothing was written.";; esac
printf '%s\n' '@@STOCK@@' > "$WORK/stock.rows"
printf '%s\n' '@@IMMUT@@' > "$WORK/immut.rows"
printf '%s\n' '@@SYNC@@' > "$WORK/sync.spec"
check_stock_profile() {
    rows_file="$1"
    MISMATCH_FILE=""
    MISMATCH_ACTUAL=""
    while read -r file expected; do
        stock_path=$WORK/stock-fw/image/$file
        [ -f "$stock_path" ] && [ ! -L "$stock_path" ] || abort "Missing stock firmware: $file. Nothing was written."
        actual="$(sha256sum "$stock_path" | awk '{print $1}')" || abort "Cannot hash stock firmware. Nothing was written."
        if [ "$actual" != "$expected" ]; then
            MISMATCH_FILE="$file"
            MISMATCH_ACTUAL="$actual"
            return 1
        fi
    done < "$rows_file"
    return 0
}
if check_stock_profile "$WORK/stock.rows"; then
    IPA_SYNC_NEEDED=0
    IPA_PROFILE_NOTE="R2 is already baked into Vendor."
elif check_stock_profile "$WORK/immut.rows"; then
    IPA_SYNC_NEEDED=1
    IPA_PROFILE_NOTE="device APNHLOS IPA will sync into Vendor after Super write."
    mkdir "$WORK/apnhlos-sync" || abort "Cannot stage device stock firmware. Nothing was written."
    : > "$WORK/apnhlos-sync.rows"
    while read -r file min_bytes; do
        stock_path=$WORK/stock-fw/image/$file
        [ -f "$stock_path" ] && [ ! -L "$stock_path" ] || abort "Missing stock firmware: $file. Nothing was written."
        fsize="$(wc -c < "$stock_path")" || abort "Cannot size stock firmware: $file. Nothing was written."
        [ "$fsize" -ge "$min_bytes" ] || abort "Stock firmware differs: $file (invalid size $fsize). Nothing was written; send recovery.log."
        actual="$(sha256sum "$stock_path" | awk '{print $1}')" || abort "Cannot hash stock firmware: $file. Nothing was written."
        cp "$stock_path" "$WORK/apnhlos-sync/$file" || abort "Cannot stage stock firmware: $file. Nothing was written."
        staged_sha="$(sha256sum "$WORK/apnhlos-sync/$file" | awk '{print $1}')" || abort "Cannot verify staged firmware: $file. Nothing was written."
        [ "$staged_sha" = "$actual" ] || abort "Staged stock firmware differs: $file. Nothing was written."
        printf '%s %s\n' "$file" "$actual" >> "$WORK/apnhlos-sync.rows"
    done < "$WORK/sync.spec"
else
    abort "Stock firmware differs: $MISMATCH_FILE ($MISMATCH_ACTUAL). Nothing was written; send recovery.log."
fi
umount "$WORK/stock-fw" || abort "Cannot release firmware preflight mount. Nothing was written."
STOCK_MOUNTED=0
ui_print "P1r5: Samsung firmware profile matches; $IPA_PROFILE_NOTE"
'''.replace('@@STOCK@@',rows).replace('@@IMMUT@@',rows_immut).replace('@@SYNC@@',rows_sync)
    script=script.replace(anchor,anchor+guard)
    start=script.index('verify_written() (')
    end=script.index('# Resolve target devices through sysfs',start)
    function='''verify_written() (
    wanted="$1"
    device="$(readlink -f "$2")" || abort "Cannot resolve fresh readback target; restore the base."
    "$ZIPREAD" --flush-block "$device" || abort "Write flush/cache invalidation failed; restore the base."
    cursor_blocks=0
    while read -r part name rawbytes rawsha cbytes csha offset readbacksha; do
        [ "$part" = "$wanted" ] || continue
        offset_blocks="$(awk -v value="$offset" 'BEGIN {printf "%.0f",value/4096}')" || abort "Invalid readback offset."
        [ "$offset_blocks" -eq "$cursor_blocks" ] || abort "Readback order differs; restore the base."
        start="$offset"; length="$rawbytes"
        if [ "$part" = super ] && [ "$offset" = 0 ]; then start=4096; length=$((rawbytes-4096)); fi
        ui_print "Fresh storage readback: $name..."
        got="$("$ZIPREAD" --read-block "$device" "$start" "$length" | hash_stream)" || abort "Direct readback failed: $name; restore the base."
        [ "${got%% *}" = "$readbacksha" ] || abort "Stored hash differs: $name; restore the base."
        cursor_blocks=$((cursor_blocks+rawbytes/4096))
    done < "$WORK/payload.rows"
    [ "$cursor_blocks" -gt 0 ] || abort "No readback chunks; restore the base."
)
'''
    script=script[:start]+function+script[end:]
    anchor='# Hashing and storage checks can take minutes; measure the battery again.\n'
    if script.count(anchor)!=1:raise ValueError('Pre-write anchor differs')
    preflight='''# Exercise flush permissions and aligned O_DIRECT on actual unmounted targets
# before writing any image. Unsupported recovery/kernel combinations abort here.
for target in "$SUPER" "$BOOT" "$DTBO"; do
    canonical="$(readlink -f "$target")" || abort "Cannot resolve target. Nothing was written."
    "$ZIPREAD" --flush-block "$canonical" || abort "Target flush is unsupported. Nothing was written."
    "$ZIPREAD" --read-block "$canonical" 0 4096 > "$WORK/direct-probe" || abort "Direct target reads are unsupported. Nothing was written."
    [ "$(wc -c < "$WORK/direct-probe")" -eq 4096 ] || abort "Short direct target probe. Nothing was written."
done
'''
    script=script.replace(anchor,preflight+anchor)
    old='''prefix_after="$(dd if="$SUPER" bs=1 count=4096 2>/dev/null | sha256sum | awk '{print $1}')" || abort "Falha ao reler prefixo super."
[ "$prefix_after" = "$prefix_before" ] || abort "Prefixo super mudou; restaure a base."
verify_written super "$SUPER"'''
    new='''verify_written super "$SUPER"
super_real="$(readlink -f "$SUPER")" || abort "Cannot resolve Super after writing."
prefix_after="$("$ZIPREAD" --read-block "$super_real" 0 4096 | hash_stream)" || abort "Cannot reread preserved Super prefix."
[ "${prefix_after%% *}" = "$prefix_before" ] || abort "Super prefix changed; restore the base."
if [ "$IPA_SYNC_NEEDED" = 1 ]; then
    ui_print "P1r5: Syncing device APNHLOS IPA firmware into logical Vendor (offset @@VENDOR_OFFSET@@)..."
    mkdir "$WORK/vendor-sync" || abort "Cannot create temporary Vendor mount for APNHLOS IPA sync."
    "$ZIPREAD" --dm-unmap r8q-vendor-sync 2>/dev/null || true
    dm_ids="$("$ZIPREAD" --dm-map r8q-vendor-sync "$super_real" @@VENDOR_OFFSET@@ @@VENDOR_BYTES@@)" || abort "Cannot create dm-linear Vendor mapping at offset @@VENDOR_OFFSET@@ for APNHLOS IPA sync."
    VENDOR_DM=r8q-vendor-sync
    set -- $dm_ids
    [ "$#" -eq 2 ] || abort "Unexpected dm-linear device identity: $dm_ids."
    dm_major="$1"; dm_minor="$2"
    VENDOR_DEV="/dev/block/dm-$dm_minor"
    tries=0
    while [ ! -b "$VENDOR_DEV" ] && [ "$tries" -lt 3 ]; do
        sleep 1 2>/dev/null || true
        tries=$((tries+1))
    done
    if [ ! -b "$VENDOR_DEV" ]; then
        mknod "$WORK/vendor-dm" b "$dm_major" "$dm_minor" || abort "Cannot create dm-linear node ($dm_major:$dm_minor) for APNHLOS IPA sync."
        VENDOR_DEV="$WORK/vendor-dm"
    fi
    "$ZIPREAD" --flush-block "$VENDOR_DEV" 2>/dev/null || true
    if ! mount -t ext4 -o rw "$VENDOR_DEV" "$WORK/vendor-sync"; then
        dmesg 2>/dev/null | grep -iE 'ext4|dm-|vendor|sda' | tail -n 10 || true
        abort "Cannot mount dm-linear Vendor ($VENDOR_DEV, $dm_major:$dm_minor) for APNHLOS IPA sync."
    fi
    VENDOR_SYNC_MOUNTED=1
    while read -r file expected; do
        dest="$WORK/vendor-sync/firmware/$file"
        if ! dd if="$WORK/apnhlos-sync/$file" of="$dest" bs=4096 conv=fsync 2>"$WORK/dd.err"; then
            ui_print "IPA sync dd failed for $file: $(cat "$WORK/dd.err" 2>/dev/null || true)"
            df -k "$WORK/vendor-sync" 2>/dev/null || true
            df -i "$WORK/vendor-sync" 2>/dev/null || true
            abort "Cannot write APNHLOS IPA firmware: $file."
        fi
        chmod 0644 "$dest" || abort "Cannot chmod APNHLOS IPA firmware: $file."
        chown 0:0 "$dest" 2>/dev/null || true
        chcon u:object_r:vendor_firmware_file:s0 "$dest" 2>/dev/null || true
        sync
        actual="$(sha256sum "$dest" | awk '{print $1}')" || abort "Cannot verify written APNHLOS IPA firmware: $file."
        if [ "$actual" != "$expected" ]; then
            ui_print "IPA sync mismatch $file: expected=$expected actual=$actual"
            ls -l "$WORK/apnhlos-sync/$file" "$dest" 2>/dev/null || true
            df -k "$WORK/vendor-sync" 2>/dev/null || true
            df -i "$WORK/vendor-sync" 2>/dev/null || true
            abort "Written APNHLOS IPA firmware hash differs: $file."
        fi
    done < "$WORK/apnhlos-sync.rows"
    sync
    umount "$WORK/vendor-sync" || abort "Cannot unmount logical Vendor after APNHLOS IPA sync."
    VENDOR_SYNC_MOUNTED=0
    "$ZIPREAD" --dm-unmap "$VENDOR_DM" || abort "Cannot release dm-linear Vendor mapping after APNHLOS IPA sync."
    VENDOR_DM=""
    rm -f "$WORK/vendor-dm"
    "$ZIPREAD" --flush-block "$super_real" || true
    ui_print "P1r5: Device APNHLOS IPA firmware synced to Vendor."
fi'''.replace('@@VENDOR_OFFSET@@', str(vendor_offset)).replace('@@VENDOR_BYTES@@', str(vendor_bytes))
    if script.count(old)!=1:raise ValueError('Super prefix readback anchor differs')
    return script.replace(old,new)

