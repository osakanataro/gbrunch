// SPDX-License-Identifier: GPL-2.0
/*
 * User-space test for the GBRUNCH ISA emulation (gbrunch_avxvnni): AVX-VNNI, GFNI, SHA, VAES,
 * VPCLMULQDQ and AVX-IFMA. Build: gcc -O2 -static -maes -mpclmul -mavx2 isa_test.c
 *
 * Every test loads all 16 ymm registers with random data, runs one instruction, stores all 16
 * back and compares them with a C model of the whole register file, so the destination, the
 * untouched registers, the upper halves (kept by legacy SSE forms, zeroed by VEX.128) and the
 * memory forms (base, base+index, RIP-relative with and without an immediate) are all checked.
 *
 * Run it on a CPU that has the instructions (no module) to check the C models against the
 * hardware, and on one that lacks them with the module loaded to check the emulation. A test
 * whose instruction raises SIGILL is reported as SKIP; the run fails if any test fails, or if
 * EMULATION=1 is set and anything was skipped. The last test checks that ud2 still gets SIGILL.
 */
#include <immintrin.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef uint8_t reg_t[32];
static reg_t in[16] __attribute__((aligned(32))), out[16] __attribute__((aligned(32))), want[16];
static uint8_t mem[64] __attribute__((aligned(32)));
uint8_t gmem[64] __attribute__((aligned(32)));
static int fails, skips, passes;
static sigjmp_buf jb;
static volatile int sigill;
static uint32_t seed = 12345;
static uint32_t rnd(void) { seed = seed * 1103515245u + 12345u; return seed ^ (seed >> 13); }
static void fill(void *p, int n) { uint8_t *b = p; for (int i = 0; i < n; i++) b[i] = rnd() >> 7; }
static void on_ill(int s) { (void)s; sigill = 1; siglongjmp(jb, 1); }

#define LD(i) "vmovdqu " #i "*32(%0), %%ymm" #i "\n\t"
#define ST(i) "vmovdqu %%ymm" #i ", " #i "*32(%1)\n\t"
#define RUN(INSN) asm volatile( \
	LD(0) LD(1) LD(2) LD(3) LD(4) LD(5) LD(6) LD(7) LD(8) LD(9) LD(10) LD(11) LD(12) LD(13) LD(14) LD(15) \
	INSN "\n\t" \
	ST(0) ST(1) ST(2) ST(3) ST(4) ST(5) ST(6) ST(7) ST(8) ST(9) ST(10) ST(11) ST(12) ST(13) ST(14) ST(15) \
	: : "r"(in), "r"(out), "r"(mem), "r"((long)8) : "memory", \
	"xmm0", "xmm1", "xmm2", "xmm3", "xmm4", "xmm5", "xmm6", "xmm7", "xmm8", "xmm9", "xmm10", \
	"xmm11", "xmm12", "xmm13", "xmm14", "xmm15")

/* ---------- C models ---------- */
static uint8_t gf_mul(uint8_t a, uint8_t b)
{
	uint8_t r = 0;
	for (int i = 0; i < 8; i++) { if (b & 1) r ^= a; a = (a << 1) ^ ((a & 0x80) ? 0x1B : 0); b >>= 1; }
	return r;
}
static uint8_t gf_inv(uint8_t x)
{
	if (!x) return 0;
	for (int y = 1; y < 256; y++) if (gf_mul(x, y) == 1) return y;	/* brute force: independent of the kernel's */
	return 0;
}
static void m_gf(int op, const uint8_t *x, const uint8_t *m, uint8_t *d, int n, uint8_t imm)
{
	for (int i = 0; i < n; i++) {
		if (op == 0) { d[i] = gf_mul(x[i], m[i]); continue; }
		uint8_t v = op == 2 ? gf_inv(x[i]) : x[i], r = 0;
		const uint8_t *q = m + (i & ~7);
		for (int k = 0; k < 8; k++)
			r |= (uint8_t)((__builtin_popcount(q[7 - k] & v) & 1) ^ ((imm >> k) & 1)) << k;
		d[i] = r;
	}
}
static uint32_t rol(uint32_t x, int n) { return (x << n) | (x >> (32 - n)); }
static uint32_t ror(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
/* SHA models on dword arrays, [0] = bits 31:0. */
static void m_sha(int op, const uint32_t *s1, const uint32_t *s2, uint32_t *d, int imm, const uint32_t *x0)
{
	uint32_t r[4];
	switch (op) {
	case 0: /* sha1nexte */ r[3] = s2[3] + rol(s1[3], 30); r[2] = s2[2]; r[1] = s2[1]; r[0] = s2[0]; break;
	case 1: /* sha1msg1 */ r[3] = s1[3] ^ s1[1]; r[2] = s1[2] ^ s1[0]; r[1] = s1[1] ^ s2[3]; r[0] = s1[0] ^ s2[2]; break;
	case 2: { /* sha1msg2 */
		uint32_t a = rol(s1[3] ^ s2[2], 1), b = rol(s1[2] ^ s2[1], 1), c = rol(s1[1] ^ s2[0], 1), e = rol(s1[0] ^ a, 1);
		r[3] = a; r[2] = b; r[1] = c; r[0] = e; break; }
	case 3: { /* sha1rnds4 */
		static const uint32_t K[4] = { 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xCA62C1D6 };
		uint32_t A = s1[3], B = s1[2], C = s1[1], D = s1[0], E = 0, W[4] = { s2[3], s2[2], s2[1], s2[0] };
		for (int i = 0; i < 4; i++) {
			uint32_t f = (imm & 3) == 0 ? (B & C) | (~B & D) : (imm & 3) == 2 ? (B & C) | (B & D) | (C & D) : B ^ C ^ D;
			uint32_t t = rol(A, 5) + f + W[i] + E + K[imm & 3];
			E = D; D = C; C = rol(B, 30); B = A; A = t;
		}
		r[3] = A; r[2] = B; r[1] = C; r[0] = D; break; }
	case 4: { /* sha256rnds2 */
		uint32_t A = s2[3], B = s2[2], C = s1[3], D = s1[2], E = s2[1], F = s2[0], G = s1[1], H = s1[0];
		for (int i = 0; i < 2; i++) {
			uint32_t t1 = H + (ror(E, 6) ^ ror(E, 11) ^ ror(E, 25)) + ((E & F) ^ (~E & G)) + x0[i];
			uint32_t t2 = (ror(A, 2) ^ ror(A, 13) ^ ror(A, 22)) + ((A & B) ^ (A & C) ^ (B & C));
			H = G; G = F; F = E; E = D + t1; D = C; C = B; B = A; A = t1 + t2;
		}
		r[3] = A; r[2] = B; r[1] = E; r[0] = F; break; }
	case 5: { /* sha256msg1 */
#define S0(x) (ror(x, 7) ^ ror(x, 18) ^ ((x) >> 3))
		r[3] = s1[3] + S0(s2[0]); r[2] = s1[2] + S0(s1[3]); r[1] = s1[1] + S0(s1[2]); r[0] = s1[0] + S0(s1[1]); break; }
	default: { /* sha256msg2 */
#define S1(x) (ror(x, 17) ^ ror(x, 19) ^ ((x) >> 10))
		uint32_t w16 = s1[0] + S1(s2[2]), w17 = s1[1] + S1(s2[3]), w18 = s1[2] + S1(w16), w19 = s1[3] + S1(w17);
		r[3] = w19; r[2] = w18; r[1] = w17; r[0] = w16; break; }
	}
	memcpy(d, r, 16);
}
static void m_aes(int op, const uint8_t *s, const uint8_t *k, uint8_t *d, int n)
{
	for (int i = 0; i < n; i += 16) {
		__m128i a = _mm_loadu_si128((const __m128i *)(s + i)), b = _mm_loadu_si128((const __m128i *)(k + i));
		a = op == 0 ? _mm_aesenc_si128(a, b) : op == 1 ? _mm_aesenclast_si128(a, b) :
		    op == 2 ? _mm_aesdec_si128(a, b) : _mm_aesdeclast_si128(a, b);
		_mm_storeu_si128((__m128i *)(d + i), a);
	}
}
static void m_clmul(const uint8_t *s1, const uint8_t *s2, uint8_t *d, int n, int imm)
{
	for (int i = 0; i < n; i += 16) {
		uint64_t a = ((const uint64_t *)(s1 + i))[imm & 1], b = ((const uint64_t *)(s2 + i))[(imm >> 4) & 1];
		uint64_t lo = 0, hi = 0;
		for (int k = 0; k < 64; k++) if (b >> k & 1) { lo ^= a << k; if (k) hi ^= a >> (64 - k); }
		((uint64_t *)(d + i))[0] = lo; ((uint64_t *)(d + i))[1] = hi;
	}
}
static void m_ifma(int hi, const uint8_t *s1, const uint8_t *s2, uint8_t *d, int n)
{
	const uint64_t m = (1ULL << 52) - 1;
	for (int i = 0; i < n; i += 8) {
		unsigned __int128 p = (unsigned __int128)(*(const uint64_t *)(s1 + i) & m) * (*(const uint64_t *)(s2 + i) & m);
		*(uint64_t *)(d + i) += hi ? (uint64_t)(p >> 52) & m : (uint64_t)p & m;
	}
}
static void m_vnni(int op, const uint8_t *s1, const uint8_t *s2, uint8_t *d, int n)
{
	for (int i = 0; i < n; i += 4) {
		int64_t sum = 0;
		if (op < 2) for (int k = 0; k < 4; k++) sum += (int64_t)s1[i + k] * (int8_t)s2[i + k];
		else for (int k = 0; k < 4; k += 2) sum += (int64_t)*(const int16_t *)(s1 + i + k) * *(const int16_t *)(s2 + i + k);
		int64_t r = (int64_t)*(int32_t *)(d + i) + sum;
		if (op & 1) r = r > INT32_MAX ? INT32_MAX : r < INT32_MIN ? INT32_MIN : r;
		*(int32_t *)(d + i) = (int32_t)r;
	}
}

/* ---------- harness ---------- */
enum { K_GF, K_SHA, K_AES, K_CLMUL, K_IFMA, K_VNNI };
struct t { const char *name; int kind, op, dst, src1, src2, vl, vex, imm; int memsrc; /* 0 reg, 1 mem+8, 2 gmem, 3 mem+16 */ };

static void model(const struct t *t)
{
	uint8_t s2[32], r[32];
	memcpy(want, in, sizeof(want));
	/* memory forms: 1 = mem+8 (8(%2), (%2,%3)), 3 = mem+16 (legacy SSE needs 16-byte alignment), 2 = gmem */
	memcpy(s2, t->memsrc == 1 ? mem + 8 : t->memsrc == 3 ? mem + 16 : t->memsrc == 2 ? gmem : in[t->src2], 32);
	memcpy(r, in[t->dst], 32);
	switch (t->kind) {
	case K_GF: m_gf(t->op, in[t->src1], s2, r, t->vl, t->imm); break;
	case K_SHA: m_sha(t->op, (uint32_t *)in[t->src1], (uint32_t *)s2, (uint32_t *)r, t->imm, (uint32_t *)in[0]); break;
	case K_AES: m_aes(t->op, in[t->src1], s2, r, t->vl); break;
	case K_CLMUL: m_clmul(in[t->src1], s2, r, t->vl, t->imm); break;
	case K_IFMA: m_ifma(t->op, in[t->src1], s2, r, t->vl); break;
	case K_VNNI: m_vnni(t->op, in[t->src1], s2, r, t->vl); break;
	}
	memcpy(want[t->dst], r, t->vl);
	if (t->vex) memset(want[t->dst] + t->vl, 0, 32 - t->vl);
}

typedef void (*fn_t)(void);
static void report(const struct t *t, int skipped)
{
	if (skipped) { skips++; printf("SKIP %s (SIGILL)\n", t->name); return; }
	if (!memcmp(out, want, sizeof(out))) { passes++; return; }
	fails++;
	printf("FAIL %s\n", t->name);
	for (int r = 0; r < 16; r++) if (memcmp(out[r], want[r], 32)) {
		printf("  ymm%-2d got  ", r); for (int i = 31; i >= 0; i--) printf("%02x", out[r][i]);
		printf("\n        want "); for (int i = 31; i >= 0; i--) printf("%02x", want[r][i]); printf("\n");
	}
}

#define T(NAME, KIND, OP, D, S1, S2, VL, VEX, IMM, MEM, INSN) \
	static void f_##NAME(void) { RUN(INSN); } \
	static const struct t t_##NAME = { #NAME, KIND, OP, D, S1, S2, VL, VEX, IMM, MEM };
/*      name            kind     op dst s1 s2 vl vex imm mem  instruction (mem form: 8(%2) = mem+8; (%2,%3) = mem+8) */
T(gfaff_y_reg,      K_GF,   1, 12, 9, 3, 32, 1, 0x63, 0, "vgf2p8affineqb $0x63, %%ymm3, %%ymm9, %%ymm12")
T(gfaff_x_mem,      K_GF,   1, 14, 1, 0, 16, 1, 0x00, 1, "vgf2p8affineqb $0x00, 8(%2), %%xmm1, %%xmm14")
T(gfaff_y_rip,      K_GF,   1, 0, 15, 0, 32, 1, 0x1f, 2, "vgf2p8affineqb $0x1f, gmem(%%rip), %%ymm15, %%ymm0")
T(gfinv_y_rip,      K_GF,   2, 5, 4, 0, 32, 1, 0xa5, 2, "vgf2p8affineinvqb $0xa5, gmem(%%rip), %%ymm4, %%ymm5")
T(gfinv_x_idx,      K_GF,   2, 8, 8, 0, 16, 1, 0x00, 1, "vgf2p8affineinvqb $0x00, (%2,%3), %%xmm8, %%xmm8")
T(gfmul_y_reg,      K_GF,   0, 7, 2, 11, 32, 1, 0, 0, "vgf2p8mulb %%ymm11, %%ymm2, %%ymm7")
T(gfmul_x_rip,      K_GF,   0, 13, 6, 0, 16, 1, 0, 2, "vgf2p8mulb gmem(%%rip), %%xmm6, %%xmm13")
T(gfaff_sse_rex,    K_GF,   1, 3, 3, 10, 16, 0, 0x37, 0, "gf2p8affineqb $0x37, %%xmm10, %%xmm3")
T(gfinv_sse_rip,    K_GF,   2, 12, 12, 0, 16, 0, 0x63, 2, "gf2p8affineinvqb $0x63, gmem(%%rip), %%xmm12")
T(gfmul_sse_mem,    K_GF,   0, 9, 9, 0, 16, 0, 0, 3, "gf2p8mulb 16(%2), %%xmm9")
T(sha1nexte,        K_SHA,  0, 12, 12, 3, 16, 0, 0, 0, "sha1nexte %%xmm3, %%xmm12")
T(sha1msg1_mem,     K_SHA,  1, 5, 5, 0, 16, 0, 0, 3, "sha1msg1 16(%2), %%xmm5")
T(sha1msg2,         K_SHA,  2, 1, 1, 8, 16, 0, 0, 0, "sha1msg2 %%xmm8, %%xmm1")
T(sha1rnds4_0,      K_SHA,  3, 2, 2, 9, 16, 0, 0, 0, "sha1rnds4 $0, %%xmm9, %%xmm2")
T(sha1rnds4_1,      K_SHA,  3, 10, 10, 4, 16, 0, 1, 0, "sha1rnds4 $1, %%xmm4, %%xmm10")
T(sha1rnds4_2_rip,  K_SHA,  3, 7, 7, 0, 16, 0, 2, 2, "sha1rnds4 $2, gmem(%%rip), %%xmm7")
T(sha1rnds4_3,      K_SHA,  3, 15, 15, 14, 16, 0, 3, 0, "sha1rnds4 $3, %%xmm14, %%xmm15")
T(sha256rnds2,      K_SHA,  4, 11, 11, 4, 16, 0, 0, 0, "sha256rnds2 %%xmm0, %%xmm4, %%xmm11")
T(sha256rnds2_mem,  K_SHA,  4, 3, 3, 0, 16, 0, 0, 3, "sha256rnds2 %%xmm0, (%2,%3,2), %%xmm3")
T(sha256msg1,       K_SHA,  5, 6, 6, 13, 16, 0, 0, 0, "sha256msg1 %%xmm13, %%xmm6")
T(sha256msg2_mem,   K_SHA,  6, 15, 15, 0, 16, 0, 0, 3, "sha256msg2 16(%2), %%xmm15")
T(vaesenc_y,        K_AES,  0, 12, 9, 3, 32, 1, 0, 0, "vaesenc %%ymm3, %%ymm9, %%ymm12")
T(vaesenclast_y_m,  K_AES,  1, 2, 1, 0, 32, 1, 0, 1, "vaesenclast 8(%2), %%ymm1, %%ymm2")
T(vaesdec_y_rip,    K_AES,  2, 5, 5, 0, 32, 1, 0, 2, "vaesdec gmem(%%rip), %%ymm5, %%ymm5")
T(vaesdeclast_y,    K_AES,  3, 0, 8, 15, 32, 1, 0, 0, "vaesdeclast %%ymm15, %%ymm8, %%ymm0")
T(vpclmul_y_00,     K_CLMUL,0, 3, 2, 1, 32, 1, 0x00, 0, "vpclmulqdq $0x00, %%ymm1, %%ymm2, %%ymm3")
T(vpclmul_y_01_m,   K_CLMUL,0, 4, 5, 0, 32, 1, 0x01, 1, "vpclmulqdq $0x01, (%2,%3), %%ymm5, %%ymm4")
T(vpclmul_y_10_rip, K_CLMUL,0, 14, 13, 0, 32, 1, 0x10, 2, "vpclmulqdq $0x10, gmem(%%rip), %%ymm13, %%ymm14")
T(vpclmul_y_11,     K_CLMUL,0, 11, 10, 9, 32, 1, 0x11, 0, "vpclmulqdq $0x11, %%ymm9, %%ymm10, %%ymm11")
T(madd52lo_y,       K_IFMA, 0, 3, 2, 1, 32, 1, 0, 0, "%{vex%} vpmadd52luq %%ymm1, %%ymm2, %%ymm3")
T(madd52hi_x_m,     K_IFMA, 1, 11, 10, 0, 16, 1, 0, 1, "%{vex%} vpmadd52huq 8(%2), %%xmm10, %%xmm11")
T(madd52hi_y_rip,   K_IFMA, 1, 6, 7, 0, 32, 1, 0, 2, "%{vex%} vpmadd52huq gmem(%%rip), %%ymm7, %%ymm6")
T(vpdpbusd_y,       K_VNNI, 0, 12, 9, 3, 32, 1, 0, 0, "%{vex%} vpdpbusd %%ymm3, %%ymm9, %%ymm12")
T(vpdpwssds_x_rip,  K_VNNI, 3, 4, 1, 0, 16, 1, 0, 2, "%{vex%} vpdpwssds gmem(%%rip), %%xmm1, %%xmm4")

static const struct { fn_t f; const struct t *t; } tests[] = {
#define E(N) { f_##N, &t_##N },
	E(gfaff_y_reg) E(gfaff_x_mem) E(gfaff_y_rip) E(gfinv_y_rip) E(gfinv_x_idx) E(gfmul_y_reg) E(gfmul_x_rip)
	E(gfaff_sse_rex) E(gfinv_sse_rip) E(gfmul_sse_mem)
	E(sha1nexte) E(sha1msg1_mem) E(sha1msg2) E(sha1rnds4_0) E(sha1rnds4_1) E(sha1rnds4_2_rip) E(sha1rnds4_3)
	E(sha256rnds2) E(sha256rnds2_mem) E(sha256msg1) E(sha256msg2_mem)
	E(vaesenc_y) E(vaesenclast_y_m) E(vaesdec_y_rip) E(vaesdeclast_y)
	E(vpclmul_y_00) E(vpclmul_y_01_m) E(vpclmul_y_10_rip) E(vpclmul_y_11)
	E(madd52lo_y) E(madd52hi_x_m) E(madd52hi_y_rip) E(vpdpbusd_y) E(vpdpwssds_x_rip)
};

int main(void)
{
	const int rounds = 40, ntests = sizeof(tests) / sizeof(tests[0]);
	int emulation = getenv("EMULATION") && atoi(getenv("EMULATION"));
	struct sigaction sa = { .sa_handler = on_ill, .sa_flags = SA_NODEFER };

	setvbuf(stdout, NULL, _IONBF, 0);
	sigaction(SIGILL, &sa, NULL);
	for (int n = 0; n < ntests; n++) {
		int skipped = 0, f0 = fails;
		for (int r = 0; r < rounds && !skipped && fails == f0; r++) {
			fill(in, sizeof(in)); fill(mem, sizeof(mem)); fill(gmem, sizeof(gmem));
			model(tests[n].t);
			sigill = 0;
			if (sigsetjmp(jb, 1) == 0)
				tests[n].f();
			if (sigill) { skipped = 1; break; }
			if (memcmp(out, want, sizeof(out))) { report(tests[n].t, 0); break; }
		}
		if (skipped) report(tests[n].t, 1);
		else if (fails == f0) { passes++; printf("ok   %s\n", tests[n].t->name); }
	}
	/* cost per emulated (or native) instruction */
	{
		struct timespec a, b; int iters = 20000;
		sigill = 0;
		if (sigsetjmp(jb, 1) == 0) {
			clock_gettime(CLOCK_MONOTONIC, &a);
			for (int i = 0; i < iters; i++)
				asm volatile("vgf2p8affineqb $0, %%ymm1, %%ymm2, %%ymm3" ::: "xmm1", "xmm2", "xmm3");
			clock_gettime(CLOCK_MONOTONIC, &b);
			printf("time vgf2p8affineqb: %.0f ns per instruction\n",
			       ((b.tv_sec - a.tv_sec) * 1e9 + (b.tv_nsec - a.tv_nsec)) / iters);
		}
	}
	/* an unrelated #UD must still be SIGILL */
	sigill = 0;
	if (sigsetjmp(jb, 1) == 0)
		asm volatile("ud2");
	if (!sigill) { fails++; printf("FAIL ud2 did not raise SIGILL\n"); } else printf("ok   ud2 still raises SIGILL\n");

	printf("isa_test: %d passed, %d failed, %d skipped\n", passes, fails, skips);
	if (fails || (emulation && skips)) { printf("isa_test FAILED\n"); return 1; }
	printf("isa_test PASSED\n");
	return 0;
}
