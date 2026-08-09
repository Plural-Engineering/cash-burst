# Cash Burst

This package launches the matching prebuilt Cash Burst binary without npm
lifecycle scripts, downloads, or native compilation. It has not been published
by this repository. After installation is explicitly authorized, use:

```sh
npx -y cash-burst install --client codex
npx -y cash-burst doctor --json
```

The installed daemon makes one automatic checkpoint after a routed session has
no successful activity for one hour. See the repository README for privacy,
cost caveats, supported targets, metrics, configuration, and uninstall guidance.
