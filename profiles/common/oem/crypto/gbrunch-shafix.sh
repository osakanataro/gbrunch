#!/system/bin/sh
# GBRUNCH: bind copies of libraries patched for this CPU (BoringSSL libcrypto without SHA-NI/VAES, libz without AVX-VNNI)
# over the image's own.
# The copies are made at image build time by tools/sha_less_libcrypto.py and tools/libz_scalar_adler.py (tools/build_odm_experiment.py); each line
# of /oem/crypto/targets is "target original-sha256 replacement replacement-sha256". A target is replaced only while
# it is still the exact file the copy was made from: after an OTA or a mainline (APEX) update the target differs and
# is left alone. Runs from init (exec_start in post-fs-data: after APEX activation, before zygote).
T=/oem/crypto/targets
log() { echo "GBRUNCH shafix: $*" > /dev/kmsg; }
[ -f "$T" ] || { log "no $T"; exit 0; }
while read -r target orig repl repl_sha; do
    case "$target" in ''|\#*) continue ;; esac
    if [ ! -f "$target" ]; then log "$target: missing, skipped"; continue; fi
    cur=$(sha256sum "$target" 2>/dev/null); cur=${cur%% *}
    if [ "$cur" != "$orig" ]; then log "$target: differs from the build ($cur), not replaced"; continue; fi
    got=$(sha256sum "$repl" 2>/dev/null); got=${got%% *}
    if [ "$got" != "$repl_sha" ]; then log "$repl: damaged ($got), not used"; continue; fi
    if mount -o bind "$repl" "$target"; then log "$target: replaced by $repl"
    else log "$target: bind mount failed"; fi
done < "$T"
exit 0
