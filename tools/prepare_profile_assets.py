#!/usr/bin/env python3
"""Derive a hardware-profile asset directory from an existing GBRUNCH asset kit.

The source kit is read-only. A NEW output directory receives a copy with:
  * pinned linux-firmware GPU files added to the initramfs firmware list,
  * pinned Wi-Fi/Bluetooth firmware written into a copy of compat.ext4 (/oem/firmware),
  * native-grub.cfg admission regenerated from googlebook_boot_menu.PROFILES,
  * native-assets.json file hashes updated and a profile record added,
  * with --kernel DIR (tools/build_profile_kernel.py output): the profile's replacement kernel, its
    first-stage modules (manifest 'modules', read by the kit's assembler instead of extracting Google's)
    and its other modules in /oem/modules, loaded by init.gbrunch.rc in dependency order.
Use the output with assemble_native_android.py --assets OUTPUT.
No Google recovery bytes are read or written, and no block devices are touched.
"""
import argparse,base64,gzip,hashlib,io,json,os,pathlib,tarfile,re,shutil,subprocess,sys,tempfile,urllib.request
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent))
import googlebook_boot_menu
from googlebook_boot_menu import smbios_gate
from build_profile_kernel import module_closure

COMMIT='788aadc8f73d93908cf8545b2fc770fb6580a3f2'  # same linux-firmware commit as download_hp_radio_firmware.py
SOURCE='https://gitlab.com/kernel-firmware/linux-firmware/-/raw/'+COMMIT+'/'
FIRMWARE_LABEL='u:object_r:vendor_firmware_file:s0'
BASE_COMPAT='77cb6ec0e399a944a020b5d7d55d03dbd1bb5a2ba01012be91d315987ab69722'  # tested V7 compat.ext4
# Fixed e2fsprogs clock so the derived compat.ext4 is byte-reproducible and can be
# pinned in dualboot_installer.COMPAT_HASHES (2025-10-10T05:00:00Z, close to the V7 build).
FAKE_TIME='1760072400'
# Debian packages used as pinned firmware sources (entries with 'deb' and 'member').
DEBS={
 'firmware-sof-signed':{'url':'https://deb.debian.org/debian/pool/non-free-firmware/f/firmware-sof/firmware-sof-signed_2026.09.2-1_all.deb',
                        'sha256':'eb9ff4928b739ae88e63261839299951a66b27a01e573622e0213ac14f0aa609'},
}
# Extra logger capture: backlight sysfs and ALSA state, for brightness/audio bring-up.
LOGGER_ANCHOR='''    capture "$n-wifi.txt" dumpsys -t 5 wifi
'''
LOGGER_CAPTURE='''    capture "$n-backlight-audio.txt" sh -c 'for d in /sys/class/backlight/*; do echo "== $d"; for f in type max_brightness brightness actual_brightness bl_power; do echo "$f=$(cat $d/$f)"; done; done; cat /proc/asound/cards /proc/asound/pcm; ls -l /dev/snd; dumpsys -t 5 media.audio_flinger | head -200; dumpsys -t 5 media.audio_policy | head -200'
    capture "$n-audio-logcat.txt" sh -c 'logcat -b all -d -v threadtime | grep -iE "audio|dras|APM_|soundcard|hal_?config|sofhdadsp|sof-hda|tinyalsa|mixer|alsa" | tail -c 1048576'
    capture "$n-audio-kernel.txt" sh -c 'dmesg | grep -iE "cs35l41|cs_dsp|sof-audio|snd_hda|alc269|ehdaudio|hdac|skl_hda" | tail -c 262144'
    capture "$n-camera.txt" sh -c 'dmesg | grep -iE "ipu6|hi556|int3472|ov01|ovti|isys" | tail -60; ls -l /sys/bus/i2c/drivers/hi556 /sys/bus/platform/drivers/int3472-discrete /sys/bus/pci/drivers/intel-ipu6 2>&1; ls -lZ /dev/dma_heap /dev/video* /dev/media* /dev/v4l-subdev* 2>&1; for v in /sys/class/video4linux/*; do echo "$v $(cat $v/name)"; done; dumpsys -t 5 media.camera | head -150; p=$(pidof android.hardware.camera.provider@2.7-service-legacy-wrapper); [ -n "$p" ] && top -b -n 1 -H -p $p | head -30; logcat -b main,system -d -v threadtime -s gbcam:V libcamera:V gbrunch-camera:V camera_hal_adapter_AidlCameraProvider:V camera_hal_adapter_AidlCameraService:V CameraService:V CameraProviderManager:V | tail -c 393216'
    capture "$n-battery.txt" sh -c 'dumpsys -t 5 battery; for d in /sys/class/power_supply/*; do echo "== $d -> $(readlink -f $d)"; for f in type online status capacity; do echo "$f=$(cat $d/$f)"; done; done'
'''
PROFILE_DIR=pathlib.Path(__file__).resolve().parents[1]/'profiles'
# Every profile: skip Google's SetupWizard on a fresh install (profiles/common/gbrunch-skip-setup.sh explains why).
# The script exits at once when the foreground user has finished setup, or when GBLOG holds keep-setupwizard.
SKIP_SETUP_SCRIPT=PROFILE_DIR/'common'/'gbrunch-skip-setup.sh'
# Every profile: GBLOG (256 MiB FAT) is never cleaned by the base logger, so it filled up (Dragonfly: 12 runs, 259 MB)
# and every log stopped, including Power-Logs (2026-12-06). Before creating its run directory (which fails on a full
# GBLOG), the logger now deletes the oldest Android-Logs runs until at most 5 remain and at least 40 MiB is free
# (a run takes up to 24 MiB). Deletions are listed in GBLOG/log-rotation.txt (kept under 64 KiB).
LOGGER_ROTATE_ANCHOR='mkdir -p "$base" || exit 1\n'
LOGGER_ROTATE=r"""rotlog=/oem/logs/log-rotation.txt
[ "$(stat -c %s "$rotlog" 2>/dev/null || echo 0)" -lt 65536 ] || { tail -c 32768 "$rotlog" > "$rotlog.tmp"; mv "$rotlog.tmp" "$rotlog"; }
for old in $(ls "$base" 2>/dev/null | grep -E '^run-[0-9]' | sort); do
    runs_now=$(ls "$base" 2>/dev/null | grep -E '^run-[0-9]' | wc -l)
    free_now=$(df -k /oem/logs 2>/dev/null | awk 'END {print $4}')
    # The logger's domain may not statfs the FAT (df prints only its header): estimate from the 256 MiB size.
    case "$free_now" in ''|*[!0-9]*) free_now=$((262144 - 4096 - $(du -sk /oem/logs 2>/dev/null | awk '{print $1+0}'))) ;; esac
    [ "$runs_now" -le 5 ] && [ "$free_now" -ge 40960 ] && break
    rm -rf -- "/oem/logs/Android-Logs/$old"
    echo "$(date '+%Y-%m-%d %H:%M:%S') removed $old (runs $runs_now, freeKiB $free_now)" >> "$rotlog"
done
sync
"""
SKIP_SETUP_RC='''
service gbrunch.skipsetup /system/bin/sh /oem/gbrunch-skip-setup.sh
    user shell
    group shell system
    seclabel u:r:shell:s0
    disabled
    oneshot

on property:sys.boot_completed=1
    start gbrunch.skipsetup
'''
# The compat init.gbrunch.rc forces four HWC colour properties at early-init. Two of them made Night Light
# far too strong (deep red-orange) because the CTM was applied to gamma-encoded pixels:
# - use_log_gamma_lut false: without it the HWC falls back from LOG_GAMMA_LUT to the CRTC GAMMA_LUT and applies
#   the matrix correctly; works on i915 (Surface Pro 7) and xe (Dragonfly G4), 2026-12-12.
# - enable_color_pipeline false: only for profiles whose kernel has the plane COLOR_PIPELINE (Google's kernel).
#   On the Surface Pro 7 i915 the HWC then rejects every plane ("does not support COLOR_PIPELINE") and the screen
#   stays black.
# force_color_mode 7 (sRGB) and persistent_hdr false stay: Ruby's values (13, true) wash out these SDR panels.
HWC_LOG_GAMMA_RC='    setprop vendor.hwc.use_log_gamma_lut false\n'
HWC_COLOR_PIPELINE_RC='    setprop vendor.hwc.drm.enable_color_pipeline false\n'
RC_RENAME_ANCHOR='import /vendor/etc/init/android.hardware.power-service.pixel-libperfmgr.rc\n'
RC_RENAMED_IMPORTS=('import /vendor/etc/init/android.hardware.power-service.desktop.rc\n'
                    'import /vendor/etc/init/android.hardware.thermal-service.desktop.rc\n'
                    'import /vendor/etc/init/thermal-symlinks-desktop.rc\n')
INIT_ANCHOR='''    mount none /oem/weaver-manifest.xml /vendor/etc/vintf/manifest/android.hardware.weaver-service.android-desktop.xml bind
'''
# target: 'initrd' -> /lib/firmware in the generated ramdisk (needed before /oem mounts),
#         'oem'    -> /oem/firmware (init.gbrunch.rc sets firmware_class.path there),
#         'license'-> licenses/ in the asset directory.
PROFILES={
 # Microsoft Surface Pro 7 (Ice Lake). Needs the profile's replacement kernel (profiles/surface-pro-7/kernel.json,
 # tools/build_profile_kernel.py --compile; pass --kernel DIR): Gen11 graphics (i915) and AVX-VNNI emulation are not
 # possible with Google's kernel. No stock (Ruby vendor_dlkm) module can load on it, so every module comes from
 # the kernel build: the GPU closure in the first-stage ramdisk, the rest in /oem/modules via init.gbrunch.rc.
 # Hardware not yet booted; firmware names from the drivers' MODULE_FIRMWARE declarations and linux-surface.
 'surface-pro-7':{
  'board':'Surface Pro 7',
  'compat_sha256':'c4eca659963368cda01621cb848a97140139aee33d1bcae8c8f751a2fa283dd9',  # + HWC colour (use_log_gamma_lut kept at Ruby's value) + kernel 6.18.21-gbrunch-sp7 modules + firmware + DRAS audio (speaker, internal mic, 3.5 mm jack) + iptsd + tinymix + sys.use_memfd + IPU4P camera (ov5693/ov8865, libcamera softISP; firmware local-only) + density 240 + camera fixes (sensor delays, native orientation, 10 ms flicker period, HAL log-levels file, ov8865 SCLK pixel rate, V4L2/DelayedControls debug (logger log-levels file) + periodic kernel log, ov8865 fine gain, ISYS dyndbg, filtered kernel log, IPU4P unpacked RAW only), binned max width, full-width source, debug off, SetupWizard skip, power drivers (pmc_core, RAPL, int340x) + powerlog + suspend_notifier + dw9719 suspend fix + PM kernel log + IPTS input exclusion + log rotation + pen latency (IPTS idle poll 16 ms, SF durations 10.5 ms, iptsd nice -10) + pen tilt log (Pen-Logs) + 16833189+ power/thermal HAL rc names + iptsd DFT diagnostics + adb tuning entry (temporary)
  'kernel':True,
  'stock_modules':False,
  'evidence':'kernel 6.18 driver tables (i915 ICL, iwlwifi QuZ, surface_aggregator_registry sp7, surface_gpe DMI) and linux-surface; no device log yet',
  # androidboot.gbrunch_kernel: marks a build that carries this replacement kernel (boot menu admission, ro.boot.gbrunch_kernel).
  # dsp_driver=3: SOF (snd_soc_avs would otherwise claim the Ice Lake DSP). Note that options for modules loaded by init's
  # insmod are NOT taken from the kernel command line (only modprobe does that); the Pro 7 needs none (no DMIC).
  'cmdline_append':'androidboot.gbrunch_kernel=gbrunch-sp7 snd_intel_dspcfg.dsp_driver=3',
  # GRUB menu: the firmware text console is tiny at 2736x1824 (32 px looked no larger on the Surface Pro 2017); 64 px.
  'grub_font_px':64,
  'logger_capture':True,
  # Touchscreen/pen: iptsd (surface/build-iptsd.sh, --surface WORK/out) under /oem/surface, started by the wrapper
  # below once ipts.ko has created the IPTS hidraw device. It runs in the shell domain (like the GBRUNCH logger) as
  # uid system with groups uhid/input, which own the device nodes, so no CAP_DAC_OVERRIDE is needed; the rules give
  # that domain the IPTS hidraw node, /dev/uinput and the /oem/surface binaries.
  'oem_files':[('surface/iptsd.sh','vendor_configs_file'),('surface/audiodump.sh','vendor_configs_file'),
               # Pen tilt check: GBLOG/Pen-Logs/pen-DATE.txt, raw stylus events for 30 min (service gbrunch.pentilt).
               ('surface/pentilt.sh','vendor_configs_file'),
               # Battery diagnostics: GBLOG/Power-Logs/power-DATE-{trace,detail}.txt (service gbrunch.powerlog).
               ('power/powerlog.sh','vendor_configs_file'),
               # InputReader ignores the kernel IPTS inputs, whose removal on suspend aborted every suspend (file comment).
               ('input/excluded-input-devices.xml','vendor_configs_file'),
               # DRAS: Ruby's HAL config names the sofrt5682 card and never finds it ("internal card not found", device
               # log 2026-11-10); these point it at the SOF HDA generic card like the Dragonfly profile does.
               ('audio/hal_audio.xml','vendor_configs_file'),('audio/audio_config.xml','vendor_configs_file'),
               ('audio/mixer_paths.xml','vendor_configs_file')],
  'init_binds':[('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_default.xml'),
                ('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_alc5682i_tas2563rppr.xml'),
                ('/oem/audio/audio_config.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/audio_config.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/mixer_paths.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/mixer_paths.xml'),
                ('/oem/input/excluded-input-devices.xml','/vendor/etc/excluded-input-devices.xml'),
                ('/vendor/firmware/intel/ipu/ipu4p_fw.bin','/oem/firmware/intel/ipu/ipu4p_fw.bin'),
                ('/oem/camera/lib64','/vendor/lib64/libcamera')],
  # qemu.sf.lcd_density: the base init sets 160 (HP 15.6" 1080p); the SP7 panel is 12.3" 2736x1824 (267 dpi), where 160
  # makes text and the 10dp scrollbar overlay about 60 % of their intended size. 240 gives a 1824x1216dp desktop.
  # Pen latency: SurfaceFlinger wakes 15.7 ms before vsync when debug.sf.*.duration are unset (the GBLOG
  # SurfaceFlinger dump, 2026-12-06). 10.5 ms (the Pixel value for 60 Hz) shows a frame about 5 ms sooner; the
  # earlyGl pair covers GPU (client) composition, which this display uses with more than one layer.
  'init_early':['setprop ro.hardware.camera gbrunch','setprop qemu.sf.lcd_density 240',
                'setprop debug.sf.late.sf.duration 10500000','setprop debug.sf.late.app.duration 16600000',
                'setprop debug.sf.early.sf.duration 10500000','setprop debug.sf.early.app.duration 16600000',
                'setprop debug.sf.earlyGl.sf.duration 10500000','setprop debug.sf.earlyGl.app.duration 16600000'],
  # surface/build-iptsd.sh output (iptsd v3.1.1, static Android x86_64; hashes printed by the script, reproducible).
  # bin/ is executed by the gbrunch.iptsd service (shell domain, rule execute_no_trans on vendor_file); etc/ and
  # share/iptsd are read as /oem/surface/etc/iptsd.conf and the device presets.
  'oem_surface':[
   {'file':'bin/iptsd','sha256':'05320559617e9593cad25f49e0be954fb24fff34e0f73d1c9951b9fe41c7d033','mode':'0755'},
   {'file':'bin/iptsd-check-device','sha256':'ab21d2ce68d90f24348690e75e59de63a96932c3cd5c09da79d76e1d819adef3','mode':'0755'},
   {'file':'bin/tinymix','sha256':'dcbd096ee40f8d929fff05582483717f6019935bb6242d3135d8266a304b92d5','mode':'0755'},  # surface/build-tinymix.sh
   {'file':'licenses/tinyalsa-NOTICE.txt','sha256':'1401e1769d37424806c1f453124a7220b7fe544c82cdc68d3137c64451baf61e'},
   {'file':'etc/iptsd.conf','sha256':'c12573855d7ea300643f83e46950abc55874a4e74b6f382a4bc6f90ce6c23d9b','label':'vendor_configs_file'},
   {'file':'licenses/CLI11-LICENSE','sha256':'cfc76368aef8f51868fa1cda6bcfa26e583406a4cf8e48e725e7624df24d8855'},
   {'file':'licenses/GSL-LICENSE','sha256':'4c21dc82a1c7186ea754fd59d504c00947953a3401fe8e24eaa44109ef8e2555'},
   {'file':'licenses/README.txt','sha256':'9a3701bba308d2acedf67b96bbc58e47f8faf13f80adc45a1b140d76a53bab20'},
   {'file':'licenses/eigen-COPYING.APACHE','sha256':'03379001a7b12a2ec997a25554247d985270b353c10d5bafee9ac8d6519820b7'},
   {'file':'licenses/fmt-LICENSE','sha256':'07580f2a3b35709ce703d523f447b242f6dfec7582a8c0df102c7fa2849375f8'},
   {'file':'licenses/inih-LICENSE.txt','sha256':'9ae3b39e83e9158e44b67733baa3bb2d84e80efdcfb14a5820210a42c7abdf7f'},
   {'file':'licenses/iptsd-LICENSE.txt','sha256':'8177f97513213526df2cf6184d8ff986c675afb514d4e68a404010521b880643'},
   {'file':'licenses/spdlog-LICENSE','sha256':'d678c20826e1392578508e1c78649a1e3c31bda05ef4388d967dbd654461b140'},
   {'file':'share/iptsd/surface-book-1.conf','sha256':'0f4af10e49501a9d5fabde4015f603aea16c36d3aa0bb75ad8e5c8b9d96cefd2','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-book-2-13.conf','sha256':'a53631adec91f6780bfa424d67e1a8daef01431e4765699e296eb7578022f670','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-book-2-15.conf','sha256':'8887c26d5466c60bdc78a5e899455537054072ff145e921ee54b3e4f2ab8c758','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-laptop-1+2.conf','sha256':'845cc4d3a28f2ba39c6aee4e3cc873e96c640f7f1ae2e97be2e5a0d69d48d5aa','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-laptop-studio-2.conf','sha256':'90eefcebe5ff5b99adfc6e435f4bfa295f6bfa5e6e8dc30aa84503cd10b232f5','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-pro-4-a.conf','sha256':'b0402a324c4787ed1b6ae2a07a1ce9ccb8a2ada5f9ec64fdebe320adc1936a5d','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-pro-4-b.conf','sha256':'d3cb133912f4f6d704d9fd5a5d3641b33f24e5865bf26f5361e5dc414500297a','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-pro-4-c.conf','sha256':'61e18beb1b18e7ba5cdc5921238cb18af302a36b9cdb2462d3e81f2bd408651b','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-pro-5.conf','sha256':'86f65a8ddb230a5013585650e0948c2a083dcd815f5d14a4160d84ccd2d0a850','label':'vendor_configs_file'},
   {'file':'share/iptsd/surface-pro-6.conf','sha256':'b2fd2676f745cd8949f2dbd8a8bf2800a275ac89c2dde199505190afe8ae8bd8','label':'vendor_configs_file'},
  ],
  'policy_rules':[
   ('shell','hidraw_device','chr_file','open,read,write,ioctl,getattr'),
   ('shell','uhid_device','chr_file','open,read,write,ioctl,getattr'),
   ('shell','vendor_file','file','execute,execute_no_trans,open,read,getattr,map'),
   ('shell','vendor_file','dir','search,read,open,getattr'),
   ('shell','vendor_configs_file','file','open,read,getattr,map'),
   ('shell','kmsg_device','chr_file','open,write,getattr'),
   # gbrunch.powerlog: read-only power state; shell already reads sysfs, batteryinfo, mem_sleep and cpu.
   ('shell','sysfs_thermal','dir','search,read,open,getattr'),
   ('shell','sysfs_thermal','file','open,read,getattr'),
   ('shell','sysfs_thermal','lnk_file','read,getattr'),
   ('shell','sysfs_suspend_stats','dir','search,read,open,getattr'),
   ('shell','sysfs_suspend_stats','file','open,read,getattr'),
   ('shell','sysfs_power','file','open,read,getattr'),
   ('shell','sysfs_wakeup','dir','search,read,open,getattr'),
   ('shell','sysfs_wakeup','file','open,read,getattr'),
   ('shell','sysfs_wakeup','lnk_file','read,getattr'),
   # gbrunch.audiodump (uid audio): the ALSA control node and /proc/asound for the mixer dump.
   ('shell','audio_device','chr_file','open,read,write,ioctl,getattr'),
   ('shell','audio_device','dir','search,read,open,getattr'),
   ('shell','proc_asound','file','open,read,getattr'),
   ('shell','proc_asound','dir','search,read,open,getattr'),
   # init binds the locally supplied IPU4P firmware over its /oem placeholder.
   ('init','vendor_firmware_file','file','mounton'),
  ],
  'init_post_fs_data':['start gbrunch.iptsd','start gbrunch.audiodump','mkdir /data/vendor/camera 0775 system camera'],
  # GBLOG snapshots for the touch stack (no shell on the device): kernel messages of ipts/iptsd, the hidraw and
  # uinput nodes with labels, the input device names (uinput "IPTS Touchscreen"/"IPTS Stylus" when iptsd runs),
  # the gbrunch.iptsd service state and SELinux denials of the shell domain.
  # live-kernel.txt: the last 512 KiB of the kernel log without the per-frame ISYS debug lines (SOF/EOF, buffer
  # queueing, capture responses), rewritten every 5 s from the first snapshot on, so events
  # between snapshots (camera stream errors) survive when GBLOG is collected right after a test. The loop ignores
  # SIGTERM/SIGHUP: on the device a background dmesg -w and then this loop were terminated about 30 s after boot.
  'logger_extra':'''    [ -n "$kfollow" ] || { ( trap "" TERM HUP; while :; do dmesg | grep -vE "sof_event|eof_event|sof: |eof: |buffer|queue buf|iova|output pin 0: buffer|index:|get buffer list|send_token: STREAM_CAPTURE$|FW resp .. (STREAM_CAPTURE_ACK|STREAM_CAPTURE_DONE|PIN_DATA_READY|FRAME_SOF|FRAME_EOF)" | tail -c 524288 > "$run/live-kernel.tmp" && mv "$run/live-kernel.tmp" "$run/live-kernel.txt"; sleep 5; done ) & kfollow=$!; echo "LIVE_KERNEL pid=$kfollow" >> "$status"; }
    capture "$n-camera.txt" sh -c 'dmesg | grep -iE "ipu|ov5693|ov8865|ov7251|dw9719|int3472|INT33BE|INT347|isys|csi" | grep -vE "sof_event|eof_event" | tail -160; echo "== csi2 sof/eof events: $(dmesg | grep -c sof_event) sof, $(dmesg | grep -c eof_event) eof; last:"; dmesg | grep -E "sof_event|eof_event" | tail -6; ls -lZ /oem/firmware/intel/ipu /vendor/firmware/intel/ipu /dev/video* /dev/media* /dev/v4l-subdev* 2>&1 | head -40; for v in /sys/class/video4linux/*; do echo "$v $(cat $v/name)"; done | head -20; dumpsys -t 5 media.camera | head -120; logcat -b main,system -d -v threadtime -s libcamera:V gbrunch-camera:V camera_hal_adapter_AidlCameraProvider:V CameraService:V CameraProviderManager:V | tail -c 262144'
    capture "$n-audio-controls.txt" sh -c 'logcat -d -s gbrunch-audiodump:V | tail -c 393216'
    capture "$n-touch.txt" sh -c 'dmesg | grep -iE "ipts|hidraw|uinput" | tail -60; echo "== gbrunch-iptsd (logcat)"; logcat -d -s gbrunch-iptsd:V | tail -80; echo "== /dev nodes"; ls -lZ /dev/hidraw* /dev/uinput 2>&1; echo "== input devices"; for d in /sys/class/input/input*; do echo "$d $(cat $d/name 2>/dev/null)"; done; echo "== service"; getprop init.svc.gbrunch.iptsd; ps -AZ | grep -E "iptsd|PID"; echo "== avc (kernel)"; dmesg | grep -E "avc:.*scontext=u:r:shell" | tail -40; echo "== avc (logcat)"; logcat -b events -d | grep -E "avc:.*scontext=u:r:shell" | tail -40; echo "== dumpsys input"; dumpsys -t 5 input | head -120'
''',
  'init_append':'''
service gbrunch.iptsd /system/bin/sh /oem/surface/iptsd.sh
    class late_start
    user system
    group system uhid input
    # nice -10 like inputflinger's threads: pen frames are not delayed behind app work under load.
    priority -10
    seclabel u:r:shell:s0
    disabled

# Tuning entry (temporary): the adb shell may set debug.* properties; a new value restarts iptsd, which then
# reads /data/local/tmp/iptsd.conf when present (surface/iptsd.sh).
on property:debug.gbrunch.iptsd.restart=*
    restart gbrunch.iptsd

service gbrunch.powerlog /system/bin/sh /oem/power/powerlog.sh
    class late_start
    capabilities SYSLOG
    user shell
    group shell system log readproc
    seclabel u:r:shell:s0
    disabled
    oneshot

# Group input: read access to the iptsd uinput stylus node for getevent.
service gbrunch.pentilt /system/bin/sh /oem/surface/pentilt.sh
    class late_start
    user shell
    group shell input log
    seclabel u:r:shell:s0
    disabled
    oneshot

# pm_debug_messages: the kernel log names the wakeup source or step that aborts a suspend
# (powerlog copies those lines to Power-Logs/power-DATE-kernel.txt).
on property:sys.boot_completed=1
    write /sys/power/pm_debug_messages 1
    start gbrunch.powerlog
    start gbrunch.pentilt

service gbrunch.audiodump /system/bin/sh /oem/surface/audiodump.sh
    class late_start
    user audio
    group audio
    seclabel u:r:shell:s0
    disabled
    oneshot

on boot
    wait /sys/bus/i2c/drivers/ov5693/i2c-INT33BE:00 15
    wait /sys/bus/i2c/drivers/ov8865/i2c-INT347A:00 5
    restart vendor.camera-provider-2-7-legacy-wrapper
''',
  'vendor_files':[
   {'path':'lib64/hw/camera.gbrunch.so','camera_src':'vendor/camera.gbrunch.so',
    'sha256':'1b93099a7dab6a9cd4a583390930bfe8484219070c78d2a1d255610df502ae8e','template':'/lib64/hw/camera.libcamera_hal_base.so'},
   {'path':'firmware/intel/ipu/ipu4p_fw.bin','local':'intel/ipu/ipu4p_fw.bin','bytes':3960832,
    'sha256':'ff2c36cc81a5c726508b22970c2e2538ff06107dc5a72c93401403c227e5157f','template':'/firmware/intel/ipu/ipu6ep_fw.bin',
    'fetch':'run surface/fetch-ipu4p-firmware.sh WORK and pass --local-files WORK/out (Microsoft firmware, not redistributable)'},
   # DRAS fallback paths /vendor/etc/{audio_config,mixer_paths,volume_curves}.xml (absent in Ruby's vendor).
   {'path':'etc/audio_config.xml','src':'vendor/etc/audio_config.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/mixer_paths.xml','src':'vendor/etc/mixer_paths.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/volume_curves.xml','copy_from':'/etc/audio/sof-rt5682_alc5682ivs_tas2563/volume_curves.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'overlay/GbrunchScrollbarOverlay.apk','src':'../hp-dragonfly-g4/vendor/overlay/GbrunchScrollbarOverlay.apk',
    'sha256':'a6c790663bdac1b22f4677cc074b0906e22dd51d9b2624b01c718b843926281e','template':'/overlay/framework-res__ruby__auto_generated_rro_vendor.apk'},
  ],
  # 'module' entries are expanded to their dependency closure from the kernel build's modules.dep.
  # early-init: ACPI platform devices (SAM on the LPSS UART, buttons). post-fs-data: PCI/USB devices and audio;
  # the HDA codecs and the machine driver are loaded before the SOF PCI driver because request_module() has no
  # usable modprobe here (Google's would look in vendor_dlkm).
  'oem_modules':[
   {'module':'surface_aggregator_registry','stage':'early-init'},
   {'module':'surface_aggregator_hub','stage':'early-init'},
   {'module':'surface_battery','stage':'early-init'},
   {'module':'surface_charger','stage':'early-init'},
   {'module':'surface_platform_profile','stage':'early-init'},
   {'module':'surface_gpe','stage':'early-init'},
   {'module':'surface_hotplug','stage':'early-init'},
   {'module':'soc_button_array','stage':'early-init'},
   {'module':'iwlmvm','stage':'post-fs-data'},
   {'module':'btusb','stage':'post-fs-data'},
   # The SOF HDA generic board always has dmic01/dmic16k links and waits for the "dmic-codec" component even with no
   # DMIC in the NHLT; without snd-soc-dmic the card stayed in "deferred probe pending" (device log 2026-11-10).
   {'module':'snd_soc_dmic','stage':'post-fs-data'},
   {'module':'snd_hda_codec_alc269','stage':'post-fs-data'},
   {'module':'snd_hda_codec_intelhdmi','stage':'post-fs-data'},
   {'module':'snd_soc_skl_hda_dsp','stage':'post-fs-data'},
   {'module':'snd_sof_pci_intel_icl','stage':'post-fs-data'},
   {'module':'sdhci_pci','stage':'post-fs-data'},
   {'module':'ipts','stage':'post-fs-data'},
   # Cameras: INT3472 (sensor power GPIOs), sensors and the focus motor, then the IPU (its ipu-bridge builds the
   # sensor graph from ACPI and requests the firmware at probe).
   {'module':'intel_skl_int3472_discrete','stage':'post-fs-data'},
   {'module':'ov5693','stage':'post-fs-data'},
   {'module':'ov8865','stage':'post-fs-data'},
   {'module':'dw9719','stage':'post-fs-data'},
   {'module':'intel_ipu6','stage':'post-fs-data'},
   # Add 'args':'dyndbg=+p' (kernel patch 0021) for the ISYS debug messages (stream setup, output pin format, D-PHY
   # timing, CSI-2 SOF/EOF per frame) in dmesg; the periodic live-kernel.txt leaves out the per-frame lines. They
   # found the rear camera's packed-RAW stall (kernel patch 0024).
   {'module':'intel_ipu6_isys','stage':'post-fs-data'},
   # USB Ethernet adapters (RTL8153 docks, ASIX, CDC): registered at boot so a later hot-plug binds; with Google's
   # kernel ueventd loaded these from vendor_dlkm by modalias, which cannot work for this kernel's modules.
   {'module':'r8152','stage':'post-fs-data'},
   {'module':'cdc_ether','stage':'post-fs-data'},
   {'module':'cdc_ncm','stage':'post-fs-data'},
   {'module':'ax88179_178a','stage':'post-fs-data'},
   {'module':'asix','stage':'post-fs-data'},
   # Power management (Ruby loads these from vendor_dlkm; Google's builds cannot load on this kernel): the PMC driver
   # (S0ix quirks, SLP_S0 residency), RAPL power limits (powercap; Ruby's init.device-x86.rc opens them to the
   # power HAL), package temperature, TCC offset cooling and the DPTF/processor thermal devices (Ice Lake 8086:8a03).
   {'module':'intel_pmc_core','stage':'post-fs-data'},
   {'module':'intel_pmc_core_pltdrv','stage':'post-fs-data'},
   {'module':'intel_rapl_msr','stage':'post-fs-data'},
   {'module':'x86_pkg_temp_thermal','stage':'post-fs-data'},
   {'module':'intel_tcc_cooling','stage':'post-fs-data'},
   {'module':'processor_thermal_device_pci_legacy','stage':'post-fs-data'},
   {'module':'int3400_thermal','stage':'post-fs-data'},
   {'module':'int3403_thermal','stage':'post-fs-data'},
   {'module':'fan','stage':'post-fs-data'},
   # /dev/suspend_notifier (kernel patch 0025) for Ruby's suspend_notification_service (class hal, starts after
   # post-fs-data); without it the service exited at boot and suspend_diagnostics waited for it (log 2026-12-05).
   {'module':'suspend_notifier','stage':'post-fs-data'},
  ],
  # Cameras (IPU4P, kernel patches 0007-0020): the GBRUNCH libcamera stack (camera/build.sh, --camera WORK/out) with the
  # Surface configuration from profiles/surface-pro-7/camera (front OV5693, rear OV8865, CC0 tuning from the IPU4P work).
  # libcamera-base.so, libcamera.so, libcamera-hal.so, ipa_softisp.so from camera/build.sh with patches 0001-0007 (0002 ov5693/ov8865 sensor delays: steady
  # AGC; 0003 frames kept in the sensor's native orientation, which the HAL reports; 0004 flickerPeriod; 0005 log-levels file read by the logger; 0006 binned max width; 0007 full-width source).
  'oem_camera':[
   {'file':'lib64/libc++_shared.so','sha256':'39faf2d59346e65a18980f207794fab2f1faff8a8de3f087b8319a181fa16fbd'},
   {'file':'lib64/libcamera-base.so','sha256':'e6ea1e8fbe72d90e4e7a067dc68b6660e8efd714d816eab1de8261b56a458521'},
   {'file':'lib64/libcamera.so','sha256':'94f21f9530815b9a7f99a9197316823518ca78ed19c39fa05599f29bef217aa9'},
   {'file':'lib64/libcamera-hal.so','sha256':'064e9c866643b490f3fb947dfb067d624e65d416c13e2266cf7771f817db3017'},
   {'file':'lib64/libcamera/ipa/ipa_softisp.so','sha256':'f540374d6da97ff2906dd76074add18d2e6c8ff5ed005b7bb7cd1c3215c3a40f'},
   {'file':'lib64/share/libcamera/ipa/softisp/uncalibrated.yaml','sha256':'0689579ca79036bbd31d104deafca70fb8b267c4c8f8492e07bd6f6e875ee1ac'},
   {'file':'lib64/etc/libcamera/camera_hal.yaml','src':'camera/lib64/etc/libcamera/camera_hal.yaml','sha256':'9ae3b3d67bd5b2eb25b95af9b3ef51396e384104bc6184ab203278afaa0a20b3'},
   {'file':'lib64/etc/libcamera/log-levels','src':'camera/lib64/etc/libcamera/log-levels','sha256':'483780e5eabd52f57f829160308d4c3cf7312add9ba1f375ccd263bc1169ef62'},
   {'file':'lib64/share/libcamera/ipa/softisp/ov5693.yaml','src':'camera/lib64/share/libcamera/ipa/softisp/ov5693.yaml','sha256':'b7e0774e4aaa1c9191be3697f399844b48aab55e293d713b15ac63735787586c'},
   {'file':'lib64/share/libcamera/ipa/softisp/ov8865.yaml','src':'camera/lib64/share/libcamera/ipa/softisp/ov8865.yaml','sha256':'cc2e54022636983d51067a27ebdd61947d74696baf9ee646fb8d1f89d9d6d9ad'},
  ],
  # IPU4P firmware (Microsoft, not redistributable): GBVENDOR /vendor/firmware/intel/ipu/ipu4p_fw.bin from
  # assemble_native_android.py --local-files (surface/fetch-ipu4p-firmware.sh); init binds it over this empty
  # placeholder in firmware_class.path (/oem/firmware), where intel_ipu6 requests it at probe.
  'oem_placeholders':['firmware/intel/ipu/ipu4p_fw.bin'],
  'files':[
   {'name':'i915/icl_dmc_ver1_09.bin','target':'initrd','sha256':'aafad1967679baa36e971e5331da73eea31c68239416432df83e71332755dc01','bytes':25952},
   # AX201 (CNVi on Ice Lake, 8086:34f0): the Surface Pro 7 unit is a Qu C-step (rev 0x332: "iwlwifi-Qu-c0-hr-b0-77 is
   # required", device log 2026-11-09); the other 34f0 steppings ask for Qu-b0 or QuZ-a0. API 77 is the highest for this
   # RF and what the Qu MAC config accepts; no PNVM for HR.
   {'name':'iwlwifi-Qu-c0-hr-b0-77.ucode','target':'oem','sha256':'8044afa242ebbc68e84a64c235cb976288a3e0b3cecceeafc77c17fea0a86448','bytes':1406200},
   {'name':'iwlwifi-Qu-b0-hr-b0-77.ucode','target':'oem','sha256':'26d99bbda19a502d2052c5f885088a89576746522e60512b4c71f93900193300','bytes':1406184},
   {'name':'iwlwifi-QuZ-a0-hr-b0-77.ucode','target':'oem','sha256':'d4e84849de6d8b1f7c022278d8927d3e64f8e0e8713fbc9263b622d98b088dfd','bytes':1406320},
   # RTL8153 USB Ethernet firmware patches (r8152 works without them but logs a failed load).
   {'name':'rtl_nic/rtl8153a-3.fw','target':'oem','sha256':'c7099a1b0fc80e02ff7276aacbb08b5771e2f5c763fb76a7a8df3a89d58d8208','bytes':1440},
   {'name':'rtl_nic/rtl8153a-4.fw','target':'oem','sha256':'9cdafb4b6caa944c35b6ccb0ab7563ff377a36f38720b5b1eb35d90ecd756cd5','bytes':712},
   {'name':'rtl_nic/rtl8153b-2.fw','target':'oem','sha256':'137c9c752e8648ecfcf3b74ffc7d675c098145c222e2969721e6257af31716bc','bytes':1880},
   {'name':'LICENCE.rtlwifi_firmware.txt','target':'license','sha256':'a61351665b4f264f6c631364f85b907d8f8f41f8b369533ef4021765f9f3b62e','bytes':2115},
   # AX201 Bluetooth (USB 8087:0026): btintel asks for ibt-19-0-4 (hw_revision 0) or ibt-19-32-4 (a symlink to it upstream).
   {'name':'intel/ibt-19-0-4.sfi','target':'oem','sha256':'3ac36812eed6ef706a3444fbbacbba510d862eef7ac97b5987a62b07f5d88e7e','bytes':801224},
   {'name':'intel/ibt-19-0-4.ddc','target':'oem','sha256':'fe272982577efdc289cfe3e8bedafca607c0b7d6c9df1aab1880e22ef930d077','bytes':9},
   {'name':'intel/ibt-19-32-4.sfi','target':'oem','src':'intel/ibt-19-0-4.sfi','sha256':'3ac36812eed6ef706a3444fbbacbba510d862eef7ac97b5987a62b07f5d88e7e','bytes':801224},
   {'name':'intel/ibt-19-32-4.ddc','target':'oem','src':'intel/ibt-19-0-4.ddc','sha256':'fe272982577efdc289cfe3e8bedafca607c0b7d6c9df1aab1880e22ef930d077','bytes':9},
   # SOF for Ice Lake (IPC3): Intel-signed firmware and the HDA generic topologies.
   {'name':'intel/sof/sof-icl.ri','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof/intel-signed/sof-icl.ri','sha256':'ba5b9271d8266a09ceef17582bc3de7d690d788e87a4df690055ce4eaf37b2ed','bytes':557824},
   # The Pro 7's NHLT reports no DMICs (device log 2026-11-09), so the driver wants the plain sof-hda-generic.tplg.
   {'name':'intel/sof-tplg/sof-hda-generic.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-tplg/sof-hda-generic.tplg','sha256':'db62fb43dee542a57cf20c15df5724fc7c446e320924db3bb4f06ab1c688f00f','bytes':31395},
   {'name':'intel/sof-tplg/sof-hda-generic-2ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-tplg/sof-hda-generic-2ch.tplg','sha256':'7896ab52853e64d063f5e897011d200c2944732d75a96787667454fe2f443c53','bytes':44247},
   {'name':'intel/sof-tplg/sof-hda-generic-4ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-tplg/sof-hda-generic-4ch.tplg','sha256':'7b1b185b35f1034ca1957f41e75c184f79ea1cae7b38bcef995acf7481145d20','bytes':44383},
   {'name':'firmware-sof-signed.copyright','target':'license','deb':'firmware-sof-signed','member':'usr/share/doc/firmware-sof-signed/copyright','sha256':'f769db7d9007c9e2c6aaa4076fc6604e771c88c685c2fda4045e0d0ab11ffc06','bytes':109946},
   {'name':'LICENSE.i915','target':'license','sha256':'8542aeabf2761935122d693561e16766ce1bcc2b0d003204f9040b7d6d929f2e','bytes':2080},
   {'name':'LICENCE.iwlwifi_firmware','target':'license','sha256':'16d5040c7cf851fc693b7542e20870935b99802533ea1bfd231c377a2305e5c5','bytes':2046},
   {'name':'LICENCE.ibt_firmware','target':'license','sha256':'5181b0b51efc79d5acb2c9bb92042878fdbad97a92114d4ab5e32e2b5b52fce4','bytes':2040},
  ],
 },
 'fujitsu-lifebook-u938':{
  # FUJITSU LIFEBOOK U938/S (FMVU14003, board FJNB2B5): Kaby Lake i5-7300U, HD Graphics 620, SATA SSD, AX210, I219-LM,
  # ALC255 (legacy HDA). The CPU lacks GFNI/SHA/VAES/VPCLMULQDQ/AVX-VNNI/AVX-IFMA: the replacement kernel's built-in
  # emulation (patch 0002) covers them. The UVC camera is not configured yet.
  'board':'FJNB2B5',
  'kernel':True,
  'stock_modules':False,
  'compat_sha256':None,  # not pinned yet: the derived compat still changes (audio config pending)
  'evidence':'Live USB inventory 2026-12-13; booted from USB 2026-12-13 to the desktop: display, backlight keys, touchpad, keyboard, Wi-Fi, Bluetooth, battery OK; speaker, headphone and internal mic OK (ALSA card id PCH); wired headset 2026-12-14: mic offered as "Wired Headset Mic" and recorded, playback starts on the headphone, unplug returns to speaker and internal mic; UVC camera as front camera: first launch, photo and 720p video OK (video recorded with sound); SHA-NI-free libcrypto (system, conscrypt) bound at boot 2026-12-15: emulated instructions in the first log snapshot 526M -> 44M (SHA 444M -> 29M), fan stops when idle; s2idle suspend and lid wake OK; S3 resume panicked',
  # mem_sleep_default=s2idle: the first lid-close suspend went to S3 (deep) and the kernel panicked on resume
  # (Caps Lock blinking, 2026-12-13); s2idle until the S3 resume is understood.
  # The ALC255 model (alc255-dell2) is an insmod argument in oem_modules below, not a command-line option.
  # efi_pstore.pstore_disable=0 (overrides the common =1) + kmsg_bytes: keep a panic's kernel log in a UEFI
  # variable (16 KiB cap) for the suspend investigation; the *_panic switches turn a hang into such a panic.
  'cmdline_append':'androidboot.gbrunch_kernel=gbrunch-u938'
                   ' mem_sleep_default=s2idle'
                   ' efi_pstore.pstore_disable=0 pstore.kmsg_bytes=16384 hung_task_panic=1 softlockup_panic=1'
                   ' hardlockup_panic=1',
  # DRAS audio (speaker, headphone jack, codec digital mic, HDMI) as on the Dragonfly/SP7; powerlog for suspend.
  'oem_files':[('audio/hal_audio.xml','vendor_configs_file'),('audio/audio_config.xml','vendor_configs_file'),
               ('audio/mixer_paths.xml','vendor_configs_file'),('power/powerlog.sh','vendor_configs_file'),
               ('camera/internal_usb_camera_info.txtpb','vendor_configs_file'),('camera/media_profiles.xml','vendor_configs_file')],
  'init_binds':[('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_default.xml'),
                ('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_alc5682i_tas2563rppr.xml'),
                ('/oem/audio/audio_config.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/audio_config.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/mixer_paths.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/mixer_paths.xml'),
                ('/oem/camera/internal_usb_camera_info.txtpb','/vendor/etc/camera/internal_usb_camera_info.txtpb'),
                    ('/oem/camera/media_profiles.xml','/vendor/etc/media_profiles_camera_bbf503n3b.xml')],
  'vendor_files':[
   {'path':'etc/audio_config.xml','src':'vendor/etc/audio_config.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/mixer_paths.xml','src':'vendor/etc/mixer_paths.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/volume_curves.xml','copy_from':'/etc/audio/sof-rt5682_alc5682ivs_tas2563/volume_curves.xml',
    'template':'/etc/audio_policy_configuration.xml'},
   {'path':'overlay/GbrunchScrollbarOverlay.apk','src':'../hp-dragonfly-g4/vendor/overlay/GbrunchScrollbarOverlay.apk',
    'sha256':'a6c790663bdac1b22f4677cc074b0906e22dd51d9b2624b01c718b843926281e',
    'template':'/overlay/framework-res__ruby__auto_generated_rro_vendor.apk'},
  ],
  'init_append':'''
service gbrunch.powerlog /system/bin/sh /oem/power/powerlog.sh
    class late_start
    capabilities SYSLOG
    user shell
    group shell system log readproc
    seclabel u:r:shell:s0
    disabled
    oneshot

# pm_debug_messages: the kernel log names each suspend step (powerlog copies those lines to Power-Logs).
on property:sys.boot_completed=1
    write /sys/power/pm_debug_messages 1
    start gbrunch.powerlog
''',
  'policy_rules':[('shell','sysfs_thermal','dir','search,read,open,getattr'),('shell','sysfs_thermal','file','open,read,getattr'),
                  ('shell','sysfs_thermal','lnk_file','read,getattr'),
                  ('shell','sysfs_suspend_stats','dir','search,read,open,getattr'),
                  ('shell','sysfs_suspend_stats','file','open,read,getattr'),('shell','sysfs_power','file','open,read,getattr'),
                  ('shell','sysfs_wakeup','dir','search,read,open,getattr'),('shell','sysfs_wakeup','file','open,read,getattr'),
                  ('shell','sysfs_wakeup','lnk_file','read,getattr')],
  'logger_capture':True,
  # Emulation counters (instructions per class since boot) and the arming line, for the cost of the missing ISA.
  'logger_extra':'''    capture "$n-isa.txt" sh -c 'for f in /sys/module/gbrunch_avxvnni/parameters/*; do echo "${f##*/} $(cat $f)"; done; cat /proc/uptime; dmesg | grep -E "GBRUNCH|traps:" | tail -40'
''',
  # Only a UVC camera: Ruby's MIPI camera provider (legacy wrapper) has no HAL here, exits and is restarted every
  # 5 s, and the first camera open waited on it and failed (device log 2026-12-14).
  'rc_drop_imports':['import /vendor/etc/init/android.hardware.camera.provider@2.7-service-legacy-wrapper.rc'],
  # Kaby Lake has no SHA, VAES or VPCLMULQDQ; BoringSSL here calls its SHA-NI block functions and its VAES/VPCLMULQDQ
  # AES-GCM unconditionally, and the kernel emulation kept a CPU busy while the Play Store verified and downloaded
  # (2026-12-14/15). The A/B build binds SSSE3/AES-NI copies over these at boot, only while each target is still the
  # file the copy was made from. The tethering APEX's libcrypto_httpengine.so is HttpEngine (Cronet), which zygote
  # preloads: device-tested 2026-12-15 with VAES emulation down from 145M to 25k in the first 10 minutes. The other
  # APEX copies (wifi, adbd, configinfrastructure, ondevicepersonalization) are labelled system_file, which the
  # shafix domain may not mount on.
  'sha_less_libcrypto':[{'target':'/system/lib64/libcrypto.so','partition':'system_a','path':'/system/lib64/libcrypto.so'}]+
                       [{'target':'/apex/com.android.%s/lib64/%s'%(m,l),'partition':'system_a',
                         'apex':'/system/apex/com.google.android.%s.apex'%m,'path':'/lib64/'+l}
                        for m,l in [('conscrypt','libcrypto.so'),('tethering','libcrypto.so'),('bt','libcrypto.so'),
                                    ('tethering','libcrypto_httpengine.so')]]+
  # libz (Chromium zlib, AVX-VNNI baseline): adler32_z's SIMD gate ignores AVX-VNNI, so every adler32 of 64 bytes or
  # more ran {vex} vpdpwssd through the emulation: 115M of the 119M VNNI traps in the first 10 minutes, at boot and
  # while installing apps. tools/libz_scalar_adler.py sends it to its scalar loop; device-tested 2026-12-15 (VNNI
  # 119M -> 0.3M). The /vendor copies of libz and libcrypto are left alone: binding them (2026-12-15) made Chrome hit
  # repeated 'not responding' dialogs, gone again once they were dropped.
                       [{'target':'/system/lib64/libz.so','partition':'system_a','path':'/system/lib64/libz.so',
                         'tool':'libz_scalar_adler'}],
  'oem_modules':[{'module':m,'stage':'early-init'} for m in ['psmouse','fujitsu_laptop']]+
                [{'module':m,'stage':'post-fs-data'} for m in [
                 'iwlmvm','btusb','e1000e',
                 # Codec drivers before the controller: a codec probed before its driver is loaded binds
                 # snd_hda_codec_generic (no ALC255 fixups or headset mic; device log 2026-12-14).
                 'snd_hda_codec_alc269','snd_hda_codec_intelhdmi']]+
                # insmod does not take options from the kernel command line (only modprobe does), so the model that
                # adds the headset mic (pin 0x19) is passed here; on the command line it never took effect.
                [{'module':'snd_hda_intel','stage':'post-fs-data','args':'model=alc255-dell2'}]+
                [{'module':m,'stage':'post-fs-data'} for m in [
                 'sdhci_pci',
                 'r8152','cdc_ether','cdc_ncm','ax88179_178a','asix',
                 'intel_pmc_core','intel_pmc_core_pltdrv','intel_rapl_msr','x86_pkg_temp_thermal',
                 'processor_thermal_device_pci_legacy','int3400_thermal','int3403_thermal','fan','suspend_notifier']],
  'files':[
   {'name':'i915/kbl_dmc_ver1_04.bin','target':'initrd','sha256':'2cde41c3e5ad181423bcc3e98ff9c49f743c88f18646af4d0b3c3a9664b831a1','bytes':8840},
   {'name':'iwlwifi-ty-a0-gf-a0-89.ucode','target':'oem','sha256':'a7b82d27b319df85143d6f42937576327f6282c1eab2cbc95dee518cb5dfd948','bytes':1677812},
   {'name':'iwlwifi-ty-a0-gf-a0.pnvm','target':'oem','sha256':'ad3fb0f7851481f5cf6a24039b92073c1e76947757d2e8cc5b605cf616da2cbb','bytes':55052},
   {'name':'intel/ibt-0041-0041.sfi','target':'oem','sha256':'1a73ea48292f1a75c15363944818b654fbc1692766f47dda9731feefc2900218','bytes':711580},
   {'name':'intel/ibt-0041-0041.ddc','target':'oem','sha256':'fe272982577efdc289cfe3e8bedafca607c0b7d6c9df1aab1880e22ef930d077','bytes':9},
   {'name':'LICENSE.i915','target':'license','sha256':'8542aeabf2761935122d693561e16766ce1bcc2b0d003204f9040b7d6d929f2e','bytes':2080},
   {'name':'LICENCE.iwlwifi_firmware','target':'license','sha256':'16d5040c7cf851fc693b7542e20870935b99802533ea1bfd231c377a2305e5c5','bytes':2046},
   {'name':'LICENCE.ibt_firmware','target':'license','sha256':'5181b0b51efc79d5acb2c9bb92042878fdbad97a92114d4ab5e32e2b5b52fce4','bytes':2040}],
 },
 'hp-dragonfly-g4':{
  'board':'8B63',
  # Google's kernel and xe driver expose the plane COLOR_PIPELINE, so the HWC keeps Ruby's own colour pipeline
  # (see HWC_COLOR_RC). Profiles with a replacement kernel (i915 without COLOR_PIPELINE) must leave this unset.
  'hwc_color_pipeline':True,
  'compat_sha256':'c60d5bd951c522fbfd1fd44a7f8f149913e8483dabf7ad032ece5558a87bdaa0',  # + HWC colour (Ruby's colour pipeline and log gamma LUT) + + libcamera patches 0001-0007, hi556 anti-flicker (50 Hz), SetupWizard skip, powerlog + PM kernel log, stock suspend_notifier, ACPI power button kept, log rotation, power-button wake filter, S0ix diagnostics (pmcdiag + PCI/xe/cpuidle state) + 16833189+ power/thermal HAL rc names + debugfs opt-in (OTA postinstall)
  # Physical test 2026-10-31: with defaults the RPL-U eDP primary plane faulted
  # ("[PLANE:33:plane 1A] fault", Y-tiled XRGB via DPT) and the panel went black.
  # These xe display options removed every fault; setup and apps then worked.
  # snd_intel_dspcfg.dsp_driver=3: force SOF. Otherwise snd_soc_avs claims 8086:51ca, finds no
  # intel/avs/adl/dsp_basefw.bin and leaves "No soundcards found" (physical test 2026-10-31).
  # Ruby's vendor_dlkm modules.options sets "snd_sof_intel_hda_generic hda_model=alc-2024y-chromebook
  # dmic_num=4". libmodprobe appends kernel-cmdline module options, so these override it: 2 DMICs (NHLT),
  # and an unknown model name so the ALC245 falls back to its 103c:8b63 SSID quirk.
  'cmdline_append':'xe.enable_psr=0 xe.enable_dpt=0 xe.enable_fbc=0 snd_intel_dspcfg.dsp_driver=3 '
                   'snd_sof_intel_hda_generic.dmic_num=2 snd_sof_intel_hda_generic.hda_model=auto',
  'logger_capture':True,
  # Owned files under profiles/<name>/oem, written to /oem with the given SELinux label, and
  # file bind mounts added to init.gbrunch.rc early-init (init may mount on vendor_configs_file files).
  'oem_files':[('audio/hal_audio.xml','vendor_configs_file'),('audio/audio_config.xml','vendor_configs_file'),
               ('audio/mixer_paths.xml','vendor_configs_file'),
               # Battery and suspend diagnostics: GBLOG/Power-Logs/ (service gbrunch.powerlog), as on the Surface Pro 7.
               ('power/powerlog.sh','vendor_configs_file'),
               # S0ix diagnostics: GBLOG/Power-Logs/pmc-DATE.txt (service gbrunch.pmcdiag, root).
               ('power/pmcdiag.sh','vendor_configs_file'),
               # Keeps the ACPI Power Button, which Ruby's list excludes (file comment).
               ('input/excluded-input-devices.xml','vendor_configs_file')],
  # gbrunch.powerlog (domain shell): read-only power state; shell already reads sysfs, batteryinfo, mem_sleep and cpu.
  'policy_rules':[
   ('shell','sysfs_thermal','dir','search,read,open,getattr'),
   ('shell','sysfs_thermal','file','open,read,getattr'),
   ('shell','sysfs_thermal','lnk_file','read,getattr'),
   ('shell','sysfs_suspend_stats','dir','search,read,open,getattr'),
   ('shell','sysfs_suspend_stats','file','open,read,getattr'),
   ('shell','sysfs_power','file','open,read,getattr'),
   ('shell','sysfs_wakeup','dir','search,read,open,getattr'),
   ('shell','sysfs_wakeup','file','open,read,getattr'),
   ('shell','sysfs_wakeup','lnk_file','read,getattr'),
   # gbrunch.pmcdiag (root, domain shell) reads /sys/kernel/debug/pmc_core; init mounts debugfs for it only
   # with persist.gbrunch.debugfs=1 (see the rc below: a mounted debugfs breaks OTA postinstall).
   ('init','debugfs','filesystem','mount'),
   ('init','sysfs','dir','mounton'),
   ('shell','debugfs','dir','search,read,open,getattr'),
   ('shell','debugfs','file','open,read,getattr'),
   # GBLOG is vfat uid 2000 fmask/dmask 0077, so root needs DAC override to write there. Only uid 0 has the
   # capability; adb shell (uid 2000) gains nothing.
   ('shell','shell','capability','dac_override,dac_read_search'),
   # PCI config space beyond the first 64 bytes needs CAP_SYS_ADMIN (pci_read_config in sysfs).
   ('shell','shell','capability','sys_admin'),
  ],
  # Files added to the locally derived GBVENDOR (vendor.erofs) by the tool VM. DRAS cannot resolve a
  # SKU/model on non-Google hardware (no ro.boot.product.hardware.id), so it reads its fallback paths
  # /vendor/etc/{audio_config,mixer_paths,volume_curves}.xml, which do not exist in Ruby's vendor.
  # 'src' is an owned profile file; 'copy_from' copies a file of the local recovery inside the VM,
  # so no Google bytes enter the public kit. 'template' supplies mode/owner/SELinux xattrs.
  'vendor_files':[
   {'path':'etc/audio_config.xml','src':'vendor/etc/audio_config.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/mixer_paths.xml','src':'vendor/etc/mixer_paths.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/volume_curves.xml','copy_from':'/etc/audio/sof-rt5682_alc5682ivs_tas2563/volume_curves.xml','template':'/etc/audio_policy_configuration.xml'},
   # Camera HAL module for ro.hardware.camera=gbrunch: it loads the libcamera HAL from /vendor/lib64/libcamera,
   # which GBRUNCH bind-mounts from /oem/camera/lib64, so HAL updates need only GBRUNCH.
   {'path':'lib64/hw/camera.gbrunch.so','camera_src':'vendor/camera.gbrunch.so',
    'sha256':'1b93099a7dab6a9cd4a583390930bfe8484219070c78d2a1d255610df502ae8e','template':'/lib64/hw/camera.libcamera_hal_base.so'},
   # Static RRO on framework-res: config_scrollbarSize 4dp -> 10dp, so View scrollbars (Settings, Files...)
   # are visible and easy to grab with a mouse. Built reproducibly by overlays/scrollbar/build.sh
   # (AOSP public test key); PackageManager picks up static overlays in /vendor/overlay by itself.
   {'path':'overlay/GbrunchScrollbarOverlay.apk','src':'vendor/overlay/GbrunchScrollbarOverlay.apk',
    'sha256':'a6c790663bdac1b22f4677cc074b0906e22dd51d9b2624b01c718b843926281e','template':'/overlay/framework-res__ruby__auto_generated_rro_vendor.apk'},
  ],
  # Out-of-tree GKI modules from tools/build_gki_modules.py (--gki-modules DIR), loaded by init.
  # ac.ko: ACPI0003 AC adapter. Ruby's vendor modules ship battery.ko but not ac.ko, so Android
  # never saw the charger (AC powered: false).
  # 'stage': early-init (ACPI platform devices exist) or post-fs-data (after ueventd coldboot has loaded the
  # LPSS SPI controller). Entries with 'stock' are Ruby vendor modules, loaded in place from /vendor.
  # Speakers: 4x CS35L41 on SPI0 behind ACPI CSC3551. The chain is stock cs_dsp/cs-amp-lib, then our
  # cs35l41-lib (it replaces the stock one, whose CRCs come from a different tree; never load both), then
  # the gbrunch-csc3551-spi shim (creates and names the SPI devices), then the CS35L41 HDA driver + SPI glue.
  # system_heap: /dev/dma_heap/system. Ruby loads it from init.insmod.rc, which the compat image
  # excludes; without it the USB camera HAL fails V4L2 buffer allocation (black preview).
  'oem_modules':[
   {'file':'ac.ko','sha256':'773b704764e4b45ad853630c986634a54146ddcd65fbe5a0009ea6c421ffe680','stage':'early-init'},
   # Drops the ACPI power button's KEY_WAKEUP after resumes it did not cause: the stock button driver reports it on
   # every resume, so each RTC alarm wake turned the screen on, even with the lid closed (device log 2026-12-06).
   {'file':'gbrunch_pwrbtn_wake.ko','sha256':'1b37a8aba6456d5417ae84d30b45bbb125381573aeb494102bc2d9cf0dfb7de0','stage':'early-init'},
   {'stock':'/vendor/lib/modules/system_heap.ko','stage':'early-init'},
   # /dev/suspend_notifier (no modalias; Ruby loads it from modules.load via the excluded init.insmod.rc). Without it
   # suspend_notification_service exits at once and Android never suspends (device log 2026-12-06).
   {'stock':'/vendor/lib/modules/suspend_notifier.ko','stage':'post-fs-data'},
   {'stock':'/vendor/lib/modules/cs_dsp.ko','stage':'post-fs-data'},
   {'stock':'/vendor/lib/modules/snd-soc-cs-amp-lib.ko','stage':'post-fs-data'},
   {'file':'snd-soc-cs35l41-lib.ko','sha256':'e6fa3f7048e07641a68efc4a497280dcef83f0738f8a482f539e8250ae6f6712','stage':'post-fs-data'},
   {'file':'gbrunch_csc3551_spi.ko','sha256':'78b2f6b1af927176ed74e404b16bc3d120638124060e9c826f0c93a1e17233d9','stage':'post-fs-data'},
   {'file':'snd-hda-scodec-cs35l41.ko','sha256':'d31627c356db31814b1f6d15c223df610165db8e45eef28259fcd14beb391ab7','stage':'post-fs-data'},
   {'file':'snd-hda-scodec-cs35l41-spi.ko','sha256':'d1c1c194fb96482ac067db41536319aa70f99688a477f20b4ff7ddfdb5513c71','stage':'post-fs-data'},
   # Internal camera: upstream ipu-bridge, then the shim that builds the sensor graph for the stock IPU6
   # driver (INT3472 has bound by post-fs-data). init rebinds intel-ipu6 on boot so it uses the graph.
   {'file':'ipu-bridge.ko','sha256':'08d84420ae0d6fc05bd52ea2b467feb8a4eb2cc217fd66718b799f78a154b71f','stage':'post-fs-data'},
   {'file':'gbrunch_ipu6_bridge.ko','sha256':'5b093f922d5a73ab7535ba0437f66b30b9ea81ed67b286ec3c84bad9eb7a882a','stage':'post-fs-data'},
  ],
  # Internal camera: upstream libcamera (simple pipeline + software ISP + Android HAL), camera/build.sh
  # (--camera WORK/out). lib64/ is bind-mounted over /vendor/lib64/libcamera, where GBVENDOR's camera.gbrunch.so
  # loads libcamera-hal.so. bin/gbcam-probe is a manual capture test (logcat tag gbcam), not started by init.
  # The same camera/build.sh output as surface-pro-7 (patches 0001-0007): 0003 native orientation, 0004 anti-flicker
  # (hi556.yaml flickerPeriod 10000, 50 Hz), 0005 optional log-levels file (none here), 0006/0007 HAL sizes; 0002 is
  # ov5693/ov8865 only.
  'oem_camera':[
   {'file':'lib64/libc++_shared.so','sha256':'39faf2d59346e65a18980f207794fab2f1faff8a8de3f087b8319a181fa16fbd'},
   {'file':'lib64/libcamera-base.so','sha256':'e6ea1e8fbe72d90e4e7a067dc68b6660e8efd714d816eab1de8261b56a458521'},
   {'file':'lib64/libcamera.so','sha256':'94f21f9530815b9a7f99a9197316823518ca78ed19c39fa05599f29bef217aa9'},
   {'file':'lib64/libcamera-hal.so','sha256':'064e9c866643b490f3fb947dfb067d624e65d416c13e2266cf7771f817db3017'},
   {'file':'lib64/libcamera/ipa/ipa_softisp.so','sha256':'f540374d6da97ff2906dd76074add18d2e6c8ff5ed005b7bb7cd1c3215c3a40f'},
   {'file':'lib64/share/libcamera/ipa/softisp/uncalibrated.yaml','sha256':'0689579ca79036bbd31d104deafca70fb8b267c4c8f8492e07bd6f6e875ee1ac'},
   {'file':'lib64/share/libcamera/ipa/softisp/hi556.yaml','sha256':'1e9ccd37f26ec8c21fbb39f1ff8c5e5fb83038fe57dc2f551ecebbeaedb7bbf9'},
   {'file':'lib64/etc/libcamera/camera_hal.yaml','sha256':'a049647d62d3f92fa346a5058b55bb4a504af04cd28f337af323c2b6734de428'},
   {'file':'bin/gbcam-probe','sha256':'601005b7c8e1411b2803261f19a44eb34588f0f0e639bc4c69e74423629c5147',
    'label':'hal_camera_default_exec','mode':'0755'},
  ],
  # Text appended to init.gbrunch.rc.
  # Ruby's intel-ipu6.ko has no ipu-bridge, so hi556 waits for its fwnode endpoint. After
  # gbrunch_ipu6_bridge.ko (post-fs-data) has set the sensor graph, rebind the stock driver to use it.
  # The camera provider (class hal) starts before the sensor is bound, and libcamera without udev does
  # not see later cameras, so restart it once hi556 has probed after the rebind.
  'init_append':'''
on boot
    write /sys/bus/pci/drivers/intel-ipu6/unbind 0000:00:05.0
    write /sys/bus/pci/drivers/intel-ipu6/bind 0000:00:05.0
    wait /sys/bus/i2c/drivers/hi556/i2c-INT3537:00 10
    restart vendor.camera-provider-2-7-legacy-wrapper

service gbrunch.powerlog /system/bin/sh /oem/power/powerlog.sh
    class late_start
    capabilities SYSLOG
    user shell
    group shell system log readproc
    seclabel u:r:shell:s0
    disabled
    oneshot

service gbrunch.pmcdiag /system/bin/sh /oem/power/pmcdiag.sh
    class late_start
    user root
    group root shell system log readproc
    seclabel u:r:shell:s0
    disabled
    oneshot

# pm_debug_messages: the kernel log names the wakeup source or step that aborts a suspend
# (powerlog copies those lines to Power-Logs/power-DATE-kernel.txt). warn_on_s0ix_failures: intel_pmc_core
# logs the blocking PKGC/LPM status after each resume that missed S0ix (Dragonfly: never reaches PC10).
on property:sys.boot_completed=1
    write /sys/power/pm_debug_messages 1
    write /sys/module/intel_pmc_core/parameters/warn_on_s0ix_failures 1
    start gbrunch.powerlog
    start gbrunch.pmcdiag

# debugfs (for pmcdiag's /sys/kernel/debug/pmc_core) only on request: a mounted debugfs makes OTA
# postinstall hang. ART's pre-reboot dexopt (dexopt_chroot_setup) bind-mounts every mount under /sys into
# its chroot, SELinux denies it debugfs, and the update stops at "optimizing". Stock Googlebooks never
# mount debugfs. To enable: setprop persist.gbrunch.debugfs 1 (adb root shell) and reboot.
on property:sys.boot_completed=1 && property:persist.gbrunch.debugfs=1
    mount debugfs debugfs /sys/kernel/debug
''',
  # Extra post-fs-data commands. /data/vendor/camera is created by Ruby's excluded init.common.rc;
  # the camera effects pipeline caches there.
  'init_post_fs_data':['mkdir /data/vendor/camera 0775 system camera'],
  'init_binds':[('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_default.xml'),
                ('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_alc5682i_tas2563rppr.xml'),
                ('/oem/audio/audio_config.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/audio_config.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/mixer_paths.xml'),
                # DRAS's fallback path (vendor_files below); bound so mixer changes need only GBRUNCH.
                ('/oem/audio/mixer_paths.xml','/vendor/etc/mixer_paths.xml'),
                ('/oem/input/excluded-input-devices.xml','/vendor/etc/excluded-input-devices.xml'),
                # Camera stack (directory bind; Ruby's own libcamera plugins there are unused).
                ('/oem/camera/lib64','/vendor/lib64/libcamera')],
  # Extra early-init commands, after the binds. Ruby sets this in the excluded init.fatcat.rc (to its own
  # libcamera_hal_base); the legacy camera provider then loads /vendor/lib64/hw/camera.gbrunch.so.
  'init_early':['setprop ro.hardware.camera gbrunch'],
  'evidence':'Ubuntu 7.0 live dmesg on the target: i915 adlp_dmc/adlp_guc_70/tgl_huc, iwlwifi so-a0-gf-a0-89 (8086:51f1 sub 8086:0094), btintel ibt-0040-0041 (8087:0033)',
  'files':[
   {'name':'i915/adlp_dmc.bin','target':'initrd','sha256':'3516de2e134ddcf3b319c75d2e437779fecbd58cbb77234bd6f297c544e92ccb','bytes':79088},
   {'name':'i915/adlp_guc_70.bin','target':'initrd','sha256':'451ee39d1dcd0c8169dfb6af7b585e4873e8bf5ca72e7625e4d79b9cc66c2f4c','bytes':341696},
   {'name':'i915/tgl_huc.bin','target':'initrd','sha256':'dbb1316bac13a76427ffa7827e52b5b9affe8a4cadd23dc22e2a54e35c53bdad','bytes':589888},
   # Internal camera (IPU6EP 8086:a75d). Ruby's vendor has its own build, but GBVENDOR's /firmware/intel/ipu is empty.
   {'name':'intel/ipu/ipu6ep_fw.bin','target':'oem','sha256':'60105304e5b66a5a85aac7541b31dc71740240c6dc1a144036b4b72ef2fb1ba1','bytes':466944},
   {'name':'iwlwifi-so-a0-gf-a0-89.ucode','target':'oem','sha256':'73171b7b1e0ded4687772cf7faac1e87d7ebbb193704361542f1eac73086f401','bytes':1735944},
   {'name':'iwlwifi-so-a0-gf-a0.pnvm','target':'oem','sha256':'99b9fb2c88e4e9dbd0559a768190affc78846897764f7c9af21d29fd65ff69b7','bytes':55208},
   {'name':'intel/ibt-0040-0041.sfi','target':'oem','sha256':'e4d46a2d9c0fe973c1a62a037c9a792df9b8aa2f5bf072eedd63b2c03ef3fdf9','bytes':719012},
   {'name':'intel/ibt-0040-0041.ddc','target':'oem','sha256':'fe272982577efdc289cfe3e8bedafca607c0b7d6c9df1aab1880e22ef930d077','bytes':9},
   # SOF for RPL-P (8086:51ca), HDA codec ALC245 + 2 DMICs. Both IPC3 and IPC4 sets, since the
   # GKI default IPC for RPL is not established; Ubuntu 7.0 used IPC3 with the -2ch topology.
   {'name':'intel/sof/sof-rpl.ri','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof/intel-signed/sof-adl.ri','sha256':'294e5a51b1d3fc4ceda57780927c2a2ec95bb5d23477f879a9fb648c6c01cb30','bytes':525056},
   {'name':'intel/sof-tplg/sof-hda-generic-2ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-tplg/sof-hda-generic-2ch.tplg','sha256':'7896ab52853e64d063f5e897011d200c2944732d75a96787667454fe2f443c53','bytes':44247},
   # 4ch topologies too, in case the dmic_num override is not applied (Ruby default requests -4ch).
   {'name':'intel/sof-tplg/sof-hda-generic-4ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-tplg/sof-hda-generic-4ch.tplg','sha256':'7b1b185b35f1034ca1957f41e75c184f79ea1cae7b38bcef995acf7481145d20','bytes':44383},
   {'name':'intel/sof-ipc4-tplg/sof-hda-generic-4ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-ipc4-tplg/sof-hda-generic-4ch.tplg','sha256':'381712d6b22d0bcdabc1d84ac5be083efe874b71691484211b1d22bc56a54ebe','bytes':60366},
   {'name':'intel/sof-ipc4/rpl/sof-rpl.ri','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-ipc4/rpl/intel-signed/sof-rpl.ri','sha256':'351325786e53ca7cd23ffc1462d82913f3e0c08ad78f89053d85e4b6703cf12b','bytes':707036},
   {'name':'intel/sof-ipc4-tplg/sof-hda-generic-2ch.tplg','target':'oem','deb':'firmware-sof-signed','member':'usr/lib/firmware/intel/sof-ipc4-tplg/sof-hda-generic-2ch.tplg','sha256':'6d1313cf7311dcc47ccb78a05841f25da9640c4e87cb04a346ddf56f43f13f7b','bytes':60982},
   {'name':'firmware-sof-signed.copyright','target':'license','deb':'firmware-sof-signed','member':'usr/share/doc/firmware-sof-signed/copyright','sha256':'f769db7d9007c9e2c6aaa4076fc6604e771c88c685c2fda4045e0d0ab11ffc06','bytes':109946},
   # CS35L41 speaker-protection firmware, as loaded by Ubuntu on this unit (SSID 103C8B63, 4 amps).
   {'name':'cirrus/cs35l41-dsp1-spk-prot-103c8b63.wmfw','src':'cirrus/cs35l41/v6.61.1/halo_cspl_RAM_revB2_29.63.1.wmfw','target':'oem','sha256':'c11cb3e25825c673a955a3519370ad77fbcd8bcf68808e8e34140a70caefcec4','bytes':34068},
   {'name':'cirrus/cs35l41-dsp1-spk-prot-103c8b63-l0.bin','target':'oem','sha256':'273abb7b27ff930b29903831b9e3961849f0478e4dada14e1b06aa7f0713d5bc','bytes':5408},
   {'name':'cirrus/cs35l41-dsp1-spk-prot-103c8b63-r0.bin','target':'oem','sha256':'07cc98f864fc0a4df842b00daf9bf640ac0d118a3902c05f934b2d0db0389c3d','bytes':5408},
   {'name':'cirrus/cs35l41-dsp1-spk-prot-103c8b63-l1.bin','target':'oem','sha256':'14d9db516818695bc6e88b40c9a4a4b53e213b6967ea71f524070bce5b868681','bytes':5448},
   {'name':'cirrus/cs35l41-dsp1-spk-prot-103c8b63-r1.bin','target':'oem','sha256':'1c98637a6e347383db3051263933b8e9c143e0a168b40e6e5595f39256bae1f6','bytes':5448},
   {'name':'LICENSE.cirrus','target':'license','sha256':'ff6e5ab98d3e3c50d9e750580059bc23a0663a5613659828d0536db44c38f4e0','bytes':26746},
   {'name':'LICENSE.i915','target':'license','sha256':'8542aeabf2761935122d693561e16766ce1bcc2b0d003204f9040b7d6d929f2e','bytes':2080},
   {'name':'LICENCE.iwlwifi_firmware','target':'license','sha256':'16d5040c7cf851fc693b7542e20870935b99802533ea1bfd231c377a2305e5c5','bytes':2046},
   {'name':'LICENCE.ibt_firmware','target':'license','sha256':'5181b0b51efc79d5acb2c9bb92042878fdbad97a92114d4ab5e32e2b5b52fce4','bytes':2040},
  ]},
}


# Microsoft Surface Pro (5th generation, 2017; DMI product "Surface Pro", SKU Surface_Pro_1807): the Kaby Lake CPU of
# the LIFEBOOK U938/S (same emulation and libcrypto/libz copies) with the Surface parts of the Pro 7 (SAM, IPTS and
# iptsd, panel). Dual boot on the internal SSD next to Windows (tools/usb/install-dualboot-ab.sh). Device tests 2026-12-15:
# touch, pen, speaker, headset and internal mic, Wi-Fi (kernel patch 0029: interface wlan0), power and volume buttons,
# battery, s2idle sleep and resume OK; no auto-rotation (the sensor hub of this generation has no Linux driver) and no
# IPU3 camera. IPTS writes through the IOMMU bypass corrupted page cache (GBLOG broke on most boots) until patches
# 0030 (CLEAR_MEM_WINDOW on stop) and 0031 (32-bit DMA buffers); with both, three boots in a row stayed clean.
PROFILES['surface-pro-2017']={
  'board':'Surface Pro',
  'kernel':True,
  'stock_modules':False,
  'compat_sha256':None,  # not pinned yet
  'evidence':'Ubuntu Live USB inventory and dual-boot Android tests on the device 2026-12-15 (touch, pen, audio, Wi-Fi, buttons, battery, sleep OK)',
  # s2idle is the only sleep state the firmware offers (/sys/power/mem_sleep on the Live USB).
  'cmdline_append':'androidboot.gbrunch_kernel=gbrunch-sp2017',
  # GRUB menu: the firmware text console is tiny at 2736x1824 (32 px looked no larger on the Surface Pro 2017); 64 px.
  'grub_font_px':64,
  'logger_capture':True,
  'oem_files':[('surface/iptsd.sh','vendor_configs_file'),('surface/pentilt.sh','vendor_configs_file'),
               ('power/powerlog.sh','vendor_configs_file'),('input/excluded-input-devices.xml','vendor_configs_file'),
               ('audio/hal_audio.xml','vendor_configs_file'),('audio/audio_config.xml','vendor_configs_file'),
               ('audio/mixer_paths.xml','vendor_configs_file')],
  'init_binds':[('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_default.xml'),
                ('/oem/audio/hal_audio.xml','/vendor/etc/data/hal_configs/audio_alc5682i_tas2563rppr.xml'),
                ('/oem/audio/audio_config.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/audio_config.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/audio/sof-rt5682_alc5682ivs_tas2563/mixer_paths.xml'),
                ('/oem/audio/mixer_paths.xml','/vendor/etc/mixer_paths.xml'),
                ('/oem/input/excluded-input-devices.xml','/vendor/etc/excluded-input-devices.xml')],
  # The panel is the Pro 7's (12.3" 2736x1824, 267 dpi): the same density and SurfaceFlinger wake-up durations.
  'init_early':['setprop qemu.sf.lcd_density 240',
                'setprop debug.sf.late.sf.duration 10500000','setprop debug.sf.late.app.duration 16600000',
                'setprop debug.sf.early.sf.duration 10500000','setprop debug.sf.early.app.duration 16600000',
                'setprop debug.sf.earlyGl.sf.duration 10500000','setprop debug.sf.earlyGl.app.duration 16600000'],
  # gbrunch-lte (surface/build-gbrunch-lte.sh): the LTE modem as wired Ethernet for Android ('lte_mbim' below).
  'oem_surface':PROFILES['surface-pro-7']['oem_surface']+[
   {'file':'bin/gbrunch-lte','sha256':'78e47f68bea2efdcc842c35293587649ad507682db830353ca8b1993f61e2378','mode':'0755'}],
  # LTE (SKU 1807, Surface Pro LTE Advanced): build_odm_experiment.py adds the gbrunch.lte service and its SELinux
  # domain. It reads the APN from LTE.txt at the root of the GBLOG partition (apn=, user=, password=, auth=); without
  # that file the modem is left alone. Data only: no SIM/signal UI, no SMS (Ruby ships no radio HAL for it).
  'lte_mbim':True,
  'policy_rules':[r for r in PROFILES['surface-pro-7']['policy_rules']
                  if r[1] not in ('audio_device','proc_asound','vendor_firmware_file')],
  'init_post_fs_data':['start gbrunch.iptsd'],
  # Emulation counters (as on the U938) and the touch/Wi-Fi/SAM kernel messages.
  'logger_extra':PROFILES['fujitsu-lifebook-u938']['logger_extra']+
    '    capture "$n-touch.txt" sh -c \'dmesg | grep -iE "ipts|hidraw|uinput|mwifiex|surface|ssam" | tail -80;'
    ' echo "== gbrunch-iptsd (logcat)"; logcat -d -s gbrunch-iptsd:V | tail -80; echo "== /dev nodes";'
    ' ls -lZ /dev/hidraw* /dev/uinput 2>&1; echo "== input devices";'
    ' for d in /sys/class/input/input*; do echo "$d $(cat $d/name 2>/dev/null)"; done; echo "== service";'
    ' getprop init.svc.gbrunch.iptsd; echo "== avc (kernel)"; dmesg | grep -E "avc:.*scontext=u:r:shell" | tail -40;'
    ' echo "== dumpsys input"; dumpsys -t 5 input | head -120\'\n',
  'init_append':'''
service gbrunch.iptsd /system/bin/sh /oem/surface/iptsd.sh
    class late_start
    user system
    group system uhid input
    priority -10
    seclabel u:r:shell:s0
    disabled

service gbrunch.powerlog /system/bin/sh /oem/power/powerlog.sh
    class late_start
    capabilities SYSLOG
    user shell
    group shell system log readproc
    seclabel u:r:shell:s0
    disabled
    oneshot

service gbrunch.pentilt /system/bin/sh /oem/surface/pentilt.sh
    class late_start
    user shell
    group shell input log
    seclabel u:r:shell:s0
    disabled
    oneshot

on property:sys.boot_completed=1
    write /sys/power/pm_debug_messages 1
    start gbrunch.powerlog
    start gbrunch.pentilt
''',
  'vendor_files':[
   {'path':'etc/audio_config.xml','src':'vendor/etc/audio_config.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/mixer_paths.xml','src':'vendor/etc/mixer_paths.xml','template':'/etc/audio_policy_configuration.xml'},
   {'path':'etc/volume_curves.xml','copy_from':'/etc/audio/sof-rt5682_alc5682ivs_tas2563/volume_curves.xml',
    'template':'/etc/audio_policy_configuration.xml'},
   {'path':'overlay/GbrunchScrollbarOverlay.apk','src':'../hp-dragonfly-g4/vendor/overlay/GbrunchScrollbarOverlay.apk',
    'sha256':'a6c790663bdac1b22f4677cc074b0906e22dd51d9b2624b01c718b843926281e',
    'template':'/overlay/framework-res__ruby__auto_generated_rro_vendor.apk'},
  ],
  # The IPU3 cameras have no HAL here: drop Ruby's MIPI camera provider, which otherwise restarts every 5 s (U938).
  'rc_drop_imports':['import /vendor/etc/init/android.hardware.camera.provider@2.7-service-legacy-wrapper.rc'],
  'sha_less_libcrypto':PROFILES['fujitsu-lifebook-u938']['sha_less_libcrypto'],
  # early-init: the SAM on the LPSS UART and what hangs off it (the battery and thermal ACPI methods of this
  # generation go through the Surface ACPI Notify bridge), lid wake, buttons. post-fs-data: PCI/USB devices and
  # audio (codec drivers before the controller, as on the U938), IPTS, power management.
  'oem_modules':[{'module':m,'stage':'early-init'} for m in [
                  'surface_aggregator_registry','surface_acpi_notify','surface_platform_profile','surface_gpe',
                  'surfacepro3_button','soc_button_array']]+
                [{'module':m,'stage':'post-fs-data'} for m in [
                  'mwifiex_pcie','btusb','snd_hda_codec_alc269','snd_hda_codec_intelhdmi','snd_hda_intel','ipts',
                  'r8152','cdc_ether','cdc_ncm','ax88179_178a','asix','cdc_mbim',
                  'intel_pmc_core','intel_pmc_core_pltdrv','intel_rapl_msr','x86_pkg_temp_thermal',
                  'processor_thermal_device_pci_legacy','int3400_thermal','int3403_thermal','fan','suspend_notifier']],
  'files':[
   {'name':'i915/kbl_dmc_ver1_04.bin','target':'initrd','sha256':'2cde41c3e5ad181423bcc3e98ff9c49f743c88f18646af4d0b3c3a9664b831a1','bytes':8840},
   # Marvell 88W8897 (11ab:2b38): the same file the Ubuntu Live USB loads on this device.
   {'name':'mrvl/pcie8897_uapsta.bin','target':'oem','sha256':'cf4f51f41bd7ef4d7fe65fb76b8a2a0897bc70a0742bc4aea13d93b03fffd03a','bytes':723540},
   {'name':'LICENCE.Marvell','target':'license','sha256':'2d6062d63b91eb750bf741498691604f75184b9fee97608ec537cd09bd6a42b4','bytes':1152},
   {'name':'LICENSE.i915','target':'license','sha256':'8542aeabf2761935122d693561e16766ce1bcc2b0d003204f9040b7d6d929f2e','bytes':2080},
   {'name':'LICENCE.rtlwifi_firmware.txt','target':'license','sha256':'a61351665b4f264f6c631364f85b907d8f8f41f8b369533ef4021765f9f3b62e','bytes':2115},
   {'name':'rtl_nic/rtl8153a-3.fw','target':'oem','sha256':'c7099a1b0fc80e02ff7276aacbb08b5771e2f5c763fb76a7a8df3a89d58d8208','bytes':1440},
   {'name':'rtl_nic/rtl8153a-4.fw','target':'oem','sha256':'9cdafb4b6caa944c35b6ccb0ab7563ff377a36f38720b5b1eb35d90ecd756cd5','bytes':712},
   {'name':'rtl_nic/rtl8153b-2.fw','target':'oem','sha256':'137c9c752e8648ecfcf3b74ffc7d675c098145c222e2969721e6257af31716bc','bytes':1880},
  ],
}

ENV=dict(os.environ,E2FSPROGS_FAKE_TIME=FAKE_TIME)

def sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(1<<20),b''):h.update(b)
    return h.hexdigest()

def deb_member(entry,cache):
    pkg=DEBS[entry['deb']];deb=cache/'debs'/pkg['url'].rsplit('/',1)[1]
    if not deb.exists():
        deb.parent.mkdir(parents=True,exist_ok=True);part=deb.with_name(deb.name+'.download')
        print('Downloading',pkg['url'],flush=True)
        with urllib.request.urlopen(pkg['url'],timeout=120) as r:part.write_bytes(r.read())
        part.rename(deb)
    if sha(deb)!=pkg['sha256']:raise ValueError('Pinned package mismatch: '+str(deb))
    tar=subprocess.run(['dpkg-deb','--fsys-tarfile',str(deb)],check=True,capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        m=t.getmember('./'+entry['member'])
        if not m.isfile():raise ValueError('Package member is not a regular file: '+entry['member'])
        return t.extractfile(m).read()

def fetch(entry,cache):
    if 'deb' in entry:
        path=cache/'from-deb'/entry['deb']/entry['name']
        if not path.exists():
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(deb_member(entry,cache))
    else:
        path=cache/COMMIT/entry.get('src',entry['name'])  # 'src': linux-firmware link target
    if not path.exists():
        path.parent.mkdir(parents=True,exist_ok=True);part=path.with_name(path.name+'.download')
        url=SOURCE+entry.get('src',entry['name']);print('Downloading',url,flush=True)
        with urllib.request.urlopen(url,timeout=60) as r:part.write_bytes(r.read())
        part.rename(path)
    if path.stat().st_size!=entry['bytes'] or sha(path)!=entry['sha256']:
        raise ValueError('Pinned firmware mismatch: '+str(path))
    return path

def debugfs(image,*commands):
    with tempfile.NamedTemporaryFile('w',suffix='.cmd',delete=False) as f:
        f.write('\n'.join(commands)+'\n');script=f.name
    try:
        out=subprocess.run(['debugfs','-w','-f',script,str(image)],check=True,capture_output=True,text=True,env=ENV)
    finally:pathlib.Path(script).unlink()
    bad=[l for l in out.stderr.splitlines() if l.strip() and not l.startswith('debugfs ')]
    if bad:raise RuntimeError('debugfs: '+'\n'.join(bad))

def exists_in(image,path):
    out=subprocess.run(['debugfs','-R','stat '+path,str(image)],capture_output=True,text=True,env=ENV)
    return 'Inode:' in out.stdout

def add_oem_firmware(image,entries):
    for e,src in entries:
        dest='/firmware/'+e['name']
        parts=dest.split('/')[1:-1]
        for i in range(2,len(parts)+1):  # /firmware itself exists; create missing descendants top-down
            parent='/'+'/'.join(parts[:i])
            if not exists_in(image,parent):
                debugfs(image,'mkdir '+parent,'sif %s mode 040755'%parent,'sif %s uid 0'%parent,'sif %s gid 0'%parent,
                        'ea_set %s security.selinux %s'%(parent,FIRMWARE_LABEL))
        if exists_in(image,dest):raise ValueError('Refusing to replace existing '+dest)
        debugfs(image,'write %s %s'%(src,dest),'sif %s mode 0100644'%dest,'sif %s uid 0'%dest,'sif %s gid 0'%dest,
                'ea_set %s security.selinux %s'%(dest,FIRMWARE_LABEL))
    subprocess.run(['e2fsck','-fn',str(image)],check=True,capture_output=True,env=ENV)

# Patch for the tool VM's payload/native_vendor_in_vm.py (V7 initrd version): add profile files from
# /payload/extra-vendor.json to the vendor overlay, taking metadata from an existing template path.
VM_PATCHES=[
 # The vendor_a offset differs between recovery builds (16833189's vendor grew); assemble_native_android.py passes
 # the build's offset (assemble_external_lab.RECOVERIES 'vendor_offset', tools/lp_extents.py) on the VM command line.
 ("""OFFSET=6289358848  # Pinned Ruby 16452207 vendor_a extent.
""","""OFFSET=6289358848  # Ruby 16452207/16693588 vendor_a extent; gbrunch.vendor_offset= overrides it.
for _arg in pathlib.Path('/proc/cmdline').read_text().split():
    if _arg.startswith('gbrunch.vendor_offset='):OFFSET=int(_arg.split('=',1)[1])
"""),
 ("""RULES += GRAPHICS_RULES
""","""RULES += GRAPHICS_RULES
# Profile rules (prepare_profile_assets.py 'policy_rules'): the same source,target,class,perms quadruples.
if pathlib.Path('/payload/extra-rules.json').exists():
    for rule in json.loads(pathlib.Path('/payload/extra-rules.json').read_text()):RULES+=list(rule)
"""),
 ("""    for n in TOOLS:
""","""    extra=json.loads(pathlib.Path('/payload/extra-vendor.json').read_text()) if pathlib.Path('/payload/extra-vendor.json').exists() else []
    template={}
    for e in extra:
        if 'local' in e:
            # Not redistributable: supplied at assembly time (assemble_native_android.py --local-files).
            lp=pathlib.Path('/payload/local')/e['local']
            if not lp.exists():print('LOCAL_FILE_MISSING',e['local'],'(not added to vendor)');continue
            data=lp.read_bytes();assert hashlib.sha256(data).hexdigest()==e['sha256'],e['path']
        else:
            data=extract(e['copy_from']) if 'copy_from' in e else __import__('base64').b64decode(e['data'])
            assert 'copy_from' in e or hashlib.sha256(data).hexdigest()==e['sha256'],e['path']
        overlays[e['path']]=data;template[e['path']]=e['template']
    for n in TOOLS:
"""),
 ("""            m=meta(SOURCE,'/'+n,OFFSET);ti=tarfile.TarInfo(n);ti.size=len(b)""",
  """            m=meta(SOURCE,template.get(n,'/'+n),OFFSET);ti=tarfile.TarInfo(n);ti.size=len(b)"""),
]

def cpio_newc(entries):
    out=b''
    for i,(name,mode,data) in enumerate(entries+[('TRAILER!!!',0,b'')]):
        n=name.encode()+b'\0';fields=[880000+i,mode,0,0,1,0,len(data),0,0,0,0,len(n),0]
        h=b'070701'+b''.join(b'%08x'%v for v in fields)+n
        out+=h+bytes(-len(h)%4)+data+bytes(-len(data)%4)
    return out

def cpio_last(raw,want):
    pos=0;found=None
    while pos+110<=len(raw):
        if raw[pos:pos+6]!=b'070701':pos+=1;continue  # archive padding between members
        f=[int(raw[pos+6+i*8:pos+14+i*8],16) for i in range(13)];size,ns=f[6],f[11]
        name=raw[pos+110:pos+110+ns-1].decode();h=(110+ns+3)&~3
        if name==want:found=raw[pos+h:pos+h+size]
        pos+=h+((size+3)&~3)
    if found is None:raise ValueError('initrd lacks '+want)
    return found

def patch_tool_initrd(path,vendor_files,profile_dir,camera_dir=None,no_stock_modules=False,policy_rules=()):
    # Append a second gzip'd cpio member; the kernel unpacks it after the original and its files win.
    raw=gzip.decompress(path.read_bytes())
    # The initrd holds several concatenated cpio archives and the kernel keeps the LAST copy of a path.
    # (cpio -i stops at the first TRAILER, which is an older script without the graphics/shell rules.)
    script=cpio_last(raw,'payload/native_vendor_in_vm.py').decode()
    for old,new in VM_PATCHES:
        if script.count(old)!=1:raise ValueError('tool VM script patch anchor not found: '+old[:40])
        script=script.replace(old,new)
    extra=[]
    for e in vendor_files:
        d={'path':e['path'],'template':e['template']}
        if 'local' in e:
            d['local']=e['local'];d['sha256']=e['sha256'];extra.append(d);continue
        if 'src' in e or 'camera_src' in e:
            if 'camera_src' in e and not camera_dir:raise ValueError('vendor file %s needs --camera'%e['path'])
            data=(profile_dir/e['src'] if 'src' in e else camera_dir/e['camera_src']).read_bytes()
            if 'sha256' in e and hashlib.sha256(data).hexdigest()!=e['sha256']:raise ValueError('vendor file hash mismatch: '+e.get('src',e.get('camera_src')))
            d['data']=base64.b64encode(data).decode();d['sha256']=hashlib.sha256(data).hexdigest()
        else:d['copy_from']=e['copy_from']
        extra.append(d)
    entries=[('payload/native_vendor_in_vm.py',0o100755,script.encode()),
             ('payload/extra-vendor.json',0o100644,(json.dumps(extra,indent=1)+'\n').encode())]
    # With a replacement kernel the first-stage modules come from the kit, so the VM extracts none.
    if no_stock_modules:entries.append(('payload/modules.json',0o100644,b'[]\n'))
    for r in policy_rules:
        if len(r)!=4 or not all(re.fullmatch(r'[a-z0-9_,]+',x) for x in r):raise ValueError('bad policy rule %r'%(r,))
    if policy_rules:entries.append(('payload/extra-rules.json',0o100644,(json.dumps([list(r) for r in policy_rules],indent=1)+'\n').encode()))
    member=cpio_newc(entries)
    with path.open('ab') as f:f.write(gzip.compress(member,mtime=0))

def add_oem_file(image,src,dest,label,mode='0644'):
    if mode not in ('0644','0755'):raise ValueError('Unsupported mode '+mode)
    if not re.fullmatch(r'[a-z0-9_]+',label) or not re.fullmatch(r'/[A-Za-z0-9_.+/-]+',dest):raise ValueError('Unsafe oem file '+dest)
    if exists_in(image,dest):raise ValueError('Refusing to replace existing '+dest)
    parts=dest.split('/')[1:-1]
    for i in range(1,len(parts)+1):
        d='/'+'/'.join(parts[:i])
        if not exists_in(image,d):
            debugfs(image,'mkdir '+d,'sif %s mode 040755'%d,'sif %s uid 0'%d,'sif %s gid 0'%d,  # never an exec type
                    'ea_set %s security.selinux u:object_r:%s:s0'%(d,'vendor_file' if label.endswith('_exec') else label))
    debugfs(image,'write %s %s'%(src,dest),'sif %s mode 0100%s'%(dest,mode[1:]),'sif %s uid 0'%dest,'sif %s gid 0'%dest,
            'ea_set %s security.selinux u:object_r:%s:s0'%(dest,label))

def replace_oem_text(image,path,old,new):
    # Rewrite one owned text file in compat.ext4, keeping mode, owner and SELinux label.
    with tempfile.TemporaryDirectory() as td:
        cur=pathlib.Path(td)/'cur';subprocess.run(['debugfs','-R','dump %s %s'%(path,cur),str(image)],check=True,capture_output=True,env=ENV)
        text=cur.read_text()
        if text.count(old)!=1:raise ValueError('%s: anchor not found exactly once'%path)
        ea=subprocess.run(['debugfs','-R','ea_get -V %s security.selinux'%path,str(image)],check=True,capture_output=True,text=True,env=ENV).stdout.strip()
        if not re.fullmatch(r'u:object_r:[a-z0-9_]+:s0',ea):raise ValueError('%s: unexpected label %r'%(path,ea))
        upd=pathlib.Path(td)/'new';upd.write_text(text.replace(old,new))
        debugfs(image,'rm '+path,'write %s %s'%(upd,path),'sif %s mode 0100644'%path,'sif %s uid 0'%path,'sif %s gid 0'%path,
                'ea_set %s security.selinux %s'%(path,ea))
    subprocess.run(['e2fsck','-fn',str(image)],check=True,capture_output=True,env=ENV)

def strip_oem_lines(image,path,pattern):
    # Remove every line of an owned text file in compat.ext4 that matches pattern (a regex on the whole line).
    with tempfile.TemporaryDirectory() as td:
        cur=pathlib.Path(td)/'cur';subprocess.run(['debugfs','-R','dump %s %s'%(path,cur),str(image)],check=True,capture_output=True,env=ENV)
        lines=cur.read_text().splitlines(keepends=True)
        kept=[l for l in lines if not re.fullmatch(pattern,l.rstrip('\n'))]
        removed=[l.strip() for l in lines if re.fullmatch(pattern,l.rstrip('\n'))]
        if not removed:raise ValueError('%s: no line matches %s'%(path,pattern))
        ea=subprocess.run(['debugfs','-R','ea_get -V %s security.selinux'%path,str(image)],check=True,capture_output=True,text=True,env=ENV).stdout.strip()
        if not re.fullmatch(r'u:object_r:[a-z0-9_]+:s0',ea):raise ValueError('%s: unexpected label %r'%(path,ea))
        upd=pathlib.Path(td)/'new';upd.write_text(''.join(kept))
        debugfs(image,'rm '+path,'write %s %s'%(upd,path),'sif %s mode 0100644'%path,'sif %s uid 0'%path,'sif %s gid 0'%path,
                'ea_set %s security.selinux %s'%(path,ea))
    subprocess.run(['e2fsck','-fn',str(image)],check=True,capture_output=True,env=ENV)
    return removed

def kernel_assets(kdir,tmp,manifest,profile_name):
    """Copy a tools/build_profile_kernel.py output into the asset directory; returns (spec, modules root)."""
    spec=json.loads((kdir/'kernel.json').read_text())
    if spec.get('profile')!=profile_name:raise ValueError('kernel build is for profile %r, not %r'%(spec.get('profile'),profile_name))
    if 'kernel_sha256' not in spec:raise ValueError('kernel build was not compiled (no kernel_sha256 in kernel.json)')
    if sha(kdir/'kernel')!=spec['kernel_sha256']:raise ValueError('kernel image does not match kernel.json')
    for n in ['kernel','kernel.json','kernel.config']:shutil.copyfile(kdir/n,tmp/n)
    (tmp/'modules').mkdir()
    for m in spec['ramdisk_modules']:
        src=kdir/'ramdisk-modules'/m['file']
        if sha(src)!=m['sha256']:raise ValueError('ramdisk module hash mismatch: '+m['file'])
        shutil.copyfile(src,tmp/'modules'/m['file'])
    manifest['modules']=[{k:m[k] for k in ['name','file','sha256','depends','aliases']} for m in spec['ramdisk_modules']]
    manifest['replacement_kernel']={'file':'kernel','sha256':spec['kernel_sha256'],'release':spec['release'],'profile':profile_name,
                                    'source_commit':spec['source_commit'],'patches':spec['patches'],'fragments':spec['fragments']}
    return spec,kdir/'modules'/'lib/modules'/spec['release']

def regenerate_gate(cfg,cmd):
    # Replace the SMBIOS admission block of the default entry with the shared profile list.
    m=re.search(r"(menuentry '[^']*' \{\n)( insmod smbios\n.*?)( if \[ \"\$allowed\" = \"1\" \]; then\n)",cfg,re.S)
    if not m:raise ValueError('native-grub.cfg: admission block not found')
    cfg=cfg[:m.start(2)]+smbios_gate(cmd)+cfg[m.end(2):]
    return cfg.replace("This experiment is restricted to the tested HP 15-fe1xxx / 8C4F or QEMU.",
                       "This experiment requires a known hardware profile (exact SMBIOS match) or QEMU.")

def main():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--assets',required=True,type=pathlib.Path,help='existing kit assets directory (read only)')
    p.add_argument('--output',required=True,type=pathlib.Path,help='NEW output assets directory')
    p.add_argument('--profile',default='hp-dragonfly-g4',choices=sorted(PROFILES))
    p.add_argument('--gki-modules',type=pathlib.Path,help='output directory of tools/build_gki_modules.py')
    p.add_argument('--camera',type=pathlib.Path,help='camera stack directory (layout of /oem/camera)')
    p.add_argument('--kernel',type=pathlib.Path,help='output directory of tools/build_profile_kernel.py --compile (profiles with a kernel)')
    p.add_argument('--surface',type=pathlib.Path,help='surface/build-iptsd.sh output directory (layout of /oem/surface)')
    p.add_argument('--firmware-cache',type=pathlib.Path,default=pathlib.Path('profile-firmware-cache'))
    a=p.parse_args();src=a.assets.resolve();out=a.output.absolute();profile=PROFILES[a.profile]
    if out.exists() or out.is_symlink():p.error('Output must not exist')
    if not shutil.which('debugfs') or not shutil.which('e2fsck'):p.error('Missing e2fsprogs (debugfs, e2fsck)')
    manifest=json.loads((src/'native-assets.json').read_text())
    for n,h in manifest['files'].items():
        if sha(src/n)!=h:raise ValueError('Source asset hash mismatch: '+n)
    cache=a.firmware_cache.resolve();fetched=[(e,fetch(e,cache)) for e in profile['files']]
    tmp=out.with_name(out.name+'.partial')
    if tmp.exists():p.error('Remove stale '+str(tmp))
    if profile.get('kernel') and not a.kernel:p.error('profile %s needs --kernel (tools/build_profile_kernel.py output)'%a.profile)
    if a.kernel and not profile.get('kernel'):p.error('profile %s does not use a replacement kernel'%a.profile)
    shutil.copytree(src,tmp,symlinks=False)
    try:
        kspec,kmods=(kernel_assets(a.kernel.resolve(),tmp,manifest,a.profile) if a.kernel else (None,None))
        if profile.get('stock_modules') is False:
            # Google's vendor_dlkm / system_dlkm modules cannot load on the replacement kernel.
            strip_oem_lines(tmp/'compat.ext4','/init.gbrunch.rc',r'\s*insmod /(vendor|system)/lib/modules/\S+')
        known={v['name'] for v in manifest['firmware']}
        for e,f in fetched:
            if e['target']=='initrd':
                if e['name'] in known:continue
                dest=tmp/'firmware'/e['name'];dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(f,dest)
                manifest['firmware'].append({'name':e['name'],'sha256':e['sha256'],'bytes':e['bytes'],'package':'linux-firmware '+COMMIT})
            elif e['target']=='license':
                shutil.copyfile(f,tmp/'licenses'/e['name'])
        add_oem_firmware(tmp/'compat.ext4',[(e,f) for e,f in fetched if e['target']=='oem'])
        for rel,label in profile.get('oem_files',[]):
            # A profile's own oem/ file wins; otherwise the shared one in profiles/common/oem.
            src=PROFILE_DIR/a.profile/'oem'/rel
            if not src.exists():src=PROFILE_DIR/'common'/'oem'/rel
            add_oem_file(tmp/'compat.ext4',src,'/'+rel,label)
        if profile.get('vendor_files') or kspec or profile.get('policy_rules'):
            patch_tool_initrd(tmp/'tool-initrd.gz',profile.get('vendor_files',[]),PROFILE_DIR/a.profile,a.camera,no_stock_modules=bool(kspec),
                              policy_rules=profile.get('policy_rules',[]))
        mods=list(profile.get('oem_modules',[]))
        if any('module' in m for m in mods) and not kspec:raise ValueError("'module' entries need a replacement kernel (--kernel)")
        if any('file' in m for m in mods) and not a.gki_modules:raise ValueError('profile needs --gki-modules (tools/build_gki_modules.py output)')
        # Expand kernel-build module names to their dependency closure (modules.dep order); a module already
        # loaded at an earlier stage is not listed again.
        expanded=[];loaded=set()
        for m in mods:
            if 'module' in m:
                for c in module_closure(kmods.parent.parent.parent,kspec['release'],[m['module']]):
                    if c['file'] in loaded:continue
                    loaded.add(c['file']);e={'file':c['file'],'src':kmods/c['path'],'sha256':c['sha256'],'stage':m['stage']}
                    # 'args': module parameters for the insmod line of the named module itself (not its dependencies)
                    if m.get('args') and c['file'][:-3].replace('-','_')==m['module'].replace('-','_'):e['args']=m['args']
                    expanded.append(e)
            else:expanded.append(m)
        mods=expanded
        for m in mods:
            if 'stock' in m:continue
            ko=m.get('src') or a.gki_modules/m['file']
            if sha(ko)!=m['sha256']:raise ValueError('module hash mismatch: %s'%ko)
            add_oem_file(tmp/'compat.ext4',ko,'/modules/'+m['file'],'vendor_file')
        cams=profile.get('oem_camera',[])
        if any('src' not in c for c in cams) and not a.camera:raise ValueError('profile needs --camera (camera stack build output)')
        for c in cams:
            f=PROFILE_DIR/a.profile/c['src'] if 'src' in c else a.camera/c['file']
            if sha(f)!=c['sha256']:raise ValueError('camera file hash mismatch: %s'%f)
            add_oem_file(tmp/'compat.ext4',f,'/camera/'+c['file'],c.get('label','vendor_file'),c.get('mode','0644'))
        # Files the kit may not carry (vendor firmware): the manifest names them, the assembler takes them from
        # --local-files DIR, and the tool VM writes them into the locally built GBVENDOR. Empty placeholders in /oem
        # give init a bind-mount target inside firmware_class.path.
        local=[e for e in profile.get('vendor_files',[]) if 'local' in e]
        if local:manifest['local_files']=[{k:e[k] for k in ['local','sha256','bytes','fetch']} for e in local]
        else:manifest.pop('local_files',None)
        for rel in profile.get('oem_placeholders',[]):
            with tempfile.NamedTemporaryFile() as empty:add_oem_file(tmp/'compat.ext4',empty.name,'/'+rel,'vendor_firmware_file')
        surf=profile.get('oem_surface',[])
        if surf and not a.surface:raise ValueError('profile needs --surface (surface/build-iptsd.sh output)')
        for c in surf:
            f=a.surface/c['file']
            if sha(f)!=c['sha256']:raise ValueError('surface file hash mismatch: %s'%f)
            add_oem_file(tmp/'compat.ext4',f,'/surface/'+c['file'],c.get('label','vendor_file'),c.get('mode','0644'))
        add_oem_file(tmp/'compat.ext4',SKIP_SETUP_SCRIPT,'/gbrunch-skip-setup.sh','shell_data_file')
        rc=tmp/'init-skipsetup.rc'
        subprocess.run(['debugfs','-R','dump /init.gbrunch.rc %s'%rc,str(tmp/'compat.ext4')],check=True,capture_output=True,env=ENV)
        text=rc.read_text();rc.unlink()
        replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',text[-200:],text[-200:]+SKIP_SETUP_RC)
        # 16833189 renamed the power and thermal HAL init files (pixel-libperfmgr/pixel -> desktop). The V7 import
        # list only names the old files, so on 17068098 no IPower service started and system_server's
        # PowerManagerService waited for it until the watchdog killed it, every 65 s (Surface Pro 7, 2026-12-10:
        # Google logo, then a black screen). Import both names; init only warns about a missing import file.
        if RC_RENAME_ANCHOR in text:
            replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',RC_RENAME_ANCHOR,RC_RENAME_ANCHOR+RC_RENAMED_IMPORTS)
        if HWC_LOG_GAMMA_RC in text:
            replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',HWC_LOG_GAMMA_RC,'')
        if profile.get('hwc_color_pipeline') and HWC_COLOR_PIPELINE_RC in text:
            replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',HWC_COLOR_PIPELINE_RC,'')
        # Imports a profile does not want (for example the MIPI camera provider on a machine with only a UVC camera).
        for line in profile.get('rc_drop_imports',[]):
            if line+'\n' in text:
                replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',line+'\n','')
        # (the real base image ships the logger; small test images do not)
        if subprocess.run(['debugfs','-R','stat /gbrunch-logger.sh',str(tmp/'compat.ext4')],capture_output=True,text=True,env=ENV).stdout:
            replace_oem_text(tmp/'compat.ext4','/gbrunch-logger.sh',LOGGER_ROTATE_ANCHOR,LOGGER_ROTATE_ANCHOR+LOGGER_ROTATE)
        if profile.get('init_append'):
            rc=tmp/'init-append.rc'
            subprocess.run(['debugfs','-R','dump /init.gbrunch.rc %s'%rc,str(tmp/'compat.ext4')],check=True,capture_output=True,env=ENV)
            text=rc.read_text();rc.unlink()
            replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',text[-200:],text[-200:]+profile['init_append'])
        def insmods(stage):
            return ''.join('    insmod %s%s\n'%(m.get('stock') or '/oem/modules/'+m['file'],' '+m['args'] if m.get('args') else '')
                           for m in mods if m['stage']==stage)
        if profile.get('init_binds') or mods or profile.get('init_post_fs_data') or kspec:
            binds=''.join('    mount none %s %s bind\n'%(s,d) for s,d in profile.get('init_binds',[]))
            if kspec:
                # Replacement kernels are built without Rust, so there is no /dev/ashmem; the kernel answers the
                # ashmem ioctls on memfd instead (gki-kernel/patches/0001). libcutils only takes that path when
                # sys.use_memfd is true (it defaults to false and then opens /dev/ashmem: "Android Setup keeps
                # stopping" on the Surface Pro 7, first hardware boot 2026-11-09).
                binds+='    setprop sys.use_memfd true\n'
            binds+=insmods('early-init')+''.join('    %s\n'%c for c in profile.get('init_early',[]))
            replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc',INIT_ANCHOR,INIT_ANCHOR+binds)
            late=insmods('post-fs-data')+''.join('    %s\n'%c for c in profile.get('init_post_fs_data',[]))
            if late:replace_oem_text(tmp/'compat.ext4','/init.gbrunch.rc','on post-fs-data\n','on post-fs-data\n'+late)
        if profile.get('logger_capture'):
            replace_oem_text(tmp/'compat.ext4','/gbrunch-logger.sh',LOGGER_ANCHOR,LOGGER_CAPTURE+LOGGER_ANCHOR)
        if profile.get('logger_extra'):  # profile-specific captures, same shape as LOGGER_CAPTURE
            replace_oem_text(tmp/'compat.ext4','/gbrunch-logger.sh',LOGGER_ANCHOR,profile['logger_extra']+LOGGER_ANCHOR)
        compat=sha(tmp/'compat.ext4')
        if profile.get('compat_sha256') is None:
            print('WARNING: profile compat.ext4 is not pinned yet; derived image is '+compat,flush=True)
        elif manifest['files']['compat.ext4']==BASE_COMPAT and compat!=profile['compat_sha256']:
            raise ValueError('Derived compat.ext4 %s differs from the pinned profile image %s'%(compat,profile['compat_sha256']))
        if manifest['files']['compat.ext4']!=BASE_COMPAT:
            print('WARNING: source kit is not the tested V7 image; the trial/installer will refuse this compat.ext4',flush=True)
        extra=profile.get('cmdline_append','')
        if extra and extra not in manifest['cmdline']:
            if not re.fullmatch(r'[A-Za-z0-9_.=, -]+',extra):raise ValueError('Unsafe cmdline_append')
            manifest['cmdline']=manifest['cmdline'].replace(' androidboot.init_rc=',' '+extra+' androidboot.init_rc=',1)
            assert extra in manifest['cmdline'],'cmdline anchor androidboot.init_rc= not found'
        # The boot menu admits the board only if this build's command line carries its required options.
        if profile['board'] not in {v['board'] for v in googlebook_boot_menu.admitted(manifest['cmdline'])}:
            raise ValueError('cmdline_append lacks the boot menu requirements for board '+profile['board'])
        cfg=tmp/'native-grub.cfg';cfg.write_text(regenerate_gate(cfg.read_text(),manifest['cmdline']))
        # assemble_native_android.py renders grub.cfg with the googlebook_boot_menu.py beside it; ship this
        # branch's copy so the kit's own assemble admits the profile board.
        shutil.copyfile(pathlib.Path(googlebook_boot_menu.__file__),tmp/'googlebook_boot_menu.py')
        # The assembler beside the kit is this branch's copy too (it reads 'replacement_kernel' and kit modules).
        shutil.copyfile(pathlib.Path(__file__).with_name('assemble_native_android.py'),tmp/'assemble_native_android.py')
        # Kit facts (image name, firmware keys, notes) for tools/usb/make-usb-kit.sh and make-dev-kit.sh.
        kit=PROFILE_DIR/a.profile/'kit.json'
        if kit.is_file():
            if json.loads(kit.read_text()).get('profile')!=a.profile:raise ValueError('kit.json profile mismatch')
            shutil.copyfile(kit,tmp/'kit.json')
        # GRUB menu font for high-resolution panels (googlebook_boot_menu.render font=True): DejaVu Sans Mono from the
        # build host (fonts-dejavu-core, free licence) converted by the host's grub-mkfont.
        if profile.get('grub_font_px'):
            ttf=pathlib.Path('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf')
            if not ttf.is_file() or not shutil.which('grub-mkfont'):
                raise SystemExit('grub_font_px needs grub-mkfont and fonts-dejavu-core on the build host')
            subprocess.run(['grub-mkfont','-s',str(int(profile['grub_font_px'])),'-o',str(tmp/'grub-font.pf2'),str(ttf)],check=True)
        record={'profile':a.profile,'board':profile['board'],'cmdline_append':profile.get('cmdline_append',''),'status':'profile: inventory-matched, Android boot not yet observed',
                'policy_rules':[list(r) for r in profile.get('policy_rules',[])],
                'evidence':profile['evidence'],'source':SOURCE,'source_kit_compat_sha256':manifest['files']['compat.ext4'],
                'files':[{k:e[k] for k in ['name','target','sha256','bytes']} for e,_ in fetched],
                'oem_modules':[{'file':m['file'],'sha256':m['sha256'],'stage':m['stage']} for m in mods if 'stock' not in m]}
        # Libraries build_odm_experiment.py replaces by SHA-NI-free copies (tools/sha_less_libcrypto.py).
        if profile.get('sha_less_libcrypto'):record['sha_less_libcrypto']=profile['sha_less_libcrypto']
        if profile.get('lte_mbim'):record['lte_mbim']=True
        if profile.get('grub_font_px'):record['grub_font']={'file':'grub-font.pf2','px':int(profile['grub_font_px']),'sha256':sha(tmp/'grub-font.pf2')}
        if kspec:record['kernel']={'release':kspec['release'],'sha256':kspec['kernel_sha256'],'source_commit':kspec['source_commit'],'patches':kspec['patches']}
        (tmp/('profile-'+a.profile+'.json')).write_text(json.dumps(record,indent=2)+'\n')
        files={}
        for f in sorted(tmp.rglob('*')):
            if f.is_file() and f.name!='native-assets.json':files[str(f.relative_to(tmp))]=sha(f)
        manifest['files']=files;manifest['scope']+=' + '+a.profile+' firmware profile'
        (tmp/'native-assets.json').write_text(json.dumps(manifest,indent=2)+'\n')
        tmp.rename(out)
    except BaseException:
        shutil.rmtree(tmp,ignore_errors=True);raise
    print(json.dumps({'output':str(out),'profile':a.profile,'initrd_firmware':len(manifest['firmware']),
                      'oem_firmware_added':sum(e['target']=='oem' for e,_ in fetched),'compat_sha256':files['compat.ext4']},indent=2))

if __name__=='__main__':main()
