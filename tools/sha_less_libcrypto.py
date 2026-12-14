#!/usr/bin/env python3
"""Make a Googlebook BoringSSL libcrypto.so stop using the SHA extensions (SHA-NI).

The Googlebook BoringSSL is built for CPUs with SHA-NI, so SHA-1 and SHA-256 call the SHA-NI block
functions directly, with no CPUID check. On CPUs without SHA (Kaby Lake: FUJITSU LIFEBOOK U938/S) every
sha1rnds4/sha256rnds2 traps into the kernel emulator (about 2 million instructions a second), and hashing
keeps a CPU busy. The same library still carries BoringSSL's SSSE3 block functions, which take the same
arguments (state, data, number of 64-byte blocks); they sit right after the SHA-NI ones in the assembly.

This tool:
  1. finds the SHA-NI block functions and the SSSE3 function that follows each,
  2. runs both on this host against a reference implementation (the host must have SSSE3; SHA-NI is
     only needed to run the original function, and is skipped otherwise),
  3. points every direct call/jmp at the SSSE3 functions,
  4. recomputes the FIPS module integrity hash (HMAC-SHA256 that BORINGSSL_integrity_test checks at load)
     and writes it back. The hash is first reproduced on the unmodified library, so a library whose
     integrity layout this tool does not understand is refused instead of being written.

Usage: sha_less_libcrypto.py IN.so OUT.so [--report report.json]
"""
import argparse, ctypes, hashlib, hmac, json, mmap, os, re, struct, subprocess, sys

SHA_INSNS = ('sha1rnds4', 'sha1nexte', 'sha1msg1', 'sha1msg2', 'sha256rnds2', 'sha256msg1', 'sha256msg2')
PAD = ('int3', 'nop', 'cs nop', 'data16', 'xchg   %ax,%ax')


def disasm(path, start=None, stop=None):
    cmd = ['objdump', '-d', '--no-show-raw-insn', '-M', 'att']
    if start is not None:
        cmd += ['--start-address=0x%x' % start, '--stop-address=0x%x' % stop]
    out = subprocess.run(cmd + [path], check=True, capture_output=True, text=True).stdout
    ins = []
    for l in out.split('\n'):
        m = re.match(r'\s+([0-9a-f]+):\s+(.*)', l)
        if m:
            ins.append((int(m.group(1), 16), m.group(2).strip()))
    return ins


def dynsym(path, name):
    out = subprocess.run(['nm', '-D', '--defined-only', path], check=True, capture_output=True, text=True).stdout
    for l in out.split('\n'):
        p = l.split()
        if len(p) == 3 and p[2] == name:
            return int(p[0], 16)
    return None


def rip_target(t):
    m = re.search(r'#\s+([0-9a-f]+)\b', t)
    return int(m.group(1), 16) if m else None


def integrity_layout(path):
    """Read the HMAC key, the two hashed ranges and the expected-hash address out of BORINGSSL_integrity_test."""
    a = dynsym(path, 'BORINGSSL_integrity_test')
    if a is None:
        return None
    ins = disasm(path, a, a + 0x800)
    reg_start = {}
    key = expected = None
    ranges = []
    for i, (addr, t) in enumerate(ins):
        m = re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%(r\w+)', t)
        if m and m.group(1) not in reg_start and m.group(1) not in ('rax', 'rdi', 'rsi', 'rdx', 'rcx', 'r8', 'r9'):
            reg_start[m.group(1)] = rip_target(t)
        # HMAC_Init_ex(ctx, key, 64, EVP_sha256(), NULL): the key is loaded into %rsi near "mov $0x40,%edx".
        if t.startswith('call') and 'HMAC_Init_ex' in t and key is None:
            for _, u in ins[max(0, i - 6):i]:
                if re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rsi', u):
                    key = rip_target(u)
        # Range length: lea END(%rip),%rax ; sub %REG,%rax
        m = re.match(r'sub\s+%(r\w+),%rax', t)
        if m and i and re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rax', ins[i - 1][1]) and m.group(1) in reg_start:
            ranges.append((reg_start[m.group(1)], rip_target(ins[i - 1][1])))
        # check_test(expected, result, 32, "FIPS integrity test") after HMAC_Final
        if t.startswith('call') and 'HMAC_Final' in t:
            for _, u in ins[i + 1:i + 12]:
                if re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rdi', u):
                    expected = rip_target(u)
                    break
    if key is None or expected is None or len(ranges) != 2:
        raise SystemExit('%s: integrity test layout not recognised (key=%s expected=%s ranges=%s)' % (path, key, expected, ranges))
    return {'key': key, 'ranges': ranges, 'expected': expected}


def file_offset(segs, vaddr):
    for off, va, sz in segs:
        if va <= vaddr < va + sz:
            return vaddr - va + off
    raise SystemExit('address 0x%x not in a PT_LOAD segment' % vaddr)


def load_segments(b):
    assert b[:4] == b'\x7fELF' and b[4] == 2
    phoff, = struct.unpack_from('<Q', b, 0x20)
    phentsize, phnum = struct.unpack_from('<HH', b, 0x36)
    segs = []
    for i in range(phnum):
        p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from('<IIQQQQ', b, phoff + i * phentsize)
        if p_type == 1:
            segs.append((p_offset, p_vaddr, p_filesz))
    return segs


def integrity_hash(b, segs, lay):
    key = bytes(b[file_offset(segs, lay['key']):][:64])
    h = hmac.new(key, digestmod=hashlib.sha256)
    for s, e in lay['ranges']:
        h.update(struct.pack('<Q', e - s))
        h.update(bytes(b[file_offset(segs, s):file_offset(segs, s) + (e - s)]))
    return h.digest()


def sha_functions(ins):
    """Entry of each function containing SHA-NI instructions, and the entry of the function after it."""
    called = {int(m.group(1), 16) for _, t in ins for m in [re.match(r'call\s+([0-9a-f]+)\b', t)] if m}

    def entry_before(i):
        j = i
        while j > 0 and not ins[j - 1][1].startswith(('ret', 'int3', 'jmp ')):
            j -= 1
        while ins[j][1].startswith(PAD):
            j += 1
        return j
    funcs = {}
    for i, (a, t) in enumerate(ins):
        if t.split()[0] in SHA_INSNS:
            # Walk back to an entry that is called: a loop head after an internal jmp is not an entry.
            j = entry_before(i)
            while ins[j][0] not in called:
                k = j - 1                                   # step back over the padding and ret/jmp before j
                while k > 0 and ins[k][1].startswith(PAD):
                    k -= 1
                if k <= 0:
                    raise SystemExit('no called entry before 0x%x' % a)
                j = entry_before(k)
            kind = 'sha256' if t.startswith('sha256') else 'sha1'
            funcs.setdefault(ins[j][0], [kind, j])
    out = []
    for entry, (kind, j) in sorted(funcs.items()):
        k = j
        while not ins[k][1].startswith('ret'):
            k += 1
        k += 1
        while ins[k][1].startswith(PAD):
            k += 1
        out.append({'kind': kind, 'shani': entry, 'replacement': ins[k][0]})
    return out


# --- host check of the block functions -------------------------------------------------------------
K256 = [0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
        0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
        0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
        0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
        0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
        0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
        0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2]
INIT = {'sha256': [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19],
        'sha1': [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0]}
M = 0xffffffff


def ref_blocks(kind, data):
    st = list(INIT[kind])
    R = lambda x, n: ((x >> n) | (x << (32 - n))) & M
    for o in range(0, len(data), 64):
        w = list(struct.unpack('>16I', data[o:o + 64]))
        if kind == 'sha256':
            for i in range(16, 64):
                s0 = R(w[i - 15], 7) ^ R(w[i - 15], 18) ^ (w[i - 15] >> 3)
                s1 = R(w[i - 2], 17) ^ R(w[i - 2], 19) ^ (w[i - 2] >> 10)
                w.append((w[i - 16] + s0 + w[i - 7] + s1) & M)
            a, b, c, d, e, f, g, h = st
            for i in range(64):
                t1 = (h + (R(e, 6) ^ R(e, 11) ^ R(e, 25)) + ((e & f) ^ (~e & g)) + K256[i] + w[i]) & M
                t2 = ((R(a, 2) ^ R(a, 13) ^ R(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) & M
                h, g, f, e, d, c, b, a = g, f, e, (d + t1) & M, c, b, a, (t1 + t2) & M
            st = [(x + y) & M for x, y in zip(st, [a, b, c, d, e, f, g, h])]
        else:
            Lr = lambda x, n: ((x << n) | (x >> (32 - n))) & M
            for i in range(16, 80):
                w.append(Lr(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1))
            a, b, c, d, e = st
            for i in range(80):
                if i < 20: f, k = (b & c) | (~b & d), 0x5a827999
                elif i < 40: f, k = b ^ c ^ d, 0x6ed9eba1
                elif i < 60: f, k = (b & c) | (b & d) | (c & d), 0x8f1bbcdc
                else: f, k = b ^ c ^ d, 0xca62c1d6
                a, b, c, d, e = (Lr(a, 5) + (f & M) + e + k + w[i]) & M, a, Lr(b, 30), c, d
            st = [(x + y) & M for x, y in zip(st, [a, b, c, d, e])]
    return st


def host_has(flag):
    try:
        return re.search(r'\b%s\b' % flag, open('/proc/cpuinfo').read()) is not None
    except OSError:
        return False


def run_block(b, segs, addr, kind, data):
    """Map the library's PT_LOAD segments at their offsets in one RWX area and call addr(state, data, n)."""
    top = max(va + sz for _, va, sz in segs)
    size = (top + 0xfff) & ~0xfff
    m = mmap.mmap(-1, size, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
    for off, va, sz in segs:
        m[va:va + sz] = bytes(b[off:off + sz])
    base = ctypes.addressof(ctypes.c_char.from_buffer(m))
    st = (ctypes.c_uint32 * 16)(*INIT[kind])
    buf = ctypes.create_string_buffer(data, len(data))
    ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)(base + addr)(
        ctypes.addressof(st), ctypes.addressof(buf), len(data) // 64)
    res = list(st)[:len(INIT[kind])]
    del st, buf
    return res


def check_block(b, segs, addr, kind):
    data = os.urandom(64 * 9)
    # Run in a child so that a wrong guess crashes the child, not this tool.
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            ok = run_block(b, segs, addr, kind, data) == ref_blocks(kind, data)
            os.write(w, b'1' if ok else b'0')
        finally:
            os._exit(0)
    os.close(w)
    got = os.read(r, 1)
    os.waitpid(pid, 0)
    return got == b'1'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src'); ap.add_argument('dst'); ap.add_argument('--report')
    a = ap.parse_args()
    b = bytearray(open(a.src, 'rb').read())
    segs = load_segments(b)
    report = {'src': a.src, 'src_sha256': hashlib.sha256(b).hexdigest()}
    lay = integrity_layout(a.src)
    if lay:
        stored = bytes(b[file_offset(segs, lay['expected']):][:32])
        if integrity_hash(b, segs, lay) != stored:
            raise SystemExit('%s: could not reproduce the stored FIPS integrity hash; refusing' % a.src)
        report['fips'] = {'key': hex(lay['key']), 'ranges': [[hex(s), hex(e)] for s, e in lay['ranges']],
                          'expected': hex(lay['expected'])}
    ins = disasm(a.src)
    funcs = sha_functions(ins)
    if not funcs:
        raise SystemExit('%s: no SHA-NI block functions found' % a.src)
    shani_ok = host_has('sha_ni')
    patched = []
    for f in funcs:
        if shani_ok and not check_block(b, segs, f['shani'], f['kind']):
            raise SystemExit('%s: 0x%x does not compute %s blocks (not the SHA-NI block function?)' % (a.src, f['shani'], f['kind']))
        if not check_block(b, segs, f['replacement'], f['kind']):
            raise SystemExit('%s: 0x%x after the %s SHA-NI function is not a working block function' % (a.src, f['replacement'], f['kind']))
        f['callers'] = []
        for addr, t in ins:
            m = re.match(r'(call|jmp)\s+%x\b' % f['shani'], t)
            if not m:
                continue
            off = file_offset(segs, addr)
            op = b[off]
            if op not in (0xe8, 0xe9):
                raise SystemExit('%s: unexpected encoding at 0x%x (%s)' % (a.src, addr, t))
            rel, = struct.unpack_from('<i', b, off + 1)
            assert addr + 5 + rel == f['shani']
            struct.pack_into('<i', b, off + 1, f['replacement'] - (addr + 5))
            f['callers'].append(hex(addr))
        # Anything else that names the SHA-NI function (an address taken) would still reach it.
        others = [hex(x) for x, t in ins if ('%x' % f['shani']) in t and not re.match(r'(call|jmp)\s', t)]
        if others:
            raise SystemExit('%s: 0x%x is also referenced at %s' % (a.src, f['shani'], others))
        patched.append({'kind': f['kind'], 'shani': hex(f['shani']), 'replacement': hex(f['replacement']),
                        'callers': f['callers']})
    report['patched'] = patched
    report['shani_checked_on_host'] = shani_ok
    if lay:
        h = integrity_hash(b, segs, lay)
        b[file_offset(segs, lay['expected']):file_offset(segs, lay['expected']) + 32] = h
    tmp = a.dst + '.tmp'
    open(tmp, 'wb').write(b)
    os.chmod(tmp, 0o644)
    # The patched file: no call reaches SHA-NI code any more, and its integrity hash matches again.
    ins2 = disasm(tmp)
    for f in funcs:
        if any(re.match(r'(call|jmp)\s+%x\b' % f['shani'], t) for _, t in ins2):
            raise SystemExit('patched file still calls 0x%x' % f['shani'])
    if lay and integrity_hash(b, segs, lay) != bytes(b[file_offset(segs, lay['expected']):][:32]):
        raise SystemExit('patched integrity hash does not verify')
    os.replace(tmp, a.dst)
    report['dst_sha256'] = hashlib.sha256(b).hexdigest()
    if a.report:
        json.dump(report, open(a.report, 'w'), indent=1)
    print(json.dumps(report, indent=1))


if __name__ == '__main__':
    main()
