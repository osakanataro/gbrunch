#!/system/bin/sh
# GBRUNCH pen tilt check (init service gbrunch.pentilt, uid shell, domain shell; started at boot_completed).
# iptsd computes the Surface Pen's tilt from its second transmitter and reports it as ABS_TILT_X/ABS_TILT_Y
# (-9000..9000, 1/100 degree) on the uinput "IPTSD Virtual Stylus"; Android turns that into AXIS_TILT and
# AXIS_ORIENTATION. The device log of 2026-12-06 only ever showed 0/0, so this records the raw stylus events
# for the first 30 minutes after boot: tilt the pen in several directions while drawing, then collect GBLOG.
# Output: GBLOG Pen-Logs/pen-DATE.txt (the 5 newest boots are kept), at most 2 MiB of events:
#   the axis ranges (getevent -lp), then timestamped ABS_TILT_X/ABS_TILT_Y/ABS_PRESSURE/BTN_TOUCH events,
#   then a summary (event counts, number of non-zero tilt values).
dir=/oem/logs/Pen-Logs
mkdir -p "$dir" || exit 1
old=$(ls "$dir" | grep -E '^pen-[0-9-]+\.txt$' | sort -r | tail -n +5)
for f in $old; do rm -f "$dir/$f"; done
out="$dir/pen-$(date +%Y%m%d-%H%M%S).txt"

dev=
i=0
while [ -z "$dev" ] && [ "$i" -lt 60 ]; do
	for n in /sys/class/input/input*; do
		case "$(cat $n/name 2>/dev/null)" in
		"IPTSD Virtual Stylus"*)
			for e in $n/event*; do [ -e "$e" ] && dev=/dev/input/${e##*/}; done ;;
		esac
	done
	[ -n "$dev" ] || { i=$((i + 1)); sleep 2; }
done
if [ -z "$dev" ]; then
	echo "no IPTSD Virtual Stylus input device after 120 s (is gbrunch.iptsd running?)" > "$out"
	exit 0
fi

{
	echo "== device $dev ($(date))"
	getevent -lp "$dev" 2>&1
	echo "== events (30 min; tilt the pen while drawing)"
} > "$out"
timeout 1800 getevent -lt "$dev" 2>&1 | grep -E 'ABS_TILT|ABS_PRESSURE|BTN_TOUCH|BTN_TOOL_PEN|BTN_TOOL_RUBBER' |
	head -c 2097152 >> "$out"
{
	echo "== summary"
	ev=$(grep '^\[' "$out")
	echo "tilt_x events: $(echo "$ev" | grep -c 'ABS_TILT_X')"
	echo "tilt_y events: $(echo "$ev" | grep -c 'ABS_TILT_Y')"
	echo "non-zero tilt: $(echo "$ev" | grep -E 'ABS_TILT_[XY]' | grep -vcE ' 0+ *$')"
	echo "pressure events: $(echo "$ev" | grep -c 'ABS_PRESSURE')"
} >> "$out"
exit 0
