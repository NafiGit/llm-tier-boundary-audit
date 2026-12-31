# llm-tier-boundary-audit

## The problem

LiteLLM-style pricing maps store long-context and service-tier prices as separate keys. A request that is both long and Priority needs a combined key such as `input_cost_per_token_above_272k_tokens_priority`. If that key is missing, a cost estimator can fall back to the standard long-context rate, which may be cheaper than the short Priority rate. Then adding one input token makes the estimated cost go down.

A public study of LiteLLM 1.115.0 (https://aicostbudget.com/en/research/long-context-tiered-pricing) reported this for GPT-5.5 Priority with 1000 output tokens and 0 cached tokens:

| Input tokens | Rates used (input / output, USD per 1M) | Estimate (USD) |
|---|---|---|
| 272000 | 12.50 / 75 (short Priority) | 3.47500 |
| 272001 | 10 / 45 (standard long) | 2.76501 |

This tool reads a cost map, prices a request at the threshold and at threshold + 1, and reports drops and missing combined keys. It needs Python 3 only (tested on 3.12), with no dependencies and no network access.

## Screenshots

![Audit finding for the demo GPT-5.5 entry, showing the cost drop and the two missing combined keys.](screenshots/audit-finding.png)

![Scan of the whole demo map, showing one clean model and one finding.](screenshots/audit-scan-all.png)

Demo data only. The screenshots show the sample map described below.

## Demo data

`sample_map.json` is **demo data**. Its `gpt-5.5` entry is built to reproduce the numbers above and omits the combined Priority keys. `demo-clean-model` is invented. Neither is a current price list. To audit real prices, pass your own map.

## Usage

```
$ python3 audit.py --map sample_map.json --model gpt-5.5 --tier priority --threshold 272000 --output-tokens 1000
FINDING  gpt-5.5  tier=priority  threshold=272000  output_tokens=1000
  272000 input tokens: 3.47500 USD
    input  12.5 USD/M  (input_cost_per_token_priority)
    output 75 USD/M  (output_cost_per_token_priority)
  272001 input tokens: 2.76501 USD
    input  10 USD/M  (input_cost_per_token_above_272k_tokens)
    output 45 USD/M  (output_cost_per_token_above_272k_tokens)
  delta: -0.70999 USD  COST DROP
  missing combined keys:
    input_cost_per_token_above_272k_tokens_priority
    output_cost_per_token_above_272k_tokens_priority

checked 1 model/threshold pair(s): 1 finding(s), 0 model(s) skipped, 0 error(s)
```

A model with the combined keys present:

```
$ python3 audit.py --map sample_map.json --model demo-clean-model
CLEAN  demo-clean-model  tier=priority  threshold=272000  output_tokens=1000
  272000 input tokens: 1.10400 USD
    input  4 USD/M  (input_cost_per_token_priority)
    output 16 USD/M  (output_cost_per_token_priority)
  272001 input tokens: 2.200008 USD
    input  8 USD/M  (input_cost_per_token_above_272k_tokens_priority)
    output 24 USD/M  (output_cost_per_token_above_272k_tokens_priority)
  delta: 1.096008 USD
  missing combined keys: none

checked 1 model/threshold pair(s): 0 finding(s), 0 model(s) skipped, 0 error(s)
```

Every model and every threshold found in the keys:

```
python3 audit.py --map sample_map.json --scan-all
python3 audit.py --map sample_map.json --scan-all --json
```

| Option | Meaning |
|---|---|
| `--map FILE` | Cost map (required) |
| `--model NAME` or `--scan-all` | One model, or all of them (one is required) |
| `--tier priority\|standard` | Default `priority` |
| `--threshold N` | With `--model` only. Default is every threshold the model has |
| `--output-tokens N` | Default 1000 |
| `--json` | Machine-readable output. Money and rates are strings to keep exact decimals |

JSON output is `{"exit_code", "results", "skipped", "errors"}`. Each result has `model`, `tier`, `threshold`, `output_tokens`, `at_threshold`, `above_threshold`, `delta_usd`, `cost_drop`, `missing_combined_keys` and `finding`. A fatal error prints `{"exit_code": 1, "error": "..."}`; command-line usage errors print text to stderr only.

## Input format

A JSON object mapping model name to an entry. Values are USD **per token**. Other fields are ignored.

```json
{
  "my-model": {
    "input_cost_per_token": 5e-06,
    "output_cost_per_token": 3e-05,
    "input_cost_per_token_priority": 1.25e-05,
    "output_cost_per_token_priority": 7.5e-05,
    "input_cost_per_token_above_272k_tokens": 1e-05,
    "output_cost_per_token_above_272k_tokens": 4.5e-05,
    "input_cost_per_token_above_272k_tokens_priority": 2e-05,
    "output_cost_per_token_above_272k_tokens_priority": 9e-05
  }
}
```

Thresholds are read from the key names (`272k` means 272000).

## Rate selection

Input and output rates are chosen separately, based on the input token count.

- Above a threshold: combined long + tier, else standard long, else short tier, else base.
- At or below: short tier, else base.
- With several thresholds, the highest one exceeded is tried first.

A combined key counts as missing when the model has a short tier rate for that direction, and also has either a standard long rate for it or a combined key for the other direction.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Clean |
| 2 | Cost drop or missing combined key |
| 1 | Error: unreadable map, bad value, unknown model or threshold, nothing to audit, bad arguments |

A drop is flagged even when all keys exist. In `--scan-all`, a bad entry is reported, the other models are still checked, and the exit code is 1 even if there are findings. Models without threshold keys or without rates for the tier are skipped. JSON output lists them.

## Limits

- This models the fallback order above. It does not run LiteLLM, and a given LiteLLM version may choose rates differently. Treat a finding as a prompt to check your estimator and the provider's price page.
- Only input and output token rates. Cached, cache-write, audio, image, reasoning and per-request costs are ignored.
- Only the `priority` and `standard` tiers, and only `above_<N>k_tokens` thresholds.
- Compares exactly N and N + 1 input tokens with a fixed output count. A drop can depend on the output count.
- It does not check that the prices themselves are correct.

## Tests

```
python3 -m unittest -v test_audit
```
