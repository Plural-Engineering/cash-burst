# Cash Burst

Cash Burst is a local loopback proxy for explicitly identified OpenAI and Anthropic conversations. It uses a useful, validated checkpoint before a provider cache window closes; it never sends throwaway keepalives.

## Install

```sh
npx -y cash-burst install --client codex
cash-burst status
cash-burst stats --json
cash-burst doctor --json
```

Installation is explicit and idempotent. The per-user daemon, not the plugin skill, schedules idle checkpoints. It supports `POST /v1/responses`, `/v1/chat/completions`, and `/v1/messages`; generic clients must supply `X-Cash-Burst-Session-Id`, while the Codex integration authorizes OpenAI `prompt_cache_key`.

Cash Burst binds to loopback by default. It must not persist prompts, complete provider responses, auth headers, keys, or raw session ids. Provider usage is labelled provider-reported; avoided tokens and money are estimates in integer micro-USD.

## Development

```sh
cargo test --workspace
npm --prefix packages/cash-burst test
```

Run `cash-burst uninstall` to remove the service; use `--purge-data` only to remove metrics. Packages are not published by this repository.
