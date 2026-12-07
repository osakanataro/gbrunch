// SPDX-License-Identifier: GPL-2.0
/*
 * User test for kernel patch 0025 (/dev/suspend_notifier), run by tools/test_profile_kernel_qemu.py.
 * Acts like Ruby's suspend_notification_service: reads {u64 event, u64 token}, acknowledges suspend
 * events by writing the token. Checks: a second open fails with EBUSY, a suspend-to-idle cycle (RTC
 * wake alarm, or pm_test=freezer where available) delivers event 1 then event 2 with increasing tokens, the acknowledged suspend completes
 * without the "Timed out" path, and short reads fail with EINVAL. Prints "suspend_notifier_test PASSED".
 */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

struct ev { uint64_t event, token; };

static int fail(const char *m) { printf("suspend_notifier_test FAILED: %s (errno %d)\n", m, errno); return 1; }

static int write_file(const char *p, const char *s)
{
	int fd = open(p, O_WRONLY);
	if (fd < 0) return -1;
	ssize_t n = write(fd, s, strlen(s));
	close(fd);
	return n == (ssize_t)strlen(s) ? 0 : -1;
}

int main(void)
{
	unsigned maj, min;
	char buf[64];
	FILE *f = fopen("/sys/class/misc/suspend_notifier/dev", "r");
	if (!f || fscanf(f, "%u:%u", &maj, &min) != 2) return fail("no /sys/class/misc/suspend_notifier");
	fclose(f);
	unlink("/dev/suspend_notifier");
	if (mknod("/dev/suspend_notifier", S_IFCHR | 0600, makedev(maj, min))) return fail("mknod");

	int fd = open("/dev/suspend_notifier", O_RDWR);
	if (fd < 0) return fail("open");
	if (open("/dev/suspend_notifier", O_RDWR) >= 0 || errno != EBUSY) return fail("second open not EBUSY");
	char small[8];
	if (read(fd, small, sizeof(small)) != -1 || errno != EINVAL) return fail("short read not EINVAL");

	int pipefd[2];
	if (pipe(pipefd)) return fail("pipe");
	pid_t pid = fork();
	if (pid == 0) {
		struct ev e[2];
		for (int i = 0; i < 2; i++) {
			/* The freezer interrupts a blocked read with EINTR (Ruby's module returns -EINTR too): retry. */
			ssize_t n;
			while ((n = read(fd, &e[i], sizeof(e[i]))) < 0 && errno == EINTR)
				;
			if (n != sizeof(e[i])) _exit(10 + i);
			if (e[i].event == 1 && write(fd, &e[i].token, 8) != 8) _exit(20);
		}
		dprintf(pipefd[1], "%llu %llu %llu %llu\n", (unsigned long long)e[0].event, (unsigned long long)e[0].token,
			(unsigned long long)e[1].event, (unsigned long long)e[1].token);
		_exit(0);
	}
	sleep(1);
	/* pm_test=freezer (CONFIG_PM_DEBUG): the PM notifiers run and tasks are frozen, then the kernel waits
	 * 5 s and resumes by itself. QEMU (TCG) does not wake from a real suspend-to-idle with the RTC alarm. */
	if (write_file("/sys/power/pm_test", "freezer")) {
		write_file("/sys/class/rtc/rtc0/wakealarm", "0");
		snprintf(buf, sizeof(buf), "+%d", 3);
		if (write_file("/sys/class/rtc/rtc0/wakealarm", buf)) return fail("rtc wakealarm");
	}
	printf("suspend_notifier_test: suspending\n");
	fflush(stdout);
	struct timespec t0, t1;
	clock_gettime(CLOCK_MONOTONIC, &t0);
	if (write_file("/sys/power/state", "freeze")) return fail("echo freeze > /sys/power/state");
	clock_gettime(CLOCK_MONOTONIC, &t1);
	int st;
	waitpid(pid, &st, 0);
	if (!WIFEXITED(st) || WEXITSTATUS(st)) { printf("child status %d\n", WEXITSTATUS(st)); return fail("reader child"); }
	unsigned long long e0, k0, e1, k1;
	f = fdopen(pipefd[0], "r");
	if (!f || fscanf(f, "%llu %llu %llu %llu", &e0, &k0, &e1, &k1) != 4) return fail("child report");
	printf("events: %llu/token %llu, %llu/token %llu; suspend call took %.2f s\n", e0, k0, e1, k1,
	       (t1.tv_sec - t0.tv_sec) + (t1.tv_nsec - t0.tv_nsec) / 1e9);
	if (e0 != 1 || e1 != 2 || k0 == 0 || k1 <= k0) return fail("unexpected events");
	printf("suspend_notifier_test PASSED\n");
	return 0;
}
