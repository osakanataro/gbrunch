# A/B self-update: slot selection design (2026-12-10)

Status: experimental, implemented and tested on the HP Dragonfly G4 with the ODM layout
(`tools/build_odm_experiment.py --ab`). On 2026-12-10 the Dragonfly took Google's real delta OTA
16833189 → 17068098 from Settings, booted the new slot, marked it successful and finished the snapshot merge.
GRUB's fallback to the old slot was then tested twice (see "Test results").

Profiles with a replacement kernel (Surface Pro 7) are supported and tested on hardware (2026-12-12, R2 -> 17068098
inside SetupWizard, own kernel kept): see section 5. A Google OTA updates their Android, never their kernel.

## Facts this design rests on (checked on 17068098)

- **Update scheme:** Virtual A/B with compressed snapshots (`ro.virtual_ab.enabled=true`,
  `ro.virtual_ab.compression.enabled=true`, userspace snapshots).
  - `ro.product.ab_ota_partitions`: boot, init_boot, product, pvmfw, system, system_dlkm, system_ext, vbmeta,
    vendor, vendor_boot, vendor_dlkm.
  - Until the merge after the first successful boot of the new slot, the old slot stays intact. Fallback works
    without copying anything.
- **Boot control:**
  - Google's HAL (`android.hardware.boot-service.android-desktop`) keeps slot state in ChromeOS GPT attribute bits
    (priority 48-51, tries 52-55, successful 56) and calls `crossystem`.
  - gbrunch does not run it. It runs the AOSP default HAL from `/oem/boot` (service `gbrunch.boot`). That HAL keeps
    `bootloader_control` in `misc` at offset 2048.
  - Layout: `slot_suffix[4]`, magic `BCAB`, version, `nb_slot`/`recovery_tries`/`merge_status` bit fields,
    `slot_info[4]` of 2 bytes each at offset 12 (byte 0 = priority:4, tries_remaining:3, successful_boot:1), and a
    zlib CRC-32 of bytes 0..27 at offset 28.
  - When update_engine finishes, it sets the new slot to priority 15, 7 tries, not successful, and drops the old
    slot to priority 14.
- **What the boot partitions hold:**
  - `boot_X`: a v4 boot image. The kernel starts at offset 4096; its size is the u32 at offset 8.
  - `vendor_boot_X`: v4, page size 2048. The vendor ramdisk table has three fragments:

    | Fragment | Type | Format | Size |
    |---|---|---|---|
    | platform | 1 | plain cpio, starts with the early microcode | 3.0 MiB |
    | recovery | 2 | lz4 | 23 MiB |
    | dlkm | 3 | lz4 | 4.0 MiB |

  - A normal boot needs platform + dlkm, plus the `init_boot_X` ramdisk.
  - The bootconfig is three `androidboot.*` lines; gbrunch already passes them on the kernel command line.
- **The gbrunch archive** (fstab, i915 firmware, xe and its helper modules) is not slot specific, with one
  exception: its xe modules carry the vendor build's vermagic. modversions makes them load on the kernel of a
  neighbouring build; this held for R2 → 17068098.
- **`androidboot.vbmeta.digest`** is `sha256(vbmeta_X[:header+auth+aux])`. Chained vbmeta images are not hashed,
  so a shell can compute it on the device.
- **Sizes:** one slot's boot set is about 41 MiB (kernel 26.7 MiB + initrd 14.5 MiB). EFI-SYSTEM (64 MiB) cannot
  hold two. The ODM EROFS in GBVENDOR uses 32 KiB of its 450 MiB.

## Design

### 1. A boot partition for slot files: GBBOOT

- **Layout:** GBVENDOR is split into GBVENDOR (64 MiB, ODM EROFS at its start) and GBBOOT (the rest, vfat, label
  `GBBOOT`).
- **Contents:**
  ```
  GBBOOT/
    grubenv               1024-byte GRUB environment block
    gbrunch-initrd.lz4    slot-independent gbrunch archive, lz4-legacy (copied from /oem/boot by slotsync)
    slot_a/ kernel  initrd  STAMP
    slot_b/ (same)
    slotsync.log
  ```
- **`slot_X/initrd`** is one file: the platform and dlkm fragments, the init_boot ramdisk and
  `gbrunch-initrd.lz4`, back to back with no padding. This is the byte stream an Android bootloader hands the kernel.
  - Do not pass the parts as separate GRUB initrd files. GRUB pads each file to 4 bytes, and the kernel's lz4 reader
    fails on the padding. The Dragonfly panicked this way on the first try.
- **EFI-SYSTEM** keeps GRUB, `grub.cfg`, and the legacy kernel and initrd. GRUB boots the legacy pair when GBBOOT
  or a slot's files are missing.
- **Images:** `build_odm_experiment.py --ab` splits the image's GBVENDOR (64 MiB GBVENDOR, the rest GBBOOT, partition
  GUID `4ab7c004-…`, basic-data type) and fills GBBOOT with slot a. It runs `gbrunch-slotsync.sh build-slot a` and
  `init a` on the host, with the image's partitions copied to a `GB_BLK` directory and `GB_DISK` set to the image
  file for the GPT. A freshly written disk boots from GBBOOT on the first boot.
- **Existing disks:** `tools/usb/apply-image-update.sh` with an A/B image:
  - If the disk has no GBBOOT, it splits the disk's GBVENDOR like the image (no data moves) and formats GBBOOT.
    The disk's GBVENDOR must be exactly the image's GBVENDOR + GBBOOT.
  - It never copies GBBOOT from the image. After writing, it runs the new GBRUNCH's `gbrunch-slotsync.sh` from Live
    against the disk: it copies the new `gbrunch-initrd.lz4` to GBBOOT and rebuilds the slot that grubenv names
    (slot a and a fresh grubenv on a new GBBOOT). With `--system` it rebuilds slot a, runs `init a`, and
    `misc-activate a` (slot a active and successful, slot b unbootable).
  - A disk with GBBOOT and an image without it is refused.
- **Not covered:** `dualboot_installer.py` does not know GBBOOT yet.

### 2. GRUB chooses the slot

- **grubenv variables:**

  | Variable | Values | Meaning |
  |---|---|---|
  | `gb_active` | `a` or `b` | slot to boot |
  | `gb_ok_a`, `gb_ok_b` | 0 or 1 | slot has booted successfully |
  | `gb_tries_a`, `gb_tries_b` | 3, 2, 1, 0 | boot attempts left; GRUB has no arithmetic, so the script steps them down with if chains |
  | `gb_uuid_X`, `gb_vbsize_X`, `gb_digest_X` | | PARTUUID of `boot_X`, vbmeta size and digest |
  | `gb_stamp_X` | 16 hex digits | first 16 digits of the vbmeta digest: identifies the build in that slot |
  | `gb_failed_X` | stamp | that build of slot X failed; slotsync does not re-arm it unless update_engine applies it again (job 2) |
  | `gb_miscoff_X` | stamp | slotsync marked that build unbootable in `misc` (job 5) |
  | `gb_gone_X` | 1 or empty | slot X has no system: the update to the other slot was merged |

- **`gbslot_boot` in grub.cfg** (generated by `ab_grub_cfg()` in `build_odm_experiment.py`):
  1. `search --label GBBOOT`, then `load_env` from it.
  2. Let `s=$gb_active`. If `gb_ok_$s` is not 1:
     - if `gb_tries_$s` > 0, step it down, `save_env`, and print `slot s: new build, n tries left after this one`;
     - otherwise print `slot s has no tries left: falling back` and switch `s` to the other slot.
     - If `gb_gone_$s` is 1 (also for a hand-picked slot), print `slot s has no system since the last update
       merged` and boot the other slot.
  3. Boot:
     ```
     linux  ($gbboot)/slot_$s/kernel <profile cmdline> androidboot.slot_suffix=_$s \
            androidboot.boot_part_uuid=$u androidboot.vbmeta.size=$vs androidboot.vbmeta.digest=$vd \
            androidboot.gbrunch_manual=$manual
     initrd ($gbboot)/slot_$s/initrd
     ```
  4. If GBBOOT or the slot files are missing, boot the legacy EFI kernel and initrd with slot a.
- **Menu:**
  - The default entry is "Googlebook OS - A/B slot from GBBOOT".
  - "A/B: boot slot a/b (no try counting)" boots a slot by hand. They pass `androidboot.gbrunch_manual=1`, so
    slotsync does not take a hand-picked boot for a fallback.
  - The legacy entry stays as a fallback.
- `save_env` on vfat works when grubenv is a preallocated 1024-byte file. This was checked on the Dragonfly.

### 3. gbrunch.slotsync: Android-side service

- `profiles/common/oem/boot/gbrunch-slotsync.sh` is installed at `/oem/boot`. It is a POSIX sh script using toybox
  `od`, `dd`, `sha256sum`; no new binary.
- **Service:** `gbrunch.slotsync`, started at `sys.boot_completed=1`, user root, domain `gbrunch_slotsync`.
  - The domain is declared in the ODM CIL.
  - It may read `boot_*`, `vendor_boot_*`, `init_boot_*`, `vbmeta_*` and `misc`, and write `misc` (job 5).
  - It may write files on GBBOOT, which `init.gbrunch.rc` mounts at `/oem/gbboot` with context
    `gbrunch_gbboot_file`.
- **Jobs of `daemon`:**
  1. **Keep the running slot current.** If `/oem/boot/gbrunch-initrd.lz4` differs from GBBOOT's copy, or the slot's
     vbmeta digest differs from grubenv, rebuild the running slot.
     - `build-slot` writes `slot_X.new/`, syncs, and renames it. A half-written slot is never selectable.
  2. **Follow `misc`.** Poll every 10 s.
     - When update_engine makes the other slot active (end of postinstall), build that slot. Then set
       `gb_active=X`, `gb_tries_X=3` and `gb_ok_X=0`.
     - A build whose stamp is in `gb_failed_X` is not armed again, with one exception: if slotsync itself marked
       that build unbootable in `misc` (`gb_miscoff_X`), a new activation can only come from update_engine
       applying the update again (Settings "Try again"). slotsync then clears the failure and arms the slot, as a
       real bootloader would.
     - Arming a slot clears `gb_gone_X`.
  3. **Mirror success.** When `misc` shows the running slot successful, set `gb_ok_X=1` and `gb_tries_X=0`.
     update_verifier and update_engine set the successful flag after boot.
     - If the other slot was the old ok slot, this is the first good boot of an update. update_engine merges the
       snapshots now, and after the merge the old slot's dynamic partitions in super are gone. slotsync sets
       `gb_gone_<old>=1` and `gb_ok_<old>=0`, so GRUB never boots it.
  4. **Notice a fallback.** If grubenv names another slot that is not marked ok, GRUB ran out of tries. Record
     `gb_failed_<slot>=<stamp>` and set `gb_active` back to the running slot.
     - This is skipped when the kernel command line has `androidboot.gbrunch_manual=1`.
  5. **Tell update_engine about the fallback.** A real bootloader marks a slot that ran out of tries as unbootable
     in `misc`; slotsync does the same.
     - It sets the failed slot's byte to priority 0, tries 0, not successful, and rewrites the CRC-32.
     - Before writing, it checks that the stored CRC is valid. After writing, it reads the bytes back.
     - The CRC code is written to stay correct under mksh's 32-bit signed arithmetic.
     - On success it records `gb_miscoff_<slot>=<stamp>`.
  6. **Last pass at shutdown.** SetupWizard reboots on its own as soon as its mandatory update is installed, and
     "Restart now" can be pressed right away; either may beat the 10 s poll. `gbrunch.slotsync_now` (oneshot,
     `shutdown critical`) starts on `sys.shutdown.requested`, which ShutdownThread sets first, and runs
     `gbrunch-slotsync.sh sync-now`: one pass of jobs 2 and 3. A lock directory on GBBOOT (`.lock`, mkdir is atomic
     on vfat) keeps it and the daemon from building a slot at the same time; the daemon clears a stale lock at start.
     That pass still races the reboot: on the Surface Pro 7, init rebooted 0.7 s after update_engine switched misc
     and killed the pass after it built slot b but before it wrote grubenv. GRUB booted a, and Android on a dropped
     the pending update (SetupWizard then reported an install error). A second pass, `gbrunch.slotsync_last`, now
     runs from `on shutdown` with `exec_start`. init runs that trigger inside its reboot sequence and does not reboot
     until the pass exits.
  7. **Stale switch at boot.** If misc names the other slot (not yet successful) while grubenv chose this one, the
     switch was missed before the last reboot, and the update is gone. The daemon marks that slot unbootable in misc
     and records `gb_failed`/`gb_miscoff`, as for a fallback. Applying the update again re-activates it in misc and
     re-arms it (job 3). Not yet seen on hardware since the fix.
- **Other commands** (also usable from Ubuntu Live): `build-slot a|b`, `init a|b`, `show`, `misc`, `misc-activate a|b`, `sync-now`.

### 4. Enabling update_engine and postinstall

- `init.gbrunch.rc` imports `/system/etc/init/update_engine.rc` and `update_verifier.rc`, and runs
  `exec_start update_verifier` at `post-fs-data`.
- **Two things that block postinstall on a PC.** Both were found on the Dragonfly. While either is present,
  Settings sits at "Optimizing your device" forever.
  1. **debugfs must not be mounted.** ART's pre-reboot dexopt (`dexopt_chroot_setup`) bind-mounts every mount under
     `/sys` into its chroot, and SELinux denies it debugfs. The Dragonfly profile mounted debugfs at boot for
     pmcdiag. That mount is now only made when `persist.gbrunch.debugfs=1` is set (`prepare_profile_assets.py`).
  2. **`google_desktop_firmware_updater` is stubbed.** `updater-wrapper-system` runs it from the running `/system`
     to update the Googlebook GSC and AP/EC firmware. It waits forever for the GSC executor service, because
     gbrunch does not load `gscutil-executor.rc`. Past that wait, it would flash Googlebook firmware.
     - gbrunch bind-mounts `profiles/common/oem/stubs/google_desktop_firmware_updater` (label `system_file`) over
       it in early-init. The stub does nothing and exits 0.
- Updates stay user-initiated from Settings. The SetupWizard OTA skip and the Gservices overrides stay.

### 5. Profiles with a replacement kernel (Surface Pro 7)

The Surface Pro 7 cannot boot Google's kernel (no Ice Lake i915, no AVX-VNNI emulator). Its A/B image keeps its own
kernel and lets an OTA update everything else.
- **Kernel.** For a profile whose assets carry `replacement_kernel`, `build_odm_experiment.py --ab` checks the EFI
  kernel against the profile hash and writes `linux /EFI/GBRUNCH/kernel` into `gbslot_boot`. Every slot boots that
  kernel; `slot_X/kernel` (Google's, still extracted by slotsync) is not used. The kernel is 24 MB and does not fit
  in GBRUNCH (9 MB free), so it stays on the EFI partition. A kernel update is still `apply-image-update.sh`
  (EFI-SYSTEM and GBRUNCH); it serves both slots at once.
- **First-stage modules.** The profile's initrd overlay (i915 closure, `modules.load`, display firmware, fstab) is
  everything after Google's ramdisks, so it becomes `gbrunch-initrd.lz4` exactly as on the Dragonfly. Google's
  ramdisk modules stay in the initrd but are not in `modules.load`.
- **Both slots follow the initrd part.** When slotsync finds a new `gbrunch-initrd.lz4` in GBRUNCH (after a kernel
  update), it rebuilds the running slot and also the other slot, unless that slot is gone. GRUB may still boot the
  other slot, and its modules must match the one EFI kernel.
- **GBVENDOR additions.** The Surface Pro 7's GBVENDOR adds the same files as the Dragonfly's plus the IPU4P camera
  firmware (local only). Firmware that GBVENDOR adds below `/vendor/firmware` goes to `/odm/firmware`, which
  ueventd also searches. The profile's SELinux rules come from the assets' `extra-rules.json`, as before.
- **Limits.** The kernel stays at its ACK revision. That works while Google's Android stays on the same kernel
  branch and KMI (16693588 to 17068098 did). A build that needs a newer kernel, or that uses CPU instructions the
  Ice Lake lacks, fails to boot and GRUB falls back. The kernel's security fixes still come only from rebuilding it.

## Test results (Dragonfly, 2026-12-10)

| Phase | What | Result |
|---|---|---|
| 0 | Split GBVENDOR/GBBOOT by hand. Build `slot_a` with slotsync from Live. Boot slot a from GBBOOT. | Boots. `ro.boot.*`, module list and services match the legacy boot. |
| 1 | Fresh R2 16833189 (ODM + A/B). Settings applies Google's 121 MB delta to 17068098. | Install and postinstall finish (after the two fixes in section 4). slotsync builds `slot_b` within 1 s and arms grubenv. GRUB boots b. `ro.build.fingerprint` is 17068098. b is marked successful 1 s after boot. The snapshot merge completes about 30 s after boot. Power and thermal HALs run. |
| 2 | Fallback with a broken slot initrd: grubenv on the broken slot with 3 tries; `misc` set as update_engine leaves it. | Three panics, then GRUB prints "no tries left: falling back" and boots the good slot. slotsync records `gb_failed_a`, sets `gb_active` back, and marks a unbootable in `misc` (CRC valid). No SELinux denials. |

| 3 | Real failed update: fresh R2, Settings applies the 121 MB delta; before the first boot of b, `slot_b/initrd` is broken. | Three panics, fallback to a (R2). slotsync records the failure and marks b unbootable in `misc`. Settings shows "Couldn't update / Installation problem / Try again". |
| 5 | Stock SetupWizard on a fresh R2 install (`keep-setupwizard` on GBLOG). | The wizard finds the mandatory 121 MB update, installs it and reboots by itself. The shutdown pass (job 6) built `slot_b` and armed grubenv within 1 s of the shutdown request; the daemon had not seen the misc change yet. b boots 17068098, the wizard finishes, the merge completes, and slotsync sets `gb_gone_a=1`. |
| 4 | "Try again" after phase 3, with `slot_b/initrd` restored. | update_engine applies the update again and activates b. slotsync logs "update_engine re-activated slot b … trying it again", builds b and arms grubenv. b boots 17068098, is marked successful, and the merge completes. |


## Test results (Surface Pro 7, 2026-12-11/12)

| Step | What | Result |
|---|---|---|
| 1 | Back up the whole internal disk to the NAS. Write R2 16833189 (ODM + A/B, own kernel) with `apply-image-update.sh --internal --system`. Wipe userdata and metadata. | GBVENDOR split and slot a built from Live. GRUB boots slot a with `/EFI/GBRUNCH/kernel`. SetupWizard is shown. |
| 2 | SetupWizard applies the 121 MB delta to 17068098. | Install and postinstall succeed. init reboots 0.7 s later and kills the shutdown pass before grubenv. GRUB boots a, Android drops the update, SetupWizard shows an install error. |
| 3 | Add `gbrunch.slotsync_last` (`on shutdown`, `exec_start`). Wipe and retry. | GRUB: "slot b: new build". Slot b boots 17068098 on `6.18.21-gbrunch-sp7`. b is marked successful, the merge completes and slot a is marked gone. SetupWizard finishes; Settings reports the 2026-12-01 patch level. |
| 4 | Write the NAS backup back. | Every hash matches. The device boots with its old data, lock screen and pen. |

## Lessons

- **Never downgrade across a security patch level with userdata kept.** R2 on 17068098's userdata loops at the
  lock screen: KeyMint rejects the keys with `INVALID_KEY_BLOB`. Wipe userdata and metadata instead.
- **After the merge, the old slot is empty.** Virtual A/B reuses the old slot's space in super, so a merged update
  cannot be rolled back by switching slots. Pointing grubenv and `misc` at the old slot bootloops. Going back to an
  old build needs super and the slot's boot partitions rewritten. `gb_gone_X` now guards GRUB against this.
- **SetupWizard needs no skip on A/B images.** Without update_engine the wizard cannot get past its mandatory
  update, so `gbrunch-skip-setup.sh` marks the device set up. With update_engine it installs the update and
  continues; `build_odm_experiment.py --ab` no longer starts `gbrunch.skipsetup`. Non-A/B images keep the skip.
- **GBLOG's logger stops after about 5 minutes.** To debug postinstall, keep a filtered logcat running for the whole
  boot.

## Known risks and open items

- **init.gbrunch.rc imports vendor rc files by name.** A rename in an update (as in 16833189) starts the new slot
  without a HAL, and the boot never completes.
  - The fallback catches it, but the update can never succeed.
  - Options: import whole directories with an exclusion mechanism (init has none), or keep slot-specific compat
    data. Unsolved.
- **The ODM SELinux CIL must compile against the new slot's policy.** A removed type fails the compile, and the
  fallback catches it.
- **xe modules in the slot-independent gbrunch archive.** No vermagic guard yet. It worked for R2 → 17068098; a
  larger kernel jump may need the xe modules left out of the early archive.
- **vendor_boot cmdline/bootconfig changes in an update are ignored** (gbrunch's cmdline is fixed).
- **userdata is not encrypted in this experiment.** Virtual A/B COW files on /data worked unencrypted.
- **No GBBOOT support in the dual-boot installer** (section 1).
- The Dragonfly currently carries the slotsync, policy and grub.cfg changes written in place. A rebuilt image from
  this source would match, except for the extended OTA logcat that was added to its logger by hand.
