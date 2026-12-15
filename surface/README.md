# Surface user-space pieces

`build-iptsd.sh WORK` builds [linux-surface/iptsd](https://github.com/linux-surface/iptsd) (the daemon that turns
the raw IPTS heatmaps of Surface touchscreens into multitouch and stylus input) for Android x86_64 with the
pinned Android NDK r30, statically linked against bionic. `patches/` is applied to the pinned iptsd commit.
`WORK/out` is the `--surface` input of `tools/prepare_profile_assets.py` and lands in `/oem/surface`:

| Path | Purpose |
| --- | --- |
| `bin/iptsd`, `bin/iptsd-check-device` | daemon and device probe |
| `etc/iptsd.conf` | upstream sample configuration, read from `/oem/surface/etc/iptsd.conf` |
| `share/iptsd/*.conf` | device presets for Surfaces that do not report metadata (the Pro 7 does) |
| `licenses/` | iptsd (GPL-2.0-or-later) and dependency license texts |

The Surface Pro 7 profile starts it through `profiles/surface-pro-7/oem/surface/iptsd.sh` (init service
`gbrunch.iptsd`, class `late_start`, uid root, SELinux domain `shell`): the wrapper waits for the IPTS hidraw
device created by `ipts.ko`, probes it with `iptsd-check-device -t touchscreen` and execs `iptsd` on it. The
profile's `policy_rules` give the shell domain the hidraw node, `/dev/uinput` and the `/oem/surface` files.
Diagnostics on the device: `dmesg | grep gbrunch-iptsd`, `ls -lZ /dev/hidraw*`, `getevent -i` (the uinput
devices appear as "IPTS Touchscreen" and "IPTS Stylus").

The output is byte-reproducible (fixed prefix maps, no build ids, stripped); the hashes are pinned in the
profile's `oem_surface` list. The binaries also run on a Linux host for a quick `--help` check.

## LTE (Surface Pro LTE Advanced)

`build-gbrunch-lte.sh WORK` builds `gbrunch-lte.c` into `WORK/out/bin/gbrunch-lte` (same NDK, static, reproducible).
Ruby's image ships no radio HAL for this modem (USB 045e:094a, MBIM), so the profile offers its data session to
Android as wired Ethernet instead:

* The kernel needs `cdc_mbim` and patch 0032: the modem refuses MBIM OPEN until the host has sent
  SET_NTB_INPUT_SIZE. `gbrunch-lte` also sends it through sysfs if OPEN fails.
* `gbrunch-lte` (init service `gbrunch.lte`, started at `sys.boot_completed`, SELinux domain `gbrunch_lte` from
  `tools/build_odm_experiment.py`) checks the SIM, turns the radio on, waits for registration and opens an IPv4
  session. It moves the modem's network interface into a private network namespace with NAT and a DHCP server,
  and hands Android the other end of a veth pair, `eth9`: EthernetService gets 10.250.0.2/30 and validates it like
  any wired network. When the session drops, `eth9` goes down until it is back.
* The APN comes from `LTE.txt` at the root of the GBLOG partition (FAT; writable from Windows or Linux):

  ```
  apn=<APN>
  user=<user name, if any>
  password=<password, if any>
  auth=none|pap|chap|mschapv2
  ```

  Without that file the service leaves the modem alone. Messages: `dmesg | grep gbrunch-lte`.
* Data only: Android shows a wired network, not a mobile one (no signal bars, SIM state, APN settings or SMS).
  IPv4 only.
