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

AES-GCM has the same problem: the library picks the VAES/VPCLMULQDQ (ymm) GCM code whenever the CPU lacks
AVX-512, without checking for VAES. Its AES-NI GCM functions (aesni_gcm_encrypt/decrypt) are still there,
but the GHASH functions they need (gcm_init_avx & co.) were dropped by the linker. When the library has
that layout, this tool also:
  5. assembles BoringSSL's GHASH code (third_party/boringssl-ghash) into the space of the VAES/VPCLMULQDQ
     GCM code (referenced only from the two GCM key set-up functions and the two crypt dispatchers),
  6. makes the key set-up use gcm_init_avx/gcm_gmult_avx/gcm_ghash_avx and select the AES-NI path,
     and points the now unreachable VAES calls at int3,
  7. checks GHASH and aesni_gcm_encrypt/decrypt on this host against AES-GCM computed in Python
     (the host needs AES-NI, PCLMULQDQ, AVX and MOVBE, and the cryptography module).

Usage: sha_less_libcrypto.py IN.so OUT.so [--report report.json]
"""
import argparse, ctypes, hashlib, hmac, json, mmap, os, re, struct, subprocess, sys, tempfile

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


def integrity_check_window(path):
    """Builds without exported symbols (e.g. the tethering APEX's libcrypto_httpengine.so): the integrity test is the
    code before the check_test(expected, result, 32, "FIPS integrity test") call that loads that message into %r8.
    Returns (instructions, index of that lea), or None if the library has no such message."""
    data = open(path, 'rb').read()
    n = data.count(b'\0FIPS integrity test\0')
    if n == 0:
        return None
    if n != 1:
        raise SystemExit('%s: %d "FIPS integrity test" messages' % (path, n))
    segs = load_segments(bytearray(data))
    off = data.index(b'\0FIPS integrity test\0') + 1
    va = next((va + off - o for o, va, sz in segs if o <= off < o + sz), None)
    ins = disasm(path)
    hits = [i for i, (_, t) in enumerate(ins) if re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%r8\b', t) and rip_target(t) == va]
    if len(hits) != 1:
        raise SystemExit('%s: FIPS integrity message referenced %d times' % (path, len(hits)))
    return ins, hits[0]


def integrity_layout(path):
    """Read the HMAC key, the two hashed ranges and the expected-hash address out of BORINGSSL_integrity_test."""
    a = dynsym(path, 'BORINGSSL_integrity_test')
    if a is None:
        w = integrity_check_window(path)
        if w is None:
            return None
        return integrity_layout_unnamed(path, *w)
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


def integrity_layout_unnamed(path, ins, k):
    """integrity_layout for a build whose HMAC calls have no names: walk back from the message's lea (index k)."""
    expected = next((rip_target(t) for _, t in reversed(ins[k - 8:k])
                     if re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rdi', t)), None)
    lo = k - 200
    reg_start, ranges, key = {}, [], None
    for i in range(lo, k):
        t = ins[i][1]
        m = re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%(r\w+)', t)
        if m and m.group(1) not in ('rax', 'rdi', 'rsi', 'rdx', 'rcx', 'r8', 'r9'):
            reg_start[m.group(1)] = rip_target(t)
        # HMAC_Init_ex(ctx, key, 64, md, engine): lea KEY(%rip),%rsi shortly before mov $0x40,%edx.
        if re.match(r'mov\s+\$0x40,%edx$', t):
            for _, u in ins[i - 3:i]:
                if re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rsi', u):
                    key = rip_target(u)
        m = re.match(r'sub\s+%(r\w+),%rax', t)
        if m and re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%rax', ins[i - 1][1]) and m.group(1) in reg_start:
            ranges.append((reg_start[m.group(1)], rip_target(ins[i - 1][1])))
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


# ---------------------------------------------------------------- AES-GCM without VAES/VPCLMULQDQ (ymm)

GHASH_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'third_party',
                         'boringssl-ghash', 'ghash-x86_64-linux.S')
GHASH_SYMS = ('gcm_init_avx', 'gcm_gmult_avx', 'gcm_ghash_avx')


def build_ghash_blob(addr):
    """Assemble BoringSSL's GHASH code linked at addr; return (bytes, {symbol: address})."""
    src = open(GHASH_SRC).read()
    src = re.sub(r'^#include.*$', '', src, flags=re.M).replace('.section\t.rodata', '.text')
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, 'g.S'), 'w').write(src)
        for cmd in (['cpp', '-P', '-D_CET_ENDBR=', '-DOPENSSL_X86_64', '-D__ELF__', 'g.S', '-o', 'g.s'],
                    ['as', '--64', '-o', 'g.o', 'g.s'],
                    ['ld', '-m', 'elf_x86_64', '-Ttext=0x%x' % addr, '-e', '0', '-o', 'g.elf', 'g.o'],
                    ['objcopy', '-O', 'binary', '-j', '.text', 'g.elf', 'g.bin']):
            subprocess.run(cmd, cwd=d, check=True, stdout=subprocess.DEVNULL)
        vma = None
        for l in subprocess.check_output(['objdump', '-h', 'g.elf'], cwd=d, text=True).splitlines():
            f = l.split()
            if len(f) > 3 and f[1] == '.text':
                vma = int(f[3], 16)
        if vma != addr:
            raise SystemExit('GHASH code was linked at %s, not 0x%x' % (vma, addr))
        syms = {}
        for l in subprocess.check_output(['nm', 'g.elf'], cwd=d, text=True).splitlines():
            f = l.split()
            if len(f) == 3:
                syms[f[2]] = int(f[0], 16)
        dis = subprocess.check_output(['objdump', '-d', 'g.elf'], cwd=d, text=True)
        if re.search(r'%[yz]mm', dis):
            raise SystemExit('the GHASH code uses ymm/zmm registers')
        return open(os.path.join(d, 'g.bin'), 'rb').read(), syms


def target_of(t):
    m = re.search(r'\b([0-9a-f]+) <', t)
    return int(m.group(1), 16) if m else None


IMPL_REG = r'(?:%r(?:8|9|1[0-5])d|%e(?:ax|bx|cx|dx|si|di|bp))'


def gcm_sites(ins):
    """The two GCM key set-up branches: cmp $0xc0000000,%eax; jne AVX2; [AVX-512 branch]; AVX2: ..."""
    where = {a: i for i, (a, _) in enumerate(ins)}
    sites = []
    for i, (a, t) in enumerate(ins):
        if not re.match(r'cmp\s+\$0xc0000000,%eax$', t):
            continue
        m = re.match(r'jne\s+([0-9a-f]+)\b', ins[i + 1][1])
        if not m:
            raise SystemExit('0x%x: GCM CPU check not followed by jne' % a)
        branches = []
        for j in (i + 2, where[int(m.group(1), 16)]):
            br = {'call': None, 'lea': [], 'impl': None}
            while not re.match(r'(jmp|mov\s+%r..?,)', ins[j][1]) or br['call'] is None or len(br['lea']) < 2:
                aa, tt = ins[j]
                if tt.startswith('call'):
                    br['call'] = (aa, target_of(tt))
                elif re.match(r'lea\s+-?0x[0-9a-f]+\(%rip\),%r[ac]x', tt):
                    br['lea'].append((aa, target_of(tt), tt.split(',')[-1]))
                elif re.match(r'mov\s+\$0x[0-9a-f]+,' + IMPL_REG + '$', tt):
                    br['impl'] = (aa, int(re.search(r'\$0x([0-9a-f]+)', tt).group(1), 16), tt.split(',')[-1])
                j += 1
                if j - i > 40:
                    raise SystemExit('0x%x: GCM set-up branch not understood' % a)
            branches.append(br)
        # A mov of the default impl value (2) into the register the AVX-512 branch sets, shortly before the check
        # (another mov $0x2 there, e.g. into %edi, is the CPU-capability query's argument).
        default = None
        reg = branches[0]['impl'][2] if branches[0]['impl'] else None
        for k in range(i - 1, max(i - 12, 0), -1):
            if reg and re.match(r'mov\s+\$0x2,%s$' % re.escape(reg), ins[k][1]):
                default = (ins[k][0], 2)
                break
        sites.append({'check': a, 'avx512': branches[0], 'avx2': branches[1], 'default_impl': default})
    return sites


def patch_rel32(b, segs, addr, new, kind):
    off = file_offset(segs, addr)
    if kind == 'call':
        if b[off] != 0xe8:
            raise SystemExit('0x%x: not a rel32 call' % addr)
        struct.pack_into('<i', b, off + 1, new - (addr + 5))
    else:
        if b[off] not in (0x48, 0x4c) or b[off + 1] != 0x8d or (b[off + 2] & 0xc7) != 0x05:
            raise SystemExit('0x%x: not a rip-relative lea' % addr)
        struct.pack_into('<i', b, off + 3, new - (addr + 7))


def patch_imm(b, segs, addr, old, new):
    off = file_offset(segs, addr)
    if 0xb8 <= b[off] <= 0xbf:
        imm = off + 1
    elif b[off] == 0x41 and 0xb8 <= b[off + 1] <= 0xbf:
        imm = off + 2
    else:
        raise SystemExit('0x%x: not a mov $imm32,%%reg' % addr)
    if struct.unpack_from('<I', b, imm)[0] != old:
        raise SystemExit('0x%x: immediate is not %d' % (addr, old))
    struct.pack_into('<I', b, imm, new)


def aes_expand(key):
    p = q = 1
    box = [0] * 256
    while True:  # the AES S-box from the multiplicative inverse
        p = p ^ ((p << 1) & 0xff) ^ (0x1b if p & 0x80 else 0)
        q ^= q << 1; q ^= q << 2; q ^= q << 4; q &= 0xff
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1 | q >> 7) & 0xff) ^ ((q << 2 | q >> 6) & 0xff) ^ ((q << 3 | q >> 5) & 0xff) ^ ((q << 4 | q >> 4) & 0xff)
        box[p] = x ^ 0x63
        if p == 1:
            break
    box[0] = 0x63
    sbox = box
    nk = len(key) // 4
    rounds = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (rounds + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = [sbox[x] for x in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = ((rcon << 1) ^ (0x1b if rcon & 0x80 else 0)) & 0xff
        elif nk > 6 and i % nk == 4:
            t = [sbox[x] for x in t]
        w.append([x ^ y for x, y in zip(w[i - nk], t)])
    ks = bytes(x for word in w for x in word)
    # The AES-NI key schedule (aesni-x86_64.pl) keeps rounds - 1 in the rounds field.
    return ks.ljust(240, b'\0') + struct.pack('<I', rounds - 1), rounds


def gf_mul(x, y):
    z = 0
    for i in range(127, -1, -1):
        if (y >> i) & 1:
            z ^= x
        x = (x >> 1) ^ (0xe1 << 120 if x & 1 else 0)
    return z


def ghash_ref(h, xi, data):
    x = int.from_bytes(xi, 'big')
    for k in range(0, len(data), 16):
        x = gf_mul(x ^ int.from_bytes(data[k:k + 16], 'big'), h)
    return x.to_bytes(16, 'big')


def gcm_selftest(b, segs, syms, aesni):
    """In a child: GHASH and aesni_gcm_encrypt/decrypt from the patched bytes against Python AES-GCM.
    Returns {address: 'encrypt'|'decrypt'} for the AES-NI functions, or raises."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    def child():
        top = max(va + sz for _, va, sz in segs)
        m = mmap.mmap(-1, (top + 0xfff) & ~0xfff, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        for off, va, sz in segs:
            m[va:va + sz] = bytes(b[off:off + sz])
        base = ctypes.addressof(ctypes.c_char.from_buffer(m))
        scratch = mmap.mmap(-1, 1 << 16)
        sb = ctypes.addressof(ctypes.c_char.from_buffer(scratch))
        V = ctypes.c_void_p
        init = ctypes.CFUNCTYPE(None, V, V)(base + syms['gcm_init_avx'])
        gmult = ctypes.CFUNCTYPE(None, V, V)(base + syms['gcm_gmult_avx'])
        ghash = ctypes.CFUNCTYPE(None, V, V, V, ctypes.c_size_t)(base + syms['gcm_ghash_avx'])
        HT, XI, KEY, IV, IN, OUT, HV = 0, 0x400, 0x500, 0x700, 0x1000, 0x8000, 0x480
        roles = {}
        for keylen in (16, 32):
            key = os.urandom(keylen)
            ecb = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            hb = ecb.update(b'\0' * 16)
            h = int.from_bytes(hb, 'big')
            ks, _ = aes_expand(key)
            scratch[KEY:KEY + 244] = ks
            scratch[HV:HV + 16] = struct.pack('<QQ', int.from_bytes(hb[:8], 'big'), int.from_bytes(hb[8:], 'big'))
            scratch[HT:HT + 256] = b'\0' * 256
            init(sb + HT, sb + HV)
            for _ in range(4):
                xi = os.urandom(16)
                scratch[XI:XI + 16] = xi
                gmult(sb + XI, sb + HT)
                if scratch[XI:XI + 16] != gf_mul(int.from_bytes(xi, 'big'), h).to_bytes(16, 'big'):
                    raise SystemExit('gcm_gmult_avx gives a wrong result')
            for n in (16, 32, 48, 112, 128, 144, 256, 400, 1024, 4096):
                xi, data = os.urandom(16), os.urandom(n)
                scratch[XI:XI + 16] = xi
                scratch[IN:IN + n] = data
                ghash(sb + XI, sb + HT, sb + IN, n)
                if scratch[XI:XI + 16] != ghash_ref(h, xi, data):
                    raise SystemExit('gcm_ghash_avx gives a wrong result for %d bytes' % n)
            for fn in aesni:
                f = ctypes.CFUNCTYPE(ctypes.c_size_t, V, V, ctypes.c_size_t, V, V, V, V)(base + fn)
                for n in (288, 300, 1000, 4096 + 7):
                    data, iv, xi = os.urandom(n), os.urandom(12) + b'\0\0\0\2', os.urandom(16)
                    scratch[IN:IN + n] = data
                    scratch[IV:IV + 16] = iv
                    scratch[XI:XI + 16] = xi
                    scratch[OUT:OUT + n] = b'\0' * n
                    done = f(sb + IN, sb + OUT, n, sb + KEY, sb + IV, sb + HT, sb + XI)
                    if done == 0 or done % 16 or done > n:
                        raise SystemExit('0x%x processed %d of %d bytes' % (fn, done, n))
                    ctr = int.from_bytes(iv[12:], 'big')
                    stream = ecb.update(b''.join(iv[:12] + ((ctr + k) & 0xffffffff).to_bytes(4, 'big') for k in range(done // 16)))
                    out = bytes(scratch[OUT:OUT + done])
                    if out != bytes(x ^ y for x, y in zip(data[:done], stream)):
                        raise SystemExit('0x%x: wrong CTR output' % fn)
                    if scratch[IV + 12:IV + 16] != ((ctr + done // 16) & 0xffffffff).to_bytes(4, 'big'):
                        raise SystemExit('0x%x: counter not advanced' % fn)
                    got = bytes(scratch[XI:XI + 16])
                    role = 'encrypt' if got == ghash_ref(h, xi, out) else 'decrypt' if got == ghash_ref(h, xi, data[:done]) else None
                    if role is None or roles.setdefault(fn, role) != role:
                        raise SystemExit('0x%x: wrong GHASH over the data' % fn)
        return roles

    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            os.write(w, json.dumps({'roles': {str(k): v for k, v in child().items()}}).encode())
        except SystemExit as e:
            os.write(w, json.dumps({'error': str(e)}).encode())
        except Exception as e:
            os.write(w, json.dumps({'error': repr(e)}).encode())
        finally:
            os._exit(0)
    os.close(w)
    data = b''
    while True:
        c = os.read(r, 65536)
        if not c:
            break
        data += c
    _, st = os.waitpid(pid, 0)
    if not data:
        raise SystemExit('GCM self-test crashed (wait status %d)' % st)
    res = json.loads(data)
    if 'error' in res:
        raise SystemExit('GCM self-test: ' + res['error'])
    return {int(k): v for k, v in res['roles'].items()}


def gcm_patch(b, segs, ins, src):
    sites = gcm_sites(ins)
    if not sites:
        return None
    if len(sites) != 2 or sum(1 for s in sites if s['default_impl']) != 1:
        raise SystemExit('%s: GCM set-up sites not understood (%d sites)' % (src, len(sites)))
    for flag in ('aes', 'pclmulqdq', 'avx', 'movbe'):
        if not host_has(flag):
            raise SystemExit('this host lacks %s, needed to check the AES-GCM change' % flag)
    known = set()
    for s in sites:
        for br in (s['avx512'], s['avx2']):
            if br['call'] is None or len(br['lea']) != 2:
                raise SystemExit('%s: GCM branch at 0x%x not understood' % (src, s['check']))
            known.add(br['call'][1])
            known.update(t for _, t, _ in br['lea'])
    lo = min(known)
    where = {a: i for i, (a, _) in enumerate(ins)}
    # The crypt dispatchers: cmp $0x3,%r; je L3; cmp $0x2,%r; jne L1; <impl 2 call> ... L3: <impl 3 call>
    # ... L1: <AES-NI call>.
    def first_call(k):
        for j in range(k, k + 24):
            if ins[j][1].startswith('call'):
                return ins[j][0], target_of(ins[j][1])
        raise SystemExit('%s: GCM dispatcher at 0x%x not understood' % (src, ins[k][0]))
    dispatch, aesni = [], set()
    for i, (a, t) in enumerate(ins):
        m3 = re.match(r'cmp\s+\$0x3,(%e[a-z]+)$', t)
        if not m3 or not ins[i + 1][1].startswith('je '):
            continue
        k = next((k for k in range(i + 2, i + 5) if re.match(r'cmp\s+\$0x2,%s$' % m3.group(1), ins[k][1])), None)
        if k is None or not ins[k + 1][1].startswith('jne '):
            continue
        c2 = first_call(k + 2)
        c3 = first_call(where[target_of(ins[i + 1][1])])
        c1 = first_call(where[target_of(ins[k + 1][1])])
        if not (lo <= c2[1] and lo <= c3[1]):
            continue
        dispatch += [c2, c3]
        aesni.add(c1[1])
    if len(dispatch) != 4 or len(aesni) != 2:
        raise SystemExit('%s: expected 2 GCM crypt dispatchers, found %d' % (src, len(dispatch) // 2))
    # The region ends where the AES-NI GCM code starts: the lowest address its code reaches.
    seen, todo = set(), sorted(aesni)
    while todo:
        e = todo.pop()
        if e in seen or e not in where:
            continue
        seen.add(e)
        for j in range(where[e], len(ins)):
            tt = ins[j][1]
            d = target_of(tt)
            if d is not None and re.match(r'(call|jmp|j[a-z]+)\s', tt):
                todo.append(d)
            if tt.startswith(('ret', 'ud2', 'int3')) or re.match(r'jmp\s', tt):
                break
    vmax = max([d for _, d in dispatch] + list(known))
    hi = min([x for x in seen if x > vmax], default=None)
    if hi is None or hi > min(aesni):
        raise SystemExit('%s: start of the AES-NI GCM code not found' % src)
    refs = []
    for a, t in ins:
        d = target_of(t)
        if d is not None and re.match(r'(call|jmp|j[a-z]+|lea)\s', t):
            refs.append((a, d))
    outside_targets = sorted({d for a, d in refs if lo <= d < hi and not lo <= a < hi})
    site_addrs = {a for a, _ in dispatch}
    for s in sites:
        for br in (s['avx512'], s['avx2']):
            site_addrs.add(br['call'][0])
            site_addrs.update(a for a, _, _ in br['lea'])
    stray = [hex(a) for a, d in refs if lo <= d < hi and not lo <= a < hi and a not in site_addrs]
    if stray:
        raise SystemExit('%s: the VAES GCM code is also referenced at %s' % (src, stray))
    rel = subprocess.check_output(['readelf', '-rW', src], text=True)
    for l in rel.splitlines():
        f = l.split()
        if len(f) >= 4 and 'RELATIVE' in f[2]:
            try:
                v = int(f[3], 16)
            except ValueError:
                continue
            if lo <= v < hi:
                raise SystemExit('%s: a relocation points into the VAES GCM code (0x%x)' % (src, v))
    start = (lo + 63) & ~63
    blob, syms = build_ghash_blob(start)
    trap = hi - 16
    if start + len(blob) > trap:
        raise SystemExit('%s: GHASH code (%d bytes) does not fit in 0x%x-0x%x' % (src, len(blob), lo, hi))
    o = file_offset(segs, lo)
    b[o:o + (hi - lo)] = b'\xcc' * (hi - lo)
    o = file_offset(segs, start)
    b[o:o + len(blob)] = blob
    changes = []
    for s in sites:
        for br in (s['avx512'], s['avx2']):
            patch_rel32(b, segs, br['call'][0], syms['gcm_init_avx'], 'call')
            changes.append('0x%x call gcm_init_avx' % br['call'][0])
            # gmult is the shorter of the two functions the branch stores.
            (a1, t1, r1), (a2, t2, r2) = br['lea']
            size = lambda t: min(x for x in outside_targets + [hi] if x > t) - t
            mult, hsh = ((a1, a2) if size(t1) < size(t2) else (a2, a1))
            patch_rel32(b, segs, mult, syms['gcm_gmult_avx'], 'lea')
            patch_rel32(b, segs, hsh, syms['gcm_ghash_avx'], 'lea')
            changes += ['0x%x lea gcm_gmult_avx' % mult, '0x%x lea gcm_ghash_avx' % hsh]
            if br['impl']:
                patch_imm(b, segs, br['impl'][0], br['impl'][1], 1)
                changes.append('0x%x impl %d -> 1' % br['impl'][:2])
        if s['default_impl']:
            patch_imm(b, segs, s['default_impl'][0], 2, 1)
            changes.append('0x%x impl 2 -> 1' % s['default_impl'][0])
    for a, _ in dispatch:
        patch_rel32(b, segs, a, trap, 'call')
        changes.append('0x%x VAES call -> int3' % a)
    roles = gcm_selftest(b, segs, syms, sorted(aesni))
    if sorted(roles.values()) != ['decrypt', 'encrypt']:
        raise SystemExit('%s: AES-NI GCM roles %s' % (src, roles))
    return {'region': [hex(lo), hex(hi)], 'ghash_code': hex(start), 'ghash_bytes': len(blob),
            'ghash_source': 'third_party/boringssl-ghash/ghash-x86_64-linux.S',
            'functions': {k: hex(syms[k]) for k in GHASH_SYMS},
            'aesni': {hex(k): v for k, v in roles.items()}, 'changes': changes}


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
    report['gcm'] = gcm_patch(b, segs, ins, a.src)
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
