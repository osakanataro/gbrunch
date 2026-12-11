#!/system/bin/sh
# gbrunch slot sync (docs/AB-UPDATE-DESIGN.md).
#
# Builds one slot's boot files on the GBBOOT vfat partition from the slot's own Android partitions, and keeps the
# GRUB environment block (GBBOOT/grubenv) that grub.cfg's gbslot_boot reads. POSIX sh: runs under Android toybox
# (service gbrunch.slotsync, domain gbrunch_slotsync) and under a Linux live system (coreutils).
#
#   build-slot a|b   slot_X/kernel and slot_X/initrd, vbmeta size/digest, boot partition UUID.
#                    initrd = vendor ramdisk fragments (platform + dlkm, no recovery) + init_boot ramdisk +
#                    GBBOOT/gbrunch-initrd.lz4, back to back with no padding, as an Android bootloader passes them.
#                    The lz4-legacy parts must not be split into separate GRUB initrd files: GRUB pads each file to
#                    4 bytes and the kernel's lz4 reader fails on the padding (Dragonfly panic, 2026-12-10).
#   init a|b         new grubenv: that slot active and known good
#   show             print grubenv
#   misc             print the boot control block of misc (AOSP libboot_control layout)
#   daemon           Android service loop: keep the running slot's files current, follow misc (update_engine's
#                    setActiveBootSlot, markBootSuccessful), and stop GRUB from retrying a slot it fell back from.
#   misc-activate X  (from Live) make slot X active and successful in misc, the other slot unbootable
#   sync-now         one pass of the misc follow-up, for the shutdown sequence (gbrunch.slotsync_now)
#
# Environment: GB_DISK (whole disk or image file holding the GPT; default: the disk of $GB_BLK/misc), GB_BLK (partition symlink dir; default /dev/block/by-name), GB_MNT (mounted GBBOOT; default
# /mnt/gbboot, must already be mounted), GB_LOG (optional log file), GB_INITRD_SRC (daemon: gbrunch initrd part to
# keep on GBBOOT; default /oem/boot/gbrunch-initrd.lz4).
set -eu
BLK=${GB_BLK:-/dev/block/by-name}
MNT=${GB_MNT:-/mnt/gbboot}
ENV=$MNT/grubenv

log() { echo "slotsync: $*"; if [ -n "${GB_LOG:-}" ]; then echo "$(date '+%F %T') $*" >>"$GB_LOG"; fi; }
die() { log "ERROR: $*"; exit 1; }
u32() { od -An -tu4 -j"$2" -N4 "$1" | tr -d ' \n'; }            # little-endian (x86 host)
u8() { od -An -tu1 -j"$2" -N1 "$1" | tr -d ' \n'; }
u64be() { v=0; for b in $(od -An -tu1 -j"$2" -N8 "$1"); do v=$((v * 256 + b)); done; echo "$v"; }
magic() { head -c "$2" "$1" | od -An -c | tr -d ' \n'; }
align() { echo $((($1 + $2 - 1) / $2 * $2)); }
range() { tail -c +"$(($2 + 1))" "$1" | head -c "$3"; }        # dev offset size -> stdout
LZ4MAGIC=$(printf '\002!L\030' | od -An -c | tr -d ' \n')

# Whole disk holding the partitions (by-name/misc -> /dev/block/nvme0n1p24 -> /dev/block/nvme0n1).
disk() { if [ -n "${GB_DISK:-}" ]; then echo "$GB_DISK"; else readlink -f "$BLK/misc" | sed -E 's/p?[0-9]+$//'; fi; }
# Unique GUID of the GPT entry named $1 (UTF-16 name compared as ASCII).
part_uuid() {
	d=$(disk); elba=$(u32 "$d" $((512 + 72))); cnt=$(u32 "$d" $((512 + 80))); esz=$(u32 "$d" $((512 + 84)))
	want=$(printf '%s' "$1" | od -An -tx1 | tr -d ' \n' | sed 's/\(..\)/\100/g')
	i=0; while [ "$i" -lt "$cnt" ]; do
		e=$((elba * 512 + i * esz))
		got=$(od -An -tx1 -j$((e + 56)) -N$((${#1} * 2 + 2)) "$d" | tr -d ' \n')
		if [ "$got" = "${want}0000" ]; then
			set -- $(od -An -tx1 -j$((e + 16)) -N16 "$d")
			echo "$4$3$2$1-$6$5-$8$7-$9${10}-${11}${12}${13}${14}${15}${16}"; return 0
		fi
		i=$((i + 1))
	done
	die "no GPT entry named $1"
}
vb_size() { echo $((256 + $(u64be "$1" 12) + $(u64be "$1" 20))); }
vb_digest() { head -c "$(vb_size "$1")" "$1" | sha256sum | cut -c1-64; }

env_get() { if [ -f "$ENV" ]; then sed -n "s/^$1=//p" "$ENV" | head -n 1; fi; }
env_set() {     # env_set k=v ...
	tmp=$MNT/grubenv.tmp
	{ [ -f "$ENV" ] && grep -E '^[a-z_0-9]+=' "$ENV" || true; } >"$tmp.kv"
	for kv in "$@"; do
		k=${kv%%=*}; grep -v "^$k=" "$tmp.kv" >"$tmp.kv2" || true; echo "$kv" >>"$tmp.kv2"; mv "$tmp.kv2" "$tmp.kv"
	done
	{ echo '# GRUB Environment Block'; cat "$tmp.kv"; } >"$tmp"
	len=$(wc -c <"$tmp"); [ "$len" -le 1024 ] || die "grubenv would exceed 1024 bytes"
	head -c $((1024 - len)) /dev/zero | tr '\0' '#' >>"$tmp"
	cat "$tmp" >"$ENV"; rm -f "$tmp" "$tmp.kv"; sync
}

build_slot() {
	s=$1; boot=$BLK/boot_$s; vb=$BLK/vendor_boot_$s; ib=$BLK/init_boot_$s; vm=$BLK/vbmeta_$s
	for p in "$boot" "$vb" "$ib" "$vm"; do [ -e "$p" ] || die "missing $p"; done
	[ "$(magic "$boot" 8)" = 'ANDROID!' ] || die "boot_$s: no boot image"
	[ "$(u32 "$boot" 40)" = 4 ] || die "boot_$s: header version $(u32 "$boot" 40), want 4"
	[ "$(magic "$ib" 8)" = 'ANDROID!' ] || die "init_boot_$s: no boot image"
	[ "$(magic "$vb" 8)" = 'VNDRBOOT' ] || die "vendor_boot_$s: no vendor boot image"
	[ "$(u32 "$vb" 8)" = 4 ] || die "vendor_boot_$s: header version $(u32 "$vb" 8), want 4"
	[ "$(magic "$vm" 4)" = 'AVB0' ] || die "vbmeta_$s: no AVB0 magic"
	gbi=$MNT/gbrunch-initrd.lz4
	[ -f "$gbi" ] && [ "$(magic "$gbi" 4)" = "$LZ4MAGIC" ] || die "missing or not lz4-legacy: $gbi"
	out=$MNT/slot_$s.new; rm -rf "$out" "$MNT/slot_$s.old"; mkdir -p "$out"

	ks=$(u32 "$boot" 8); range "$boot" 4096 "$ks" >"$out/kernel"
	# init_boot v4: kernel_size 0, ramdisk_size at 12, ramdisk on the page after the 4096-byte header.
	rs=$(u32 "$ib" 12); [ "$(u32 "$ib" 8)" = 0 ] || die "init_boot_$s carries a kernel"
	# vendor_boot v4: ramdisk section after the header; fragments listed in the vendor ramdisk table.
	page=$(u32 "$vb" 12); vrs=$(u32 "$vb" 24); hs=$(u32 "$vb" 2096); dtbs=$(u32 "$vb" 2100)
	ts=$(u32 "$vb" 2112); tn=$(u32 "$vb" 2116); tes=$(u32 "$vb" 2120)
	roff=$(align "$hs" "$page"); toff=$((roff + $(align "$vrs" "$page") + $(align "$dtbs" "$page")))
	: >"$out/initrd"; frags=
	i=0; while [ "$i" -lt "$tn" ]; do
		e=$((toff + i * tes)); fsz=$(u32 "$vb" "$e"); fo=$(u32 "$vb" $((e + 4))); ft=$(u32 "$vb" $((e + 8)))
		# type 1 platform, 2 recovery, 3 dlkm: a normal boot loads everything but recovery.
		if [ "$ft" != 2 ]; then range "$vb" $((roff + fo)) "$fsz" >>"$out/initrd"; frags="$frags $ft:$fsz"; fi
		i=$((i + 1))
	done
	[ -n "$frags" ] || die "vendor_boot_$s: no platform/dlkm fragment (table $ts bytes, $tn entries)"
	range "$ib" 4096 "$rs" >>"$out/initrd"; cat "$gbi" >>"$out/initrd"
	vbs=$(vb_size "$vm"); dig=$(vb_digest "$vm"); uuid=$(part_uuid "boot_$s")
	{ echo "slot=$s"; echo "kernel_bytes=$ks"; echo "init_boot_ramdisk_bytes=$rs"; echo "vendor_fragments=$frags"
	  echo "vbmeta_size=$vbs"; echo "vbmeta_digest=$dig"; echo "boot_uuid=$uuid"
	  echo "gbrunch_initrd_sha256=$(sha256sum "$gbi" | cut -c1-64)"; echo "built=$(date '+%F %T')"; } >"$out/STAMP"
	sync
	[ ! -d "$MNT/slot_$s" ] || mv "$MNT/slot_$s" "$MNT/slot_$s.old"
	mv "$out" "$MNT/slot_$s"; rm -rf "$MNT/slot_$s.old"; sync
	env_set "gb_uuid_$s=$uuid" "gb_vbsize_$s=$vbs" "gb_digest_$s=$dig" "gb_stamp_$s=$(echo "$dig" | cut -c1-16)"
	log "slot $s built: kernel $ks bytes, vendor fragments$frags, init_boot ramdisk $rs bytes, vbmeta $vbs $(echo "$dig" | cut -c1-16), uuid $uuid"
}

# bootloader_control at misc+2048: slot_suffix[4] magic(BCAB) version nb_slot... then slot_info[4] x 2 bytes:
# byte0 = priority:4 tries_remaining:3 successful_boot:1.
MISC_OFF=2048
misc_ok() { [ "$(magic "$BLK/misc" $((MISC_OFF + 8)) | tail -c 4)" = BCAB ]; }
misc_slot() { b=$(u8 "$BLK/misc" $((MISC_OFF + 12 + 2 * $1))); echo "$((b & 15)) $(((b >> 4) & 7)) $(((b >> 7) & 1))"; }
misc_active() {     # highest priority wins; equal priority keeps the running slot
	set -- $(misc_slot 0); pa=$1; set -- $(misc_slot 1); pb=$1
	if [ "$pa" -gt "$pb" ]; then echo a; elif [ "$pb" -gt "$pa" ]; then echo b; else echo "$CUR"; fi
}
misc_success() { set -- $(misc_slot "$([ "$1" = a ] && echo 0 || echo 1)"); echo "$3"; }
other() { [ "$1" = a ] && echo b || echo a; }
# bootloader_control CRC-32 (zlib) over bytes 0..27. Written to stay right under mksh's 32-bit signed arithmetic.
misc_crc() {
	c=-1
	for b in $(od -An -tu1 -j"$MISC_OFF" -N28 "$BLK/misc"); do
		c=$((c ^ b)); i=0
		while [ "$i" -lt 8 ]; do
			if [ $((c & 1)) = 1 ]; then c=$((((c >> 1) & 0x7FFFFFFF) ^ 0xEDB88320)); else c=$(((c >> 1) & 0x7FFFFFFF)); fi
			i=$((i + 1))
		done
	done
	c=$((c ^ -1)); echo "$((c & 255)) $(((c >> 8) & 255)) $(((c >> 16) & 255)) $(((c >> 24) & 255))"
}
misc_put() {     # misc_put offset byte...: write raw bytes into misc in place
	o=$1; shift; f=''
	for b in "$@"; do f="$f\\$(printf %03o "$b")"; done
	printf "$f" | dd of="$BLK/misc" bs=1 seek="$o" conv=notrunc 2>/dev/null
}
misc_mark_unbootable() {     # what a bootloader does when a slot runs out of tries: priority 0, tries 0, not successful
	n=$([ "$1" = a ] && echo 0 || echo 1)
	if [ "$(misc_crc)" != "$(od -An -tu1 -j$((MISC_OFF + 28)) -N4 "$BLK/misc" | xargs)" ]; then
		log "misc: bootloader_control CRC does not match; not touching it"; return 1
	fi
	misc_put $((MISC_OFF + 12 + 2 * n)) 0
	misc_put $((MISC_OFF + 28)) $(misc_crc)
	sync
	if [ "$(misc_slot "$n")" != "0 0 0" ] || [ "$(misc_crc)" != "$(od -An -tu1 -j$((MISC_OFF + 28)) -N4 "$BLK/misc" | xargs)" ]; then
		log "misc: ERROR: read-back after marking slot $1 unbootable does not match"; return 1
	fi
	log "misc: slot $1 marked unbootable (update_engine sees the update as failed)"
}

# One pass of jobs 2 and 3. Runs every 10 s from the daemon, and once more from gbrunch.slotsync_now when the
# framework starts a shutdown or reboot: SetupWizard and "Restart now" can reboot within a second of update_engine
# switching misc, before the next poll would build the new slot.
follow_misc() {
	if misc_ok; then
		if [ "$(misc_success "$CUR")" = 1 ] && [ "$(env_get "gb_ok_$CUR")" != 1 ]; then
			o=$(other "$CUR")
			if [ "$(env_get "gb_ok_$o")" = 1 ] && [ -n "$(env_get "gb_stamp_$o")" ]; then
				# First good boot of an update from slot $o: update_engine now merges the snapshots, after which
				# slot $o's dynamic partitions are gone (Virtual A/B). GRUB must not offer $o again until an
				# update rebuilds it.
				env_set "gb_ok_$CUR=1" "gb_tries_$CUR=0" "gb_ok_$o=0" "gb_tries_$o=0" "gb_gone_$o=1"
				log "slot $CUR marked successful (misc); slot $o has no system after the merge"
			else
				env_set "gb_ok_$CUR=1" "gb_tries_$CUR=0"; log "slot $CUR marked successful (misc)"
			fi
		fi
		want=$(misc_active)
		if [ "$want" != "$CUR" ] && [ "$want" != "$(env_get gb_active)" ]; then
			stamp=$(vb_digest "$BLK/vbmeta_$want" | cut -c1-16)
			if [ "$stamp" = "$(env_get "gb_failed_$want")" ] && [ "$stamp" = "$(env_get "gb_miscoff_$want")" ]; then
				# This build failed and slotsync marked it unbootable in misc; update_engine made it active again,
				# so the update was applied again. A real bootloader would try it again too.
				env_set "gb_failed_$want=" "gb_miscoff_$want="
				log "misc: update_engine re-activated slot $want (build $stamp failed before); trying it again"
			fi
			if [ "$stamp" = "$(env_get "gb_failed_$want")" ]; then
				: # this build of $want already failed once and misc was not reset by us; leave GRUB on $CUR
			else
				log "misc: slot $want became active (update_engine); building it"
				if (build_slot "$want"); then
					env_set "gb_active=$want" "gb_tries_$want=3" "gb_ok_$want=0" "gb_gone_$want="
					log "grubenv: next boot tries slot $want (3 tries, falls back to $CUR)"
				else
					log "building slot $want failed; GRUB stays on $CUR"; return 1
				fi
			fi
		elif [ "$want" = "$CUR" ] && [ "$(env_get gb_active)" != "$CUR" ]; then
			env_set "gb_active=$CUR"; log "misc: active slot back to $CUR"
		fi
	fi
}

# Serialise the daemon and the shutdown pass (both may build a slot). mkdir is atomic on vfat. The daemon clears a
# stale lock at start, when no other instance can run.
with_lock() {
	i=0
	until mkdir "$MNT/.lock" 2>/dev/null; do
		i=$((i + 1)); [ "$i" -lt 60 ] || { log "lock busy for 30 s; skipping this pass"; return 0; }
		sleep 0.5
	done
	trap 'rmdir "$MNT/.lock" 2>/dev/null' EXIT   # die() exits with the lock held
	"$@"; r=$?
	rmdir "$MNT/.lock"; trap - EXIT
	return $r
}

running_slot() {
	CUR=$(sed -n 's/.*androidboot.slot_suffix=_\([ab]\).*/\1/p' /proc/cmdline)
	[ -n "$CUR" ] || die "no androidboot.slot_suffix on the kernel command line"
}

daemon() {
	running_slot
	rmdir "$MNT/.lock" 2>/dev/null || true
	log "daemon start: running slot $CUR, grubenv active $(env_get gb_active), misc $(misc_ok && echo ok || echo invalid)"
	src=${GB_INITRD_SRC:-/oem/boot/gbrunch-initrd.lz4}
	rebuild=0
	if [ -f "$src" ] && ! cmp -s "$src" "$MNT/gbrunch-initrd.lz4"; then
		cp "$src" "$MNT/gbrunch-initrd.lz4.new"; sync; mv "$MNT/gbrunch-initrd.lz4.new" "$MNT/gbrunch-initrd.lz4"; sync
		log "gbrunch initrd part updated from $src"; rebuild=1
	fi
	if [ "$rebuild" = 1 ] || [ ! -f "$MNT/slot_$CUR/kernel" ] || [ "$(env_get "gb_digest_$CUR")" != "$(vb_digest "$BLK/vbmeta_$CUR")" ]; then
		build_slot "$CUR"
	fi
	# A new initrd part (GBRUNCH update, e.g. a replacement kernel's modules) must reach the other slot too: GRUB may
	# still boot it (pending update or fallback), and a profile kernel on the EFI partition serves both slots.
	o=$(other "$CUR")
	if [ "$rebuild" = 1 ] && [ -f "$MNT/slot_$o/kernel" ] && [ "$(env_get "gb_gone_$o")" != 1 ]; then
		( build_slot "$o" ) || log "slot $o not rebuilt with the new initrd part"
	fi
	act=$(env_get gb_active)
	if [ "$act" != "$CUR" ]; then
		if grep -q 'androidboot.gbrunch_manual=1' /proc/cmdline; then
			log "slot $CUR picked by hand from the GRUB menu; grubenv keeps slot $act"
		elif [ "$(env_get "gb_ok_$act")" != 1 ] && [ -n "$act" ]; then
			# GRUB ran out of tries on $act and fell back: never re-arm this build of $act, and tell
			# update_engine through misc, as a real bootloader would.
			env_set "gb_failed_$act=$(env_get "gb_stamp_$act")" "gb_active=$CUR"
			log "fallback detected: slot $act (stamp $(env_get "gb_stamp_$act")) failed, running $CUR"
			if misc_ok; then
				set -- $(misc_slot "$([ "$act" = a ] && echo 0 || echo 1)")
				if [ "$1" != 0 ] || [ "$3" != 0 ]; then
					# Remember that misc no longer offers this build: a later activation of it can only come from
					# update_engine applying the update again (Settings "Try again"), which re-arms it below.
					if misc_mark_unbootable "$act"; then env_set "gb_miscoff_$act=$(env_get "gb_stamp_$act")"; fi
				fi
			fi
		else
			env_set "gb_active=$CUR"; log "grubenv active slot set to running slot $CUR"
		fi
	fi
	# misc already names the other slot, yet GRUB was told to boot this one: update_engine switched misc right before
	# a reboot that slotsync did not see in time. Android on this slot then drops the pending update, so the other
	# slot must not be armed later from this stale switch. Mark it unbootable as a bootloader would after skipping it;
	# applying the update again re-activates it in misc and re-arms it (gb_miscoff, follow_misc).
	if misc_ok; then
		want=$(misc_active)
		if [ "$want" != "$CUR" ] && [ "$(env_get gb_active)" = "$CUR" ] && [ "$(misc_success "$want")" != 1 ]; then
			stamp=$(vb_digest "$BLK/vbmeta_$want" | cut -c1-16)
			if misc_mark_unbootable "$want"; then
				env_set "gb_failed_$want=$stamp" "gb_miscoff_$want=$stamp"
				log "misc: slot $want (stamp $stamp) was activated before the last reboot but GRUB booted $CUR; marked it unbootable"
			fi
		fi
	fi
	while :; do
		with_lock follow_misc || sleep 300
		sleep 10
	done
}

[ -d "$MNT" ] || die "GBBOOT is not mounted at $MNT"
case "${1:-}" in
build-slot) case "${2:-}" in a | b) build_slot "$2" ;; *) die "usage: build-slot a|b" ;; esac ;;
init) case "${2:-}" in
	a | b) o=$(other "$2")
		env_set "gb_active=$2" "gb_ok_$2=1" "gb_tries_$2=0" "gb_ok_$o=0" "gb_tries_$o=0" \
			"gb_gone_$2=" "gb_failed_$2=" "gb_miscoff_$2=" "gb_failed_$o=" "gb_miscoff_$o="
		log "grubenv: slot $2 active" ;;
	*) die "usage: init a|b" ;; esac ;;
show) if [ -f "$ENV" ]; then grep -v '^#' "$ENV"; else echo "(no grubenv)"; fi ;;
misc-activate) case "${2:-}" in
	# After writing a build to slot X from Live (apply-image-update.sh --system): X active and successful, the other
	# slot unbootable (its system may be gone after a Virtual A/B merge).
	a | b) if misc_ok; then
			n=$([ "$2" = a ] && echo 0 || echo 1)
			misc_put "$MISC_OFF" $(printf '_%s' "$2" | od -An -tu1) 0 0
			misc_put $((MISC_OFF + 12 + 2 * n)) $((15 | 128)); misc_put $((MISC_OFF + 12 + 2 * (1 - n))) 0
			misc_put $((MISC_OFF + 28)) $(misc_crc); sync
			[ "$(misc_slot "$n")" = "15 0 1" ] && [ "$(misc_slot $((1 - n)))" = "0 0 0" ] || die "misc read-back mismatch"
			log "misc: slot $2 active and successful, slot $(other "$2") unbootable"
		else log "misc: no BCAB block yet (the boot control HAL creates it on first boot, slot a)"; fi ;;
	*) die "usage: misc-activate a|b" ;; esac ;;
misc) if misc_ok; then for i in 0 1; do echo "slot $i: priority tries successful = $(misc_slot $i)"; done; else echo "misc: no BCAB block"; fi ;;
daemon) daemon ;;
sync-now) running_slot; log "shutdown requested: checking misc"; with_lock follow_misc ;;
*) die "usage: build-slot a|b | init a|b | show | misc | daemon" ;;
esac
