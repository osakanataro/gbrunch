#!/system/bin/sh
# GBRUNCH: bind copies of libraries patched for this CPU (BoringSSL libcrypto without SHA-NI/VAES, libz without AVX-VNNI)
# over the image's own.
# The copies are made at image build time by tools/sha_less_libcrypto.py and tools/libz_scalar_adler.py
# (tools/build_odm_experiment.py); each line of /oem/crypto/targets is
# "target original-md5 replacement replacement-md5". A target is replaced only while it is still the exact file
# the copy was made from: after an OTA or a mainline (APEX) update the target differs and is left alone.
# Runs from init twice:
#   early: early-init, right after init.rc's own early-init (apexd-bootstrap): the /system targets, so that
#          the processes init starts from then on (BoringSSL self tests, logd, vold, keystore, ...) map the copies;
#   (no argument): post-fs-data, after APEX activation, before zygote: the /apex targets, and anything early did not
#          reach in this mount namespace ("already replaced" when it did).
# All hashes come from one md5sum (the build has verified the SHA-256 of every file): sha256sum here would run the
# original libcrypto's SHA-NI code through the kernel's emulation, which took 11 s at early-init.
T=/oem/crypto/targets
MODE=$1
log() { echo "GBRUNCH shafix${MODE:+ ($MODE)}: $*" > /dev/kmsg; }
[ -f "$T" ] || { log "no $T"; exit 0; }
want() {  # target -> whether this pass handles it
    case "$MODE:$1" in early:/apex/*) return 1 ;; esac
    return 0
}
files=
while read -r target orig repl repl_sum; do
    case "$target" in ''|\#*) continue ;; esac
    want "$target" || continue
    [ -f "$target" ] && files="$files $target"
    [ -f "$repl" ] && files="$files $repl"
done < "$T"
[ -n "$files" ] || { log "nothing to check"; exit 0; }
sums=$(md5sum $files 2>/dev/null)
hash_of() {
    echo "$sums" | while read -r h f; do
        if [ "$f" = "$1" ]; then echo "$h"; break; fi
    done
}
while read -r target orig repl repl_sum; do
    case "$target" in ''|\#*) continue ;; esac
    want "$target" || continue
    if [ ! -f "$target" ]; then log "$target: missing, skipped"; continue; fi
    cur=$(hash_of "$target")
    if [ "$cur" = "$repl_sum" ]; then log "$target: already replaced"; continue; fi
    if [ "$cur" != "$orig" ]; then log "$target: differs from the build ($cur), not replaced"; continue; fi
    got=$(hash_of "$repl")
    if [ "$got" != "$repl_sum" ]; then log "$repl: damaged ($got), not used"; continue; fi
    if mount -o bind "$repl" "$target"; then log "$target: replaced by $repl"
    else log "$target: bind mount failed"; fi
done < "$T"
exit 0
