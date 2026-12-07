#!/system/bin/sh
# GBRUNCH S0ix diagnostics (init service gbrunch.pmcdiag, uid root, domain shell; started at boot_completed).
# Why: on the HP Dragonfly G4 the package never reaches PC10/S0ix, even in s2idle (~1 W RAPL package power
# while suspended, 2026-12-06). intel_pmc_core shows which IP blocks the SoC, but only in debugfs (root only)
# and, with warn_on_s0ix_failures (set by init), in the kernel log after each failed S0ix resume
# (powerlog copies the intel_pmc_core lines to power-DATE-kernel.txt).
# Output: GBLOG Power-Logs/pmc-DATE.txt (the 5 newest boots are kept, capped at 4 MiB). A snapshot of every
# readable /sys/kernel/debug/pmc_core file plus the cpuidle state table is written at start and after each
# resume (suspend_stats/success changed), and every 30 minutes otherwise; PCI config space at start
# (the NVMe link showed no ASPM L1 attributes on 2026-12-06, package C-states stopped at PC3). Read only: ltr_ignore and
# lpm_latch_mode are never written.
dir=/oem/logs/Power-Logs
pmc=/sys/kernel/debug/pmc_core
mkdir -p "$dir" || exit 1
old=$(ls "$dir" | grep -E '^pmc-[0-9-]+\.txt$' | sort -r | tail -n +5)
for f in $old; do rm -f "$dir/$f"; done
out="$dir/pmc-$(date +%Y%m%d-%H%M%S).txt"
rd() { cat "$1" 2>/dev/null || echo -; }

snapshot() {
	[ "$(stat -c %s "$out" 2>/dev/null || echo 0)" -lt 4194304 ] || return
	{
		echo "===== $1 $(date '+%Y-%m-%d %H:%M:%S') uptime=$(cut -d' ' -f1 /proc/uptime) suspend_success=$(rd /sys/power/suspend_stats/success)"
		echo "== warn_on_s0ix_failures=$(rd /sys/module/intel_pmc_core/parameters/warn_on_s0ix_failures) ltr_ignore_all_suspend=$(rd /sys/module/intel_pmc_core/parameters/ltr_ignore_all_suspend)"
		echo "== lpi_sys_us=$(rd /sys/devices/system/cpu/cpuidle/low_power_idle_system_residency_us) lpi_cpu_us=$(rd /sys/devices/system/cpu/cpuidle/low_power_idle_cpu_residency_us)"
		if [ -d "$pmc" ]; then
			for f in "$pmc"/*; do
				case "${f##*/}" in ltr_restore) continue ;; esac
				echo "== ${f##*/}"; cat "$f" 2>&1 | head -400
			done
		else
			echo "== $pmc missing (debugfs not mounted or no access): $(ls -ld /sys/kernel/debug 2>&1)"
		fi
		echo "== PCI runtime (device driver power_state runtime_status)"
		for d in /sys/bus/pci/devices/*; do
			drv=$(readlink $d/driver 2>/dev/null); echo "${d##*/} ${drv##*/} $(rd $d/power_state) $(rd $d/power/runtime_status)"
		done
		echo "== cpuidle usage (cpu: state=usage/time_us ...)"
		for c in /sys/devices/system/cpu/cpu[0-9]*; do
			l="${c##*/}:"; for s in $c/cpuidle/state*; do l="$l ${s##*/}=$(rd $s/usage)/$(rd $s/time)"; done; echo "$l"
		done
		echo "== xe gtidle"
		for g in /sys/class/drm/card*/device/tile*/gt*/gtidle; do echo "$g $(rd $g/name) $(rd $g/idle_status) $(rd $g/idle_residency_ms)ms"; done
		for f in i915_dmc_info i915_edp_psr_status i915_power_domain_info; do
			[ -e /sys/kernel/debug/dri/0/$f ] && { echo "== dri/0/$f"; head -120 /sys/kernel/debug/dri/0/$f 2>&1; }
		done
		if [ "$1" = start ]; then
			# Full config space (root + CAP_SYS_ADMIN gives all 4096 bytes): LNKCAP/LNKCTL/L1SS are decoded offline.
			echo "== PCI config space"
			for d in /sys/bus/pci/devices/*; do echo "-- ${d##*/} $(rd $d/vendor) $(rd $d/device)"; od -An -tx1 -v $d/config 2>&1; done
			echo "== cpuidle states (cpu0: name desc latency residency)"
			for s in /sys/devices/system/cpu/cpu0/cpuidle/state*; do echo "${s##*/} $(rd $s/name) | $(rd $s/desc) | $(rd $s/latency) $(rd $s/residency)"; done
			echo "== intel_idle params"; for p in /sys/module/intel_idle/parameters/*; do echo "${p##*/}=$(rd $p)"; done
			echo "== nvme"; for n in /sys/class/nvme/nvme*; do echo "${n##*/} model=$(rd $n/model) fw=$(rd $n/firmware_rev)"; done
			echo "nvme_core.default_ps_max_latency_us=$(rd /sys/module/nvme_core/parameters/default_ps_max_latency_us)"
			echo "== PCIe link ASPM (device l0s l1 l1_1 l1_2 l1_1_pcipm l1_2_pcipm clkpm)"
			for d in /sys/bus/pci/devices/*; do
				[ -d "$d/link" ] || continue
				echo "${d##*/} $(rd $d/link/l0s_aspm) $(rd $d/link/l1_aspm) $(rd $d/link/l1_1_aspm) $(rd $d/link/l1_2_aspm) $(rd $d/link/l1_1_pcipm) $(rd $d/link/l1_2_pcipm) $(rd $d/link/clkpm)"
			done
			echo "== d3cold_allowed / power_state"
			for d in /sys/bus/pci/devices/*; do echo "${d##*/} d3cold=$(rd $d/d3cold_allowed) state=$(rd $d/power_state)"; done
		fi
	} >> "$out" 2>&1
	sync
}

snapshot start
last=$(rd /sys/power/suspend_stats/success)
i=0
while [ "$i" -lt 20160 ]; do
	sleep 30
	i=$((i + 1))
	now=$(rd /sys/power/suspend_stats/success)
	if [ "$now" != "$last" ]; then
		last=$now
		snapshot after-resume
	elif [ $((i % 60)) = 0 ]; then
		snapshot periodic
	fi
done
