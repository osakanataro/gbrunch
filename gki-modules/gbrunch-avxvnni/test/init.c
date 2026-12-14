// SPDX-License-Identifier: GPL-2.0
/* PID 1 of the QEMU test initramfs: load the module, run /vnni_test and /isa_test, power off. */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <stdlib.h>
#include <unistd.h>

int main(void)
{
	int fd = open("/dev/ttyS0", O_RDWR), st = -1;

	/* The GKI built-in cmdline ends with console=ttynull, so /dev/console is silent. */
	if (fd >= 0) { dup2(fd, 0); dup2(fd, 1); dup2(fd, 2); }
	setvbuf(stdout, NULL, _IONBF, 0);
	fd = open("/gbrunch_avxvnni.ko", O_RDONLY);

	if (fd < 0 || syscall(SYS_finit_module, fd, "", 0))
		printf("init: module load failed: %s\n", strerror(errno));
	else
		printf("init: module loaded\n");
	static const char *const tests[] = { "/vnni_test", "/isa_test" };
	for (unsigned t = 0; t < sizeof(tests) / sizeof(tests[0]); t++) {
		if (access(tests[t], X_OK))
			continue;
		if (fork() == 0) {
			setenv("EMULATION", "1", 1);
			execl(tests[t], tests[t], NULL);
			_exit(127);
		}
		wait(&st);
		printf("init: %s exit status %d%s\n", tests[t], WEXITSTATUS(st), WIFSIGNALED(st) ? " (killed by signal)" : "");
	}
	mount("sysfs", "/sys", "sysfs", 0, NULL);
	static const char *const params[] = { "emulated", "declined", "vnni", "gfni", "sha", "vaes", "vpclmul", "ifma" };
	for (unsigned i = 0; i < sizeof(params) / sizeof(params[0]); i++) {
		char path[96], b[32] = "";
		snprintf(path, sizeof(path), "/sys/module/gbrunch_avxvnni/parameters/%s", params[i]);
		fd = open(path, O_RDONLY);
		if (fd >= 0) {
			int n = read(fd, b, 31); if (n > 0) b[n] = 0;
			printf("init: %s=%s", params[i], b);
			close(fd);
		}
	}
	sync();
	reboot(RB_POWER_OFF);
	return 0;
}
