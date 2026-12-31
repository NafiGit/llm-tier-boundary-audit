#!/usr/bin/env python3
"""Audit a LiteLLM-style cost map for cost drops at long-context thresholds.

Exit codes: 0 clean, 2 finding (cost drop or missing combined key), 1 error.
"""

import argparse
import json
import re
import sys
from decimal import Decimal

EXIT_CLEAN, EXIT_ERROR, EXIT_FINDING = 0, 1, 2
KINDS = ("input", "output")
TIERS = ("priority", "standard")
THRESHOLD_KEY = re.compile(
    r"^(?:input|output)_cost_per_token_above_(\d+)k_tokens(?:_priority)?$"
)


class AuditError(Exception):
    pass


def key_name(kind, threshold=None, tier="standard"):
    key = f"{kind}_cost_per_token"
    if threshold is not None:
        key += f"_above_{threshold // 1000}k_tokens"
    if tier != "standard":
        key += f"_{tier}"
    return key


def load_map(path):
    def reject_constant(name):
        raise AuditError(f"non-finite number in map: {name}")

    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(
                handle,
                parse_float=Decimal,
                parse_int=Decimal,
                parse_constant=reject_constant,
            )
    except (OSError, ValueError, RecursionError) as exc:
        raise AuditError(f"cannot read map {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AuditError("map must be a JSON object of model name to entry")
    return data


def rate(entry, key):
    """Return the rate stored under key, or None if absent or null."""
    value = entry.get(key)
    if value is None:
        return None
    if not isinstance(value, Decimal) or value < 0:
        raise AuditError(f"{key} must be a non-negative number, got {value!r}")
    return value


def thresholds(entry):
    found = (THRESHOLD_KEY.match(key) for key in entry)
    return sorted({int(m.group(1)) * 1000 for m in found if m})


def has_tier_rates(entry, tier):
    if tier == "standard":
        return True
    return any(
        key.startswith(("input_cost_per_token", "output_cost_per_token"))
        and key.endswith(f"_{tier}")
        and entry[key] is not None
        for key in entry
    )


def select_rate(entry, kind, tokens, tier):
    """Pick (key, rate) for a request with this many input tokens.

    Above a threshold: combined above+tier, else standard above. If neither
    exists (or no threshold is crossed): tier short, else base.
    """
    candidates = []
    for limit in reversed(thresholds(entry)):
        if tokens > limit:
            candidates.append(key_name(kind, limit, tier))
            candidates.append(key_name(kind, limit))
    candidates.append(key_name(kind, tier=tier))
    candidates.append(key_name(kind))
    for key in candidates:
        value = rate(entry, key)
        if value is not None:
            return key, value
    raise AuditError(f"no usable {kind} rate (missing {key_name(kind)})")


def missing_combined(entry, threshold, tier):
    """Combined keys that should exist because tier and long rates both do."""
    if tier == "standard":
        return []
    missing = []
    for kind, other in (KINDS, KINDS[::-1]):
        combined = key_name(kind, threshold, tier)
        if rate(entry, combined) is not None:
            continue
        has_short_tier = rate(entry, key_name(kind, tier=tier)) is not None
        has_long = (
            rate(entry, key_name(kind, threshold)) is not None
            or rate(entry, key_name(other, threshold, tier)) is not None
        )
        if has_short_tier and has_long:
            missing.append(combined)
    return missing


def money(value):
    """Exact decimal string with at least 5 places."""
    text = f"{value:f}"
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.rstrip('0').ljust(5, '0')}"


def per_million(value):
    text = f"{value * 1_000_000:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def estimate(entry, tokens, output_tokens, tier):
    used = {}
    total = Decimal(0)
    for kind, count in zip(KINDS, (tokens, output_tokens)):
        key, value = select_rate(entry, kind, tokens, tier)
        used[kind] = {"key": key, "usd_per_million": per_million(value)}
        total += value * count
    return total, {"input_tokens": tokens, "rates": used, "total_usd": money(total)}


def audit_threshold(model, entry, threshold, tier, output_tokens):
    total_at, at = estimate(entry, threshold, output_tokens, tier)
    total_above, above = estimate(entry, threshold + 1, output_tokens, tier)
    missing = missing_combined(entry, threshold, tier)
    drop = total_above < total_at
    return {
        "model": model,
        "tier": tier,
        "threshold": threshold,
        "output_tokens": output_tokens,
        "at_threshold": at,
        "above_threshold": above,
        "delta_usd": money(total_above - total_at),
        "cost_drop": drop,
        "missing_combined_keys": missing,
        "finding": drop or bool(missing),
    }


def run_audit(cost_map, tier, output_tokens, model=None, threshold=None):
    """Return (results, skipped, errors). model=None scans every model."""
    scan = model is None
    if not scan and model not in cost_map:
        raise AuditError(f"model not in map: {model}")
    results, skipped, errors = [], [], []
    for name in sorted(cost_map) if scan else [model]:
        entry = cost_map[name]
        try:
            if not isinstance(entry, dict):
                raise AuditError("entry is not a JSON object")
            limits = thresholds(entry)
            if not limits:
                reason = "no long-context threshold keys"
            elif not has_tier_rates(entry, tier):
                reason = f"no {tier} rates"
            else:
                reason = None
            if reason:
                if not scan:
                    raise AuditError(f"nothing to audit: {reason}")
                skipped.append({"model": name, "reason": reason})
                continue
            if threshold is not None:
                if threshold not in limits:
                    known = ", ".join(map(str, limits))
                    raise AuditError(
                        f"no keys for threshold {threshold}; model has: {known}"
                    )
                limits = [threshold]
            results.extend(
                audit_threshold(name, entry, limit, tier, output_tokens)
                for limit in limits
            )
        except AuditError as exc:
            if not scan:
                raise AuditError(f"{name}: {exc}") from exc
            errors.append({"model": name, "error": str(exc)})
    return results, skipped, errors


def format_report(results, skipped, errors):
    lines = []
    for r in results:
        lines.append(
            f"{'FINDING' if r['finding'] else 'CLEAN'}  {r['model']}  "
            f"tier={r['tier']}  threshold={r['threshold']}  "
            f"output_tokens={r['output_tokens']}"
        )
        for side in (r["at_threshold"], r["above_threshold"]):
            lines.append(
                f"  {side['input_tokens']} input tokens: {side['total_usd']} USD"
            )
            for kind in KINDS:
                used = side["rates"][kind]
                lines.append(
                    f"    {kind:<6} {used['usd_per_million']} USD/M  ({used['key']})"
                )
        note = "  COST DROP" if r["cost_drop"] else ""
        lines.append(f"  delta: {r['delta_usd']} USD{note}")
        missing = r["missing_combined_keys"]
        if missing:
            lines.append("  missing combined keys:")
            lines.extend(f"    {key}" for key in missing)
        else:
            lines.append("  missing combined keys: none")
        lines.append("")
    for item in errors:
        lines.append(f"ERROR  {item['model']}: {item['error']}")
    flagged = sum(r["finding"] for r in results)
    lines.append(
        f"checked {len(results)} model/threshold pair(s): {flagged} finding(s), "
        f"{len(skipped)} model(s) skipped, {len(errors)} error(s)"
    )
    return "\n".join(lines)


class Parser(argparse.ArgumentParser):
    # argparse exits 2 on bad usage, which would look like a finding here.
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_ERROR, f"{self.prog}: error: {message}\n")


def non_negative(text):
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser():
    parser = Parser(description=__doc__.splitlines()[0])
    parser.add_argument("--map", required=True, help="cost-map JSON file")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--model", help="audit one model")
    target.add_argument(
        "--scan-all", action="store_true", help="audit every model and threshold"
    )
    parser.add_argument("--tier", choices=TIERS, default="priority")
    parser.add_argument(
        "--threshold",
        type=non_negative,
        help="input-token threshold, e.g. 272000 (default: all for the model)",
    )
    parser.add_argument("--output-tokens", type=non_negative, default=1000)
    parser.add_argument("--json", action="store_true", help="machine output")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.scan_all and args.threshold is not None:
        parser.error("--threshold cannot be used with --scan-all")
    try:
        results, skipped, errors = run_audit(
            load_map(args.map),
            args.tier,
            args.output_tokens,
            model=None if args.scan_all else args.model,
            threshold=args.threshold,
        )
        if not results and not errors:
            raise AuditError(f"nothing to audit ({len(skipped)} model(s) skipped)")
    except (AuditError, ArithmeticError) as exc:
        if args.json:
            print(json.dumps({"exit_code": EXIT_ERROR, "error": str(exc)}, indent=2))
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if errors:
        code = EXIT_ERROR
    elif any(r["finding"] for r in results):
        code = EXIT_FINDING
    else:
        code = EXIT_CLEAN
    if args.json:
        payload = {
            "exit_code": code,
            "results": results,
            "skipped": skipped,
            "errors": errors,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_report(results, skipped, errors))
    return code


if __name__ == "__main__":
    sys.exit(main())
