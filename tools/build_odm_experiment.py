#!/usr/bin/env python3
"""ODM experiment: turn an assembled image into one that boots Google's vendor unchanged.

Local experiment for A/B self-update (docs: none yet). GBVENDOR today is a rebuilt copy of Ruby's vendor
(extended precompiled_sepolicy, maintenance stubs, added files). Nothing on the device can rebuild it after
an OTA. This tool makes a variant where
  * first-stage fstab mounts the stock logical vendor (slotselect, avb=vbmeta) again, and the GBVENDOR
    partition (name kept, so apply-image-update.sh works unchanged) holds an ODM EROFS mounted at /odm;
  * /odm/etc/selinux/odm_sepolicy.cil carries gbrunch's policy rules, and a placeholder
    /odm/etc/selinux/precompiled_sepolicy whose .sha256 sidecars never match, so init compiles the split
    policy on the device (the same path it takes after any system update);
  * camera.gbrunch.so goes to /odm/lib64/hw, the scrollbar RRO to /odm/overlay, firmware that GBVENDOR adds to
    /vendor/firmware (the Surface Pro 7's local-only IPU4P firmware) to /odm/firmware, which ueventd also searches;
  * DRAS fallback XMLs reach /vendor/etc through a read-only overlayfs (lowerdir /odm/gbrunch/vendor-etc);
  * the firmware-tool stubs are bind-mounted over /vendor/bin/*;
  * gbrunch.odmcheck writes GBLOG/ODM-Check/odm-DATE.txt about 60 s after boot.

Input: an image from assemble_native_android.py and the profile assets it was built from. The output
contains Google bytes: local use only, never upload.
"""
import argparse,gzip,hashlib,io,json,os,pathlib,re,shutil,stat,struct,subprocess,sys,tarfile,tempfile
T=pathlib.Path(__file__).resolve().parent
sys.path.insert(0,str(T))
import prepare_profile_assets as ppa,lp_extents
sys.path.insert(0,str(T.parent/'third_party/gbos-vm'))
import erofs_metadata

ESP_GUID='c12a7328-f81f-11d2-ba4b-00a0c93ec93b'
STUBS=['futility','crossystem','flashrom','fwtool','fwupd-binder','fwupd_blocking_update','vpd']
ETC_XML=['audio_config.xml','mixer_paths.xml','volume_curves.xml']
# Label types of /vendor/etc (plat_file_contexts + vendor_file_contexts + /vendor/etc/selinux). overlayfs
# checks the mounter (init) on every lower access, so init needs read access to all of them.
ETC_TYPES=['vendor_configs_file','sepolicy_file','vendor_ota_recovery_file','storage_metrics_service_config_file',
           'vendor_cgroup_desc_file','vendor_dma_heap_config_file','vendor_task_profiles_file','vendor_microdroid_file',
           'vendor_vm_profiles_file','vendor_aconfig_storage_file','vendor_service_contexts_file',
           'vendor_uuid_mapping_config_file','hwservice_contexts_file','property_contexts_file',
           'keystore2_key_contexts_file','mac_perms_file','seapp_contexts_file','file_contexts_file',
           'vndservice_contexts_file','tee_service_contexts_file']
EXTRA_RULES=[('init',t,'file','mounton') for t in ['firmware_tool_exec','fwupd_exec','fwupd_script_exec']]
EXTRA_RULES+=[('init',t,c,p) for t in ETC_TYPES for c,p in [('dir','search,open,read,getattr'),
                                                              ('file','open,read,getattr,map'),('lnk_file','read,getattr')]]
NO_MATCH='gbrunch-odm-experiment-compile-on-device\n'

# --ab: A/B self-update experiment (docs/AB-UPDATE-DESIGN.md). Needs a GBBOOT vfat partition on the device.
AB_TYPES=b"""
;; gbrunch A/B experiment: slotsync domain and the GBBOOT mount type
(type gbrunch_slotsync)
(roletype r gbrunch_slotsync)
(typeattributeset domain (gbrunch_slotsync))
(type gbrunch_gbboot_file)
(roletype object_r gbrunch_gbboot_file)
(typeattributeset file_type (gbrunch_gbboot_file))
"""
AB_RULES=[('init','gbrunch_slotsync','process','transition,rlimitinh,siginh,noatsecure'),
          ('init','gbrunch_gbboot_file','filesystem','relabelto,relabelfrom,mount,unmount'),
          ('gbrunch_gbboot_file','gbrunch_gbboot_file','filesystem','associate'),
          ('init','gbrunch_gbboot_file','dir','search,getattr,open,read'),
          ('gbrunch_slotsync','shell_exec','file','entrypoint,read,open,execute,execute_no_trans,map,getattr'),
          ('gbrunch_slotsync','toolbox_exec','file','read,open,execute,execute_no_trans,map,getattr'),
          ('gbrunch_slotsync','system_file','file','read,open,execute,execute_no_trans,map,getattr'),
          ('gbrunch_slotsync','vendor_file','dir','search,getattr,read,open'),
          ('gbrunch_slotsync','vendor_file','file','read,open,getattr,map'),
          ('gbrunch_slotsync','proc_cmdline','file','read,open,getattr'),
          ('gbrunch_slotsync','block_device','dir','search,getattr,read,open'),
          ('gbrunch_slotsync','block_device','lnk_file','read,getattr'),
          ('gbrunch_slotsync','boot_block_device','blk_file','read,open,getattr'),
          ('gbrunch_slotsync','update_ab_block_device','blk_file','read,open,getattr'),
          ('gbrunch_slotsync','misc_block_device','blk_file','read,write,open,getattr'),
          ('gbrunch_slotsync','nvme_block_device','blk_file','read,open,getattr'),
          ('gbrunch_slotsync','gbrunch_gbboot_file','dir','search,getattr,read,open,write,add_name,remove_name,create,rmdir,rename,reparent,setattr'),
          ('gbrunch_slotsync','gbrunch_gbboot_file','file','read,open,getattr,write,create,unlink,rename,append,setattr,map'),
          ('gbrunch_slotsync','gbrunch_gbboot_file','filesystem','getattr'),
          ('gbrunch_slotsync','gbrunch_slotsync','capability','dac_override,dac_read_search,fowner,chown')]
# OTA postinstall (updater-wrapper-system) runs google_desktop_firmware_updater from the running /system: it
# waits forever for the GSC executor service (gscutil-executor.rc is not loaded) and would then flash Googlebook
# AP/EC firmware. The stub (label system_file, as the original) makes it a no-op.
AB_RC_FWU='    mount none /oem/stubs/google_desktop_firmware_updater /system/bin/google_desktop_firmware_updater bind\n'
AB_RC_FS='    mount vfat /dev/block/by-name/GBBOOT /oem/gbboot nosuid nodev noexec rw fmask=0077,dmask=0077,context=u:object_r:gbrunch_gbboot_file:s0\n'
AB_RC=(
    'import /system/etc/init/update_engine.rc\n'
    'import /system/etc/init/update_verifier.rc\n\n'
    'on post-fs-data\n    exec_start update_verifier\n\n'
    'service gbrunch.slotsync /system/bin/sh /oem/boot/gbrunch-slotsync.sh daemon\n'
    '    user root\n    group root system\n    seclabel u:r:gbrunch_slotsync:s0\n'
    '    setenv GB_MNT /oem/gbboot\n    setenv GB_LOG /oem/gbboot/slotsync.log\n    disabled\n\n'
    'on property:sys.boot_completed=1\n    start gbrunch.slotsync\n\n'
    # SetupWizard / "Restart now" may reboot right after update_engine switches misc: build the new slot in the
    # shutdown sequence too. ShutdownThread sets sys.shutdown.requested first; shutdown critical keeps init from
    # killing the pass before the reboot.
    'service gbrunch.slotsync_now /system/bin/sh /oem/boot/gbrunch-slotsync.sh sync-now\n'
    '    user root\n    group root system\n    seclabel u:r:gbrunch_slotsync:s0\n'
    '    setenv GB_MNT /oem/gbboot\n    setenv GB_LOG /oem/gbboot/slotsync.log\n    disabled\n    oneshot\n    shutdown critical\n\n'
    'on property:sys.shutdown.requested=*\n    start gbrunch.slotsync_now\n\n'
    # The pass above races the reboot: on a fast machine (Surface Pro 7) init rebooted 1 s after update_engine
    # switched misc, while the pass was still writing grubenv. "on shutdown" runs in init's reboot sequence before
    # the reboot itself, and exec_start blocks that sequence until the second pass has finished.
    'service gbrunch.slotsync_last /system/bin/sh /oem/boot/gbrunch-slotsync.sh sync-now\n'
    '    user root\n    group root system\n    seclabel u:r:gbrunch_slotsync:s0\n'
    '    setenv GB_MNT /oem/gbboot\n    setenv GB_LOG /oem/gbboot/slotsync.log\n    disabled\n    oneshot\n    shutdown critical\n\n'
    'on shutdown\n    exec_start gbrunch.slotsync_last\n\n')

# Profiles with 'lte_mbim' (Surface Pro LTE Advanced): /oem/surface/bin/gbrunch-lte (surface/gbrunch-lte.c) runs the
# MBIM modem and offers the data session to Android as wired Ethernet (veth eth9, NAT and DHCP in a private network
# namespace). It needs network administration, namespaces and the modem node; its domain is permissive for now, so
# the kernel log records what it uses (avc ... permissive=1) for a later fixed rule set.
LTE_TYPES=b"""
;; gbrunch: domain of /oem/surface/bin/gbrunch-lte (permissive while its needs are recorded)
(type gbrunch_lte)
(roletype r gbrunch_lte)
(typeattributeset domain (gbrunch_lte))
(typepermissive gbrunch_lte)
"""
LTE_RULES=[('init','gbrunch_lte','process','transition,rlimitinh,siginh,noatsecure'),
           ('init','vendor_file','file','read,open,execute,getattr,map'),
           ('gbrunch_lte','vendor_file','file','entrypoint,read,open,execute,getattr,map')]
LTE_RC=('service gbrunch.lte /oem/surface/bin/gbrunch-lte /oem/logs/LTE.txt\n'
        '    class late_start\n    user root\n    group root system radio inet\n    seclabel u:r:gbrunch_lte:s0\n'
        '    disabled\n\n'
        'on property:sys.boot_completed=1\n    start gbrunch.lte\n\n')

# Profiles with 'sha_less_libcrypto' (CPUs without SHA, VAES or AVX-VNNI): patched libcrypto/libz copies in GBRUNCH
# /crypto, bound over the image's own by /oem/crypto/gbrunch-shafix.sh, which checks each target's hash first. It runs
# at early-init (from /oem/crypto/shafix-early.rc, imported right after init.rc so that it follows apexd-bootstrap) for
# the /system targets, and at post-fs-data for the /apex ones. The on-device check uses MD5 (the build verifies the
# SHA-256): sha256sum goes through the original libcrypto, whose SHA-NI code the kernel emulated for 11 s at early-init.
SHAFIX_TYPES=b"""
;; gbrunch: domain of /oem/crypto/gbrunch-shafix.sh
(type gbrunch_shafix)
(roletype r gbrunch_shafix)
(typeattributeset domain (gbrunch_shafix))
"""
SHAFIX_RULES=[('init','gbrunch_shafix','process','transition,rlimitinh,siginh,noatsecure'),
              ('gbrunch_shafix','shell_exec','file','entrypoint,read,open,execute,map,getattr'),
              ('gbrunch_shafix','toolbox_exec','file','read,open,execute,execute_no_trans,map,getattr'),
              ('gbrunch_shafix','system_file','file','read,open,execute,execute_no_trans,map,getattr'),
              ('gbrunch_shafix','vendor_file','dir','search,getattr,read,open'),
              ('gbrunch_shafix','vendor_file','file','read,open,getattr,map'),
              ('gbrunch_shafix','system_lib_file','dir','search,getattr'),
              ('gbrunch_shafix','system_lib_file','file','read,open,getattr,map,mounton'),
              ('gbrunch_shafix','apex_mnt_dir','dir','search,getattr'),
              ('gbrunch_shafix','kmsg_device','chr_file','write,open,getattr'),
              ('gbrunch_shafix','gbrunch_shafix','capability','sys_admin')]
SHAFIX_RC=('service gbrunch.shafix /system/bin/sh /oem/crypto/gbrunch-shafix.sh\n'
           '    user root\n    group root\n    seclabel u:r:gbrunch_shafix:s0\n    disabled\n    oneshot\n\n'
           'service gbrunch.shafix_early /system/bin/sh /oem/crypto/gbrunch-shafix.sh early\n'
           '    user root\n    group root\n    seclabel u:r:gbrunch_shafix:s0\n    disabled\n    oneshot\n\n'
           # After init.rc's post-fs-data (APEXes are active then), before zygote-start.
           'on post-fs-data\n    exec_start gbrunch.shafix\n\n')
# Its early-init action must follow init.rc's (apexd-bootstrap provides the bionic /system/bin/sh needs), and
# init.gbrunch.rc's own early-init runs first: a file imported right after init.rc comes after it.
SHAFIX_EARLY_RC='on early-init\n    exec_start gbrunch.shafix_early\n'
SHAFIX_IMPORT_ANCHOR='import /system/etc/init/hw/init.rc\n'

def apex_payload_offset(apex):
    """Offset of the stored apex_payload.img inside an APEX zip (apexd mounts it there)."""
    import zipfile
    with zipfile.ZipFile(apex) as z:
        i=z.getinfo('apex_payload.img')
        if i.compress_type!=zipfile.ZIP_STORED:raise SystemExit(apex+': apex_payload.img is compressed')
    with open(apex,'rb') as f:
        f.seek(i.header_offset);h=f.read(30)
        assert h[:4]==b'PK\x03\x04'
        n,e=struct.unpack_from('<HH',h,26)
    return i.header_offset+30+n+e

def ab_grub_cfg(s,kernel=None):
    """grub.cfg: new default entry boots the active slot from GBBOOT (falls back to the legacy EFI kernel).
    kernel: a profile's replacement kernel on the EFI partition (e.g. /EFI/GBRUNCH/kernel). Every slot then boots it
    instead of the slot's Google kernel; only the initrd (Google's ramdisks + the profile's first-stage modules) and
    the slot's Android come from GBBOOT. An OTA updates Android, never this kernel."""
    m=re.search(r"function gbrunch_boot \{.*?\n linux (\S+) (.*?)\n initrd",s,re.S);args=m.group(2)
    for k in ['androidboot.slot_suffix','androidboot.boot_part_uuid','androidboot.vbmeta.size','androidboot.vbmeta.digest']:
        args,n=re.subn(r' '+re.escape(k)+r'=\S+','',args);assert n==1,k
    fn=(
' search --no-floppy --label GBBOOT --set=gbboot\n'
' if [ -z "$gbboot" ]; then echo "GBBOOT not found: legacy boot"; gbrunch_boot; return; fi\n'
' load_env -f ($gbboot)/grubenv\n set s="$gb_active"\n set manual=0\n'
' if [ "$1" = a ]; then set s=a; set manual=1; fi\n if [ "$1" = b ]; then set s=b; set manual=1; fi\n'
' if [ "$s" != a ]; then if [ "$s" != b ]; then echo "grubenv has no active slot: legacy boot"; gbrunch_boot; return; fi; fi\n'
' if [ "$manual" = 0 ]; then\n  eval "set ok=\\$gb_ok_$s"\n  if [ "$ok" != 1 ]; then\n   eval "set t=\\$gb_tries_$s"\n   set n=x\n'
'   if [ "$t" = 3 ]; then set n=2; fi\n   if [ "$t" = 2 ]; then set n=1; fi\n   if [ "$t" = 1 ]; then set n=0; fi\n'
'   if [ "$n" = x ]; then\n    echo "slot $s has no tries left: falling back"\n    if [ "$s" = a ]; then set s=b; else set s=a; fi\n'
'   else\n    eval "set gb_tries_$s=$n"\n    save_env -f ($gbboot)/grubenv gb_tries_a gb_tries_b\n    echo "slot $s: new build, $n tries left after this one"\n   fi\n  fi\n fi\n'
' eval "set gone=\\$gb_gone_$s"\n'
' if [ "$gone" = 1 ]; then echo "slot $s has no system since the last update merged: booting the other slot"; if [ "$s" = a ]; then set s=b; else set s=a; fi; set manual=0; fi\n'
' if [ ! -f ($gbboot)/slot_$s/kernel ]; then echo "GBBOOT has no files for slot $s: legacy boot"; gbrunch_boot; return; fi\n'
' eval "set u=\\$gb_uuid_$s"\n eval "set vs=\\$gb_vbsize_$s"\n eval "set vd=\\$gb_digest_$s"\n'
' echo "Booting slot $s from GBBOOT (manual=$manual)"\n'
' linux '+(kernel or '($gbboot)/slot_$s/kernel')+' '+args+' androidboot.slot_suffix=_$s androidboot.boot_part_uuid=$u androidboot.vbmeta.size=$vs androidboot.vbmeta.digest=$vd androidboot.gbrunch_manual=$manual\n'
' initrd ($gbboot)/slot_$s/initrd\n')
    end=s.index('}\n',s.index('function gbrunch_boot {'))+2
    s=s[:end]+'function gbslot_boot {\n'+fn+'}\n'+s[end:]
    first=s.index('menuentry ')
    s=s[:first]+("menuentry 'Googlebook OS - A/B slot from GBBOOT' {\n gbslot_boot\n}\n")+s[first:]
    s=s.replace("menuentry 'UEFI firmware settings'",
        "menuentry 'A/B: boot slot a (no try counting)' {\n gbslot_boot a\n}\n"
        "menuentry 'A/B: boot slot b (no try counting)' {\n gbslot_boot b\n}\n"
        "menuentry 'UEFI firmware settings'")
    return s

CHECK=r'''#!/system/bin/sh
# gbrunch ODM experiment check (tools/build_odm_experiment.py).
sleep 60
d=/oem/logs/ODM-Check; mkdir -p $d; f=$d/odm-$(date +%Y%m%d-%H%M%S).txt
{
echo "== date"; date; uptime
echo "== getenforce"; getenforce
echo "== props"; getprop | grep -E 'fingerprint|ro.odm|ro.boot.slot|vbmeta|verifiedboot'
echo "== not running"; getprop | grep 'init.svc' | grep -v running
echo "== mounts"; grep -E ' /odm| /vendor| /oem' /proc/mounts
echo "== odm"; ls -lZR /odm
echo "== vendor/etc additions"; ls -lZ /vendor/etc/audio_config.xml /vendor/etc/mixer_paths.xml /vendor/etc/volume_curves.xml /vendor/etc/fstab.android-desktop /vendor/etc/vintf/manifest.xml
echo "== vendor/etc/selinux readable"; for x in /vendor/etc/selinux/*; do head -c1 $x >/dev/null 2>&1 && echo "ok $x" || echo "FAIL $x"; done
echo "== stubs"; for n in futility crossystem flashrom fwtool fwupd-binder fwupd_blocking_update vpd; do ls -lZ /vendor/bin/$n; head -n 2 /vendor/bin/$n | cut -c1-80; done
echo "== kernel log"; dmesg | grep -iE 'selinux|sepolicy|secilc|compil|avc|overlay|odm' | head -300
echo "== logcat"; logcat -d -b all | grep -iE 'avc: denied|secilc|sepolicy|odm|overlayfs|gbrunch' | head -400
echo "== camera"; dumpsys media.camera 2>&1 | head -40
echo "== audio"; dumpsys media.audio_flinger 2>&1 | head -60
echo "== overlays"; cmd overlay list 2>&1 | grep -i -B1 -A1 gbrunch
echo "== done"
} > $f 2>&1
'''

def run(*a,**k):return subprocess.run([str(x) for x in a],check=True,**k)
def sha(p):return hashlib.file_digest(open(p,'rb'),'sha256').hexdigest()
def md5(p):return hashlib.file_digest(open(p,'rb'),'md5').hexdigest()

GBBOOT_GUID='4ab7c004-7400-4bab-b412-43cbd52b9fb1'   # next to dualboot_installer.SOURCE_GUIDS
BASIC_DATA='EBD0A0A2-B9E5-4433-87C0-68B6B72699C7'
ODM_BYTES=64*1024*1024
def make_gbboot(out,w,parts,odm_bytes):
    """Split GBVENDOR into GBVENDOR (64 MiB, the ODM EROFS) and GBBOOT (vfat, the rest), and fill GBBOOT with slot a
    built by gbrunch-slotsync.sh itself from the image's boot_a, vendor_boot_a, init_boot_a and vbmeta_a."""
    assert odm_bytes<=ODM_BYTES,'odm image larger than the 64 MiB GBVENDOR of A/B images'
    pt=json.loads(subprocess.check_output(['sfdisk','-J',str(out)]))['partitiontable']
    assert pt.get('sectorsize',512)==512
    used={int(re.search(r'(\d+)$',x['node']).group(1)) for x in pt['partitions']}
    v=next(x for x in pt['partitions'] if x.get('name')=='GBVENDOR');vn=int(re.search(r'(\d+)$',v['node']).group(1))
    assert not any(x.get('name')=='GBBOOT' for x in pt['partitions'])
    vs=v['start'];vsec=ODM_BYTES//512;end=vs+v['size']-1;bn=min(set(range(1,129))-used)
    run('sgdisk','-d',str(vn),'-n','%d:%d:%d'%(vn,vs,vs+vsec-1),'-t','%d:%s'%(vn,v['type']),'-u','%d:%s'%(vn,v['uuid']),
        '-c','%d:GBVENDOR'%vn,'-n','%d:%d:%d'%(bn,vs+vsec,end),'-t','%d:%s'%(bn,BASIC_DATA),'-u','%d:%s'%(bn,GBBOOT_GUID),
        '-c','%d:GBBOOT'%bn,out,stdout=subprocess.DEVNULL)
    np=gpt(out);assert np['GBVENDOR']['bytes']==ODM_BYTES and np['GBBOOT']['offset']==np['GBVENDOR']['offset']+ODM_BYTES
    # slotsync on the host: partition files in a GB_BLK directory, the image itself as GB_DISK for the GPT.
    blk=w/'blk';mnt=w/'gbboot';blk.mkdir();mnt.mkdir()
    with open(out,'rb') as f:
        for n in ['boot_a','vendor_boot_a','init_boot_a','vbmeta_a']:
            f.seek(np[n]['offset']);(blk/n).write_bytes(f.read(np[n]['bytes']))
    shutil.copyfile(w/'gbrunch-initrd.lz4',mnt/'gbrunch-initrd.lz4')
    env=dict(os.environ,GB_BLK=str(blk),GB_MNT=str(mnt),GB_DISK=str(out),LC_ALL='C')
    sh=T.parent/'profiles/common/oem/boot/gbrunch-slotsync.sh'
    for cmd in (['build-slot','a'],['init','a']):run('sh',sh,*cmd,env=env,stdout=subprocess.DEVNULL)
    shutil.rmtree(blk)
    fat=w/'gbboot.vfat'
    run('mkfs.fat','-C','-F','32','-n','GBBOOT','--invariant',fat,str(np['GBBOOT']['bytes']//1024),stdout=subprocess.DEVNULL)
    run('mcopy','-s','-i',fat,*sorted(mnt.iterdir()),'::/')
    assert fat.stat().st_size==np['GBBOOT']['bytes']
    with open(out,'r+b') as o,open(fat,'rb') as s:o.seek(np['GBBOOT']['offset']);shutil.copyfileobj(s,o,16<<20)
    env_txt=(mnt/'grubenv').read_text()
    return {'gbvendor_bytes':ODM_BYTES,'gbboot_bytes':np['GBBOOT']['bytes'],'gbboot_partition':bn,
            'slot_a_stamp':re.search(r'^gb_stamp_a=(\w+)$',env_txt,re.M).group(1),
            'slot_a_initrd_sha256':sha(mnt/'slot_a/initrd'),'slot_a_kernel_sha256':sha(mnt/'slot_a/kernel')}

def gpt(path):
    with open(path,'rb') as f:
        f.seek(512);h=f.read(92);assert h[:8]==b'EFI PART';lba,count,esz=struct.unpack_from('<QII',h,72)
        f.seek(lba*512);t=f.read(count*esz)
    out={}
    for i in range(count):
        e=t[i*esz:(i+1)*esz]
        if not any(e[:16]):continue
        import uuid
        first,last=struct.unpack_from('<QQ',e,32);name=e[56:128].decode('utf-16-le').rstrip('\0')
        out.setdefault(name,{'type':str(uuid.UUID(bytes_le=e[:16])),'offset':first*512,'bytes':(last-first+1)*512})
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--image',type=pathlib.Path,required=True,help='image from assemble_native_android.py')
    p.add_argument('--assets',type=pathlib.Path,required=True,help='profile assets the image was assembled from')
    p.add_argument('--tools',type=pathlib.Path,required=True,help='prefix with usr/bin/{dump,mkfs,fsck}.erofs')
    p.add_argument('--secilc',type=pathlib.Path,help='host secilc for an offline compile check (policycaps it lacks are dropped)')
    p.add_argument('--output',type=pathlib.Path,required=True)
    p.add_argument('--ab',action='store_true',help='A/B experiment: slotsync service, update_engine, GBBOOT grub entry')
    a=p.parse_args()
    if a.output.exists():p.error('output exists')
    env=dict(ppa.ENV,LD_LIBRARY_PATH=str(a.tools/'usr/lib/x86_64-linux-gnu'))
    D=a.tools/'usr/bin/dump.erofs';erofs_metadata.D=D
    def cat(img,path,off=0):
        return subprocess.check_output([str(D),'--offset=%d'%off,'--path='+path,'--cat',str(img)],env=env)
    def meta(img,path,off=0):
        import os;old=os.environ.get('LD_LIBRARY_PATH');os.environ['LD_LIBRARY_PATH']=env['LD_LIBRARY_PATH']
        try:return erofs_metadata.metadata(img,path,off)
        finally:
            if old is None:os.environ.pop('LD_LIBRARY_PATH',None)
            else:os.environ['LD_LIBRARY_PATH']=old
    def ls(img,path,off=0):
        out=subprocess.check_output([str(D),'--offset=%d'%off,'--ls','--path='+path,str(img)],env=env,text=True)
        rows=[l.split() for l in out.splitlines()];i=next(i for i,r in enumerate(rows) if r[:3]==['NID','TYPE','FILENAME'])
        return [(r[2],int(r[1])) for r in rows[i+1:] if len(r)==3 and r[2] not in('.','..')]
    def walk(img,path,off):
        """(path, type) of everything below path, parents first; type 2 = directory."""
        out=[]
        for name,typ in ls(img,path,off):
            q=path.rstrip('/')+'/'+name;out.append((q,typ))
            if typ==2:out+=walk(img,q,off)
        return out

    img=a.image.resolve();parts=gpt(img)
    with open(img,'rb') as f:lp={x['name']:x for x in lp_extents.partitions(f,lp_extents.gpt_super(f))}
    V=lp['vendor_a']['offset'];GV=parts['GBVENDOR']['offset']
    report={'input_image':str(img),'vendor_a_offset':V}
    # 1. Rules: the tool VM script's RULES (+ graphics domains) and the profile's extra rules, as the image's GBVENDOR got them.
    raw=gzip.decompress((a.assets/'tool-initrd.gz').read_bytes())
    script=ppa.cpio_last(raw,'payload/native_vendor_in_vm.py').decode()
    for old,new in ppa.VM_PATCHES:
        if script.count(old)==1:script=script.replace(old,new)
    with tempfile.TemporaryDirectory() as td:
        (pathlib.Path(td)/'graphics_client_domains.json').write_bytes(ppa.cpio_last(raw,'payload/graphics_client_domains.json'))
        ns={'__file__':str(pathlib.Path(td)/'native_vendor_in_vm.py'),'__name__':'odm'}
        exec(script.split('\nTOOLS=')[0].split('# Profile rules')[0],ns)
    rules=[tuple(ns['RULES'][i:i+4]) for i in range(0,len(ns['RULES']),4)]
    try:rules+=[tuple(r) for r in json.loads(ppa.cpio_last(raw,'payload/extra-rules.json'))]
    except ValueError:pass
    rules+=EXTRA_RULES
    if a.ab:rules+=AB_RULES
    prof=json.loads(next(a.assets.glob('profile-*.json')).read_text()) if list(a.assets.glob('profile-*.json')) else {}
    shafix=prof.get('sha_less_libcrypto',[])
    if shafix:rules+=SHAFIX_RULES
    lte=prof.get('lte_mbim')
    if lte:rules+=LTE_RULES
    for r in rules:assert len(r)==4 and all(re.fullmatch(r'[a-z0-9_,]+',x) for x in r),r
    google_odm_cil=cat(img,'/odm/etc/selinux/odm_sepolicy.cil',V)
    cil=google_odm_cil+b'\n;; gbrunch odm experiment (tools/build_odm_experiment.py)\n'+''.join(
        '(allow %s %s (%s (%s)))\n'%(s,t,c,' '.join(p.split(','))) for s,t,c,p in rules).encode()
    if a.ab:cil=cil.replace(b'\n;; gbrunch odm experiment',AB_TYPES+b'\n;; gbrunch odm experiment',1)
    if shafix:cil=cil.replace(b'\n;; gbrunch odm experiment',SHAFIX_TYPES+b'\n;; gbrunch odm experiment',1)
    if lte:cil=cil.replace(b'\n;; gbrunch odm experiment',LTE_TYPES+b'\n;; gbrunch odm experiment',1)
    report['policy_rules']=len(rules)
    with tempfile.TemporaryDirectory(prefix='gbrunch-odm-',dir=a.output.parent) as td:
        w=pathlib.Path(td)
        # 2. Offline compile check of the split policy init will build (stock CIL from this image's slot a).
        if a.secilc:
            ver=cat(img,'/etc/selinux/plat_sepolicy_vers.txt',V).decode().strip()
            S,SE,PR=lp['system_a']['offset'],lp['system_ext_a']['offset'],lp['product_a']['offset']
            files=[(S,'/system/etc/selinux/plat_sepolicy.cil'),(S,'/system/etc/selinux/mapping/%s.cil'%ver),
                   (SE,'/etc/selinux/system_ext_sepolicy.cil'),(SE,'/etc/selinux/mapping/%s.cil'%ver),
                   (PR,'/etc/selinux/product_sepolicy.cil'),(PR,'/etc/selinux/mapping/%s.cil'%ver),
                   (V,'/etc/selinux/plat_pub_versioned.cil'),(V,'/etc/selinux/vendor_sepolicy.cil')]
            args=[]
            for i,(off,path) in enumerate(files):
                b=cat(img,path,off);caps=sorted(set(re.findall(rb'^\(policycap (\w+)\)',b,re.M)))
                b=re.sub(rb'^\(policycap (functionfs_seclabel|memfd_class)\)\n',b'',b,flags=re.M)
                f=w/('p%d.cil'%i);f.write_bytes(b);args.append(f)
            (w/'odm.cil').write_bytes(cil);args.append(w/'odm.cil')
            r=subprocess.run([str(a.secilc),'-m','-M','true','-G','-N','-c','30',*map(str,args),'-o',str(w/'policy'),'-f','/dev/null'],capture_output=True,text=True)
            if r.returncode:raise SystemExit('offline policy compile failed:\n'+r.stderr[-3000:])
            report['offline_compile']='ok with host secilc (policycaps functionfs_seclabel/memfd_class dropped for the host libsepol)'
            for f in args[:-1]:f.unlink()
        # 3. ODM tree as a PAX tar with SELinux xattrs, then EROFS.
        tar=w/'odm.tar'
        def add(t,name,m,data=None,label=None,mode=None):
            ti=tarfile.TarInfo(name);ti.uid=m['uid'];ti.gid=m['gid'];ti.mtime=1230768000
            ti.mode=(mode if mode is not None else m['mode'])&0o7777
            ti.pax_headers={'SCHILY.xattr.security.selinux':(label or m['xattrs']['security.selinux'].decode().rstrip('\0'))}
            if data is None:ti.type=tarfile.DIRTYPE;t.addfile(ti)
            else:ti.size=len(data);t.addfile(ti,io.BytesIO(data))
        dmeta={'mode':0o40755,'uid':0,'gid':2000}
        with tarfile.open(tar,'w',format=tarfile.PAX_FORMAT) as t:
            ti=tarfile.TarInfo('.');ti.type=tarfile.DIRTYPE;ti.mode=0o755;ti.gid=2000;ti.mtime=1230768000
            ti.pax_headers={'SCHILY.xattr.security.selinux':'u:object_r:vendor_file:s0'};t.addfile(ti)
            def copy_tree(src,dst):
                for name,typ in ls(img,src,V):
                    s=src+'/'+name;d=dst+'/'+name;m=meta(img,s,V)
                    if typ==2:add(t,d,m);copy_tree(s,d)
                    elif typ==1:
                        data=cil if s=='/odm/etc/selinux/odm_sepolicy.cil' else cat(img,s,V)
                        add(t,d,m,data)
            add(t,'etc',meta(img,'/odm/etc',V));copy_tree('/odm/etc','etc')
            pol=meta(img,'/odm/etc/selinux/odm_sepolicy.cil',V)
            add(t,'etc/selinux/precompiled_sepolicy',pol,b'gbrunch placeholder: never loaded (sidecars do not match)\n')
            for n in ['plat','system_ext','product']:
                add(t,'etc/selinux/precompiled_sepolicy.%s_sepolicy_and_mapping.sha256'%n,pol,NO_MATCH.encode())
            # Profiles without a camera HAL, scrollbar overlay or audio XML of their own (LIFEBOOK) simply lack them.
            def has(path):
                d,n=path.rsplit('/',1)
                try:return any(x==n for x,_ in ls(img,d or '/',GV))
                except Exception:return False
            report['odm_optional_missing']=[]
            add(t,'lib64',dmeta,label='u:object_r:vendor_file:s0');add(t,'lib64/hw',dmeta,label='u:object_r:vendor_file:s0')
            if has('/lib64/hw/camera.gbrunch.so'):
                add(t,'lib64/hw/camera.gbrunch.so',meta(img,'/lib64/hw/camera.gbrunch.so',GV),cat(img,'/lib64/hw/camera.gbrunch.so',GV))
            else:report['odm_optional_missing'].append('/lib64/hw/camera.gbrunch.so')
            add(t,'overlay',meta(img,'/overlay',V))
            if has('/overlay/GbrunchScrollbarOverlay.apk'):
                add(t,'overlay/GbrunchScrollbarOverlay.apk',meta(img,'/overlay/GbrunchScrollbarOverlay.apk',GV),cat(img,'/overlay/GbrunchScrollbarOverlay.apk',GV))
            else:report['odm_optional_missing'].append('/overlay/GbrunchScrollbarOverlay.apk')
            add(t,'gbrunch',dmeta,label='u:object_r:vendor_file:s0')
            add(t,'gbrunch/vendor-etc',meta(img,'/etc',V))
            for n in ETC_XML:
                if has('/etc/'+n):add(t,'gbrunch/vendor-etc/'+n,meta(img,'/etc/'+n,GV),cat(img,'/etc/'+n,GV))
                else:report['odm_optional_missing'].append('/etc/'+n)
            add(t,'gbrunch/stubs',dmeta,label='u:object_r:vendor_file:s0')
            # Firmware GBVENDOR adds to /vendor/firmware (stock vendor has none of it) -> /odm/firmware.
            stock_fw={p for p,_ in walk(img,'/firmware',V)} if any(n=='firmware' for n,_ in ls(img,'/',V)) else set()
            added=[p for p,typ in walk(img,'/firmware',GV) if typ!=2 and p not in stock_fw]
            dirs=sorted({'/'.join(p.split('/')[:i]) for p in added for i in range(2,p.count('/')+1)})
            for d in dirs:add(t,d.lstrip('/'),meta(img,d,GV))
            for path in added:add(t,path.lstrip('/'),meta(img,path,GV),cat(img,path,GV))
            report['odm_firmware']=added
            for n in STUBS:
                b=cat(img,'/bin/'+n,GV);assert b'GBRUNCH_HARDWARE_MAINTENANCE_DISABLED' in b,n
                add(t,'gbrunch/stubs/'+n,meta(img,'/bin/'+n,GV),b)
        odm=w/'odm.erofs'
        run(a.tools/'usr/bin/mkfs.erofs','--tar=f','-x0','-b4096','-T1230768000','-zlz4hc',odm,tar,env=env,stdout=subprocess.DEVNULL)
        run(a.tools/'usr/bin/fsck.erofs',odm,env=env,stdout=subprocess.DEVNULL)
        assert cat(odm,'/etc/selinux/odm_sepolicy.cil')==cil
        assert odm.stat().st_size<=parts['GBVENDOR']['bytes'],'odm image larger than GBVENDOR'
        report['odm']={'bytes':odm.stat().st_size,'sha256':sha(odm),'cil_sha256':hashlib.sha256(cil).hexdigest()}
        # 4. compat (GBRUNCH): early-init overlay + stub bind mounts, check service.
        compat=w/'compat.ext4';gb=parts['GBRUNCH']
        with open(img,'rb') as f,open(compat,'wb') as o:f.seek(gb['offset']);o.write(f.read(gb['bytes']))
        mounts='on early-init\n    mount overlay overlay /vendor/etc ro lowerdir=/odm/gbrunch/vendor-etc:/vendor/etc\n'
        mounts+=''.join('    mount none /odm/gbrunch/stubs/%s /vendor/bin/%s bind\n'%(n,n) for n in STUBS)
        mounts+='    write /dev/kmsg "GBRUNCH: odm experiment (stock vendor, /odm policy)"\n'
        ppa.replace_oem_text(compat,'/init.gbrunch.rc','on early-init\n',mounts)
        ppa.replace_oem_text(compat,'/init.gbrunch.rc','service gbrunch.skipsetup ',
            'service gbrunch.odmcheck /system/bin/sh /oem/odmcheck.sh\n    user root\n    group root shell system log readproc\n'
            '    seclabel u:r:shell:s0\n    disabled\n    oneshot\n\non property:sys.boot_completed=1\n    start gbrunch.odmcheck\n\n'
            'service gbrunch.skipsetup ')
        (w/'odmcheck.sh').write_text(CHECK);ppa.add_oem_file(compat,w/'odmcheck.sh','/odmcheck.sh','vendor_configs_file')
        if shafix:
            ppa.add_oem_file(compat,T.parent/'profiles/common/oem/crypto/gbrunch-shafix.sh','/crypto/gbrunch-shafix.sh','vendor_file')
            lines=[];report['sha_less_libcrypto']=[];made={}
            for i,e in enumerate(shafix):
                src=w/('crypto-src-%d.so'%i);dst=w/('crypto-%d.so'%i);rep=w/('crypto-%d.json'%i)
                off=lp[e['partition']]['offset']
                if e.get('apex'):
                    ap=w/'x.apex';ap.write_bytes(cat(img,e['apex'],off))
                    src.write_bytes(cat(ap,e['path'],apex_payload_offset(str(ap))));ap.unlink()
                else:src.write_bytes(cat(img,e['path'],off))
                key=(sha(src),e.get('label','system_lib_file'))
                if key in made:r,name,dmd5=made[key]  # APEXes carry byte-identical copies: bind the same replacement
                else:
                    run(sys.executable,T/(e.get('tool','sha_less_libcrypto')+'.py'),src,dst,'--report',rep,stdout=subprocess.DEVNULL)
                    r=json.loads(rep.read_text())
                    lib=e['path'].split('/')[-1]
                    name='/crypto/%s-%s'%(e['apex'].split('/')[-1].split('.')[-2] if e.get('apex') else e['partition'].split('_')[0],lib)
                    assert name not in [v[1] for v in made.values()],name
                    ppa.add_oem_file(compat,dst,name,e.get('label','system_lib_file'));dmd5=md5(dst);made[key]=(r,name,dmd5)
                assert r['src_sha256']==sha(src)
                lines.append('%s %s /oem%s %s\n'%(e['target'],md5(src),name,dmd5))
                report['sha_less_libcrypto'].append({'target':e['target'],'src_sha256':r['src_sha256'],'dst_sha256':r['dst_sha256'],
                                                    'patched':r.get('patched',r.get('gate_je'))})
            (w/'targets').write_text('# target original-md5 replacement replacement-md5 (gbrunch-shafix.sh)\n'+''.join(lines))
            ppa.add_oem_file(compat,w/'targets','/crypto/targets','vendor_file')
            ppa.replace_oem_text(compat,'/init.gbrunch.rc','service gbrunch.skipsetup ',SHAFIX_RC+'service gbrunch.skipsetup ')
            (w/'shafix-early.rc').write_text(SHAFIX_EARLY_RC)
            ppa.add_oem_file(compat,w/'shafix-early.rc','/crypto/shafix-early.rc','vendor_file')
            ppa.replace_oem_text(compat,'/init.gbrunch.rc',SHAFIX_IMPORT_ANCHOR,SHAFIX_IMPORT_ANCHOR+'import /oem/crypto/shafix-early.rc\n')
        if lte:ppa.replace_oem_text(compat,'/init.gbrunch.rc','service gbrunch.skipsetup ',LTE_RC+'service gbrunch.skipsetup ')
        run('e2fsck','-fn',compat,stdout=subprocess.DEVNULL)
        # 5. initrd: first-stage fstab with the stock vendor and /odm from the GBVENDOR partition.
        fstab=(a.assets/'fstab.android-desktop').read_text()
        old='/dev/block/by-name/GBVENDOR /vendor erofs ro wait,first_stage_mount\n'
        assert fstab.count(old)==1
        fstab=fstab.replace(old,'vendor /vendor erofs ro wait,logical,first_stage_mount,slotselect,avb=vbmeta\n'
                            'vendor /vendor ext4 ro,noatime wait,logical,first_stage_mount,slotselect,avb=vbmeta\n'
                            '/dev/block/by-name/GBVENDOR /odm erofs ro wait,first_stage_mount\n')
        esp=next(v for v in parts.values() if v['type']==ESP_GUID);espimg='%s@@%d'%(img,esp['offset'])
        rd=gzip.decompress(subprocess.check_output(['mcopy','-i',espimg,'::/EFI/GBRUNCH/initrd.gz','-']))
        assert ppa.cpio_last(rd,'first_stage_ramdisk/fstab.android-desktop').decode()==(a.assets/'fstab.android-desktop').read_text()
        rd+=ppa.cpio_newc([('first_stage_ramdisk/fstab.android-desktop',stat.S_IFREG|0o644,fstab.encode())])
        assert ppa.cpio_last(rd,'first_stage_ramdisk/fstab.android-desktop').decode()==fstab
        initrd=w/'initrd.gz';initrd.write_bytes(gzip.compress(rd,mtime=0))
        if a.ab:
            # gbrunch's part of the initrd = everything after the stock vendor platform+dlkm and init_boot ramdisks.
            import inspect_recovery
            vb=parts['vendor_boot_a'];ib=parts['init_boot_a']
            with open(img,'rb') as f:
                f.seek(vb['offset']);v=f.read(vb['bytes']);f.seek(ib['offset']);ibh=f.read(ib['bytes'])
            page,vrs=struct.unpack_from('<II',v,12)[0],struct.unpack_from('<I',v,24)[0];hs=struct.unpack_from('<I',v,2096)[0]
            dtbs=struct.unpack_from('<I',v,2100)[0];tn,tes=struct.unpack_from('<II',v,2116)
            al=lambda x:(x+page-1)//page*page;roff=al(hs);toff=roff+al(vrs)+al(dtbs);stock=b''
            for i in range(tn):
                fsz,fo,ft=struct.unpack_from('<III',v,toff+i*tes)
                if ft!=2:stock+=v[roff+fo:roff+fo+fsz]
            stock+=ibh[4096:4096+struct.unpack_from('<I',ibh,12)[0]]
            n=len(inspect_recovery.decompress(stock).rstrip(b'\0'))
            assert rd[:n]==inspect_recovery.decompress(stock)[:n],'initrd does not start with the stock ramdisks'
            while rd[n]==0:n+=1
            assert rd[n:n+6]==b'070701'
            (w/'gbrunch-initrd.cpio').write_bytes(rd[n:])
            run('lz4','-l','-9','-f','-q',w/'gbrunch-initrd.cpio',w/'gbrunch-initrd.lz4')
            assert inspect_recovery.decompress(stock+(w/'gbrunch-initrd.lz4').read_bytes()).rstrip(b'\0')==rd.rstrip(b'\0')
            ppa.add_oem_file(compat,w/'gbrunch-initrd.lz4','/boot/gbrunch-initrd.lz4','vendor_file')
            ppa.add_oem_file(compat,T.parent/'profiles/common/oem/boot/gbrunch-slotsync.sh','/boot/gbrunch-slotsync.sh','vendor_file')
            (w/'mountpoint').write_text('GBBOOT (vfat) is mounted here by init.gbrunch.rc\n')
            ppa.add_oem_file(compat,w/'mountpoint','/gbboot/.mountpoint','vendor_file')
            ppa.add_oem_file(compat,T.parent/'profiles/common/oem/stubs/google_desktop_firmware_updater',
                             '/stubs/google_desktop_firmware_updater','system_file','0755')
            fst='    mount none /oem/fstab.android-desktop /vendor/etc/fstab.android-desktop bind\n'
            ppa.replace_oem_text(compat,'/init.gbrunch.rc',fst,fst+AB_RC_FWU)
            gblog='context=u:object_r:shell_data_file:s0\n'
            ppa.replace_oem_text(compat,'/init.gbrunch.rc',gblog,gblog+AB_RC_FS)
            ppa.replace_oem_text(compat,'/init.gbrunch.rc','service gbrunch.skipsetup ',AB_RC+'service gbrunch.skipsetup ')
            # With update_engine the stock SetupWizard can apply its mandatory OTA (tested on the Dragonfly, R2 -> 17068098
            # inside the wizard): keep the wizard instead of skipping it.
            ppa.replace_oem_text(compat,'/init.gbrunch.rc','on property:sys.boot_completed=1\n    start gbrunch.skipsetup\n',
                '# gbrunch.skipsetup is not started on A/B images: SetupWizard applies its mandatory update itself.\n')
            run('e2fsck','-fn',compat,stdout=subprocess.DEVNULL)
            rk=json.loads((a.assets/'native-assets.json').read_text()).get('replacement_kernel')
            if rk:
                k=subprocess.check_output(['mcopy','-i',espimg,'::/EFI/GBRUNCH/kernel','-'])
                assert hashlib.sha256(k).hexdigest()==rk['sha256'],'EFI kernel is not the profile replacement kernel'
                report['ab_kernel']={'path':'/EFI/GBRUNCH/kernel','release':rk['release'],'sha256':rk['sha256']}
            grub=ab_grub_cfg(subprocess.check_output(['mcopy','-i',espimg,'::/EFI/GBRUNCH/grub.cfg','-']).decode(),
                             '/EFI/GBRUNCH/kernel' if rk else None)
            (w/'grub.cfg').write_text(grub)
            report['ab']={'gbrunch_initrd_lz4_sha256':sha(w/'gbrunch-initrd.lz4'),'grub_cfg_sha256':sha(w/'grub.cfg')}
        report['fstab']=fstab
        # 6. Output: sparse copy, then write the three changed pieces.
        print('copying image...',flush=True)
        run('cp','--sparse=always',img,a.output)
        out=a.output.resolve();outesp='%s@@%d'%(out,esp['offset'])
        run('mcopy','-o','-i',outesp,initrd,'::/EFI/GBRUNCH/initrd.gz')
        if a.ab:run('mcopy','-o','-i',outesp,w/'grub.cfg','::/EFI/GBRUNCH/grub.cfg')
        for off,size,f in [(gb['offset'],gb['bytes'],compat),(GV,parts['GBVENDOR']['bytes'],odm)]:
            with open(out,'r+b') as o,open(f,'rb') as s:
                o.seek(off);b=s.read();o.write(b+bytes(size-len(b)) if f==odm else b)
        assert subprocess.check_output(['mcopy','-i',outesp,'::/EFI/GBRUNCH/initrd.gz','-'])==initrd.read_bytes()
        if a.ab:report['gbboot']=make_gbboot(out,w,parts,odm.stat().st_size)
    report['output_sha256']=sha(out);report['distribution']='local use only; contains Google bytes; do not upload'
    out.with_name(out.name+'.manifest.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k!='fstab'},indent=2))

if __name__=='__main__':main()
