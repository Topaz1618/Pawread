# Model pool

The models Pawread can call, and what was actually measured about them.

This file records **measurements**, not intentions. A model is only listed as
usable if a real call was made against it and the response was checked.

## Measured availability

Full sweep on **2026-12-05** — all 195 models from the catalogue, each called
once against both endpoints.

| Outcome | Count |
|---|---|
| Callable on the native endpoint | 39 |
| Callable on the OpenAI-compatible endpoint only | 47 |
| **Total usable** | **86** |
| Free quota exhausted | 1 (`qwen-flash`, both endpoints) |

The 109 remaining failures: product not enabled (21), `Model not exist` (19),
no permission (4), `Authorization failed` (4), rate limited (1), and assorted
`url error` (60).

Raw results: `logs/model_probe.json`.

## Tiers

Models are grouped into tiers. Select one with `--tier` or the
`PAWREAD_LLM_TIER` environment variable.

| Tier | Models | Output price / 1M tokens |
|---|---|---|
| `test` | `qwen-flash-2025-07-28`, `qwen3-coder-flash-2025-07-28` | $1.5 |
| `standard` | `qwen-plus` and six snapshots | $2.0 |
| `quality` | `deepseek-v4-flash-0731` | $4.5 |
| `quality` | `qwen-max`, `qwen-max-longcontext` | $9.6 |
| `quality` | `deepseek-v4-pro-0813` | $13.5 |
| `quality` | `deepseek-v4-pro`, `glm-5`, `glm-5.1`, `glm-5.2` | $24.0 |
| `max` | `qwen3.7-max` and three snapshots | $36.0 |
| `compat_only` | `qwen4-max`, `qwen3.7-plus`, `qwen3.5-plus-2026-02-15`, … | — |
| `character` | `qwen-plus-character`, `qwen-flash-character`, … | — |

The machine-readable version is [`data/model_pool.json`](../data/model_pool.json).

Use `test` while you are tuning, `standard` for normal work, `quality` for
long-form reading tasks, and `max` only when the result has to be as good as
the model can make it.

`standard` is the **default**. The `test` tier's `qwen-flash` quota is
exhausted, so defaulting to `test` means every call first hits a 403 and then
degrades. The tier degradation in `pawread/llm.py` handles it, but paying the
failed request each time is wasteful.

## Endpoints

| Purpose | Endpoint |
|---|---|
| Search, structured output | `https://dashscope.aliyuncs.com/api/v1/services/aigc/text-generation/generation` |
| Model catalogue | `https://dashscope.aliyuncs.com/api/v1/models` (paginated, 200 per page) |
| OpenAI-compatible | `https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions` |

**Search only works on the native endpoint.** On the OpenAI-compatible
endpoint, `extra_body.enable_search` is silently ignored — no error is raised,
but the model states that it cannot search, and `usage.plugins.search` is
missing from the response. This cost real time to find: the first round of
testing concluded that none of the models had network access, and switching to
the native endpoint produced real search results immediately.

**The native endpoint rejects 47 otherwise-usable models** with
`400 url error`. `qwen4-max`, `qwen3.7-plus`, and `qwen3.5-plus` are all in
this group — some of the newest and strongest models. `pawread/llm.py` falls
back to the OpenAI-compatible endpoint when it sees `url error`, so those
models are reachable without any configuration.

The fallback costs the search capability. That is not a problem today: no
call site in the project passes `search=True` (`grep 'search=True'` returns
nothing). Reading, title normalisation, and note merging all work on local
content.

## Reasoning models need headroom

`qwen4-max` is a reasoning model. Its response splits into `reasoning_content`
and `content`, and the reasoning tokens are billed against `max_tokens`:

```json
"completion_tokens_details": {"reasoning_tokens": 80}
```

With `max_tokens=40` the reasoning consumed the entire budget and `content`
came back empty. With `max_tokens=500` the same call returned the expected
answer. Any model in the `qwen4`/`qwen3.7` family needs a generous
`max_tokens`.

## Cost per book

Reading one full book at the `standard` tier costs on the order of half a
million tokens. At the `test` tier, reading only the first few chapters of a
book costs roughly a tenth of that.

Free quota is 1M tokens per model, so one full book fits comfortably within a
single model's free allowance.

## Availability

A model that is absent from the catalogue's `features` field is not
necessarily callable, and a model that is present is not necessarily enabled
for your account. **Availability must be measured with a real call** — the
catalogue metadata is not a reliable signal.

## Reproducing the measurement

```bash
# Fetch the full catalogue
curl -s -H "Authorization: Bearer $DASHSCOPE_API_KEY" \
  "https://dashscope.aliyuncs.com/api/v1/models?page_no=1&page_size=200"

# Probe which models actually answer
python3 -c "import json; print(json.load(open('logs/model_probe.json')))"
```

The raw artifacts are written to `logs/` and are not committed:

| File | Contents |
|---|---|
| `logs/bailian_models.json` | The full catalogue metadata |
| `logs/model_probe.json` | The measured availability of each candidate |
