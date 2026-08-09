---
name: cash-burst-setup
description: Install, inspect, diagnose, and remove the local Cash Burst service.
---

# Cash Burst setup

For an explicit setup request, run `npx -y cash-burst install --client codex`.
Use `npx -y cash-burst status`, `npx -y cash-burst stats --json`, and
`npx -y cash-burst doctor --json` for inspection, or
`npx -y cash-burst uninstall` for removal. The daemon—not this skill—makes one
checkpoint after a routed session has no successful activity for one hour.
Never install, uninstall, or purge data without explicit approval.
