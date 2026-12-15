#!/bin/bash
# Build surface/gbrunch-lte.c for Android x86_64 (static, bionic) into WORK/out/bin/gbrunch-lte, next to the iptsd build.
#
#   surface/build-gbrunch-lte.sh WORK    WORK: the surface/build-iptsd.sh work directory (reuses its NDK, or GBRUNCH_NDK)
#
# gbrunch-lte offers the Surface Pro LTE Advanced modem to Android as wired Ethernet (see the comment at the top of
# the source). Byte-reproducible (no build id, fixed prefix map, stripped); the hash is pinned in the profile.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
W=$(mkdir -p "${1:?usage: surface/build-gbrunch-lte.sh WORK}" && cd "$1" && pwd)
NDK=${GBRUNCH_NDK:-$W/android-ndk-r30}
N=$NDK/toolchains/llvm/prebuilt/linux-x86_64
[ -x "$N/bin/x86_64-linux-android35-clang" ] || { echo "no Android NDK r30 at $NDK: run surface/build-iptsd.sh $W first, with the same GBRUNCH_NDK"; exit 1; }
mkdir -p "$W/out/bin"
"$N/bin/x86_64-linux-android35-clang" -O2 -Wall -Wextra -Werror -static -Wl,--build-id=none \
	-ffile-prefix-map="$HERE"=/gbrunch -o "$W/out/bin/gbrunch-lte.unstripped" "$HERE/gbrunch-lte.c"
"$N/bin/llvm-strip" -o "$W/out/bin/gbrunch-lte" "$W/out/bin/gbrunch-lte.unstripped"; rm -f "$W/out/bin/gbrunch-lte.unstripped"
sha256sum "$W/out/bin/gbrunch-lte"
