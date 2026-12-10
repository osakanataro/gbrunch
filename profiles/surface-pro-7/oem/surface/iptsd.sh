#!/system/bin/sh
# GBRUNCH: run iptsd on the Surface's IPTS touchscreen (init service gbrunch.iptsd, domain shell, uid system,
# groups system/uhid/input: the owners of /dev/hidraw* and /dev/uinput, so no CAP_DAC_OVERRIDE is needed).
# The IPTS HID device appears once ipts.ko (loaded at post-fs-data) has set up the MEI client, so wait for it.
# iptsd creates uinput touchscreen and stylus devices, which Android's input stack picks up like any other.
# Logs go to logcat: logcat -s gbrunch-iptsd (the GBLOG touch snapshot collects them).
log() { /system/bin/log -p i -t gbrunch-iptsd "$*"; }
i=0
while [ "$i" -lt 60 ]; do
	for d in /dev/hidraw*; do
		[ -e "$d" ] || continue
		if /oem/surface/bin/iptsd-check-device -q -t touchscreen "$d" 2>/dev/null; then
			# Tuning entry (temporary, for finding the [DFT] thresholds over adb): when the adb shell has put
			# /data/local/tmp/iptsd.conf, iptsd reads it instead of /oem/surface/etc/iptsd.conf and iptsd.d.
			# After editing it, "setprop debug.gbrunch.iptsd.restart N" (any new value) restarts this service.
			# The patched iptsd logs "dftdiag" lines with the signal magnitudes per pen proximity session.
			tune=/data/local/tmp/iptsd.conf
			if [ -r "$tune" ]; then
				log "starting iptsd on $d with $tune: $(grep -v '^ *#' "$tune" | grep . | tr '\n' ' ')"
				export IPTSD_CONFIG_FILE=$tune
			else
				log "starting iptsd on $d"
			fi
			# iptsd's own messages (device, mode, "Stylus is disabled!", errors) go to logcat line by line.
			/oem/surface/bin/iptsd "$d" 2>&1 | while IFS= read -r l; do log "iptsd: $l"; done
			log "iptsd exited"
			exit 0
		fi
	done
	i=$((i + 1))
	sleep 2
done
log "no IPTS touchscreen found after 120 s (is ipts.ko loaded? ls -lZ /dev/hidraw*)"
exit 0
