# Cash Burst four-strategy decision model

**Result:** **do nothing** means defer the ordinary compaction until the user resumes after cache expiry; it does not mean the session never compacts. **Compact before expiry** performs that same compaction earlier. Afterward both paths use the same compacted context, so Cash Burst's incremental value comes only from cache-priced compaction input. Every unmeasured positive compaction hit remains **HOLD**.

The long-context extension used the existing authenticated OpenAI ChatGPT OAuth route for four chained compactions and four resumed-context probes. It persisted only public-dataset hashes, counts, usage, latency, and API-price-equivalent cost; no provider bodies, credentials, synthetic keepalive traffic, or semantic content inspection were retained.

## Decision rule and formulas

For a supported window, each strategy returns integer microdollars. If there is no future resume, deferred compaction costs zero. If there is a resume, do-nothing pays one uncached compaction and then the measured compacted replay. Pre-expiry compaction pays `p_hit * cached_compaction + (1-p_hit) * miss_compaction` immediately, then the same replay cost. Keepalive count is `max(0, ceil(idle/(TTL/2)) - 1)` once idle exceeds TTL. Positive compaction-hit probability is selection-eligible only when provider telemetry measured it.

`BE = the smallest integer N (0..1000) where left_cost(N) <= right_cost(N)`. Pairwise boundaries, exact optimal winner intervals through N=1000, and the minimum-cost winner are persisted in `strategy.json`; ties use the listed strategy order.

## V6 measured evidence (provider-reported, not generalized)

Exact source: `benchmarks/agentic/results/cache-expiry-economics-adaptive-addendum-v6-20260810/adaptive-addendum-evidence.json` at commit `e8f9c5d`.

|Fact|Measured value|
|-|-|
|Checkpoint input/output|34,884 / 543 tokens|
|Checkpoint read/write|0 / 0 tokens; cost $0.076284|
|Baseline → adaptive resume input|34,513 → 30,666 (11.147% reduction)|
|Legacy artifact break-even|10 resumptions against a baseline that never compacted; not the Cash Burst baseline|
|Correct zero-hit comparison|deferred compaction and pre-expiry compaction cost the same if the user resumes; deferring costs less if they never return|

The 543 tokens are the compaction call's billed output. They are **not** the next context size. The 30,666 tokens are the later resumed request's complete provider-reported input: canonical compacted window plus retained/native/request-level material and the continuation. This single V6 run proves neither a standalone summary size, a cache hit, nor cross-model/cross-endpoint sharing.

## Live intact LongMemEval chain (OpenAI provider telemetry)

Source: [LongMemEval](https://github.com/xiaowu0162/LongMemEval) cleaned medium at dataset commit `98d7416c24c778c2fee6e6f3006e7a073259d48f` and repository commit `9e0b455f4ef0e2ab8f2e582289761153549043fc` ([paper](https://arxiv.org/abs/2410.10813), MIT). The first complete record contains 482 native sessions and 5,057 original turns. Every role/content turn was passed once in original session order. Session dates and ids were hashed for provenance but not inserted into message content: this measures transcript compaction, not LongMemEval QA-answer quality. The only boundaries are the native quarter-session indices 121, 241, 362, and 482—there are no target-token windows.

|Session boundary|New turns|Compaction input/output|Cache read/write|Full resumed context|Reduction|Zero-hit decision|
|-|-|-|-|-|-|-|
|121|1,240|278,485 / 490|0 / 0|35,702|87.180%|do_nothing (defer)|
|241|1,237|300,019 / 361|0 / 0|53,869|82.045%|do_nothing (defer)|
|362|1,277|340,765 / 407|0 / 0|53,608|84.268%|do_nothing (defer)|
|482|1,303|304,085 / 330|0 / 0|53,422|82.432%|do_nothing (defer)|

Across the completed chain, the four compaction inputs totaled 1,223,354 provider tokens. The final full resumed context was 53,422 tokens. The measured run's token-priced API equivalent was $5.315442; because the route used ChatGPT OAuth, that is not an invoice claim.

The live runs establish how much compaction shrinks the next context, but every compaction reported zero cached tokens. With zero cache reads, moving the same compaction earlier does not reduce its price and can waste money if the user never returns. The Cash Burst savings claim therefore remains HOLD until a pre-expiry compaction reports a positive cache read.

## Representative 34,884-token baseline (Terra measured; Fable modeled transfer)

|Provider/model|Zero-hit source|Do nothing|Keep original alive|Compact|Compact + smaller alive|Decision|
|-|-|-|-|-|-|-|
|gpt-5.6-terra|measured only in the exact 34,884-token Terra row; otherwise modeled zero-hit conservative|$0.689604|HOLD (modeled $0.898908)|$0.689604|HOLD (modeled $0.873600)|do_nothing|
|claude-fable-5|measured only in the exact 34,884-token Terra row; otherwise modeled zero-hit conservative|HOLD (modeled $3.475590)|HOLD (modeled $11.498910)|HOLD (modeled $3.475590)|HOLD (modeled $10.604670)|HOLD|

Baseline inputs are explicit; sensitivity rows vary each field one at a time.

|Idle|TTL|Hit p/source|Resumptions|Growth|Compaction input/output|Full compacted replay input|Keepalive input/output|
|-|-|-|-|-|-|-|-|
|3600s|1800s|0 / measured V6 Terra|10|0|34,884 / 543|30,666 (88.853% of baseline resume)|34,884 / 0|

## Window ceilings and repeated lifecycles

Each row is a supported single request. 1M and 10M totals are repeated windows, never impossible single prompts.

|Model|Provider|Documented context / modeled input ceiling|1M cycles|10M cycles|Largest-window decision|
|-|-|-|-|-|-|
|gpt-5.6-sol|openai|1,050,000 / 1,049,457|1|10|HOLD|
|gpt-5.6-terra|openai|1,050,000 / 1,049,457|1|10|HOLD|
|gpt-5.6-luna|openai|1,050,000 / 1,049,457|1|10|HOLD|
|gpt-5.5|openai|1,050,000 / 922,000|2|11|do_nothing|
|gpt-5.5-pro|openai|1,050,000 / 922,000|2|11|HOLD|
|gpt-5.4|openai|1,050,000 / 922,000|2|11|do_nothing|
|gpt-5.4-pro|openai|1,050,000 / 922,000|2|11|HOLD|
|gpt-5.4-mini|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5.4-nano|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5.3-codex|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5.2|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5.2-pro|openai|400,000 / 272,000|4|37|HOLD|
|gpt-5.1|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5-mini|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5-nano|openai|400,000 / 272,000|4|37|do_nothing|
|gpt-5-pro|openai|400,000 / 272,000|4|37|HOLD|
|gpt-4.1|openai|1,047,576 / 1,014,808|1|10|do_nothing|
|gpt-4.1-mini|openai|1,047,576 / 1,014,808|1|10|do_nothing|
|gpt-4o-mini|openai|128,000 / 111,616|9|90|do_nothing|
|gpt-5.6-cyber|openai|400,000 / 272,000|4|37|HOLD|
|claude-fable-5|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-mythos-5|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-mythos-preview|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-opus-5|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-opus-4.8|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-opus-4.7|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-opus-4.6|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-opus-4.5|anthropic|1,000,000 / 999,457|2|11|do_nothing|
|claude-sonnet-5|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-sonnet-4.6|anthropic|1,000,000 / 999,457|2|11|HOLD|
|claude-sonnet-4.5|anthropic|1,000,000 / 999,457|2|11|do_nothing|
|claude-haiku-4.5|anthropic|1,000,000 / 999,457|2|11|do_nothing|

## Hybrid win/loss and sensitivity

The machine-readable artifact varies idle duration, TTL, read/write behavior, keepalive input/output, compaction input/output, modeled replay size, expected resumptions, cache-hit probability, and session growth. Terra's 30,666-token V6 replay and the four exact LongMemEval resumed contexts are provider-measured. Fable and every other unmeasured window remain HOLD. Any p>0 row remains modeled sensitivity.

|Model|Dimension examples|Observed decision behavior|
|-|-|-|
|gpt-5.6-terra|p=.25/.5/.75/1 modeled; resumptions 1/2/5/10/20; replay 10/25/50/75/88.85%|Only the exact 30,666-token V6 replay is eligible; alternative replay fractions are sensitivity-only.|
|claude-fable-5|p=0 conservative; 5m/1h TTL; 1.25x/2x writes; 0.1x reads; growth/output sweeps|Compaction is official beta, but replay size and hit rates remain unmeasured, so the decision is HOLD.|

The explicit two-dimensional `hybrid_cases` grid retains hypothetical hybrid wins/losses, but none is promoted when either hit probability or full compacted replay size is unmeasured.

## Current catalog coverage and explicit HOLDs

The catalog is reconciled against the dated official model/pricing pages and the e8f9c5d V6 catalog. Missing cache prices, unsupported compaction, invitation-only access, and deprecated/retired models are listed as HOLD/exclusions rather than silently omitted.

|Class|Models/reason|
|-|-|
|Current calculable|gpt-5.6-sol, gpt-5.6-terra, gpt-5.6-luna, gpt-5.5, gpt-5.4, gpt-5.4-mini, gpt-5.4-nano, gpt-5.3-codex, gpt-5.2, gpt-5.1, gpt-5, gpt-5-mini, gpt-5-nano, gpt-4.1, gpt-4.1-mini, gpt-4o-mini, claude-fable-5, claude-opus-5, claude-opus-4.8, claude-opus-4.7, claude-opus-4.6, claude-opus-4.5, claude-sonnet-5, claude-sonnet-4.6, claude-sonnet-4.5, claude-haiku-4.5|
|Current HOLD|gpt-5.5-pro: official model page says GPT-5.5 Pro has no cached-input discount; cache-priced strategy cells are HOLD; gpt-5.4-pro: official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD; gpt-5.2-pro: official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD; gpt-5-pro: official model page lists input/output pricing but no cached-input price; cache-priced strategy cells are HOLD; gpt-5.6-cyber: official catalog lists GPT-5.6 Cyber; cache price is not separately documented on the model page; claude-mythos-5: official model overview says Mythos 5 is limited/invitation-only; no self-serve access; claude-mythos-preview: official model overview says Mythos Preview is invitation-only; no self-serve cache-priced economics|
|Retired/deprecated excluded|gpt-5.1-codex: official all-models catalog labels this model deprecated; gpt-5.1-codex-max: official all-models catalog labels this model deprecated; gpt-5.1-codex-mini: official all-models catalog labels this model deprecated; gpt-5-codex: official all-models catalog labels this model deprecated; gpt-5.2-codex: official all-models catalog labels this model deprecated; codex-mini-latest: official all-models catalog labels this model deprecated; gpt-4.1-nano: official all-models catalog labels this model deprecated; gpt-4o: official all-models catalog labels this model deprecated; claude-opus-4.1: official pricing marks Opus 4.1 retired on Claude API (Bedrock/Google Cloud exception); claude-sonnet-4: official pricing marks Sonnet 4 retired except partner-cloud exceptions|

## Official primary-source claims (accessed 2026-08-10)

- OpenAI pricing/model catalog: [pricing](https://developers.openai.com/api/docs/pricing), [all models](https://developers.openai.com/api/docs/models/all).
- OpenAI caching: [prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) documents `cached_tokens`, `cache_write_tokens`, GPT-5.6 1.25x writes, and a 30-minute minimum TTL that may be retained longer.
- OpenAI compaction: [guide](https://developers.openai.com/api/docs/guides/compaction) and [standalone endpoint](https://developers.openai.com/api/reference/resources/responses/methods/compact) require a full supported context and return a canonical compacted window.
- OpenAI token counting: [guide](https://developers.openai.com/api/docs/guides/token-counting) documents `POST /v1/responses/input_tokens`, which returns the exact model input count including formatting tokens.
- Anthropic pricing/caching: [pricing](https://platform.claude.com/docs/en/about-claude/pricing) and [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) document 5m writes 1.25x, 1h writes 2x, reads 0.1x, and TTL refresh on reads.
- Anthropic compaction: [beta guide](https://platform.claude.com/docs/en/build-with-claude/compaction) lists Fable/Mythos, Opus 4.6+/5, and Sonnet 4.6/5; Opus/Sonnet 4.5 and Haiku remain HOLD for compaction.

## Evidence boundaries and remaining cache A/B HOLD

Documented guarantees, provider-reported telemetry, modeled assumptions, and unsupported cross-endpoint cache sharing are separate fields in `strategy.json`. The completed LongMemEval run proves provider input/output usage and full resumed-context size for its four checkpoints. It does not prove semantic-answer quality, cache survival after idle, or cache sharing across endpoints.

No cache-survival A/B was run and no keepalive traffic was created. If OpenAI keepalive or compact-plus-keepalive must be promoted later, the remaining evidence gap is a separate preregistered idle A/B that observes provider cache telemetry.

![Strategy cost chart](strategy.svg)
