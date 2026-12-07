#!/system/bin/sh
# GBRUNCH power diagnostics (init service gbrunch.powerlog, uid shell, domain shell; started at boot_completed).
# Same script as profiles/surface-pro-7/oem/surface/powerlog.sh except for the battery lookup (to be merged).
# A service of its own: the GBLOG logger's process group is killed when it finishes (~5 min after boot).
# Output on GBLOG under Power-Logs/, one set of files per boot (the 5 newest boots are kept):
# power-DATE-trace.txt: one line per minute for as long as the device runs (on battery: the discharge rate),
#   so a battery test needs no shell on the device. Columns:
#     date uptime_s bat_status capacity_% power_mW energy_mWh rapl_pkg_uJ lpi_sys_us lpi_cpu_us
#     suspend_success suspend_fail backlight
#   power_mW is the battery's power_now (or current_now x voltage_now); lpi_sys_us is the S0ix (SLP_S0) residency
#   from ACPI LPIT, lpi_cpu_us the package C10 residency. A gap in date larger than a minute is time spent in
#   suspend (the loop does not run then); a growing suspend_success column confirms it.
# power-DATE-detail.txt: a full state dump, rewritten every 10 minutes and once at the start (the state at the
#   end of a battery test survives): CPU frequency/EPP, idle states, mem_sleep, suspend stats, wakeup sources,
#   thermal zones, RAPL limits and the runtime PM state of every PCI and HDA device.
# power-DATE-kernel.txt: kernel log lines about suspend (PM core with pm_debug_messages, wakeup sources, aborts,
#   s2idle, ACPI wake, intel_pmc_core S0ix failure reports, gbrunch_pwrbtn_wake), appended each minute; capped at
#   2 MiB. The service has CAP_SYSLOG for dmesg.
# Stops after 7 days (about 1 MiB of trace).
dir=/oem/logs/Power-Logs
mkdir -p "$dir" || exit 1
# Keep the 4 newest earlier boots (file names sort by date); GBLOG is only 256 MiB.
old=$(ls "$dir" | grep -E '^power-[0-9-]+-trace\.txt$' | sort -r | tail -n +5)
for f in $old; do rm -f "$dir/$f" "$dir/${f%-trace.txt}-detail.txt" "$dir/${f%-trace.txt}-kernel.txt"; done
stem="$dir/power-$(date +%Y%m%d-%H%M%S)"
trace="$stem-trace.txt"
detail="$stem-detail.txt"
klog="$stem-kernel.txt"
klast=0
# The first battery-type supply (BAT1 on the Surface Pro 7, BAT0 on most laptops).
bat=
for p in /sys/class/power_supply/*; do [ "$(cat $p/type 2>/dev/null)" = Battery ] && { bat=$p; break; }; done
[ -n "$bat" ] || bat=/sys/class/power_supply/BAT0
lpi=/sys/devices/system/cpu/cpuidle
# Not named r: mksh (Android sh) has a built-in alias r (fc -e -) that shadows a function of that name.
rd() { cat "$1" 2>/dev/null || echo -; }

power_mw() {
	p=$(cat $bat/power_now 2>/dev/null)
	if [ -n "$p" ]; then echo $((p / 1000)); return; fi
	c=$(cat $bat/current_now 2>/dev/null); v=$(cat $bat/voltage_now 2>/dev/null)
	if [ -n "$c" ] && [ -n "$v" ]; then echo $((c / 1000 * (v / 1000) / 1000)); else echo -; fi
}
energy_mwh() {
	e=$(cat $bat/energy_now 2>/dev/null)
	if [ -n "$e" ]; then echo $((e / 1000)); return; fi
	q=$(cat $bat/charge_now 2>/dev/null); v=$(cat $bat/voltage_min_design 2>/dev/null)
	if [ -n "$q" ] && [ -n "$v" ]; then echo $((q / 1000 * (v / 1000) / 1000)); else echo -; fi
}

# Appends the suspend-related kernel lines newer than the last one copied ([   263.816198] timestamps).
dump_kernel() {
	[ "$(stat -c %s "$klog" 2>/dev/null || echo 0)" -lt 2097152 ] || return
	dmesg 2>/dev/null | grep -E 'PM: |suspend|Suspend|wakeup|Wakeup|wake up|Abort|abort|s2idle|Freezing|ACPI: (EC|PM|button)|LPS0|_DSM|surface_gpe|i2c_hid|ipts|failed to (suspend|resume)|intel_pmc_core|gbrunch_pwrbtn' \
		| awk -v last="$klast" '{ t = substr($0, 2, index($0, "]") - 2) + 0; if (t > last) print }' > "$klog.new"
	if [ -s "$klog.new" ]; then
		cat "$klog.new" >> "$klog"
		klast=$(tail -n 1 "$klog.new" | awk '{ print substr($0, 2, index($0, "]") - 2) + 0 }')
	fi
	rm -f "$klog.new"
}

dump_detail() {
	{
		echo "== gbrunch-powerlog $(date '+%Y-%m-%d %H:%M:%S') uptime=$(cut -d' ' -f1 /proc/uptime)"
		echo "== battery"; for f in $bat/*; do [ -f "$f" ] && echo "${f##*/}=$(rd "$f")"; done
		echo "== cpufreq"
		for c in /sys/devices/system/cpu/cpu[0-9]*; do
			echo "${c##*/} gov=$(rd $c/cpufreq/scaling_governor) epp=$(rd $c/cpufreq/energy_performance_preference) cur=$(rd $c/cpufreq/scaling_cur_freq) min=$(rd $c/cpufreq/scaling_min_freq) max=$(rd $c/cpufreq/scaling_max_freq)"
		done
		echo "driver=$(rd /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver) status=$(rd /sys/devices/system/cpu/intel_pstate/status) no_turbo=$(rd /sys/devices/system/cpu/intel_pstate/no_turbo) epp_avail=$(rd /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_available_preferences)"
		echo "== cpuidle driver=$(rd $lpi/current_driver) governor=$(rd $lpi/current_governor_ro) lpi_sys_us=$(rd $lpi/low_power_idle_system_residency_us) lpi_cpu_us=$(rd $lpi/low_power_idle_cpu_residency_us)"
		for c in /sys/devices/system/cpu/cpu[0-9]*; do
			line="${c##*/}"
			for s in $c/cpuidle/state*; do [ -d "$s" ] && line="$line $(rd $s/name):$(rd $s/time)us/$(rd $s/usage)$( [ "$(rd $s/disable)" = 1 ] && echo '(off)')"; done
			echo "$line"
		done
		echo "== sleep"; echo "state=$(rd /sys/power/state) mem_sleep=$(rd /sys/power/mem_sleep) wakeup_count=$(rd /sys/power/wakeup_count)"
		for f in /sys/power/suspend_stats/*; do [ -f "$f" ] && echo "suspend_stats.${f##*/}=$(rd "$f" | tr '\n' ' ')"; done
		echo "== wakeup sources (name active_count event_count wakeup_count total_time_ms prevent_suspend_time_ms)"
		for w in /sys/class/wakeup/*; do
			[ -d "$w" ] || continue
			n=$(rd $w/name); a=$(rd $w/active_count); [ "$a" = 0 ] && continue
			echo "$n $a $(rd $w/event_count) $(rd $w/wakeup_count) $(rd $w/total_time_ms) $(rd $w/prevent_suspend_time_ms)"
		done | sort -k5 -n -r | head -40
		echo "== thermal"
		for z in /sys/class/thermal/thermal_zone*; do echo "${z##*/} $(rd $z/type) temp=$(rd $z/temp) policy=$(rd $z/policy)"; done
		for d in /sys/class/thermal/cooling_device*; do echo "${d##*/} $(rd $d/type) cur=$(rd $d/cur_state)/$(rd $d/max_state)"; done
		echo "== powercap"
		for z in /sys/class/powercap/*; do
			[ -e "$z/name" ] || continue
			echo "${z##*/} $(rd $z/name) enabled=$(rd $z/enabled) energy_uj=$(rd $z/energy_uj) pl1=$(rd $z/constraint_0_power_limit_uw) pl2=$(rd $z/constraint_1_power_limit_uw)"
		done
		echo "== platform_profile=$(rd /sys/firmware/acpi/platform_profile) choices=$(rd /sys/firmware/acpi/platform_profile_choices)"
		echo "== backlight"; for b in /sys/class/backlight/*; do echo "${b##*/} $(rd $b/brightness)/$(rd $b/max_brightness) bl_power=$(rd $b/bl_power)"; done
		echo "== PCI runtime PM (device class driver control status suspended_ms active_ms)"
		for d in /sys/bus/pci/devices/*; do
			drv=$(readlink $d/driver 2>/dev/null); drv=${drv##*/}
			echo "${d##*/} $(rd $d/class) ${drv:--} $(rd $d/power/control) $(rd $d/power/runtime_status) $(rd $d/power/runtime_suspended_time) $(rd $d/power/runtime_active_time)"
		done
		echo "== PCIe ASPM policy=$(rd /sys/module/pcie_aspm/parameters/policy)"
		echo "== HDA/USB/I2C runtime PM (control status)"
		for d in /sys/bus/hdaudio/devices/* /sys/bus/usb/devices/* /sys/bus/i2c/devices/*; do
			[ -e "$d/power/runtime_status" ] && echo "${d#/sys/bus/} $(rd $d/power/control) $(rd $d/power/runtime_status)"
		done
		echo "== modules (power)"; grep -E 'pmc|rapl|thermal|tcc|int340|platform_profile' /proc/modules
	} > "$detail.tmp" 2>&1 && mv "$detail.tmp" "$detail"
}

echo "# date uptime_s bat_status capacity_% power_mW energy_mWh rapl_pkg_uJ lpi_sys_us lpi_cpu_us suspend_success suspend_fail backlight" >> "$trace"
dump_detail
i=0
while [ "$i" -lt 10080 ]; do
	bl=-; for b in /sys/class/backlight/*; do bl=$(rd $b/brightness); break; done
	echo "$(date '+%Y-%m-%dT%H:%M:%S') $(cut -d' ' -f1 /proc/uptime) $(rd $bat/status) $(rd $bat/capacity) $(power_mw) $(energy_mwh)" \
	     "$(rd /sys/class/powercap/intel-rapl:0/energy_uj) $(rd $lpi/low_power_idle_system_residency_us) $(rd $lpi/low_power_idle_cpu_residency_us)" \
	     "$(rd /sys/power/suspend_stats/success) $(rd /sys/power/suspend_stats/fail) $bl" >> "$trace"
	dump_kernel
	i=$((i + 1))
	[ $((i % 10)) = 0 ] && dump_detail
	sync
	sleep 60
done
