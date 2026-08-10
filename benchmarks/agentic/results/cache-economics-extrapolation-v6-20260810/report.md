# Cache economics — V6 offline extrapolation

**Recommendation:** use the conservative **zero-hit** checkpoint. V6 measured `cached_tokens=0`; the 34,884-input checkpoint costs $0.076284, and measured 11.15% input reduction saves $0.007694 per post-expiry resume (integer break-even: **10 resumes**).

No provider calls, credentials, transcript/request/message-body reads, or content inspection are used. Prices are a dated Standard/global snapshot.
The machine-readable JSON matrix carries per-case checkpoint economics for every priced window, including Anthropic 5m and 1h variants.

## Measured V6 replay

|Fact|Value|
|-|-|
|Checkpoint input/output|34,884 / 543 tokens|
|Checkpoint read/write|0 / 0 tokens|
|Checkpoint cost|$0.076284|
|Baseline → adaptive resume input|34,513 → 30,666 (11.15% reduction)|
|Immediately prior warm request input/read|34,912 / 23,296 tokens|
|Modeled partial ratio|23,296/34,884 = 0.667813324|

## Checkpoint case comparison (measured 35k)

|Case|Ordinary|Read|Write|Cost|
|-|-|-|-|-|
|zero_hit|34884|0|0|$0.076284|
|measured_partial_read|11588|23296|0|$0.034351|
|full_read|0|34884|0|$0.013493|
|fresh_write|11588|0|23296|$0.087932|

## Cross-provider 35k economics

|Model / price group|Zero-hit cost|Measured reduction BE|Claim|Economics|
|-|-|-|-|-|
|GPT-5.6 Sol|$0.190710|10|official_family_modeled|calculable|
|GPT-5.6 Terra|$0.076284|10|v6_proved|calculable|
|GPT-5.6 Luna|$0.007628|10|official_family_modeled|calculable|
|Claude Fable/Mythos 5|$0.375990|10|official_compaction_modeled|calculable|
|Claude Opus 5/4.8/4.7/4.6|$0.187995|10|official_compaction_modeled|calculable|
|Claude Sonnet 5|$0.075198|10|official_compaction_modeled|calculable|
|Claude Sonnet 4.6|$0.112797|10|official_compaction_modeled|calculable|

## Largest supported window

|Model / price group|Effective input|Zero-hit cost|Measured reduction BE|
|-|-|-|-|
|GPT-5.6 Sol|922000|$9.244435|9|
|GPT-5.6 Terra|922000|$3.697774|9|
|GPT-5.6 Luna|922000|$0.369777|9|
|Claude Fable/Mythos 5|999457|$10.021720|9|
|Claude Opus 5/4.8/4.7/4.6|999457|$5.010860|9|
|Claude Sonnet 5|999457|$2.004344|9|
|Claude Sonnet 4.6|999457|$3.006516|9|

## Anthropic 5m vs 1h fresh write (35k)

The 1h write rate is 2× base input (not 2× the 5m write rate).

|Price group|5m fresh write|1h fresh write|
|-|-|-|
|Claude Fable/Mythos 5|$0.434230|$0.608950|
|Claude Opus 5/4.8/4.7/4.6|$0.217115|$0.304475|
|Claude Sonnet 5|$0.086846|$0.121790|
|Claude Sonnet 4.6|$0.130269|$0.182685|

## Reduction and break-even curve (Terra)

|Reduction|Compacted input|Savings/resume|BE resumes|
|-|-|-|-|
|11.15%|30,666|$0.007694|10|
|25.00%|25,885|$0.017256|5|
|50.00%|17,257|$0.034512|3|
|75.00%|8,628|$0.051770|2|
|90.00%|3,451|$0.062124|2|
|97.00%|1,035|$0.066956|2|

![Break-even curve](break_even.svg)

## Terra window and 10M summary

GPT-5.6 Terra has a 922,000 max-input ceiling; a requested 1M OpenAI input is HOLD and never priced. Anthropic 1M rows use context minus output.

|Window|Zero-hit checkpoint|Measured reduction BE|
|-|-|-|
|34,884 → 34,884|$0.076284|10|
|100,000 → 100,000|$0.206516|10|
|200,000 → 200,000|$0.406516|10|
|500,000 → 500,000|$2.009774|10|
|ceiling → 922,000|$3.697774|9|

|Cycle window|Full cycles|Remainder|10M checkpoint cost|11.15%-ratio net @10|
|-|-|-|-|-|
|34,884|286|23,176|$21.870092|$0.420928|
|100,000|100|0|$20.651600|$1.642400|
|200,000|50|0|$20.325800|$1.967200|
|500,000|20|0|$40.195480|$4.390920|
|922,000|10|780,000|$40.107514|$4.478606|

## Deployment claim vs calculable economics

|Model|Capability claim|Economics|
|-|-|-|
|gpt-5.6-sol|official_family_modeled|calculable|
|gpt-5.6-terra|v6_proved|calculable|
|gpt-5.6-luna|official_family_modeled|calculable|
|gpt-5.5-pro|inferred_hold|partial_price_hold|
|gpt-5.3-codex|inferred_hold|price_hold|
|claude-fable-5|official_compaction_modeled|calculable|
|claude-mythos-5-preview|official_compaction_modeled|price_hold|
|claude-opus-5|official_compaction_modeled|calculable|
|claude-sonnet-5|official_compaction_modeled|calculable|
|claude-sonnet-4.6|official_compaction_modeled|calculable|
|claude-haiku-4.5|excluded|price_hold|

## Deployment claim HOLD / exclusions

|Model|Claim status|Economics|Reason|
|-|-|-|-|
|gpt-5.5|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.5-pro|HOLD|partial_price_hold|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.4|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.4-mini|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.4-nano|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.4-pro|HOLD|partial_price_hold|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.3-codex|HOLD|price_hold|Official price is unavailable; model-specific support is also not V6-proved.|
|gpt-5.2|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.2-pro|HOLD|partial_price_hold|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.1|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5-mini|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5-nano|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5-pro|HOLD|partial_price_hold|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-4.1|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-4.1-mini|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-4.1-nano|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-4o|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-4o-mini|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|gpt-5.1-codex-max|HOLD|price_hold|Codex model price is unavailable; standalone support is not V6-proved.|
|gpt-5.6-cyber|HOLD|calculable|Model-specific standalone prompt-cache support is not V6-proved.|
|claude-mythos-5-preview|HOLD|price_hold|Official price/rate unavailable for one or more cells.|
|claude-haiku-4.5|EXCLUDED|price_hold|Official price/rate unavailable for one or more cells.|

## Formulas and assumptions

- `checkpoint = ordinary input + cache read/write bins + output`.
- `savings = baseline uncached input cost − compacted uncached input cost`; pricing tier is re-evaluated for each input independently.
- `net(N) = N × savings − checkpoint`; `BE = ceil(checkpoint / savings)` and is the minimum integer with non-negative net.
- Capability/deployment claims are separate from calculable economics; a claim HOLD does not suppress a priced cell, while missing rates or limits produce cell-level HOLD.
- OpenAI GPT-5.6 long tier applies to input/read/write above 272k (2×) and output (1.5×). Anthropic has no long surcharge; its 1M context is total context.
- Anthropic 1h fresh-write rate is 2× base input; 5m/1h compaction iteration bins are modeled, not V6-measured.
- Anthropic US-only 1.1× pricing is a secondary sensitivity; the primary matrix uses global routing.

## Sources

- [OpenAI pricing](https://developers.openai.com/api/docs/pricing), [model catalog](https://developers.openai.com/api/docs/models/all), [prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching), [compaction](https://developers.openai.com/api/docs/guides/compaction), [compact API reference](https://developers.openai.com/api/reference/resources/responses/methods/compact)
- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing), [model overview](https://platform.claude.com/docs/en/about-claude/models/overview), [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [compaction](https://platform.claude.com/docs/en/build-with-claude/compaction)
