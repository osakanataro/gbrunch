#!/system/bin/sh
# gbrunch: skip Google's SetupWizard on a fresh install (every profile; /oem/gbrunch-skip-setup.sh).
#
# Ruby's checkin answers a fresh install with a mandatory system update (updateRequiredSetup=1). The port has no
# update_engine, so the update can never apply. Offline the wizard stops at "can't check for updates", and
# ro.setupwizard.require_network=any leaves no way around either screen (SP7 NVMe install, 2026-11-11). Like
# gbos-vm's image/guest_offline_desktop.sh, this marks the device set up, disables the two wizard packages for
# the foreground user and starts the launcher. Accounts, credentials, networking, device owner and FRP are not
# touched. Add the Google account later in Settings.
#
# It does nothing once user_setup_complete is 1 for the foreground user, so a device that finished the wizard
# (or was set up before this existed) is never changed. To run the stock wizard, create an empty file named
# keep-setupwizard on the GBLOG partition (FAT, readable from any PC) before the first boot.
# Log: GBLOG/skip-setup.txt.
log=/oem/logs/skip-setup.txt
exec >>"$log" 2>&1
echo "== gbrunch-skip-setup $(date '+%Y-%m-%d %H:%M:%S') uptime=$(cut -d' ' -f1 /proc/uptime)"
if [ -e /oem/logs/keep-setupwizard ]; then echo "keep-setupwizard present: stock SetupWizard kept"; exit 0; fi

# Headless system user mode: the wizard runs as the first full user (10 on Ruby), not as user 0.
u=
i=0
while [ $i -lt 24 ]; do
    u=$(am get-current-user 2>/dev/null)
    case "$u" in ''|*[!0-9]*|0) sleep 5 ;; *) break ;; esac
    i=$((i+1))
done
case "$u" in ''|*[!0-9]*) echo "no current user: nothing done"; exit 1 ;; esac
echo "current user $u"

done_u=$(settings --user "$u" get secure user_setup_complete)
prov=$(settings get global device_provisioned)
echo "before: user_setup_complete($u)=$done_u device_provisioned=$prov"
if [ "$done_u" = 1 ] && [ "$prov" = 1 ]; then echo "already set up: nothing done"; exit 0; fi

settings put global device_provisioned 1
settings --user 0 put secure user_setup_complete 1
settings --user "$u" put secure user_setup_complete 1
for p in com.google.android.setupwizard com.google.android.desktop.setupwizard; do
    pm disable-user --user "$u" "$p"
done
am start --user "$u" -a android.intent.action.MAIN -c android.intent.category.HOME -p com.google.android.apps.nexuslauncher
echo "after: user_setup_complete($u)=$(settings --user "$u" get secure user_setup_complete)" \
     "device_provisioned=$(settings get global device_provisioned)"
pm list packages -d --user "$u" | grep -i setupwizard
echo "SetupWizard skipped"
