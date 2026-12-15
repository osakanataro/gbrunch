// gbrunch-lte: data-only LTE for Android on an MBIM modem (Surface Pro LTE Advanced, 045e:094a).
//
//   gbrunch-lte CONFIG          CONFIG: text file with apn=, user=, password=, auth=none|pap|chap|mschapv2
//
// Android has no radio HAL for this modem, so the connection is offered to Android as wired Ethernet:
//
//   modem (MBIM, /dev/radio/cdc-wdmN)  <- this program: SIM, radio, registration, data session
//   wwanN  -- moved into a private network namespace, given the session's IPv4 address and route
//   gbwan0 -- 10.250.0.1/30 in that namespace; NAT (MASQUERADE) from it to wwanN; a small DHCP server
//   eth9   -- the other end of the veth pair, in Android's namespace: EthernetService finds it, gets
//             10.250.0.2 over DHCP, and validates it like any wired network.
//
// The NAT hides the carrier address, so a new session (new address) needs no change on the Android side.
// When the session drops, eth9 goes down (Android sees the network disconnect) until it is back.
// Messages go to the kernel log (prefix "gbrunch-lte:"). Only IPv4.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <net/if.h>
#include <netinet/in.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

// Overridable for a test on a Linux desktop (GBRUNCH_LTE_IP, GBRUNCH_LTE_IPTABLES).
static const char *IP_BIN = "/system/bin/ip", *IPTABLES_BIN = "/system/bin/iptables";
#define HOST_IF "eth9"    // Android's side (EthernetService matches eth\d+)
#define NS_IF "gbwan0"    // the namespace side
#define NS_ADDR "10.250.0.1"
#define CLIENT_ADDR "10.250.0.2"

static void logm(const char *fmt, ...) {
	char msg[400], line[440];
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(msg, sizeof(msg), fmt, ap);
	va_end(ap);
	int m = snprintf(line, sizeof(line), "<6>gbrunch-lte: %s\n", msg);
	if (m >= (int)sizeof(line)) m = sizeof(line) - 1;
	int k = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
	if (k >= 0) {
		if (write(k, line, m) < 0) {}
		close(k);
	} else if (write(2, line + 3, m - 3) < 0) {}
}

static long now_ms(void) {
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec * 1000L + t.tv_nsec / 1000000;
}

static void sleep_s(int s) {
	struct timespec t = {s, 0};
	while (nanosleep(&t, &t) < 0 && errno == EINTR) {}
}

/* ---------------------------------------------------------------- config */

static char cfg_apn[128], cfg_user[128], cfg_pass[128];
static uint32_t cfg_auth;  // MBIM_AUTH_PROTOCOL: 0 none, 1 PAP, 2 CHAP, 3 MSCHAPv2

static int read_config(const char *path) {
	FILE *f = fopen(path, "r");
	if (!f) return -1;
	char line[300];
	cfg_apn[0] = cfg_user[0] = cfg_pass[0] = 0;
	cfg_auth = 0;
	int have_apn = 0;
	while (fgets(line, sizeof(line), f)) {
		char *s = line;
		if ((unsigned char)s[0] == 0xef && (unsigned char)s[1] == 0xbb && (unsigned char)s[2] == 0xbf) s += 3;  // BOM
		s[strcspn(s, "\r\n")] = 0;
		while (*s == ' ' || *s == '\t') s++;
		if (*s == '#' || !*s) continue;
		char *eq = strchr(s, '=');
		if (!eq) continue;
		*eq = 0;
		char *k = s, *v = eq + 1;
		for (char *e = k + strlen(k); e > k && (e[-1] == ' ' || e[-1] == '\t');) *--e = 0;
		while (*v == ' ' || *v == '\t') v++;
		for (char *e = v + strlen(v); e > v && (e[-1] == ' ' || e[-1] == '\t');) *--e = 0;
		if (!strcmp(k, "apn")) { snprintf(cfg_apn, sizeof(cfg_apn), "%s", v); have_apn = 1; }
		else if (!strcmp(k, "user")) snprintf(cfg_user, sizeof(cfg_user), "%s", v);
		else if (!strcmp(k, "password")) snprintf(cfg_pass, sizeof(cfg_pass), "%s", v);
		else if (!strcmp(k, "auth")) {
			if (!strcasecmp(v, "pap")) cfg_auth = 1;
			else if (!strcasecmp(v, "chap")) cfg_auth = 2;
			else if (!strcasecmp(v, "mschapv2")) cfg_auth = 3;
			else cfg_auth = 0;
		}
	}
	fclose(f);
	return have_apn ? 0 : -2;
}

/* ---------------------------------------------------------------- modem discovery */

static char wdm_path[64], wwan_if[IFNAMSIZ];

// The cdc-wdm node of a cdc_mbim interface and its network interface (both children of the same USB interface).
static int find_modem(void) {
	DIR *d = opendir("/sys/class/usbmisc");
	if (!d) return -1;
	struct dirent *e;
	int found = -1;
	while (found && (e = readdir(d))) {
		if (strncmp(e->d_name, "cdc-wdm", 7)) continue;
		char p[256], drv[256];
		snprintf(p, sizeof(p), "/sys/class/usbmisc/%s/device/driver", e->d_name);
		ssize_t n = readlink(p, drv, sizeof(drv) - 1);
		if (n <= 0) continue;
		drv[n] = 0;
		if (!strstr(drv, "cdc_mbim")) continue;
		snprintf(p, sizeof(p), "/sys/class/usbmisc/%s/device/net", e->d_name);
		DIR *nd = opendir(p);
		if (!nd) continue;
		struct dirent *ne;
		wwan_if[0] = 0;
		while ((ne = readdir(nd)))
			if (ne->d_name[0] != '.') snprintf(wwan_if, sizeof(wwan_if), "%s", ne->d_name);
		closedir(nd);
		if (!wwan_if[0]) continue;
		const char *dirs[] = {"/dev/radio/", "/dev/"};  // Ruby's ueventd.rc puts cdc_mbim nodes in /dev/radio
		for (int i = 0; i < 2 && found; i++) {
			snprintf(wdm_path, sizeof(wdm_path), "%s%s", dirs[i], e->d_name);
			if (!access(wdm_path, F_OK)) found = 0;
		}
	}
	closedir(d);
	return found;
}

// Writing a different rx_max and then the old one makes cdc_ncm send SET_NTB_INPUT_SIZE, which this modem
// needs before it accepts MBIM OPEN (patch 0032 does the same at bind; this is the fallback without it).
static void kick_ntb_size(void) {
	char p[128], v[32];
	snprintf(p, sizeof(p), "/sys/class/net/%s/cdc_ncm/rx_max", wwan_if);
	int f = open(p, O_RDWR);
	if (f < 0) return;
	ssize_t n = read(f, v, sizeof(v) - 1);
	close(f);
	if (n <= 0) return;
	v[n] = 0;
	long cur = atol(v);
	if (cur < 8192) return;
	char a[32], b[32];
	int la = snprintf(a, sizeof(a), "%ld", cur - 4096), lb = snprintf(b, sizeof(b), "%ld", cur);
	if ((f = open(p, O_WRONLY)) >= 0) { if (write(f, a, la) < 0) {} close(f); }
	if ((f = open(p, O_WRONLY)) >= 0) { if (write(f, b, lb) < 0) {} close(f); }
	logm("sent NTB input size (rx_max %ld) to the modem", cur);
}

/* ---------------------------------------------------------------- MBIM */

static const uint8_t UUID_BASIC_CONNECT[16] = {0xa2, 0x89, 0xcc, 0x33, 0xbc, 0xbb, 0x8b, 0x4f,
                                               0xb6, 0xb0, 0x13, 0x3e, 0xc2, 0xaa, 0xe6, 0xdf};
static const uint8_t UUID_CONTEXT_INTERNET[16] = {0x7e, 0x5e, 0x2a, 0x7e, 0x4e, 0x6f, 0x72, 0x72,
                                                  0x73, 0x6b, 0x65, 0x6e, 0x7e, 0x5e, 0x2a, 0x7e};
enum { CID_SUBSCRIBER_READY = 2, CID_RADIO_STATE = 3, CID_REGISTER_STATE = 9, CID_PACKET_SERVICE = 10,
       CID_CONNECT = 12, CID_IP_CONFIGURATION = 15 };
#define MBIM_MAX 4096

static int mfd = -1;
static uint32_t tid = 1;
static uint8_t rbuf[MBIM_MAX];

static void put32(uint8_t *p, uint32_t v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }
static uint32_t get32(const uint8_t *p) { return p[0] | p[1] << 8 | p[2] << 16 | (uint32_t)p[3] << 24; }

// Wait for the message of type `type` and transaction `t`; indications and stale replies are skipped.
// Returns its length, or -1.
static int mbim_wait(uint32_t type, uint32_t t, int timeout_ms) {
	long end = now_ms() + timeout_ms;
	for (;;) {
		long left = end - now_ms();
		if (left <= 0) return -1;
		struct pollfd p = {mfd, POLLIN, 0};
		int r = poll(&p, 1, (int)left);
		if (r < 0 && errno == EINTR) continue;
		if (r <= 0) return -1;
		ssize_t n = read(mfd, rbuf, sizeof(rbuf));
		if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
		if (n < 12) return -1;
		uint32_t ty = get32(rbuf), tr = get32(rbuf + 8);
		if (ty == 0x80000004 && tr == t) {  // FUNCTION_ERROR
			logm("MBIM function error %u", n >= 16 ? get32(rbuf + 12) : 0);
			return -1;
		}
		if (ty == type && tr == t) return (int)n;
	}
}

static int mbim_send(const uint8_t *b, size_t n) { return write(mfd, b, n) == (ssize_t)n ? 0 : -1; }

static int mbim_open(void) {
	uint8_t m[16];
	uint32_t t = tid++;
	put32(m, 1); put32(m + 4, 16); put32(m + 8, t); put32(m + 12, MBIM_MAX);
	if (mbim_send(m, 16) < 0) return -1;
	int n = mbim_wait(0x80000001, t, 10000);
	if (n < 16) return -1;
	uint32_t st = get32(rbuf + 12);
	if (st) logm("MBIM OPEN status %u", st);
	return st ? -1 : 0;
}

static void mbim_close(void) {
	uint8_t m[12];
	uint32_t t = tid++;
	put32(m, 2); put32(m + 4, 12); put32(m + 8, t);
	if (mbim_send(m, 12) == 0) mbim_wait(0x80000002, t, 5000);
}

// Basic Connect command; on success the reply's information buffer is at *info (in rbuf), length *ilen.
static int mbim_cmd(uint32_t cid, uint32_t set, const uint8_t *in, uint32_t inlen, const uint8_t **info,
                    uint32_t *ilen, int timeout_ms) {
	uint8_t m[MBIM_MAX];
	if (48 + inlen > sizeof(m)) return -1;
	uint32_t t = tid++;
	put32(m, 3); put32(m + 4, 48 + inlen); put32(m + 8, t);
	put32(m + 12, 1); put32(m + 16, 0);  // one fragment
	memcpy(m + 20, UUID_BASIC_CONNECT, 16);
	put32(m + 36, cid); put32(m + 40, set); put32(m + 44, inlen);
	if (inlen) memcpy(m + 48, in, inlen);
	if (mbim_send(m, 48 + inlen) < 0) return -1;
	int n = mbim_wait(0x80000003, t, timeout_ms);
	if (n < 48) return -1;
	uint32_t st = get32(rbuf + 40), len = get32(rbuf + 44);
	if (st) return (int)st;
	if (48 + len > (uint32_t)n) return -1;
	if (info) *info = rbuf + 48;
	if (ilen) *ilen = len;
	return 0;
}

static uint32_t q32(uint32_t cid, uint32_t off, int *err) {
	const uint8_t *i; uint32_t l;
	int r = mbim_cmd(cid, 0, NULL, 0, &i, &l, 15000);
	if (r || l < off + 4) { *err = r ? r : -1; return 0; }
	*err = 0;
	return get32(i + off);
}

// UTF-16LE string at the end of `b` (offset/size pair at `pair`), padded to 4 bytes.
static uint32_t add_str(uint8_t *b, uint32_t used, uint32_t pair, const char *s) {
	uint32_t len = strlen(s) * 2;
	put32(b + pair, len ? used : 0); put32(b + pair + 4, len);
	for (size_t i = 0; s[i]; i++) { b[used + 2 * i] = (uint8_t)s[i]; b[used + 2 * i + 1] = 0; }
	return used + ((len + 3) & ~3u);
}

static int mbim_connect(int activate) {
	uint8_t b[700];
	memset(b, 0, sizeof(b));
	put32(b, 0);              // session 0: the interface itself
	put32(b + 4, activate);   // 1 activate, 0 deactivate
	uint32_t used = 60;
	if (activate) {
		used = add_str(b, used, 8, cfg_apn);
		used = add_str(b, used, 16, cfg_user);
		used = add_str(b, used, 24, cfg_pass);
	}
	put32(b + 32, 0);          // no compression
	put32(b + 36, activate ? cfg_auth : 0);
	put32(b + 40, 1);          // IPv4
	memcpy(b + 44, UUID_CONTEXT_INTERNET, 16);
	const uint8_t *i; uint32_t l;
	int r = mbim_cmd(CID_CONNECT, 1, b, used, &i, &l, 60000);
	if (r) return r;
	return (l >= 8 && get32(i + 4) == (activate ? 1u : 3u)) ? 0 : -1;
}

// Activation state of session 0 (1 activated, 3 deactivated, ...); -1 on error.
static int mbim_connected(void) {
	uint8_t b[36];
	memset(b, 0, sizeof(b));
	const uint8_t *i; uint32_t l;
	if (mbim_cmd(CID_CONNECT, 0, b, sizeof(b), &i, &l, 15000) || l < 8) return -1;
	return (int)get32(i + 4);
}

struct ipcfg { char addr[16], gw[16], dns[2][16]; int prefix, ndns, mtu; };

static int mbim_ipcfg(struct ipcfg *c) {
	uint8_t b[60];
	memset(b, 0, sizeof(b));
	const uint8_t *i; uint32_t l;
	memset(c, 0, sizeof(*c));
	if (mbim_cmd(CID_IP_CONFIGURATION, 0, b, sizeof(b), &i, &l, 15000) || l < 60) return -1;
	uint32_t avail = get32(i + 4);
	if (!(avail & 1) || !get32(i + 12)) return -1;
	uint32_t ao = get32(i + 16);
	if (ao + 8 > l) return -1;
	c->prefix = (int)get32(i + ao);
	inet_ntop(AF_INET, i + ao + 4, c->addr, sizeof(c->addr));
	uint32_t go = get32(i + 28);
	if ((avail & 2) && go && go + 4 <= l) inet_ntop(AF_INET, i + go, c->gw, sizeof(c->gw));
	uint32_t dc = get32(i + 36), dof = get32(i + 40);
	for (uint32_t k = 0; (avail & 4) && k < dc && k < 2 && dof + 4 * k + 4 <= l; k++)
		inet_ntop(AF_INET, i + dof + 4 * k, c->dns[c->ndns++], 16);
	c->mtu = (avail & 8) ? (int)get32(i + 52) : 0;
	if (c->mtu < 576 || c->mtu > 1500) c->mtu = 1500;
	return 0;
}

/* ---------------------------------------------------------------- commands and the namespace */

static pid_t holder = -1;
static int ns_fd = -1;

// Run argv (NULL-terminated); in the private namespace when in_ns. Returns the exit status.
static int run(int in_ns, const char *const argv[]) {
	pid_t p = fork();
	if (p < 0) return -1;
	if (!p) {
		if (in_ns && setns(ns_fd, CLONE_NEWNET) < 0) _exit(126);
		int nul = open("/dev/null", O_RDWR);
		if (nul >= 0) { dup2(nul, 0); dup2(nul, 1); }
		execv(argv[0], (char *const *)argv);
		_exit(127);
	}
	int st;
	while (waitpid(p, &st, 0) < 0 && errno == EINTR) {}
	int rc = WIFEXITED(st) ? WEXITSTATUS(st) : -1;
	if (rc) {
		char b[300]; size_t o = 0;
		for (int k = 0; argv[k] && o < sizeof(b) - 1; k++) o += snprintf(b + o, sizeof(b) - o, "%s ", argv[k]);
		logm("command failed (%d): %s", rc, b);
	}
	return rc;
}
#define RUN(ns, ...) run(ns, (const char *const[]){__VA_ARGS__, NULL})

static void write_ns_file(const char *path, const char *v) {
	pid_t p = fork();
	if (!p) {
		if (setns(ns_fd, CLONE_NEWNET) < 0) _exit(1);
		int f = open(path, O_WRONLY);  // /proc/sys/net is the opener's namespace
		_exit(f >= 0 && write(f, v, strlen(v)) > 0 ? 0 : 1);
	}
	int st;
	if (p > 0) while (waitpid(p, &st, 0) < 0 && errno == EINTR) {}
}

/* ---------------------------------------------------------------- DHCP server (runs in the namespace) */

struct dhcp_opts { char dns[2][16]; int ndns, mtu; };

static void dhcp_serve(const struct dhcp_opts *o) {
	int s = socket(AF_INET, SOCK_DGRAM, 0), one = 1;
	setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
	setsockopt(s, SOL_SOCKET, SO_BROADCAST, &one, sizeof(one));
	if (setsockopt(s, SOL_SOCKET, SO_BINDTODEVICE, NS_IF, strlen(NS_IF) + 1) < 0) logm("DHCP: bind to device: %s", strerror(errno));
	struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(67)};
	if (bind(s, (struct sockaddr *)&a, sizeof(a)) < 0) { logm("DHCP: bind: %s", strerror(errno)); _exit(1); }
	struct in_addr srv, cli, mask;
	inet_pton(AF_INET, NS_ADDR, &srv); inet_pton(AF_INET, CLIENT_ADDR, &cli); inet_pton(AF_INET, "255.255.255.252", &mask);
	uint8_t q[1500], r[600];
	for (;;) {
		ssize_t n = recv(s, q, sizeof(q), 0);
		if (n < 240 || q[0] != 1 || get32(q + 236) != 0x63538263) continue;  // BOOTREQUEST, magic 99.130.83.99
		int type = 0; struct in_addr req = {0}; int have_req = 0;
		for (ssize_t k = 240; k < n && q[k] != 255;) {
			if (q[k] == 0) { k++; continue; }
			if (k + 1 >= n || k + 2 + q[k + 1] > n) break;
			if (q[k] == 53 && q[k + 1] >= 1) type = q[k + 2];
			if (q[k] == 50 && q[k + 1] == 4) { memcpy(&req, q + k + 2, 4); have_req = 1; }
			k += 2 + q[k + 1];
		}
		struct in_addr ci; memcpy(&ci, q + 12, 4);
		if (!have_req && ci.s_addr) { req = ci; have_req = 1; }
		int reply;
		if (type == 1) reply = 2;                                                  // DISCOVER -> OFFER
		else if (type == 3) reply = (have_req && req.s_addr != cli.s_addr) ? 6 : 5;  // REQUEST -> ACK / NAK
		else if (type == 8) reply = 5;                                             // INFORM -> ACK
		else continue;
		memset(r, 0, sizeof(r));
		r[0] = 2; r[1] = 1; r[2] = 6;
		memcpy(r + 4, q + 4, 4);    // xid
		memcpy(r + 10, q + 10, 2);  // flags
		if (type == 8) memcpy(r + 12, q + 12, 4);
		else if (reply != 6) memcpy(r + 16, &cli, 4);
		memcpy(r + 28, q + 28, 16);  // chaddr
		put32(r + 236, 0x63538263);
		int k = 240;
		r[k++] = 53; r[k++] = 1; r[k++] = reply;
		r[k++] = 54; r[k++] = 4; memcpy(r + k, &srv, 4); k += 4;
		if (reply != 6) {
			if (type != 8) { r[k++] = 51; r[k++] = 4; put32(r + k, htonl(86400)); k += 4; }
			r[k++] = 1; r[k++] = 4; memcpy(r + k, &mask, 4); k += 4;
			r[k++] = 3; r[k++] = 4; memcpy(r + k, &srv, 4); k += 4;
			r[k++] = 6; r[k++] = 4 * o->ndns;
			for (int d = 0; d < o->ndns; d++) { inet_pton(AF_INET, o->dns[d], r + k); k += 4; }
			r[k++] = 26; r[k++] = 2; r[k++] = o->mtu >> 8; r[k++] = o->mtu & 255;
		}
		r[k++] = 255;
		struct sockaddr_in to = {.sin_family = AF_INET, .sin_port = htons(68), .sin_addr.s_addr = INADDR_BROADCAST};
		if (sendto(s, r, k < 300 ? 300 : k, 0, (struct sockaddr *)&to, sizeof(to)) < 0) logm("DHCP: send: %s", strerror(errno));
		else logm("DHCP: %s -> %s", type == 1 ? "discover" : type == 3 ? "request" : "inform",
		          reply == 2 ? "offer" : reply == 5 ? "ack" : "nak");
	}
}

// Holder: a child in a new network namespace that, once told, serves DHCP there.
static int start_holder(const struct dhcp_opts *o, int *go_fd) {
	int ready[2], go[2];
	if (pipe(ready) < 0 || pipe(go) < 0) return -1;
	holder = fork();
	if (holder < 0) return -1;
	if (!holder) {
		close(ready[0]); close(go[1]);
		if (unshare(CLONE_NEWNET) < 0) { logm("unshare: %s", strerror(errno)); _exit(1); }
		if (write(ready[1], "r", 1) < 0) _exit(1);
		char c;
		if (read(go[0], &c, 1) != 1) _exit(0);
		dhcp_serve(o);
		_exit(0);
	}
	close(ready[1]); close(go[0]);
	char c;
	if (read(ready[0], &c, 1) != 1) return -1;
	close(ready[0]);
	char p[64];
	snprintf(p, sizeof(p), "/proc/%d/ns/net", holder);
	ns_fd = open(p, O_RDONLY | O_CLOEXEC);
	*go_fd = go[1];
	return ns_fd < 0 ? -1 : 0;
}

/* ---------------------------------------------------------------- main */

static const char *cfg_path;

static int bring_up_modem(void) {
	int err;
	for (int i = 0; i < 6; i++) {  // SIM ready (1 = initialized)
		uint32_t st = q32(CID_SUBSCRIBER_READY, 0, &err);
		if (!err && st == 1) break;
		if (!err && (st == 2 || st == 5)) { logm("no usable SIM (ready state %u)", st); return -1; }
		if (i == 5) { logm("SIM not ready (state %u, error %d)", st, err); return -1; }
		sleep_s(10);
	}
	uint8_t on[4]; put32(on, 1);
	int r = mbim_cmd(CID_RADIO_STATE, 1, on, 4, NULL, NULL, 30000);
	if (r) logm("radio on: status %d", r);
	for (int i = 0; i < 24; i++) {  // 3 home, 4 roaming, 5 partner
		uint32_t st = q32(CID_REGISTER_STATE, 4, &err);
		if (!err && st >= 3 && st <= 5) { logm("registered (state %u)", st); break; }
		if (i == 23) { logm("not registered (state %u)", st); return -1; }
		sleep_s(5);
	}
	uint8_t attach[4]; put32(attach, 0);
	mbim_cmd(CID_PACKET_SERVICE, 1, attach, 4, NULL, NULL, 30000);
	return 0;
}

static int open_modem(void) {
	for (int i = 0; i < 4; i++) {
		if (mfd >= 0) close(mfd);
		mfd = open(wdm_path, O_RDWR | O_CLOEXEC);
		if (mfd < 0) { logm("open %s: %s", wdm_path, strerror(errno)); return -1; }
		if (!mbim_open()) return 0;
		mbim_close();
		kick_ntb_size();
		sleep_s(2);
	}
	return -1;
}

static int session_up(struct ipcfg *c) {
	// A session left by an earlier run (killed without SIGTERM) would make the activation fail: end it and wait
	// until the modem reports it deactivated (it answered the next activation not at all, 2026-12-16).
	if (mbim_connected() != 3) {
		mbim_connect(0);
		for (int i = 0; i < 15 && mbim_connected() != 3; i++) sleep_s(2);
	}
	int r = mbim_connect(1);
	if (r && mbim_connected() == 1) r = 0;  // the reply was lost or late, but the session is up
	if (r) { logm("connect failed (status %d)", r); return -1; }
	if (mbim_ipcfg(c) || !c->gw[0]) { logm("no IPv4 configuration"); mbim_connect(0); return -1; }
	logm("connected: /%d, MTU %d, %d DNS", c->prefix, c->mtu, c->ndns);
	return 0;
}

static void ns_set_address(const struct ipcfg *c) {
	char a[32], mtu[8];
	snprintf(a, sizeof(a), "%s/%d", c->addr, c->prefix);
	snprintf(mtu, sizeof(mtu), "%d", c->mtu);
	RUN(1, IP_BIN, "addr", "flush", "dev", wwan_if);
	RUN(1, IP_BIN, "link", "set", wwan_if, "mtu", mtu, "up");
	RUN(1, IP_BIN, "addr", "add", a, "dev", wwan_if);
	RUN(1, IP_BIN, "route", "replace", "default", "via", c->gw, "dev", wwan_if, "onlink");
}

// SIGTERM (init stopping the service, shutdown): end the session, radio off, take the namespace down.
static void on_term(int sig) {
	(void)sig;
	if (holder > 0) kill(holder, SIGKILL);
	if (mfd >= 0) {
		uint8_t off[4]; put32(off, 0);
		mbim_connect(0);
		mbim_cmd(CID_RADIO_STATE, 1, off, 4, NULL, NULL, 10000);
		mbim_close();
	}
	logm("stopped");
	_exit(0);
}

int main(int argc, char **argv) {
	if (argc != 2) { fprintf(stderr, "usage: gbrunch-lte CONFIG\n"); return 2; }
	cfg_path = argv[1];
	if (getenv("GBRUNCH_LTE_IP")) IP_BIN = getenv("GBRUNCH_LTE_IP");
	if (getenv("GBRUNCH_LTE_IPTABLES")) IPTABLES_BIN = getenv("GBRUNCH_LTE_IPTABLES");
	signal(SIGPIPE, SIG_IGN);
	signal(SIGTERM, on_term);
	signal(SIGINT, on_term);
	int r = read_config(cfg_path);
	if (r) {
		logm(r == -1 ? "no %s: LTE stays off" : "%s has no apn= line: LTE stays off", cfg_path);
		for (;;) pause();  // a service that exits would be restarted
	}
	while (find_modem()) sleep_s(10);
	logm("modem %s, interface %s", wdm_path, wwan_if);

	struct ipcfg c;
	for (;;) {
		if (!open_modem() && !bring_up_modem() && !session_up(&c)) break;
		logm("retrying in 20 s");
		sleep_s(20);
	}

	// Namespace, veth pair, NAT, DHCP.
	struct dhcp_opts o = {.ndns = 0, .mtu = c.mtu};
	for (int k = 0; k < c.ndns; k++) snprintf(o.dns[o.ndns++], 16, "%s", c.dns[k]);
	if (!o.ndns) { snprintf(o.dns[0], 16, "8.8.8.8"); snprintf(o.dns[1], 16, "1.1.1.1"); o.ndns = 2; }
	int go;
	if (start_holder(&o, &go)) { logm("namespace setup failed"); return 1; }
	char pid[16], mtu[8];
	snprintf(pid, sizeof(pid), "%d", holder);
	snprintf(mtu, sizeof(mtu), "%d", c.mtu);
	if (!access("/sys/class/net/" HOST_IF, F_OK))  // from an earlier run (normally gone with its namespace)
		RUN(0, IP_BIN, "link", "del", HOST_IF);
	if (RUN(0, IP_BIN, "link", "add", HOST_IF, "mtu", mtu, "type", "veth", "peer", "name", NS_IF, "mtu", mtu) ||
	    RUN(0, IP_BIN, "link", "set", NS_IF, "netns", pid) || RUN(0, IP_BIN, "link", "set", wwan_if, "netns", pid)) {
		logm("could not move the interfaces into the namespace");
		return 1;
	}
	RUN(1, IP_BIN, "link", "set", "lo", "up");
	RUN(1, IP_BIN, "addr", "add", NS_ADDR "/30", "dev", NS_IF);
	RUN(1, IP_BIN, "link", "set", NS_IF, "up");
	ns_set_address(&c);
	write_ns_file("/proc/sys/net/ipv4/ip_forward", "1");
	RUN(1, IPTABLES_BIN, "-w", "-t", "nat", "-A", "POSTROUTING", "-o", wwan_if, "-j", "MASQUERADE");
	RUN(1, IPTABLES_BIN, "-w", "-t", "mangle", "-A", "FORWARD", "-p", "tcp", "--tcp-flags", "SYN,RST", "SYN",
	    "-j", "TCPMSS", "--clamp-mss-to-pmtu");
	if (write(go, "g", 1) < 0) return 1;
	RUN(0, IP_BIN, "link", "set", HOST_IF, "up");
	logm("offered to Android as %s", HOST_IF);

	// Watch the session; take eth9 down while it is gone.
	int up = 1;
	for (;;) {
		struct pollfd p = {mfd, POLLIN, 0};
		long until = now_ms() + (up ? 20000 : 60000);
		while (now_ms() < until) {  // drain indications
			if (poll(&p, 1, (int)(until - now_ms())) > 0 && read(mfd, rbuf, sizeof(rbuf)) < 0 && errno != EAGAIN && errno != EINTR) {
				logm("modem gone (%s)", strerror(errno));
				return 1;  // init restarts the service; the namespace goes with the holder
			}
		}
		if (waitpid(holder, NULL, WNOHANG) == holder) { logm("namespace holder exited"); return 1; }
		if (up) {
			if (mbim_connected() == 1) continue;
			logm("session lost");
			RUN(0, IP_BIN, "link", "set", HOST_IF, "down");
			up = 0;
		}
		if (bring_up_modem() || session_up(&c)) continue;
		ns_set_address(&c);
		RUN(0, IP_BIN, "link", "set", HOST_IF, "up");
		up = 1;
	}
}
