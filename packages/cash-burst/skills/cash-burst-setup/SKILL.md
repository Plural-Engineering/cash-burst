---
name: cash-burst-setup
description: Install, inspect, diagnose, and remove the local Cash Burst service.
---

# Cash Burst setup

For an explicit setup request, run `npx -y cash-burst install --client codex`.
Use `cash-burst status`, `cash-burst stats --json`, and `cash-burst doctor --json`
for inspection, or `cash-burst uninstall` for removal. The daemon—not this
skill—performs automatic idle checkpointing after a session is routed through
the loopback proxy. Never install, uninstall, or purge data without explicit approval.
