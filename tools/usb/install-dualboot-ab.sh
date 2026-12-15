#!/bin/bash
# Install an A/B Googlebook image (build_odm_experiment.py --ab) into the unallocated space of an internal disk
# that keeps Windows. Run as root from a Live USB.
#
# Only the largest unallocated extent is written: every image partition except userdata is created there with the
# image's own name, type, unique GUID and attributes (so the image's GRUB configuration, which names boot_a by its
# GUID and finds GBBOOT by label, works unchanged) and copied; userdata takes the rest of the extent and is
# formatted like grow-userdata.sh does. Existing partitions, including Windows' EFI system partition, are never
# written. GBBOOT is a Basic data partition (FAT) and gets the "no drive letter" attribute so Windows leaves it
# alone.
# Booting: a UEFI boot entry "Googlebook" for the image's own EFI partition goes first in BootOrder, and the
# GRUB menu on that partition gets an entry that chainloads Windows Boot Manager from Windows' EFI partition.
#
# Usage: sudo bash install-dualboot-ab.sh [--dry-run] [--no-bootentry] IMAGE /dev/nvme0n1
#   --dry-run       print the plan and stop before any write
#   --no-bootentry  do not touch the UEFI boot entries (for a test on a loop device)
set -euo pipefail
dry=0; bootentry=1
while [ $# -gt 2 ]; do case "$1" in --dry-run) dry=1 ;; --no-bootentry) bootentry=0 ;; *) echo "unknown option $1"; exit 1 ;; esac; shift; done
img=${1:?usage: install-dualboot-ab.sh [--dry-run] [--no-bootentry] IMAGE DISK}; d=${2:?disk}
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root"
[ -f "$img" ] || die "no image $img"
[ -b "$d" ] && [ "$(lsblk -dno TYPE "$d")" = disk ] || [ "$(lsblk -dno TYPE "$d" 2>/dev/null)" = loop ] || die "$d is not a whole disk"
[ "$(lsblk -dno TRAN "$d")" != usb ] || die "$d is a USB disk: this installer is for an internal disk"
[ "$(blockdev --getss "$d")" = 512 ] || die "$d does not use 512-byte sectors"
[ -z "$(lsblk -no MOUNTPOINTS "$d" | tr -d '[:space:]')" ] || die "unmount all partitions of $d first"
for t in sgdisk sfdisk partprobe mke2fs mcopy mtype efibootmgr blkid python3; do
	command -v $t >/dev/null || { [ $t = efibootmgr ] && [ $bootentry = 0 ]; } || die "missing tool $t"; done

# The image: an A/B Googlebook image (GBBOOT present, userdata at 1, GBLOG at 33).
idump=$(sfdisk -d "$img") || die "cannot read the image's GPT"
echo "$idump" | grep -q 'name="GBBOOT"' && echo "$idump" | grep -q 'name="GBLOG"' || die "$img is not an A/B Googlebook image"
# The disk: GPT with Windows (NTFS, not BitLocker) on it and no Googlebook partition yet.
ddump=$(sfdisk -d "$d") || die "cannot read the GPT of $d"
echo "$ddump" | grep -q '^label: gpt' || die "$d has no GPT"
for n in $(echo "$idump" | sed -n 's/.*name="\([^"]*\)".*/\1/p'); do
	echo "$ddump" | grep -q "name=\"$n\"" && die "$d already has a partition named $n (Googlebook installed already?)"; done
nt=0
while read -r p; do
	sig=$(dd if="$p" bs=1 skip=3 count=8 status=none 2>/dev/null | tr -d '\0' || true)
	[ "$sig" = "-FVE-FS-" ] && die "$p is BitLocker-encrypted: suspend/decrypt it first"
	[ "$sig" = "NTFS    " ] && nt=$((nt+1))
done < <(lsblk -lnpo NAME,TYPE "$d" | awk '$2=="part"{print $1}')
[ $nt -gt 0 ] || die "no NTFS (Windows) partition on $d"
win_esp=$(lsblk -lnpo NAME,PARTTYPE "$d" | awk 'tolower($2)=="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"{print $1}' | head -1)
[ -n "$win_esp" ] || die "no EFI system partition on $d"

# Plan: image partitions (but userdata) in image order of their start, each at a 1 MiB boundary, then userdata.
plan=$(IDUMP="$idump" DDUMP="$ddump" DISK="$d" python3 - <<'EOF'
import os,re,subprocess,sys
MiB=2048  # sectors
def parse(dump):
    out=[]
    for l in dump.splitlines():
        m=re.match(r'(\S+) : (.*)',l)
        if not m:continue
        f={k:v for k,v in re.findall(r'(\w[\w-]*)=("[^"]*"|[^,]*)',m.group(2))}
        out.append({'start':int(f['start']),'size':int(f['size']),'type':f['type'],'uuid':f.get('uuid',''),
                    'name':f.get('name','').strip('"'),'attrs':f.get('attrs','').strip('"'),'num':int(re.search(r'(\d+)$',m.group(1)).group(1))})
    return out
ip=parse(os.environ['IDUMP']);dp=parse(os.environ['DDUMP'])
hdr=dict(l.split(': ',1) for l in os.environ['DDUMP'].splitlines() if ': ' in l and not l.startswith('/'))
first=int(hdr['first-lba']);last=int(hdr['last-lba'])
# free extents (1 MiB aligned)
used=sorted((p['start'],p['start']+p['size']) for p in dp);gaps=[];cur=-(-first//MiB)*MiB
for a,b in used:
    if a>cur:gaps.append((cur,a))
    cur=max(cur,-(-b//MiB)*MiB)
if last+1>cur:gaps.append((cur,last+1))
gap=max(gaps,key=lambda g:g[1]-g[0])
rest=[p for p in sorted(ip,key=lambda p:p['start']) if p['name']!='userdata']
ud=[p for p in ip if p['name']=='userdata'];assert len(ud)==1
cur=gap[0];out=[]
for p in rest:
    out.append((cur,cur+p['size']-1,p));cur=-(-(cur+p['size'])//MiB)*MiB
ud_end=gap[1]-1;ud_size=ud_end-cur+1
if ud_size<16*1024*MiB:
    sys.exit('ERROR: the largest unallocated extent (%.1f GiB) leaves less than 16 GiB for userdata'%((gap[1]-gap[0])/2/1024/1024))
out.append((cur,ud_end,ud[0]))
freen=[n for n in range(1,129) if n not in {p['num'] for p in dp}]
for (a,b,p),n in zip(out,freen):
    attrs=p['attrs']
    if p['name']=='GBBOOT':attrs=(attrs+' ' if attrs else '')+'GUID:63'
    print(n,a,b,p['type'],p['uuid'],p['name'],p['start'],p['size'],attrs.replace(' ',',') or '-')
EOF
)
[ -n "$plan" ] || die "no plan"
echo "== plan for $d (partition, first..last sector, name, size in MiB)"
echo "$plan" | awk '{printf "  %3d %10d..%-10d %-26s %8.1f MiB\n",$1,$2,$3,$6,($3-$2+1)/2048}'
gap_mib=$(echo "$plan" | awk 'NR==1{a=$2} {b=$3} END{printf "%.1f", (b-a+1)/2048}')
echo "  total ${gap_mib} MiB inside the unallocated extent; existing partitions untouched"
[ $dry = 1 ] && { echo "dry run: nothing written"; exit 0; }

echo "== GPT backup: /root/gpt-before-googlebook-$(basename "$d").sgdisk"
sgdisk --backup="/root/gpt-before-googlebook-$(basename "$d").sgdisk" "$d" >/dev/null
echo "== creating partitions"
args=()
while read -r n a b t u name so ss attrs; do
	args+=(-n "$n:$a:$b" -t "$n:$t" -u "$n:$u" -c "$n:$name")
done <<< "$plan"
sgdisk -a 1 "${args[@]}" "$d" >/dev/null
while read -r n a b t u name so ss attrs; do
	[ "$attrs" = - ] && continue
	for bit in $(echo "$attrs" | sed 's/GUID://; s/,/ /g'); do sgdisk -A "$n:set:$bit" "$d" >/dev/null; done
done <<< "$plan"
partprobe "$d"; udevadm settle
pdev() { lsblk -lnpo NAME,PARTN "$d" | awk -v n="$1" '$2==n{print $1}'; }
echo "== copying"
while read -r n a b t u name so ss attrs; do
	p=$(pdev "$n"); [ -n "$p" ] || die "partition $n not found"
	[ "$(lsblk -no PARTLABEL "$p")" = "$name" ] || die "partition $n is not $name"
	if [ "$name" = userdata ]; then
		mke2fs -q -F -t ext4 -b 4096 -I 512 -i 16384 -m 0 \
		  -O none,has_journal,ext_attr,dir_index,filetype,extent,casefold,sparse_super,large_file,huge_file,uninit_bg,dir_nlink,extra_isize,quota,project,verity \
		  -E encoding=utf8-12.1,lazy_itable_init=0,lazy_journal_init=0,nodiscard -J size=64 -M /data "$p"
		echo "  $name formatted ($(( (b-a+1)/2048 )) MiB)"; continue
	fi
	# One read of the image (it may be on NFS): hashed on the way, then the partition is read back.
	h1=$(dd if="$img" bs=1M iflag=skip_bytes,count_bytes skip=$((so*512)) count=$((ss*512)) status=none | tee "$p" | sha256sum | cut -c1-16)
	sync "$p" 2>/dev/null || sync
	h2=$(dd if="$p" bs=1M iflag=count_bytes count=$((ss*512)) status=none | sha256sum | cut -c1-16)
	[ "$h1" = "$h2" ] || die "$name: copy differs ($h1 / $h2)"
	echo "  $name $h2"
done <<< "$plan"
sync

# GRUB: an entry that chainloads Windows Boot Manager from Windows' EFI partition (found by its file system UUID).
efin=$(echo "$plan" | awk '$6=="EFI-SYSTEM"{print $1}'); efi=$(pdev "$efin")
wuuid=$(blkid -s UUID -o value "$win_esp")
[ -n "$wuuid" ] || die "no file system UUID on $win_esp"
cfg=$(mktemp)
mtype -i "$efi" ::/EFI/GBRUNCH/grub.cfg > "$cfg"
cat >> "$cfg" <<EOF

# GBRUNCH dual boot (install-dualboot-ab.sh): Windows Boot Manager on Windows' EFI partition.
menuentry 'Windows Boot Manager' {
 insmod part_gpt
 insmod fat
 insmod chain
 search --no-floppy --fs-uuid $wuuid --set=root
 chainloader /EFI/Microsoft/Boot/bootmgfw.efi
}
EOF
mcopy -o -i "$efi" "$cfg" ::/EFI/GBRUNCH/grub.cfg; rm -f "$cfg"
echo "== GRUB: Windows entry added (EFI $wuuid)"

if [ $bootentry = 1 ]; then
	efibootmgr | grep -qw Googlebook && die "a UEFI boot entry named Googlebook exists already"
	efibootmgr -c -d "$d" -p "$efin" -L Googlebook -l '\EFI\BOOT\BOOTX64.EFI' >/dev/null
	echo "== UEFI boot entries"; efibootmgr | grep -E 'BootOrder|Googlebook|Windows'
fi
echo "== done: $d"
lsblk -o NAME,SIZE,FSTYPE,PARTLABEL "$d"
