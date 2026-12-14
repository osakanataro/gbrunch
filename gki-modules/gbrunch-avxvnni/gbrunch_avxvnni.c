// SPDX-License-Identifier: GPL-2.0
/*
 * GBRUNCH: run Ruby's user space on CPUs that lack some of its baseline instructions.
 *
 * Ruby's binaries are built for a newer x86 baseline than most laptops have. Instructions
 * found unconditionally in init, linker64, libc, surfaceflinger, libcrypto... (Google build
 * 17068098) that older CPUs lack:
 *
 *   AVX-VNNI    VEX VPDPBUSD[S], VPDPWSSD[S]        (missing before Alder Lake)
 *   GFNI        GF2P8AFFINEQB, GF2P8AFFINEINVQB, GF2P8MULB, legacy SSE and VEX 128/256
 *                                                   (missing before Ice Lake)
 *   SHA         SHA1RNDS4/NEXTE/MSG1/MSG2, SHA256RNDS2/MSG1/MSG2 (missing before Ice Lake)
 *   VAES        VEX.256 VAESENC/ENCLAST/DEC/DECLAST (missing before Ice Lake)
 *   VPCLMULQDQ  VEX.256 VPCLMULQDQ                  (missing before Ice Lake)
 *   AVX-IFMA    VEX VPMADD52LUQ/HUQ                 (missing before Alder Lake/Sierra Forest)
 *
 * Those CPUs raise #UD. This code hooks the x86 die notifier chain, which do_error_trap()
 * runs before SIGILL is delivered (IRQs still off), decodes the instruction, computes it on
 * the task's live vector registers (still in hardware: the trap came from user mode and
 * nothing has touched them), writes them back and advances RIP. AES rounds and carry-less
 * multiplies are done per 128-bit lane with the CPU's own AES-NI/PCLMULQDQ, everything else
 * in C. Anything not recognised returns NOTIFY_DONE and still gets SIGILL.
 *
 * 64-bit mode only; register, [base+disp], [base+index*scale+disp] and RIP-relative operands;
 * the only legacy prefixes accepted are 66 (where the instruction needs it) and REX. AVX-512
 * forms are not handled (Ruby dispatches those on CPUID).
 *
 * The module keeps its historical name gbrunch_avxvnni. Stock GKI exports used:
 * register_die_notifier, boot_cpu_data, __get_user_1/8.
 */
#include <linux/module.h>
#include <linux/kdebug.h>
#include <linux/notifier.h>
#include <linux/uaccess.h>
#include <linux/unaligned.h>
#include <linux/sched.h>
#include <asm/traps.h>
#include <asm/ptrace.h>
#include <asm/processor.h>
#include <asm/cpufeature.h>

enum { C_VNNI, C_GFNI, C_SHA, C_VAES, C_CLMUL, C_IFMA, NCLASS };

static unsigned long emulated, declined, vnni, gfni, sha, vaes, vpclmul, ifma;
module_param(emulated, ulong, 0444);
MODULE_PARM_DESC(emulated, "instructions emulated (all classes)");
module_param(declined, ulong, 0444);
MODULE_PARM_DESC(declined, "user #UD traps left to SIGILL");
module_param(vnni, ulong, 0444);
module_param(gfni, ulong, 0444);
module_param(sha, ulong, 0444);
module_param(vaes, ulong, 0444);
module_param(vpclmul, ulong, 0444);
module_param(ifma, ulong, 0444);
static unsigned long *const counter[NCLASS] = { &vnni, &gfni, &sha, &vaes, &vpclmul, &ifma };

#define SLOT 64	/* one zmm per slot; the ymm path uses the first 32 bytes */

/* Operations; the VNNI ones keep their opcode byte (0x50-0x53) as the value. */
enum {
	OP_GFMUL = 0x100, OP_GFAFF, OP_GFAFFINV,
	OP_SHA1NEXTE, OP_SHA1MSG1, OP_SHA1MSG2, OP_SHA1RNDS4, OP_SHA256RNDS2, OP_SHA256MSG1, OP_SHA256MSG2,
	OP_AESENC, OP_AESENCLAST, OP_AESDEC, OP_AESDECLAST, OP_CLMUL, OP_MADD52LO, OP_MADD52HI,
};

struct gb_insn {
	int op, cls;
	u8 dst, src1, src2, imm;
	u8 vex, vl;		/* vex: VEX encoded (zeroes the destination above vl); vl: 16 or 32 bytes */
	u8 len;
	bool mem;
	unsigned long addr;
};

static unsigned long reg_val(const struct pt_regs *r, int n)
{
	switch (n) {
	case 0: return r->ax;  case 1: return r->cx;  case 2: return r->dx;  case 3: return r->bx;
	case 4: return r->sp;  case 5: return r->bp;  case 6: return r->si;  case 7: return r->di;
	case 8: return r->r8;  case 9: return r->r9;  case 10: return r->r10; case 11: return r->r11;
	case 12: return r->r12; case 13: return r->r13; case 14: return r->r14; default: return r->r15;
	}
}

/* Opcode tables. Returns the operation or -1; *cls gets the class. */
static int vex_op(int map, int op, int W, int *cls)
{
	if (map == 2) {
		if (op >= 0x50 && op <= 0x53 && !W) { *cls = C_VNNI; return op; }
		if (op == 0xCF && !W) { *cls = C_GFNI; return OP_GFMUL; }
		if (op >= 0xDC && op <= 0xDF) { *cls = C_VAES; return OP_AESENC + (op - 0xDC); }
		if ((op == 0xB4 || op == 0xB5) && W) { *cls = C_IFMA; return op == 0xB4 ? OP_MADD52LO : OP_MADD52HI; }
	} else if (map == 3) {
		if (op == 0xCE && W) { *cls = C_GFNI; return OP_GFAFF; }
		if (op == 0xCF && W) { *cls = C_GFNI; return OP_GFAFFINV; }
		if (op == 0x44) { *cls = C_CLMUL; return OP_CLMUL; }
	}
	return -1;
}

static int legacy_op(int map, int op, bool p66, int *cls)
{
	static const int sha38[6] = {	/* 0F 38 C8..CD */
		OP_SHA1NEXTE, OP_SHA1MSG1, OP_SHA1MSG2, OP_SHA256RNDS2, OP_SHA256MSG1, OP_SHA256MSG2,
	};

	*cls = C_SHA;
	if (!p66 && map == 2 && op >= 0xC8 && op <= 0xCD)
		return sha38[op - 0xC8];
	if (!p66 && map == 3 && op == 0xCC)
		return OP_SHA1RNDS4;
	*cls = C_GFNI;
	if (p66 && map == 2 && op == 0xCF)
		return OP_GFMUL;
	if (p66 && map == 3 && op == 0xCE)
		return OP_GFAFF;
	if (p66 && map == 3 && op == 0xCF)
		return OP_GFAFFINV;
	return -1;
}

/* Returns 0 on success; page faults are disabled by the caller. */
static int decode(struct pt_regs *regs, struct gb_insn *v)
{
	u8 b[16];
	int i, n, mod, rm, reg, R = 0, X = 0, B = 0, map, op, W = 0;
	bool p66 = false, imm;
	s32 disp = 0;
	bool rip = false;

	for (n = 0; n < (int)sizeof(b); n++)
		if (get_user(b[n], (u8 __user *)(regs->ip + n)))
			break;
	if (n < 4)
		return -1;
	i = 0;
	if (b[0] == 0xC4) {
		R = !(b[1] & 0x80); X = !(b[1] & 0x40); B = !(b[1] & 0x20);
		map = b[1] & 0x1f; W = b[2] >> 7;
		if ((b[2] & 3) != 1)				/* pp must be 66 */
			return -1;
		v->vex = 1;
		v->vl = (b[2] & 4) ? 32 : 16;
		v->src1 = (~b[2] >> 3) & 0xf;
		op = b[3]; i = 4;
		v->op = vex_op(map, op, W, &v->cls);
	} else {
		if (b[i] == 0x66) { p66 = true; i++; }
		if ((b[i] & 0xF0) == 0x40) {			/* REX */
			W = (b[i] >> 3) & 1; R = (b[i] >> 2) & 1; X = (b[i] >> 1) & 1; B = b[i] & 1; i++;
		}
		if (i + 3 > n || b[i] != 0x0F || (b[i + 1] != 0x38 && b[i + 1] != 0x3A))
			return -1;
		map = b[i + 1] == 0x38 ? 2 : 3;
		op = b[i + 2]; i += 3;
		v->vex = 0; v->vl = 16;
		v->op = legacy_op(map, op, p66, &v->cls);
	}
	if (v->op < 0 || i >= n)
		return -1;
	imm = map == 3;
	mod = b[i] >> 6; rm = b[i] & 7; reg = ((b[i] >> 3) & 7) | (R << 3);
	i++;
	v->dst = reg;
	if (!v->vex)
		v->src1 = reg;				/* legacy forms: destination is also the first source */
	v->mem = mod != 3; v->addr = 0; v->src2 = 0;
	if (!v->mem) {
		v->src2 = rm | (B << 3);
	} else if (rm == 4) {
		int sib, idx, base;

		if (i >= n)
			return -1;
		sib = b[i++];
		idx = ((sib >> 3) & 7) | (X << 3); base = (sib & 7) | (B << 3);
		if (idx != 4)
			v->addr += reg_val(regs, idx) << (sib >> 6);
		if ((sib & 7) == 5 && mod == 0) {
			if (i + 4 > n) return -1;
			v->addr += (unsigned long)(long)get_unaligned((s32 *)&b[i]); i += 4;
		} else {
			v->addr += reg_val(regs, base);
		}
	} else if (rm == 5 && mod == 0) {
		if (i + 4 > n) return -1;
		disp = get_unaligned((s32 *)&b[i]); i += 4;
		rip = true;
	} else {
		v->addr += reg_val(regs, rm | (B << 3));
	}
	if (v->mem && mod == 1) {
		if (i + 1 > n) return -1;
		v->addr += (unsigned long)(long)(s8)b[i]; i += 1;
	} else if (v->mem && mod == 2) {
		if (i + 4 > n) return -1;
		v->addr += (unsigned long)(long)get_unaligned((s32 *)&b[i]); i += 4;
	}
	if (imm) {
		if (i + 1 > n) return -1;
		v->imm = b[i++];
	}
	v->len = i;
	if (rip)
		v->addr = regs->ip + i + (unsigned long)(long)disp;	/* relative to the next instruction */
	return 0;
}

/* ---- AVX-VNNI ---- */
static void do_vnni(int op, const u32 *s1, const u32 *s2, u32 *d, int dwords)
{
	int i;

	for (i = 0; i < dwords; i++) {
		s64 sum, r;

		if (op < 0x52) {	/* VPDPBUSD[S]: unsigned bytes of src1 x signed bytes of src2 */
			const u8 *a = (const u8 *)&s1[i];
			const s8 *b = (const s8 *)&s2[i];
			sum = (s64)a[0] * b[0] + (s64)a[1] * b[1] + (s64)a[2] * b[2] + (s64)a[3] * b[3];
		} else {		/* VPDPWSSD[S]: signed words */
			const s16 *a = (const s16 *)&s1[i];
			const s16 *b = (const s16 *)&s2[i];
			sum = (s64)a[0] * b[0] + (s64)a[1] * b[1];
		}
		r = (s64)(s32)d[i] + sum;
		if (op & 1)
			r = r > S32_MAX ? S32_MAX : r < S32_MIN ? S32_MIN : r;
		d[i] = (u32)r;
	}
}

/* ---- GFNI: GF(2^8) with the AES polynomial x^8+x^4+x^3+x+1 ---- */
static u8 gf_mul(u8 a, u8 b)
{
	u8 r = 0;

	while (b) {
		if (b & 1)
			r ^= a;
		a = (a << 1) ^ ((a & 0x80) ? 0x1B : 0);
		b >>= 1;
	}
	return r;
}

static u8 gf_inv(u8 x)
{
	u8 r = 1, p = x;
	int e = 254;		/* x^254 = x^-1, and 0 -> 0 */

	if (!x)
		return 0;
	while (e) {
		if (e & 1)
			r = gf_mul(r, p);
		p = gf_mul(p, p);
		e >>= 1;
	}
	return r;
}

static void do_gfni(int op, const u8 *s1, const u8 *s2, u8 *d, int bytes, u8 imm)
{
	int i, k;

	for (i = 0; i < bytes; i++) {
		if (op == OP_GFMUL) {
			d[i] = gf_mul(s1[i], s2[i]);
			continue;
		} else {
			const u8 *m = s2 + (i & ~7);	/* the qword holding this byte's matrix */
			u8 x = op == OP_GFAFFINV ? gf_inv(s1[i]) : s1[i], r = 0;

			for (k = 0; k < 8; k++)
				r |= (u8)((hweight8(m[7 - k] & x) & 1) ^ ((imm >> k) & 1)) << k;
			d[i] = r;
		}
	}
}

/* ---- SHA (Intel SDM pseudo code), on one xmm: dwords [0]=low .. [3]=high ---- */
static inline u32 rol32_(u32 x, int n) { return (x << n) | (x >> (32 - n)); }
static inline u32 ror32_(u32 x, int n) { return (x >> n) | (x << (32 - n)); }

static void do_sha(int op, const u32 *s1, const u32 *s2, u32 *d, u8 imm, const u32 *xmm0)
{
	u32 r[4];
	int i;

	switch (op) {
	case OP_SHA1NEXTE:
		r[3] = s2[3] + rol32_(s1[3], 30); r[2] = s2[2]; r[1] = s2[1]; r[0] = s2[0];
		break;
	case OP_SHA1MSG1:
		r[3] = s1[3] ^ s1[1]; r[2] = s1[2] ^ s1[0]; r[1] = s1[1] ^ s2[3]; r[0] = s1[0] ^ s2[2];
		break;
	case OP_SHA1MSG2: {
		u32 w16 = rol32_(s1[3] ^ s2[2], 1), w17 = rol32_(s1[2] ^ s2[1], 1);
		u32 w18 = rol32_(s1[1] ^ s2[0], 1), w19 = rol32_(s1[0] ^ w16, 1);

		r[3] = w16; r[2] = w17; r[1] = w18; r[0] = w19;
		break;
	}
	case OP_SHA1RNDS4: {
		static const u32 K[4] = { 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xCA62C1D6 };
		u32 a = s1[3], b = s1[2], c = s1[1], dd = s1[0], e = 0, w[4] = { s2[3], s2[2], s2[1], s2[0] };
		int f = imm & 3;

		for (i = 0; i < 4; i++) {
			u32 fn = f == 0 ? (b & c) ^ (~b & dd) : f == 2 ? (b & c) ^ (b & dd) ^ (c & dd) : b ^ c ^ dd;
			u32 t = rol32_(a, 5) + fn + w[i] + e + K[f];

			e = dd; dd = c; c = rol32_(b, 30); b = a; a = t;
		}
		r[3] = a; r[2] = b; r[1] = c; r[0] = dd;
		break;
	}
	case OP_SHA256RNDS2: {
		u32 A = s2[3], B = s2[2], C = s1[3], D = s1[2], E = s2[1], F = s2[0], G = s1[1], H = s1[0];
		u32 wk[2] = { xmm0[0], xmm0[1] };

		for (i = 0; i < 2; i++) {
			u32 ch = (E & F) ^ (~E & G), maj = (A & B) ^ (A & C) ^ (B & C);
			u32 s0 = ror32_(A, 2) ^ ror32_(A, 13) ^ ror32_(A, 22);
			u32 S1 = ror32_(E, 6) ^ ror32_(E, 11) ^ ror32_(E, 25);
			u32 t1 = H + S1 + ch + wk[i], t2 = s0 + maj;

			H = G; G = F; F = E; E = D + t1; D = C; C = B; B = A; A = t1 + t2;
		}
		r[3] = A; r[2] = B; r[1] = E; r[0] = F;
		break;
	}
	case OP_SHA256MSG1: {
		u32 w4 = s2[0];
#define SIG0(x) (ror32_(x, 7) ^ ror32_(x, 18) ^ ((x) >> 3))
		r[3] = s1[3] + SIG0(w4); r[2] = s1[2] + SIG0(s1[3]);
		r[1] = s1[1] + SIG0(s1[2]); r[0] = s1[0] + SIG0(s1[1]);
#undef SIG0
		break;
	}
	case OP_SHA256MSG2: {
#define SIG1(x) (ror32_(x, 17) ^ ror32_(x, 19) ^ ((x) >> 10))
		u32 w14 = s2[2], w15 = s2[3];
		u32 w16 = s1[0] + SIG1(w14), w17 = s1[1] + SIG1(w15);
		u32 w18 = s1[2] + SIG1(w16), w19 = s1[3] + SIG1(w17);
#undef SIG1
		r[3] = w19; r[2] = w18; r[1] = w17; r[0] = w16;
		break;
	}
	default:
		return;
	}
	memcpy(d, r, 16);
}

/* ---- VAES / VPCLMULQDQ: one 128-bit lane at a time with the CPU's AES-NI and PCLMULQDQ ---- */
/*
 * These use xmm0/xmm1 directly. That is safe here: every vector register of the task has been
 * saved to buf before and is reloaded from it afterwards, IRQs are off, and the kernel itself
 * does not keep anything in vector registers.
 */
static void aes_lane(int op, const u8 *state, const u8 *key, u8 *out)
{
	asm volatile("movdqu (%0), %%xmm0\n\tmovdqu (%1), %%xmm1" : : "r"(state), "r"(key) : "memory");
	switch (op) {
	case OP_AESENC:     asm volatile("aesenc %xmm1, %xmm0"); break;
	case OP_AESENCLAST: asm volatile("aesenclast %xmm1, %xmm0"); break;
	case OP_AESDEC:     asm volatile("aesdec %xmm1, %xmm0"); break;
	default:            asm volatile("aesdeclast %xmm1, %xmm0"); break;
	}
	asm volatile("movdqu %%xmm0, (%0)" : : "r"(out) : "memory");
}

static void clmul_lane(const u8 *a, const u8 *b, u8 *out, u8 imm)
{
	asm volatile("movdqu (%0), %%xmm0\n\tmovdqu (%1), %%xmm1" : : "r"(a), "r"(b) : "memory");
	switch (imm & 0x11) {
	case 0x00: asm volatile("pclmulqdq $0x00, %xmm1, %xmm0"); break;
	case 0x01: asm volatile("pclmulqdq $0x01, %xmm1, %xmm0"); break;
	case 0x10: asm volatile("pclmulqdq $0x10, %xmm1, %xmm0"); break;
	default:   asm volatile("pclmulqdq $0x11, %xmm1, %xmm0"); break;
	}
	asm volatile("movdqu %%xmm0, (%0)" : : "r"(out) : "memory");
}

/* ---- AVX-IFMA ---- */
static void do_ifma(int op, const u64 *s1, const u64 *s2, u64 *d, int qwords)
{
	const u64 m52 = (1ULL << 52) - 1;
	int i;

	for (i = 0; i < qwords; i++) {
		unsigned __int128 p = (unsigned __int128)(s1[i] & m52) * (s2[i] & m52);

		d[i] += op == OP_MADD52LO ? (u64)p & m52 : (u64)(p >> 52) & m52;
	}
}

#define SAVE16(insn, reg) \
	asm volatile(insn " %%" reg "0, 0(%0)\n\t"    insn " %%" reg "1, 64(%0)\n\t" \
		     insn " %%" reg "2, 128(%0)\n\t"  insn " %%" reg "3, 192(%0)\n\t" \
		     insn " %%" reg "4, 256(%0)\n\t"  insn " %%" reg "5, 320(%0)\n\t" \
		     insn " %%" reg "6, 384(%0)\n\t"  insn " %%" reg "7, 448(%0)\n\t" \
		     insn " %%" reg "8, 512(%0)\n\t"  insn " %%" reg "9, 576(%0)\n\t" \
		     insn " %%" reg "10, 640(%0)\n\t" insn " %%" reg "11, 704(%0)\n\t" \
		     insn " %%" reg "12, 768(%0)\n\t" insn " %%" reg "13, 832(%0)\n\t" \
		     insn " %%" reg "14, 896(%0)\n\t" insn " %%" reg "15, 960(%0)" \
		     : : "r"(buf) : "memory")
#define LOAD16(insn, reg) \
	asm volatile(insn " 0(%0), %%" reg "0\n\t"    insn " 64(%0), %%" reg "1\n\t" \
		     insn " 128(%0), %%" reg "2\n\t"  insn " 192(%0), %%" reg "3\n\t" \
		     insn " 256(%0), %%" reg "4\n\t"  insn " 320(%0), %%" reg "5\n\t" \
		     insn " 384(%0), %%" reg "6\n\t"  insn " 448(%0), %%" reg "7\n\t" \
		     insn " 512(%0), %%" reg "8\n\t"  insn " 576(%0), %%" reg "9\n\t" \
		     insn " 640(%0), %%" reg "10\n\t" insn " 704(%0), %%" reg "11\n\t" \
		     insn " 768(%0), %%" reg "12\n\t" insn " 832(%0), %%" reg "13\n\t" \
		     insn " 896(%0), %%" reg "14\n\t" insn " 960(%0), %%" reg "15" \
		     : : "r"(buf) : "memory")

/*
 * With AVX-512 the whole zmm0-15 are saved and restored so that the upper bits of the
 * untouched registers survive; a VEX instruction zeroes them in its own destination.
 */
static void save_vregs(u8 *buf, bool z)
{
	if (z) SAVE16("vmovdqu64", "zmm"); else SAVE16("vmovdqu", "ymm");
}

static void load_vregs(const u8 *buf, bool z)
{
	if (z) LOAD16("vmovdqu64", "zmm"); else LOAD16("vmovdqu", "ymm");
}

static int ud_notify(struct notifier_block *nb, unsigned long val, void *data)
{
	struct die_args *args = data;
	struct pt_regs *regs = args->regs;
	struct gb_insn v;
	u8 buf[16 * SLOT] __aligned(64);
	u8 operand[32] __aligned(16), res[32] __aligned(16);
	const u8 *s1, *s2;
	bool z;
	int i, rc;

	if (val != DIE_TRAP || args->trapnr != X86_TRAP_UD || !user_mode(regs) || !user_64bit_mode(regs))
		return NOTIFY_DONE;
	pagefault_disable();
	rc = decode(regs, &v);
	if (!rc && v.mem) {
		for (i = 0; i < v.vl / 8; i++)
			if (get_user(((u64 *)operand)[i], (u64 __user *)(v.addr + 8 * i))) {
				rc = -1;
				break;
			}
	}
	pagefault_enable();
	if (!rc && (v.cls == C_VAES && !boot_cpu_has(X86_FEATURE_AES)))
		rc = -1;
	if (!rc && (v.cls == C_CLMUL && !boot_cpu_has(X86_FEATURE_PCLMULQDQ)))
		rc = -1;
	if (rc) {
		declined++;
		return NOTIFY_DONE;
	}
	z = boot_cpu_has(X86_FEATURE_AVX512F);
	save_vregs(buf, z);
	if (!v.mem)
		memcpy(operand, buf + v.src2 * SLOT, v.vl);
	s1 = buf + v.src1 * SLOT;
	s2 = operand;
	memcpy(res, buf + v.dst * SLOT, 32);

	switch (v.cls) {
	case C_VNNI:
		do_vnni(v.op, (const u32 *)s1, (const u32 *)s2, (u32 *)res, v.vl / 4);
		break;
	case C_GFNI:
		do_gfni(v.op, s1, s2, res, v.vl, v.imm);
		break;
	case C_SHA:
		do_sha(v.op, (const u32 *)s1, (const u32 *)s2, (u32 *)res, v.imm, (const u32 *)buf);
		break;
	case C_VAES:
		for (i = 0; i < v.vl; i += 16)
			aes_lane(v.op, s1 + i, s2 + i, res + i);
		break;
	case C_CLMUL:
		for (i = 0; i < v.vl; i += 16)
			clmul_lane(s1 + i, s2 + i, res + i, v.imm);
		break;
	case C_IFMA:
		do_ifma(v.op, (const u64 *)s1, (const u64 *)s2, (u64 *)res, v.vl / 8);
		break;
	}
	memcpy(buf + v.dst * SLOT, res, v.vl);
	if (v.vex)
		memset(buf + v.dst * SLOT + v.vl, 0, SLOT - v.vl);	/* VEX zeroes the upper bits */
	load_vregs(buf, z);
	regs->ip += v.len;
	emulated++;
	(*counter[v.cls])++;
	return NOTIFY_STOP;
}

static struct notifier_block ud_nb = { .notifier_call = ud_notify, .priority = INT_MAX };

static int __init gbrunch_avxvnni_init(void)
{
	if (!boot_cpu_has(X86_FEATURE_AVX2))
		return -ENODEV;
	pr_info("GBRUNCH: ISA emulation armed (%s register save); missing:%s%s%s%s%s%s\n",
		boot_cpu_has(X86_FEATURE_AVX512F) ? "zmm" : "ymm",
		boot_cpu_has(X86_FEATURE_AVX_VNNI) ? "" : " avx-vnni",
		boot_cpu_has(X86_FEATURE_GFNI) ? "" : " gfni",
		boot_cpu_has(X86_FEATURE_SHA_NI) ? "" : " sha",
		boot_cpu_has(X86_FEATURE_VAES) ? "" : " vaes",
		boot_cpu_has(X86_FEATURE_VPCLMULQDQ) ? "" : " vpclmulqdq",
		boot_cpu_has(X86_FEATURE_AVX_IFMA) ? "" : " avx-ifma");
	return register_die_notifier(&ud_nb);
}
module_init(gbrunch_avxvnni_init);

static void __exit gbrunch_avxvnni_exit(void)
{
	unregister_die_notifier(&ud_nb);
}
module_exit(gbrunch_avxvnni_exit);

MODULE_DESCRIPTION("GBRUNCH: emulation of AVX-VNNI, GFNI, SHA, VAES, VPCLMULQDQ and AVX-IFMA for CPUs without them");
MODULE_LICENSE("GPL");
