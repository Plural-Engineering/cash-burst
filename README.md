# Cash Burst

Cash Burst makes long AI sessions cheaper to resume by compacting while the
provider's input cache is still available.

## The problem

Assume a user returns to a long AI session after its provider cache has expired.
The AI client still compacts the session, but it must process the old context at
the uncached price.

## The premise

Cash Burst runs the same compaction before the cache expires. For the comparison
below, assume the user returns and Cash Burst receives a full cache hit. Both
paths produce the same smaller context; only the compaction price changes.

## The solution

Cash Burst runs locally between your AI client and its provider. After a
session becomes idle, it asks the provider to perform the normal compaction
automatically instead of waiting for the user to return.

It does not send fake keepalive messages, choose which messages matter, or
rewrite the conversation itself. It does not store raw prompts, full responses,
API keys, or raw session IDs.

## Install

When the package is available:

```sh
npx -y cash-burst install --client codex
npx -y cash-burst status
```

Check that it is healthy and view locally recorded statistics:

```sh
npx -y cash-burst doctor --json
npx -y cash-burst stats --since 7d --provider openai
```

Remove the service while keeping its metrics:

```sh
npx -y cash-burst uninstall
```

## What we measured

We tested the premise with the first complete record from the cleaned
LongMemEval-M dataset: 482 sessions and 5,057 conversation turns, used in their
original order. We measured the growing session at 25%, 50%, 75%, and 100%.

### One concrete example

At the end of the Sol run, compaction processed 303,910 input tokens and
produced a next context of 53,468 input tokens.

That size reduction happens with or without Cash Burst. We assume the user
returns in both cases and Cash Burst gets a full cache hit.

![What happens with and without Cash Burst](benchmarks/agentic/results/cache-strategy-model-20260810/readme-how-it-works.svg)

### The cost, step by step

|Path|When compaction happens|Sol cost|Result|
|-|-|-:|-|
|Without Cash Burst|When the user returns, after expiry|$3.06|53,468-token next context|
|With Cash Burst|Before expiry, with a full cache hit|$0.32|Same context; **save $2.74**|

Terra follows the same logic under the same assumptions: $1.22 uncached versus
$0.13 cached, saving $1.09 on that compaction.

### Where the savings come from

OpenAI charges for input by the million tokens. At the measured session size,
both models were above OpenAI's 272,000-token threshold and would be priced at
twice their normal API input rate:

|Model|Normal input price|Price above 272K|
|-|-:|-:|
|[GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol)|$5 per 1M tokens|$10 per 1M tokens|
|[GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra)|$2 per 1M tokens|$4 per 1M tokens|

![Compaction cost with and without Cash Burst](benchmarks/agentic/results/cache-strategy-model-20260810/readme-cache-hit-cost.svg)

For Sol, uncached input costs $10 per 1M tokens at this session size and cached
input costs $1 per 1M. Cash Burst therefore saves $9 per 1M compaction-input
tokens. Applied to the measured 303,910-token compaction, that is $2.74 saved.

### What was measured and what was calculated

The LongMemEval run measured the compaction input, output, and complete next
request. The cost comparison applies official cached and uncached prices under
the two stated assumptions: the user returns and Cash Burst gets a full cache
hit.

Dataset source: [LongMemEval paper](https://arxiv.org/abs/2410.10813),
[official repository](https://github.com/xiaowu0162/LongMemEval), and
[cleaned dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)
at commit `98d7416c24c778c2fee6e6f3006e7a073259d48f`.

Detailed measurements are available for [Sol](benchmarks/agentic/results/cache-strategy-long-context-dataset-sol-20260810/measurement.json)
and [Terra](benchmarks/agentic/results/cache-strategy-long-context-dataset-20260810/measurement.json).
These runs measured token usage, not answer quality; the chart applies the
stated full-hit assumption.

See [CONTRIBUTING.md](CONTRIBUTING.md) for local development and
[SECURITY.md](SECURITY.md) for private disclosure. Cash Burst is dual-licensed
under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE).
