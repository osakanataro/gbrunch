// SPDX-License-Identifier: GPL-2.0
/*
 * GBRUNCH: drop the ACPI power button's KEY_WAKEUP after a resume the button did not cause.
 *
 * drivers/acpi/button.c acpi_button_resume() reports KEY_WAKEUP on the power button input device
 * on every resume, whatever woke the system. Ruby never sees it: its "Power Button" is listed in
 * /vendor/etc/excluded-input-devices.xml and the power key comes from the ChromeOS EC keyboard.
 * On the HP Dragonfly G4 the ACPI button (LNXPWRBN) is the only power key, so Android must read it,
 * and every RTC alarm wake from s2idle became WAKE_REASON_WAKE_KEY: the screen turned on for the
 * 60 s user-activity timeout even with the lid closed, about every 78 s (2026-12-06 lid test).
 *
 * A real press while suspended runs acpi_button_notify() with button->suspended set: it reports no
 * key but signals the button device's wakeup source (acpi_pm_wakeup_event). This filter keeps
 * KEY_WAKEUP when that wakeup source's event count rose since PM_SUSPEND_PREPARE and drops it
 * otherwise. If the notify work runs only after the button has resumed, the button reports
 * KEY_POWER itself, which this filter never touches. Other wake paths are unaffected: the lid
 * switch (SW_LID open wakes Android) and the keyboard (internal keys carry the wake policy flag).
 */
#include <linux/input.h>
#include <linux/module.h>
#include <linux/pm_wakeup.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/suspend.h>

struct pwrbtn {
	struct input_handle handle;
	unsigned long events_at_suspend;
	bool armed;		/* a suspend started since the last KEY_WAKEUP press */
	bool drop_release;
};

static unsigned long pwrbtn_events(struct input_handle *handle)
{
	struct device *parent = handle->dev->dev.parent;
	struct wakeup_source *ws = parent ? parent->power.wakeup : NULL;

	return ws ? READ_ONCE(ws->event_count) : 0;
}

static bool pwrbtn_filter(struct input_handle *handle, unsigned int type, unsigned int code, int value)
{
	struct pwrbtn *b = container_of(handle, struct pwrbtn, handle);
	unsigned long now;

	if (type != EV_KEY || code != KEY_WAKEUP)
		return false;
	if (value == 0) {
		bool drop = b->drop_release;

		b->drop_release = false;
		return drop;
	}
	if (value != 1 || !b->armed)
		return false;
	b->armed = false;
	now = pwrbtn_events(handle);
	if (now != b->events_at_suspend) {
		pr_info("gbrunch_pwrbtn_wake: %s: button woke the system, KEY_WAKEUP passed\n", handle->dev->phys);
		return false;
	}
	b->drop_release = true;
	pr_info("gbrunch_pwrbtn_wake: %s: resume not caused by the button, KEY_WAKEUP dropped\n", handle->dev->phys);
	return true;
}

static DEFINE_MUTEX(pwrbtn_lock);
static struct pwrbtn *pwrbtn_list[4];

static int pwrbtn_pm(struct notifier_block *nb, unsigned long action, void *data)
{
	int i;

	if (action != PM_SUSPEND_PREPARE)
		return NOTIFY_DONE;
	mutex_lock(&pwrbtn_lock);
	for (i = 0; i < ARRAY_SIZE(pwrbtn_list); i++) {
		struct pwrbtn *b = pwrbtn_list[i];

		if (!b)
			continue;
		spin_lock_irq(&b->handle.dev->event_lock);
		b->events_at_suspend = pwrbtn_events(&b->handle);
		b->armed = true;
		b->drop_release = false;
		spin_unlock_irq(&b->handle.dev->event_lock);
	}
	mutex_unlock(&pwrbtn_lock);
	return NOTIFY_DONE;
}

static struct notifier_block pwrbtn_nb = { .notifier_call = pwrbtn_pm };

static bool pwrbtn_match(struct input_handler *handler, struct input_dev *dev)
{
	/* acpi_button_add(): phys = "<HID>/button/input0"; LNXPWRBN = fixed button, PNP0C0C = control method */
	return dev->phys && dev->dev.parent &&
	       (!strcmp(dev->phys, "LNXPWRBN/button/input0") || !strcmp(dev->phys, "PNP0C0C/button/input0"));
}

static int pwrbtn_connect(struct input_handler *handler, struct input_dev *dev, const struct input_device_id *id)
{
	struct pwrbtn *b;
	int i, ret;

	b = kzalloc(sizeof(*b), GFP_KERNEL);
	if (!b)
		return -ENOMEM;
	b->handle.dev = dev;
	b->handle.handler = handler;
	b->handle.name = "gbrunch_pwrbtn_wake";
	ret = input_register_handle(&b->handle);
	if (ret)
		goto err_free;
	ret = input_open_device(&b->handle);	/* handlers only see events from opened handles */
	if (ret)
		goto err_unregister;
	mutex_lock(&pwrbtn_lock);
	for (i = 0; i < ARRAY_SIZE(pwrbtn_list) && pwrbtn_list[i]; i++)
		;
	if (i < ARRAY_SIZE(pwrbtn_list))
		pwrbtn_list[i] = b;
	mutex_unlock(&pwrbtn_lock);
	if (i == ARRAY_SIZE(pwrbtn_list)) {
		ret = -ENOSPC;
		goto err_close;
	}
	pr_info("gbrunch_pwrbtn_wake: filtering KEY_WAKEUP of %s (%s), wakeup source %s\n", dev->name, dev->phys,
		dev->dev.parent->power.wakeup ? "present" : "MISSING");
	return 0;

err_close:
	input_close_device(&b->handle);
err_unregister:
	input_unregister_handle(&b->handle);
err_free:
	kfree(b);
	return ret;
}

static void pwrbtn_disconnect(struct input_handle *handle)
{
	struct pwrbtn *b = container_of(handle, struct pwrbtn, handle);
	int i;

	mutex_lock(&pwrbtn_lock);
	for (i = 0; i < ARRAY_SIZE(pwrbtn_list); i++)
		if (pwrbtn_list[i] == b)
			pwrbtn_list[i] = NULL;
	mutex_unlock(&pwrbtn_lock);
	input_close_device(handle);
	input_unregister_handle(handle);
	kfree(b);
}

static const struct input_device_id pwrbtn_ids[] = {
	{
		.flags = INPUT_DEVICE_ID_MATCH_EVBIT | INPUT_DEVICE_ID_MATCH_KEYBIT,
		.evbit = { BIT_MASK(EV_KEY) },
		.keybit = { [BIT_WORD(KEY_WAKEUP)] = BIT_MASK(KEY_WAKEUP) },
	},
	{ }
};
MODULE_DEVICE_TABLE(input, pwrbtn_ids);

static struct input_handler pwrbtn_handler = {
	.filter = pwrbtn_filter,
	.match = pwrbtn_match,
	.connect = pwrbtn_connect,
	.disconnect = pwrbtn_disconnect,
	.name = "gbrunch_pwrbtn_wake",
	.id_table = pwrbtn_ids,
};

static int __init pwrbtn_init(void)
{
	int ret = register_pm_notifier(&pwrbtn_nb);

	if (ret)
		return ret;
	ret = input_register_handler(&pwrbtn_handler);
	if (ret)
		unregister_pm_notifier(&pwrbtn_nb);
	return ret;
}

static void __exit pwrbtn_exit(void)
{
	input_unregister_handler(&pwrbtn_handler);
	unregister_pm_notifier(&pwrbtn_nb);
}

module_init(pwrbtn_init);
module_exit(pwrbtn_exit);
MODULE_DESCRIPTION("GBRUNCH: drop the ACPI power button KEY_WAKEUP after resumes the button did not cause");
MODULE_LICENSE("GPL");
