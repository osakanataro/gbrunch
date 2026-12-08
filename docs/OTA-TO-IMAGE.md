# A newer Ruby build from Google's OTA

Google offers a Googlebook its next build as an A/B OTA package before, or instead of, a new recovery image. gbrunch
keeps Google's super/system/vendor/boot bytes unchanged, so the partitions of a recovery it was built from are exactly
the source an OTA expects. The PC turns the OTA into a recovery-style raw disk, and `assemble_native_android.py`
builds the gbrunch image from it as from an official recovery. Nothing is updated on the laptop itself: gbrunch
boots slot a with its own boot menu, so Google's update_engine must not switch slots
(`apply-image-update.sh --system` installs the new image while keeping userdata).

Everything below stays local: OTA packages, partitions and raw disks are Google's bytes.

## 1. Which OTA does Google offer?

The device logs it (logcat tag `system_update`, or SetupWizard's `updateUrl=`). A PC can ask Google's check-in
service the same question with only the build fingerprint and its time (`ro.vendor.build.fingerprint`,
`ro.vendor.build.date.utc` from vendor_a's `/build.prop`); gbos-x86's `tools/ota_check.py` does this.
On 2026-12-08 Google offered:

| from | to | package |
|---|---|---|
| 16693588 (R5) | 17068098 | full, 3049315157 bytes, `4364059891e016216068c6f2c7cdf677dacb7cba.zip` |
| 16833189 (R2) | 17068098 | delta, 121345322 bytes, `974a4aa3fef0c50640f44013b033290f659fc5ad.zip` |

Package URLs are `https://ota.googlezip.net/packages/ota-api/package/<sha1>.zip`; the file name is the package's
SHA-1, so check it (`sha1sum`). `tools/ota_payload.py list PACKAGE` prints the source and target builds and every
partition with its sha256.

## 2. Partitions of the target build

Full package: `tools/ota_payload.py extract PACKAGE DIR` writes NAME.img and checks each against the payload.

Delta package: the source partitions come from the source build's recovery raw (each is checked against the
payload's `old_partition_info` before use), and AOSP's `ota_extractor` applies the operations (BROTLI_BSDIFF,
PUFFDIFF, LZ4DIFF_*). It is in `otatools.zip` of an AOSP CI build, e.g. 17087704
`aosp_cf_x86_64_only_phone-userdebug` (sha256 dc5f9b357fec4010f76190343be378c966cbda6924dec9e2576c980d0586dee1,
the build gbos-x86 pins). Run it without network, with a writable /tmp (puffin caches there):

    bwrap --unshare-net --unshare-pid --die-with-parent --ro-bind /usr /usr --symlink usr/lib /lib \
      --symlink usr/lib64 /lib64 --symlink usr/bin /bin --proc /proc --dev /dev --tmpfs /tmp \
      --ro-bind OT /ot --ro-bind PACKAGE /pkg.zip --ro-bind SRC /in --bind NEW /out \
      /ot/bin/ota_extractor --payload /pkg.zip --payload_offset OFFSET --input_dir /in --output_dir /out

`OFFSET` is payload.bin's data offset in the zip (`ota_payload.payload_offset`). Check every NEW/NAME.img against
the sha256 that `ota_payload.py list` prints.

These checks trust the manifest inside the package; the package's own signature is not verified. Take packages
only from Google over HTTPS and check the SHA-1 file name.

## 3. Raw disk

    tools/ota_to_raw.py --base SOURCE.raw --images NEW --output TARGET.raw

writes the boot partitions to their `_a` slots and repacks super with the new `_a` logical partitions in Google's
order at 1 MiB alignment, with new LP metadata in every slot. With no images it reproduces the base byte for byte.

Result for 16833189 + the delta above (`ruby-17068098-from-delta.raw`, sha256
2a1c4e32f94e34176ee65a65c46571643c46501d997bb4f43866da546028e701), compared with the official 17068098 recovery:
the GPT, boot_a, init_boot_a, vendor_boot_a, vbmeta_a, pvmfw_a and every `_a` logical partition, at the same
offsets, are identical. Slot b (boot_b ... pvmfw_b, system_b), KERN-B, ROOT-B, ota_recovery_a and metadata stay
16833189's: an OTA does not carry them, and gbrunch does not use them.

## 4. Image

`assemble_external_lab.RECOVERIES` lists the derived raw as a `derived` 17068098 entry, so
`assemble_native_android.py --recovery-raw TARGET.raw` accepts it by hash, with 17068098's kernel, vendor_a and
vendor_dlkm offsets and stock module hashes. A new delta needs its own entry (run the steps, then pin the hash).
