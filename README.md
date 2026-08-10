# Cash Burst

AI providers temporarily keep a reusable copy of a long conversation. While that
copy helps, coming back to the conversation can be cheaper. After that temporary
copy stops helping, the AI may need to read the long conversation again.

Cash Burst saves a short summary during the idle period. When you return, the AI
reads the summary plus recent messages instead of starting from the whole old
conversation. It does not promise savings.

## TODAY vs. WITH CASH BURST

Imagine a 100-message coding chat.

### TODAY

1. You finish message 100 and stop for a while.
2. The provider's temporary copy stops helping.
3. You send message 101.
4. The AI may read all 100 old messages again before answering.

```text
temporary copy stops helping -> 100 old messages + message 101 -> AI
```

### WITH CASH BURST

1. You send the same first 100 messages.
2. Cash Burst saves a short summary during the idle period.
3. You return and send message 101 later.
4. The AI reads the summary plus recent messages and continues the chat.

```text
100-message chat -> short summary -> later resume with recent messages
```

## Expected results by conversation length

These are qualitative expectations, not measured savings. Live provider savings
remain unproven and inconclusive.

| Conversation length | Expected value | Why |
|-|-|-|
| Short | Little or none | There is not much old conversation to replace, and a summary may cost more than it saves. |
| Medium | Conditional | It depends on how often you return and how much old conversation would repeat. |
| Long | Primary benefit | Replacing a large old conversation with a short summary can shrink later requests. |
| Very long | Largest potential avoided reading | The most old conversation can be replaced, but provider behavior and summary cost still matter. |

A provider may still reuse the old conversation on its own, so Cash Burst may
sometimes cost more than it saves. Live savings remain unproven and inconclusive.

## A concrete cost comparison

These current standard API rates (checked 2026-08-10) are the cache-comparable
choices used below:

The comparison uses OpenAI's most expensive current GPT-5.6 cache-priced tier,
GPT-5.6 Sol, and Anthropic's most expensive generally available active
cache-priced tier, Claude Fable 5.

| Model | Regular input | Cache write | Cache read | Regular output | Source |
|-|-|-|-|-|-|
| [OpenAI GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) | $5.00/MTok | $6.25/MTok | $0.50/MTok | $30.00/MTok | [Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) |
| [Anthropic Claude Fable 5](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) | $10.00/MTok | $12.50/MTok (5m); $20.00/MTok (1h) | $1.00/MTok | $50.00/MTok | [Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) |

Providers call the discounted input a cache read and the input used to make a
temporary copy a cache write. GPT-5.5 Pro costs more overall, but has no
cached-input discount, so it is not a cache-comparable choice; see [GPT-5.5 Pro](https://developers.openai.com/api/docs/models/gpt-5.5-pro).

### Assumptions for the math

- Prices are standard USD API prices per million tokens.
- The saved summary is 2,000 tokens.
- There is one later resume after the original temporary copy stops helping.
- Only old-conversation cost is compared; the new user turn and answer are
  excluded because both paths pay for them.
- The checkpoint request gets a cache read for the old conversation.
- OpenAI contexts stay under 272K input tokens.
- The original cache-write cost is shown separately and shared by both paths.

The post-idle comparison is:

```text
Without Cash Burst = old_context × regular input
With Cash Burst    = old_context × cache read + 2K × regular output + 2K × regular input
```

| Old context | OpenAI without | OpenAI with | OpenAI saved | Anthropic without | Anthropic with | Anthropic saved |
|-|-|-|-|-|-|-|
| 32K | $0.160 | $0.086 | $0.074 (46.3%) | $0.320 | $0.152 | $0.168 (52.5%) |
| 100K | $0.500 | $0.120 | $0.380 (76.0%) | $1.000 | $0.220 | $0.780 (78.0%) |
| 250K | $1.250 | $0.195 | $1.055 (84.4%) | $2.500 | $0.370 | $2.130 (85.2%) |

The 100K row, with one block about $0.05:

```text
100K post-idle cost (lower is better)
OpenAI    without $0.500 |██████████          |
          with    $0.120 |██▍                 |
Anthropic without $1.000 |████████████████████|
          with    $0.220 |████▍               |
```

For a 100K old conversation, the initial cache-write cost is shared because
both paths start from the same cached conversation:

```text
OpenAI, shared initial write:   $0.625
Anthropic, 5m shared write:     $1.250
Anthropic, 1h shared write:     $2.000
```

Full lifecycle using the Anthropic 1-hour write:

```text
OpenAI without Cash Burst = $0.625 + $0.500 = $1.125
OpenAI with Cash Burst    = $0.625 + $0.050 + $0.060 + $0.010 = $0.745
OpenAI saved              = $0.380

Anthropic without Cash Burst = $2.000 + $1.000 = $3.000
Anthropic with Cash Burst    = $2.000 + $0.100 + $0.100 + $0.020 = $2.220
Anthropic saved              = $0.780
```

These are deterministic calculations under the stated assumptions, not
measured live savings or observed product performance. If the checkpoint's
cache read misses, Cash Burst costs more. Provider retention is not guaranteed,
and the percentages above are not measured results.

The current [V6 replay report](benchmarks/agentic/results/cache-economics-extrapolation-v6-20260810/report.md)
measured `cached_tokens=0` and an 11.15% input reduction, so it is zero-hit,
inconclusive evidence—not proof of the full cache-read scenario above.

## Install and status

Version 0.1.0 has not been published to npm yet. Once it is available:

```sh
npx -y cash-burst install --client codex
npx -y cash-burst status
npx -y cash-burst doctor --json
npx -y cash-burst stats --since 7d --provider openai
```

Only conversations sent through Cash Burst can use it.

## Links

- [Technical details](docs/technical-details.md)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)
- [MIT license](LICENSE-MIT) or [Apache-2.0 license](LICENSE-APACHE)
