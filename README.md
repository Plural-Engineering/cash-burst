# Cash Burst

**Make long AI sessions cheaper when you come back.**

Long sessions eventually need compaction. Cash Burst runs the same compaction
before the provider cache expires, so the old context gets the cached input
price.

> **Measured 304K-token Sol example: $1.53 without Cash Burst → $0.16 with Cash Burst.**
>
> Same 53K resumed context. **$1.37 saved on one return.**

![Cash Burst moves the same compaction into the cache window](assets/how-it-works.svg)

Cash Burst runs locally, watches idle time, sends no fake keepalive turns, and
does not inspect or rewrite conversation content.

## Install

When the package is available:

```sh
npx -y cash-burst install --client codex
npx -y cash-burst status
```

View local health and savings:

```sh
npx -y cash-burst doctor --json
npx -y cash-burst stats --since 7d --provider openai
```

Remove the service while keeping its metrics:

```sh
npx -y cash-burst uninstall
```

## Measured results

We grew one LongMemEval-M history through all 482 source sessions and 5,057
turns. After each checkpoint, we kept the compacted state and added the next
sessions. The percentage is progress through those 482 sessions—not a score or
token percentage.

|History used|Sol: input → next; saved|Terra: input → next; saved|
|-|-:|-:|
|25% · 121 sessions · 1,240 turns|278,485 → 35,481; **$1.25**|278,485 → 35,702; **$0.50**|
|50% · 241 sessions · 2,477 turns|299,798 → 53,849; **$1.35**|300,019 → 53,869; **$0.54**|
|75% · 362 sessions · 3,754 turns|340,745 → 53,433; **$1.53**|340,765 → 53,608; **$0.61**|
|100% · 482 sessions · 5,057 turns|303,910 → 53,468; **$1.37**|304,085 → 53,422; **$0.55**|

At every stage, the complete next request stayed between 35K and 54K tokens.
The 75% checkpoint saved the most because it contained the most input tokens.
The number after each arrow is the complete next request, not just the
compaction output counter.

## Cost by model

|Model|Input per 1M, uncached → cached|Example, without → with|Saved|
|-|-:|-:|-:|
|[GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol)|$5.00 → $0.50|$1.53 → $0.16|**$1.37**|
|[GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra)|$2.00 → $0.20|$0.61 → $0.06|**$0.55**|
|[Claude Fable 5](https://platform.claude.com/docs/en/about-claude/pricing)|$10.00 → $1.00|$3.06 → $0.32|**$2.74**|
|[Claude Opus 5](https://platform.claude.com/docs/en/about-claude/models/whats-new-opus-5)|$5.00 → $0.50|$1.53 → $0.16|**$1.37**|

Sol and Terra use their measured token counts. Fable and Opus reuse Sol's
303,910 input and 376 output tokens as a one-to-one extrapolation; no Anthropic
provider call was made.

## Evidence

The OpenAI runs measured provider token usage and reported zero cache reads and
zero cache writes. The cached path and dollar savings are calculated from those
counts for one return with a full cache hit.

Dataset: [LongMemEval paper](https://arxiv.org/abs/2410.10813),
[official repository](https://github.com/xiaowu0162/LongMemEval), and
[cleaned dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)
at commit `98d7416c24c778c2fee6e6f3006e7a073259d48f`.

Measurements: [compact Sol and Terra fixture](examples/long-context-measurements.json).
Recalculate them with `python3 examples/cache_savings.py`. These runs measured
compaction geometry, not answer quality.

See [CONTRIBUTING.md](CONTRIBUTING.md) for local development and
[SECURITY.md](SECURITY.md) for private disclosure. Cash Burst is licensed under
[MIT](LICENSE).
