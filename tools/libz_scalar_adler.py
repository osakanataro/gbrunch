#!/usr/bin/env python3
"""Make Googlebook libz's adler32_z always take its scalar loop, for CPUs without AVX-VNNI.

  libz_scalar_adler.py SRC DST [--report REPORT.json]

Googlebook's libz (Chromium zlib) was compiled with an AVX-VNNI baseline. For inputs of 64 bytes or more adler32_z
tests a SIMD flag that is set from CPUID without looking at AVX-VNNI, then calls an auto-vectorised helper that uses
{vex} vpdpwssd. On Kaby Lake every such instruction traps into the kernel's emulation; adler32 runs for every zip
entry (APK installs, dex2oat, Play Store downloads).

This tool:
  1. finds adler32_z (exported) and in it the gate: cmpl $0,FLAG(%rip); je SCALAR; call HELPER;
  2. requires SCALAR to be the instruction after adler32_z's own "cmp $0x40,%rdx; jae GATE" (the scalar loop it uses
     for short inputs), HELPER to contain AVX-VNNI instructions and to have no other callers;
  3. rewrites the 6-byte je rel32 into nop; jmp rel32 to SCALAR (nothing else changes; the helper becomes dead);
  4. checks on the host, in a child process with the library's segments mapped, that the patched adler32_z gives
     zlib.adler32's result for lengths 0..70000 around the block sizes, and, if this host has AVX-VNNI, that the
     original gives the same results through its helper.
Anything it does not recognise is refused. The patched file is meant to be bound over the original only while the
original's sha256 still matches (profiles/common/oem/crypto/gbrunch-shafix.sh).
"""
import argparse, ctypes, hashlib, json, mmap, os, re, struct, subprocess, sys, zlib

VNNI = re.compile(r'\b(\{vex\}\s+)?vpdp(bu|ws)sds?\b')


def disasm(path, start=None, stop=None):
    cmd = ['objdump', '-d', '--no-show-raw-insn', '-M', 'att']
    if start is not None:
        cmd += ['--start-address=0x%x' % start, '--stop-address=0x%x' % stop]
    out = subprocess.run(cmd + [path], check=True, capture_output=True, text=True).stdout
    return [(int(m.group(1), 16), m.group(2).strip()) for m in
            (re.match(r'\s+([0-9a-f]+):\s+(.*)', l) for l in out.split('\n')) if m]


def dynsym(path):
    out = subprocess.run(['nm', '-D', '--defined-only', path], check=True, capture_output=True, text=True).stdout
    syms = {}
    for l in out.split('\n'):
        p = l.split()
        if len(p) == 3:
            syms[p[2]] = int(p[0], 16)
    return syms


def segments(b):
    assert b[:4] == b'\x7fELF' and b[4] == 2, 'not a 64-bit ELF'
    phoff, = struct.unpack_from('<Q', b, 0x20)
    es, n = struct.unpack_from('<HH', b, 0x36)
    segs = []
    for i in range(n):
        t, _, off, va, _, fs, ms, _ = struct.unpack_from('<IIQQQQQQ', b, phoff + i * es)
        if t == 1:
            segs.append((off, va, fs, ms))
    return segs


def file_offset(segs, va):
    for off, v, fs, _ in segs:
        if v <= va < v + fs:
            return va - v + off
    raise SystemExit('0x%x is not in a loaded segment' % va)


def target(t):
    m = re.match(r'(?:call|jmp|j\w+)\s+([0-9a-f]+)\b', t)
    return int(m.group(1), 16) if m else None


def find_gate(ins, start):
    """(je address, scalar address, helper address, flag address) inside adler32_z."""
    fn = [x for x in ins if x[0] >= start]
    end = next(i for i, (_, t) in enumerate(fn) if t.startswith('ret')) + 40  # the gate sits after the first ret
    fn = fn[:end]
    scalar = None
    for i, (a, t) in enumerate(fn[:12]):
        if re.match(r'cmp\s+\$0x40,%rdx$', t) and fn[i + 1][1].startswith('jae '):
            scalar, gate = fn[i + 2][0], target(fn[i + 1][1])
            break
    if scalar is None:
        raise SystemExit('adler32_z: no "cmp $0x40,%rdx; jae" at its start')
    k = next((i for i, (a, _) in enumerate(fn) if a == gate), None)
    if k is None:
        raise SystemExit('adler32_z: jae target 0x%x not in the function' % gate)
    c, j, h = fn[k:k + 3]
    m = re.match(r'cmpl\s+\$0x0,-?0x[0-9a-f]+\(%rip\)\s+#\s+([0-9a-f]+)', c[1])
    if not m or not j[1].startswith('je ') or target(j[1]) != scalar or not h[1].startswith('call '):
        raise SystemExit('adler32_z: gate at 0x%x not understood: %s | %s | %s' % (gate, c[1], j[1], h[1]))
    return j[0], scalar, target(h[1]), int(m.group(1), 16)


def run_child(fn):
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            res = fn()
        except BaseException as e:  # noqa: BLE001 - report anything to the parent
            res = {'error': '%s: %s' % (type(e).__name__, e)}
        os.write(w, json.dumps(res).encode())
        os._exit(0)
    os.close(w)
    data = b''
    while chunk := os.read(r, 65536):
        data += chunk
    _, st = os.waitpid(pid, 0)
    if not data:
        raise SystemExit('host check crashed (wait status %d)' % st)
    res = json.loads(data)
    if 'error' in res:
        raise SystemExit('host check: ' + res['error'])
    return res


def host_has(flag):
    return any(flag in l.split() for l in open('/proc/cpuinfo') if l.startswith('flags'))


LENGTHS = sorted({*range(0, 200), *range(5552 - 70, 5552 + 70), *(n * 5552 + d for n in (2, 3, 7) for d in (-1, 0, 1)),
                  1000, 4096, 4097, 65536, 70000})


def check(b, segs, entry, flag, simd):
    """adler32_z(adler, buf, len) from the given bytes against zlib.adler32."""
    def child():
        top = max(va + ms for _, va, _, ms in segs)
        m = mmap.mmap(-1, (top + 0xfff) & ~0xfff, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        for off, va, fs, _ in segs:
            m[va:va + fs] = bytes(b[off:off + fs])
        m[flag:flag + 4] = struct.pack('<I', simd)
        base = ctypes.addressof(ctypes.c_char.from_buffer(m))
        f = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_size_t)(base + entry)
        data = os.urandom(max(LENGTHS) + 64)
        bad = []
        for n in LENGTHS:
            for start in (1, 0xffff0001, zlib.adler32(data[-16:])):
                for skew in (0, 3):
                    chunk = data[skew:skew + n]
                    if f(start, chunk, n) != zlib.adler32(chunk, start):
                        bad.append((n, start, skew))
        return {'checked': len(LENGTHS) * 6, 'bad': bad[:5]}
    return run_child(child)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src'); ap.add_argument('dst'); ap.add_argument('--report')
    a = ap.parse_args()
    b = bytearray(open(a.src, 'rb').read())
    segs = segments(b)
    syms = dynsym(a.src)
    if 'adler32_z' not in syms:
        raise SystemExit('%s: no exported adler32_z' % a.src)
    ins = disasm(a.src)
    je, scalar, helper, flag = find_gate(ins, syms['adler32_z'])
    # The helper: from its entry to the next function entry (next exported symbol or call target above it).
    starts = sorted({*syms.values(), *(target(t) for _, t in ins if t.startswith('call ') and target(t))})
    hend = next(s for s in starts if s > helper)
    vnni_all = [x for x in ins if VNNI.search(x[1])]
    vnni_helper = [x for x in vnni_all if helper <= x[0] < hend]
    if not vnni_helper:
        raise SystemExit('helper 0x%x has no AVX-VNNI instructions; nothing to do?' % helper)
    refs = [x for x in ins if target(x[1]) == helper or re.search(r'#\s+%x\b' % helper, x[1])]
    if len(refs) != 1:
        raise SystemExit('helper 0x%x is referenced %d times, expected only from adler32_z' % (helper, len(refs)))
    off = file_offset(segs, je)
    if b[off:off + 2] != b'\x0f\x84':
        raise SystemExit('0x%x: not a je rel32' % je)
    src_sha = hashlib.sha256(b).hexdigest()
    if host_has('avx_vnni'):
        r = check(b, segs, syms['adler32_z'], flag, 1)
        if r['bad']:
            raise SystemExit('the original adler32_z disagrees with zlib on this host: %s' % r['bad'])
    b[off:off + 6] = b'\x90\xe9' + struct.pack('<i', scalar - (je + 6))
    for simd in (0, 1):
        r = check(b, segs, syms['adler32_z'], flag, simd)
        if r['bad']:
            raise SystemExit('the patched adler32_z disagrees with zlib (flag %d): %s' % (simd, r['bad']))
    open(a.dst, 'wb').write(b)
    report = {'src': a.src, 'src_sha256': src_sha, 'dst_sha256': hashlib.sha256(b).hexdigest(),
              'adler32_z': hex(syms['adler32_z']), 'gate_je': hex(je), 'scalar': hex(scalar), 'helper': hex(helper),
              'simd_flag': hex(flag), 'vnni_in_helper': len(vnni_helper),
              'vnni_elsewhere': [hex(x[0]) for x in vnni_all if not helper <= x[0] < hend],
              'checked_lengths': len(LENGTHS), 'original_checked_on_host': host_has('avx_vnni')}
    js = json.dumps(report, indent=1)
    if a.report:
        open(a.report, 'w').write(js + '\n')
    print(js)


if __name__ == '__main__':
    main()
