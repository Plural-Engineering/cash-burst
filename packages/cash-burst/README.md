# Cash Burst

This package launches the matching prebuilt Cash Burst binary without npm
lifecycle scripts, downloads, or native compilation. It has not been published
by this repository. After installation is explicitly authorized, use:

```sh
npx -y cash-burst install --client codex
cash-burst doctor --json
```

The installed daemon performs automatic idle checkpointing only for sessions
routed through its loopback proxy. See the repository README for privacy,
supported targets, metrics, configuration, and uninstall guidance.
