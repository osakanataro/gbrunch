// SPDX-License-Identifier: GPL-2.0
/*
 * PID 1 of the QEMU test initramfs for gbrunch_pwrbtn_wake.ko (driven by run-qemu.py).
 * Runs suspend cycles with pm_test=devices (devices suspend and resume, the CPU never sleeps) and
 * reports the power button keys seen on its evdev node after each resume:
 *   A  no module, no press      -> stock behaviour, KEY_WAKEUP expected
 *   B  module, no press         -> KEY_WAKEUP must be dropped
 *   C  module, press while the devices are suspended (host sends system_powerdown) -> a wake key passes
 *   D  module, press while awake -> KEY_POWER passes
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/sysmacros.h>
#include <unistd.h>

static int put(const char *p, const char *s)
{
	int fd = open(p, O_WRONLY), r;
	if (fd < 0) return -1;
	r = write(fd, s, strlen(s)) == (ssize_t)strlen(s) ? 0 : -1;
	close(fd);
	return r;
}

static int get(const char *p, char *b, int n)
{
	int fd = open(p, O_RDONLY), k;
	if (fd < 0) return -1;
	k = read(fd, b, n - 1);
	close(fd);
	if (k < 0) return -1;
	b[k] = 0;
	while (k && b[k - 1] == '\n') b[--k] = 0;
	return 0;
}

static int open_button(void)
{
	DIR *d = opendir("/sys/class/input");
	struct dirent *e;
	char p[512], b[64];
	unsigned ma, mi;

	while (d && (e = readdir(d))) {
		if (strncmp(e->d_name, "event", 5)) continue;
		snprintf(p, sizeof(p), "/sys/class/input/%s/device/phys", e->d_name);
		if (get(p, b, sizeof(b)) || strcmp(b, "LNXPWRBN/button/input0")) continue;
		snprintf(p, sizeof(p), "/sys/class/input/%s/dev", e->d_name);
		if (get(p, b, sizeof(b)) || sscanf(b, "%u:%u", &ma, &mi) != 2) continue;
		mknod("/dev/pwrbtn", S_IFCHR | 0600, makedev(ma, mi));
		printf("init: power button is %s\n", e->d_name);
		return open("/dev/pwrbtn", O_RDONLY | O_NONBLOCK);
	}
	return -1;
}

/* Prints "init: RESULT <label> wakeup=<n> power=<n>" from the key-down events queued on fd. */
static void report(int fd, const char *label)
{
	struct input_event ev;
	int wake = 0, power = 0;

	while (read(fd, &ev, sizeof(ev)) == sizeof(ev))
		if (ev.type == EV_KEY && ev.value == 1) {
			if (ev.code == KEY_WAKEUP) wake++;
			if (ev.code == KEY_POWER) power++;
		}
	printf("init: RESULT %s wakeup=%d power=%d\n", label, wake, power);
}

static void cycle(int fd, const char *label, int press)
{
	struct input_event ev;

	while (read(fd, &ev, sizeof(ev)) == sizeof(ev))
		;
	printf("init: CYCLE %s press=%d\n", label, press);
	if (put("/sys/power/state", "freeze"))
		printf("init: freeze failed: %s\n", strerror(errno));
	sleep(2);	/* let the ACPI notify work run */
	report(fd, label);
}

int main(void)
{
	int fd = open("/dev/ttyS0", O_RDWR), b;

	if (fd >= 0) { dup2(fd, 0); dup2(fd, 1); dup2(fd, 2); }
	setvbuf(stdout, NULL, _IONBF, 0);
	mount("sysfs", "/sys", "sysfs", 0, NULL);
	mount("proc", "/proc", "proc", 0, NULL);
	b = open_button();
	if (b < 0) { printf("init: no LNXPWRBN evdev\n"); goto out; }
	if (put("/sys/power/pm_test", "devices")) { printf("init: pm_test unavailable\n"); goto out; }
	cycle(b, "A", 0);
	fd = open("/gbrunch_pwrbtn_wake.ko", O_RDONLY);
	if (fd < 0 || syscall(SYS_finit_module, fd, "", 0)) { printf("init: module load failed: %s\n", strerror(errno)); goto out; }
	printf("init: module loaded\n");
	cycle(b, "B", 0);
	cycle(b, "C", 1);
	cycle(b, "B2", 0);
	printf("init: PRESS-AWAKE\n");
	sleep(6);
	report(b, "D");
out:
	printf("init: DONE\n");
	sync();
	reboot(RB_POWER_OFF);
	return 0;
}
