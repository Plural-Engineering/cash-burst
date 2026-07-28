---
name: cash-burst-setup
description: Install, inspect, diagnose, and remove the local Cash Burst service.
---

# Cash Burst setup

Use this skill only for an explicit user request to set up or inspect Cash Burst.

```sh
npx -y cash-burst install --client codex
cash-burst status
cash-burst stats --json
cash-burst doctor --json
cash-burst uninstall
```

`install` is the one-time, user-authorized setup operation. The daemon—not this
skill—automatically schedules useful idle checkpoints for sessions routed
through its loopback proxy. Do not claim a session is protected when it bypasses
the proxy, and do not run installation, uninstallation, or purge commands
without the user's explicit approval.
