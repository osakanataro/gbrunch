#!/usr/bin/env python3
"""Local, QEMU-only UEFI research image. Never accepts physical disk outputs.

Requires qemu-img, qemu-io, mcopy and lz4 in PATH and the adjacent asset kit.
Google partitions retain their exact extents and bytes, except the EFI partition
in the new image view. The original downloaded recovery is never written.
"""
import argparse, gzip, hashlib, json, pathlib, shutil, struct, subprocess
import tempfile, urllib.request, uuid, zipfile, zlib
from inspect_recovery import boot, gpt

# Official Lenovo Ruby recoveries, newest first (Google's production_recovery.json). They share the GPT.
# 16452207 and 16693588 also share the logical partitions in super and the kernel, the values that
# native-assets.json and native_vendor_in_vm.py pin. A newer build records what differs:
#   kernel              sha256 of boot_a's kernel (native-assets.json google_kernel_sha256 otherwise)
#   vendor_offset       vendor_a's byte offset (tools/lp_extents.py; 6289358848 otherwise)
#   vendor_dlkm_offset  vendor_dlkm_a's byte offset, where the stock first-stage GPU modules are read
#   modules             sha256 of those modules (native-assets.json 'modules' otherwise)
# 16833189 and 17068098 have rebuilt kernels (17068098: ACK fd96145aca67, ab16943297)
# 16833189 has a rebuilt kernel (ACK 0e2640c903c1, ab16560873) with the same KMI: every exported
# symbol CRC equals 16693588's, so modules built for 3938c8d97142 load on it unchanged.
RECOVERIES=[
    {'build':'17068098','id':'CL3B.260622.301.R2','date':'2026-12-07',
     'url':'https://dl.google.com/device/recovery/ruby-user/17068098/recovery.zip',
     'zip':'080aebdb4a0e823b9d3735c7334046cc49cc292fcb73609c34ab4cf377d250f3',
     'raw':'8e261724a752b5d9518b0ce845ae518e90458464610ac0138630eaaeb283b869',
     'kernel':'871aeb70510824a637ba1f0ea53f5948508d5a4ea9b83f81dbb0487b1c0a3da8',
     'vendor_offset':6290407424,'vendor_dlkm_offset':9010413568,
     'modules':{'drm_exec.ko':'688400495716ea79a8eb54e1eaf4c294c9c13094b3dbab29a8a7900698b84228',
                'drm_gpuvm.ko':'697b9240e862a708f7237f8445794e91b42022e2241755bed4b41e9ca025efa8',
                'drm_ttm_helper.ko':'8fe05c770654cf92fedc6ab69aae07c31835db35f99baa7ebb38b620bf3fe38c',
                'gpu-sched.ko':'444e241670fa1d882e7cee39b3e85ec1cbc3e38977afeb8a85528cc574579d85',
                'drm_suballoc_helper.ko':'c6fa621b98f69926b6d05506d6c17d08669381deb4babb50bb837b3d3e630ea0',
                'drm_buddy.ko':'182b599f3f0d40651fd28a9ad3e0e9d3e0a3087b1bf4be93c10adaedd412d47d',
                'drm_gpusvm_helper.ko':'90f4b0768d27f1c75baabffe751422b227f6a22812e1e443b7bfc2061c41101e',
                'intel-vsec.ko':'8a07a92e9d5f54fe2bffdb51d733e377c3cb1b97d5101128f9b41479eb773cd3',
                'drm_display_helper.ko':'dec4ea8b350910721edb1f7b03d43d79d66e6423ce1b178f39f44398e4c17fa8',
                'wmi.ko':'7889a9fd061fa083232be05d9ddcad8da616a060ce5a368fff8fa9d4d0f72ebb',
                'video.ko':'4c9fe6d826de94cbbe3e0e341fbcfe35b2781c06aafdd9162acaaaba04a4bffe',
                'i2c-algo-bit.ko':'66c554d170db9618a2d99f719aa42e52fe6525f365600d7f82a24641dd49e51e',
                'xe.ko':'693a296a1fb1a3c421c92d6d6ad4a696dd121db545cb36ca5ef942913f18a04b'}},
    # The same build made locally from 16833189 and Google's delta OTA 974a4aa3fef0c50640f44013b033290f659fc5ad
    # (ota_extractor, then tools/ota_to_raw.py). Slot a (boot_a, init_boot_a, vendor_boot_a, vbmeta_a, pvmfw_a
    # and every _a logical partition, at the same offsets) is byte-identical to the official 17068098 recovery;
    # slot b, KERN-B/ROOT-B, ota_recovery_a and metadata stay 16833189's (an OTA does not carry them).
    {'build':'17068098','id':'CL3B.260622.301.R2 (from delta OTA)','date':'2026-12-07','derived':True,
     'raw':'2a1c4e32f94e34176ee65a65c46571643c46501d997bb4f43866da546028e701',
     'kernel':'871aeb70510824a637ba1f0ea53f5948508d5a4ea9b83f81dbb0487b1c0a3da8',
     'vendor_offset':6290407424,'vendor_dlkm_offset':9010413568,
     'modules':{'drm_exec.ko':'688400495716ea79a8eb54e1eaf4c294c9c13094b3dbab29a8a7900698b84228',
                'drm_gpuvm.ko':'697b9240e862a708f7237f8445794e91b42022e2241755bed4b41e9ca025efa8',
                'drm_ttm_helper.ko':'8fe05c770654cf92fedc6ab69aae07c31835db35f99baa7ebb38b620bf3fe38c',
                'gpu-sched.ko':'444e241670fa1d882e7cee39b3e85ec1cbc3e38977afeb8a85528cc574579d85',
                'drm_suballoc_helper.ko':'c6fa621b98f69926b6d05506d6c17d08669381deb4babb50bb837b3d3e630ea0',
                'drm_buddy.ko':'182b599f3f0d40651fd28a9ad3e0e9d3e0a3087b1bf4be93c10adaedd412d47d',
                'drm_gpusvm_helper.ko':'90f4b0768d27f1c75baabffe751422b227f6a22812e1e443b7bfc2061c41101e',
                'intel-vsec.ko':'8a07a92e9d5f54fe2bffdb51d733e377c3cb1b97d5101128f9b41479eb773cd3',
                'drm_display_helper.ko':'dec4ea8b350910721edb1f7b03d43d79d66e6423ce1b178f39f44398e4c17fa8',
                'wmi.ko':'7889a9fd061fa083232be05d9ddcad8da616a060ce5a368fff8fa9d4d0f72ebb',
                'video.ko':'4c9fe6d826de94cbbe3e0e341fbcfe35b2781c06aafdd9162acaaaba04a4bffe',
                'i2c-algo-bit.ko':'66c554d170db9618a2d99f719aa42e52fe6525f365600d7f82a24641dd49e51e',
                'xe.ko':'693a296a1fb1a3c421c92d6d6ad4a696dd121db545cb36ca5ef942913f18a04b'}},
    {'build':'16833189','id':'CL3B.260622.286.R2','date':'2026-12-03',
     'url':'https://dl.google.com/device/recovery/ruby-user/16833189/recovery.zip',
     'zip':'dff4e338aa085ba0d0288dbf604dd40ac3c0f5eefd9ac8467a6c36df93fa8bd0',
     'raw':'a70a5aed786f31fcd5077f477bdb7c688ee81425afec59054618f5316859d91d',
     'kernel':'9a7bb131fdf0eb35334a8e17f5b8fa76cad10d6febcad528175f258ebfa67e71',
     'vendor_offset':6289358848,'vendor_dlkm_offset':9006219264,
     'modules':{'drm_exec.ko':'3c379aa9eef6bcde4a7d7e7e4615f52a8633f8aa5f0c090f74927b1e5ac8522b',
                'drm_gpuvm.ko':'bf782608fbd24db8ff2d60a6f92aefc39fba70e5b3e8188ec55055f59ec4a777',
                'drm_ttm_helper.ko':'2ccdac1d12bff78ac182958878f47a682d291d1d0c7d3c3d31347389d6a7022a',
                'gpu-sched.ko':'26aa7b493892bd745a0aa5311ee45efa8c414204978aacb87717170e14ca373c',
                'drm_suballoc_helper.ko':'40af7fad4d847838929b2925a617adac296720898537720843afa3d8f93bb79f',
                'drm_buddy.ko':'b46f13a6185b16b0d67af3a3455941665fd7bfcc455215c6c936226fa00b8a13',
                'drm_gpusvm_helper.ko':'809a1dbcf0eccf956f6187f8f5787dbbd2b7e72bb7a067668e44fe3a50f88bed',
                'intel-vsec.ko':'5a3a87a427aa5a7bd27324a47d955b880296006c76d43420b969273635a8f805',
                'drm_display_helper.ko':'286bf796d51c2905a45d62401227dcdbfb5165bbdb6392bc1f762fe09cde6735',
                'wmi.ko':'b42058c1c553cf5ee972afebd29c67fb2122237085197fecc9570befa9791866',
                'video.ko':'95580f565dcc880e899ce0a3e71620b069783e9a613df5b373826c8ab25e6e3e',
                'i2c-algo-bit.ko':'b553dc9aab9b211eef713a0aac36ee1df7bf4c090c494117a0347b7360821429',
                'xe.ko':'16b8f1131c5409427c788e05d93c6131eccb901f3ef8994450451ff9dadcdf1e'}},
    {'build':'16693588','id':'CL3B.260622.276.R5','date':'2026-11-06',
     'url':'https://dl.google.com/device/recovery/ruby-user/16693588/recovery.zip',
     'zip':'cea70d381666c62e4035bea46ed12d8e92711d0639d147a667adcdcd8122bfa1',
     'raw':'76af59a4419c61a380c12adb2567009dfd5631377cd4e2de7335c174b30b0121'},
    {'build':'16452207','id':'CL3B.260622.271.R1','date':'2026-10',
     'url':'https://dl.google.com/device/recovery/ruby-user/16452207/recovery.zip',
     'zip':'3c4dc7f636f29a1207e71d001fd2864aa20ce8354faecd2ef1ae47582b977f6c',
     'raw':'4f4490415d4db0721fa99ad10abd64b1b05c284b6c0e413907da948561de8c9e'},
]
# The external lab VM was only ever tested on 16693588; it keeps that build.
URL,ZIP_HASH,RAW_HASH=(next(r for r in RECOVERIES if r['build']=='16693588')[k] for k in ('url','zip','raw'))

def sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(8<<20),b''):h.update(b)
    return h.hexdigest()

def run(*args): subprocess.run([str(x) for x in args],check=True)

def cpio_file(name,data,inode):
    n=name.encode()+b'\0'
    fields=[inode,0o100644,0,0,1,0,len(data),0,0,0,0,len(n),0]
    b=b'070701'+b''.join(f'{v:08x}'.encode() for v in fields)+n
    b+=bytes(-len(b)%4);b+=data+bytes(-len(data)%4)
    n=b'TRAILER!!!\0';fields=[inode+1,0,0,0,1,0,0,0,0,0,0,len(n),0]
    t=b'070701'+b''.join(f'{v:08x}'.encode() for v in fields)+n
    return b+t+bytes(-len(t)%4)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    src=p.add_mutually_exclusive_group(required=True)
    src.add_argument('--download',action='store_true');src.add_argument('--recovery-zip',type=pathlib.Path)
    src.add_argument('--recovery-raw',type=pathlib.Path)
    p.add_argument('--output',type=pathlib.Path,required=True)
    p.add_argument('--cache',type=pathlib.Path,default=pathlib.Path('google-recovery-cache'))
    p.add_argument('--assets',type=pathlib.Path,default=pathlib.Path(__file__).resolve().parent)
    p.add_argument('--format',choices=['raw','qcow2'],default='raw')
    a=p.parse_args();out=a.output.absolute();assets=a.assets.resolve()
    if out.exists() or out.is_symlink() or str(out).startswith('/dev/'):
        p.error('Output must be a new regular file, never a device or existing path.')
    if not out.parent.is_dir():p.error('Output directory must already exist.')
    for t in ['qemu-img','qemu-io','mcopy','lz4']:
        if not shutil.which(t):p.error('Missing program: '+t)
    manifest=json.loads((assets/'manifest.json').read_text())
    for name,h in manifest['files'].items():
        if sha(assets/name)!=h:raise ValueError('Asset hash mismatch: '+name)
    a.cache.mkdir(parents=True,exist_ok=True)
    if a.recovery_raw:
        base=a.recovery_raw.resolve()
    else:
        z=a.recovery_zip.resolve() if a.recovery_zip else a.cache.resolve()/'ruby-recovery.zip'
        if not z.exists():
            tmp=z.with_suffix('.download')
            print('Downloading official recovery (~7.8 GB):',URL,flush=True)
            urllib.request.urlretrieve(URL,tmp);tmp.rename(z)
        if sha(z)!=ZIP_HASH:raise ValueError('Official recovery ZIP hash mismatch')
        base=a.cache.resolve()/'ruby-recovery.raw'
        if not base.exists():
            temporary=base.with_suffix('.extracting')
            with zipfile.ZipFile(z) as archive:
                candidates=[x for x in archive.infolist() if x.file_size==19069493760]
                if len(candidates)!=1:raise ValueError('Unexpected recovery ZIP layout')
                with archive.open(candidates[0]) as f,temporary.open('xb') as dest:
                    for b in iter(lambda:f.read(1<<20),b''):
                        if b.strip(b'\0'):dest.write(b)
                        else:dest.seek(len(b),1)
                    dest.truncate()
            temporary.rename(base)
    print('Verifying original raw recovery; this reads ~19 GB.',flush=True)
    if sha(base)!=RAW_HASH:raise ValueError('Official recovery raw hash mismatch')
    with base.open('rb') as f:
        parts=gpt(f);byname={x['name']:x for x in parts}
        f.seek(0);mbr=bytearray(f.read(512));header=bytearray(f.read(512))
        tlba,count,esz=struct.unpack_from('<QII',header,72)
        f.seek(tlba*512);table=bytearray(f.read(count*esz))
        blobs={}
        for name in ['boot_a','init_boot_a','vendor_boot_a','vbmeta_a']:
            x=byname[name];f.seek(x['offset']);blobs[name]=f.read(x['bytes'])
    with tempfile.TemporaryDirectory(prefix='gbrunch-lab-') as td:
        w=pathlib.Path(td)
        for name in ['boot_a','init_boot_a','vendor_boot_a']:boot(blobs[name],name,w)
        initrd=(w/'vendor_boot_a/fragment-0-platform.cpio').read_bytes()
        initrd+=(w/'vendor_boot_a/fragment-2-dlkm.cpio').read_bytes()
        initrd+=(w/'init_boot_a/ramdisk.cpio').read_bytes()
        initrd+=cpio_file('lib/modules/modules.load',b'# GBRUNCH: board-specific early loads suppressed\n',900000)
        initrd+=cpio_file('first_stage_ramdisk/fstab.android-desktop',(assets/'fstab.android-desktop').read_bytes(),900002)
        (w/'initrd.gz').write_bytes(gzip.compress(initrd,mtime=0))
        vb=blobs['vbmeta_a'];size=256+int.from_bytes(vb[12:20],'big')+int.from_bytes(vb[20:28],'big')
        cmd=' '.join(['rdinit=/init','root=/dev/ram0','console=ttyS0,115200',
            'earlycon=uart8250,io,0x3f8,115200','8250.nr_uarts=4','panic=0','loglevel=8',
            'ignore_loglevel','printk.time=1','printk.devkmsg=on','log_buf_len=8M','initcall_debug',
            'androidboot.init_log_level=debug','androidboot.hardware=android-desktop',
            'androidboot.hardware.platform=android-desktop','androidboot.slot_suffix=_a',
            'androidboot.force_normal_boot=1','androidboot.boot_part_uuid='+byname['boot_a']['guid'],
            'androidboot.vbmeta.size='+str(size),'androidboot.vbmeta.hash_alg=sha256',
            'androidboot.vbmeta.digest='+hashlib.sha256(vb[:size]).hexdigest(),
            'androidboot.vbmeta.device_state=unlocked','androidboot.verifiedbootstate=orange',
            'androidboot.veritymode=enforcing','androidboot.hypervisor.protected_vm.supported=0',
            'androidboot.vendor.apex.com.android.hardware.keymint.strongbox.desktop=none',
            'androidboot.init_rc=/oem/init.gbrunch.rc'])
        cfg='''set timeout=5
set default=0
serial --unit=0 --speed=115200
terminal_output console serial
menuentry 'GBRUNCH Android research boot (QEMU only)' {
 insmod smbios
 smbios --type=1 --get-string=4 --set=system_vendor
 if [ "$system_vendor" = "QEMU" ]; then
  linux /EFI/GBRUNCH/kernel CMDLINE
  initrd /EFI/GBRUNCH/initrd.gz
 else
  echo 'Use the separate HP diagnostic image on physical hardware.'
  echo 'Android graphics, security and firmware audit remain incomplete.'
  sleep 15
 fi
}
menuentry 'UEFI firmware settings' { fwsetup }
'''.replace('CMDLINE',cmd)
        (w/'grub.cfg').write_text(cfg)
        fat=w/'esp.fat';shutil.copyfile(assets/'esp-template.fat',fat)
        for file,dest in [(w/'boot_a/kernel','kernel'),(w/'initrd.gz','initrd.gz'),(w/'grub.cfg','grub.cfg')]:
            run('mcopy','-o','-i',fat,file,'::/EFI/GBRUNCH/'+dest)
        # Keep the original EFI partition extent and replace only its view bytes.
        esp=byname['EFI-SYSTEM'] if 'EFI-SYSTEM' in byname else next(x for x in parts if x['type_guid']=='c12a7328-f81f-11d2-ba4b-00a0c93ec93b')
        if fat.stat().st_size>esp['bytes']:raise ValueError('EFI template exceeds original EFI partition')
        compat=assets/'compat.ext4'
        start=(base.stat().st_size+1048575)//1048576*2048
        end=start+compat.stat().st_size//512-1;ts=(len(table)+511)//512;last=end+ts+1
        slot=next(i for i in range(count) if not any(table[i*esz:i*esz+16]))
        e=bytearray(esz);e[:16]=uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le
        e[16:32]=uuid.UUID('4ab7c001-7400-4bab-b412-43cbd52b9fb1').bytes_le
        struct.pack_into('<QQQ',e,32,start,end,0);e[56:70]='GBRUNCH'.encode('utf-16le')
        table[slot*esz:(slot+1)*esz]=e
        struct.pack_into('<Q',header,32,last);struct.pack_into('<Q',header,48,end)
        struct.pack_into('<I',header,88,zlib.crc32(table));struct.pack_into('<I',header,16,0)
        struct.pack_into('<I',header,16,zlib.crc32(header[:struct.unpack_from('<I',header,12)[0]]))
        bh=bytearray(header);struct.pack_into('<QQ',bh,24,last,1);struct.pack_into('<Q',bh,72,last-ts)
        struct.pack_into('<I',bh,16,0);struct.pack_into('<I',bh,16,zlib.crc32(bh[:struct.unpack_from('<I',bh,12)[0]]))
        struct.pack_into('<I',mbr,458,min(last,0xffffffff))
        view=w/'view.qcow2'
        run('qemu-img','create','-f','qcow2','-F','raw','-b',base,view,(last+1)*512)
        for name,offset,b in [('mbr',0,mbr),('header',512,header),('table',tlba*512,table),('backup-table',(last-ts)*512,table),('backup-header',last*512,bh)]:
            patch=w/(name+'.bin');patch.write_bytes(b)
            run('qemu-io','-f','qcow2','-c',f'write -s {patch} {offset} {len(b)}',view)
        for file,offset in [(compat,start*512),(fat,esp['offset'])]:
            # qemu-io command filenames use an owned space-free temporary copy.
            patch=w/(file.name+'.patch');shutil.copyfile(file,patch)
            run('qemu-io','-f','qcow2','-c',f'write -s {patch} {offset} {patch.stat().st_size}',view)
        if a.format=='raw':run('qemu-img','convert','-f','qcow2','-O','raw',view,out)
        else:shutil.copyfile(view,out)
        out.with_name(out.name+'.manifest.json').write_text(json.dumps({
            'scope':'QEMU-only experimental UEFI image; no working desktop',
            'original_recovery':str(base),'original_raw_sha256':RAW_HASH,
            'preservation':'All original GPT extents/GUIDs retained; original system/vendor/super bytes untouched. EFI replaced in output view only.',
            'output_format':a.format,'output_sha256':sha(out),'cmdline':cmd,
            'boot_gate':'GRUB SMBIOS manufacturer must equal QEMU; physical HP uses separate diagnostics',
            'userdata_encryption':'Disabled in VM diagnostic fstab only',
            'remaining':'Graphics, software-security VINTF/SELinux, bare-metal firmware audit and HP drivers'
        },indent=2)+'\n')
    print('Prepared research image:',out,flush=True)

if __name__=='__main__':main()
