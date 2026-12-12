#!/usr/bin/env python3
"""Refresh public list prices and export aggregate usage for the Bench leaderboard."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import math
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
OPENAI_MODELS = ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-5.6-sol")
DEEPSEEK = "deepseek-v4.1-flash-1017"
STEP5_GLOBAL = "step-5-global"
PROVIDER_PRICE_URLS = {
    DEEPSEEK: "https://help.aliyun.com/zh/model-studio/deepseek-v4-1-flash",
    STEP5_GLOBAL: "https://platform.stepfun.ai/docs/en/guides/pricing/details.md",
}
QWEN4_MAX = "qwen4-max"
# The pricing page's server-rendered response omits the Qwen cache-rate table.
# The archived Qwen runs used five-minute cache writes.
QWEN4_MAX_PRICE = {
    "currency": "CNY",
    "basis": "bailian_beijing",
    "rates": [{"input": 10.0, "output": 30.0, "cached": 0.5, "write": 12.5}],
    "source": "https://help.aliyun.com/zh/model-studio/model-pricing",
    "fetched_at": "2026-12-01T05:13:13+00:00",
}
ARCHIVES = ("v2026.12.1_recovered", "v2027.01.0_delta", "v2027.02.0_delta")
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens")
COST_FIELDS = (*USAGE_FIELDS, "cache_write_tokens", "codex_unsplit_tokens")
TRACK_DIRS = {"B": "B", "C": "C_functional", "A1": "A1", "A2": "A2"}
LEGACY_SNAPSHOT = ROOT / "examples/snapshots/v2026.12.1.public.json"
ECB_RATES = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
# Archived v2026.12.1 summary.resource_usage.by_track totals, in TRACK_DIRS order.
LEGACY_CODEX_TOTALS = {
    OPENAI_MODELS[0]: (883_693, 1_026_257, 1_204_125, 1_360_052),
    OPENAI_MODELS[1]: (959_311, 1_726_240, 1_082_356, 1_378_054),
}
LEGACY_DSH_TOTALS = (
    (1_950_645, 1_690_446, 65_557_888),
    (3_404_546, 2_903_989, 188_034_176),
    (1_311_633, 769_228, 28_240_640),
    (2_056_663, 1_053_450, 167_182_976),
)


def openai_model(model: str) -> bool:
    return re.fullmatch(r"gpt-[0-9]+(?:\.[0-9]+)*(?:-[a-z0-9]+)*", model) is not None


def price_url(model: str) -> str | None:
    if openai_model(model):
        return f"https://developers.openai.com/api/docs/models/{model}"
    return PROVIDER_PRICE_URLS.get(model)


class VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.in_script_or_style = False

    def handle_starttag(self, tag, attrs) -> None:
        if tag in {"script", "style"}:
            self.in_script_or_style = True

    def handle_endtag(self, tag) -> None:
        if tag in {"script", "style"}:
            self.in_script_or_style = False

    def handle_data(self, data) -> None:
        if not self.in_script_or_style and data.strip():
            self.parts.append(" ".join(data.split()))


def page_text(html: str) -> str:
    parser = VisibleText()
    parser.feed(html)
    return " ".join(parser.parts)


def parse_rates(model: str, html: str) -> dict:
    number = r"([0-9]+(?:\.[0-9]+)?)"
    if openai_model(model):
        pattern = (
            rf"Text tokens Per 1M tokens Input \${number} Cached input \${number} "
            rf"(?:Cache writes \${number} )?Output \${number}(?=\s|$)"
        )
        matches = re.findall(pattern, page_text(html))
        if len(matches) != 1:
            raise ValueError("expected one OpenAI text-token price block")
        input_rate, cached_rate, write_rate, output_rate = matches[0]
        rate = {"input": float(input_rate), "output": float(output_rate), "cached": float(cached_rate)}
        if write_rate:
            rate["write"] = float(write_rate)
        return {
            "currency": "USD", "basis": "openai_standard",
            "rates": [rate],
        }

    if model == STEP5_GLOBAL:
        price_cell = rf" *\\?\${number} *\|"
        row = r"^\| *`step-5-preview` *\| *1M tokens *\|" + price_cell * 3 + r"[ \t]*$"
        matches = re.findall(row, html, flags=re.M)
        if len(matches) != 1:
            raise ValueError("expected one Step 5 Preview pricing row")
        input_rate, cached_rate, output_rate = map(float, matches[0])
        return {
            "currency": "USD", "basis": "stepfun_preview",
            # The cache-miss input price already includes cache writes.
            "rates": [{"input": input_rate, "cached": cached_rate, "output": output_rate, "write": input_rate}],
        }

    section = re.search(
        r'<h3\b[^>]*>\s*<code>deepseek-v4\.1-flash-1017</code>.*?(?=<h[123]\b|$)',
        html, flags=re.S,
    )
    if not section:
        raise ValueError("DeepSeek snapshot pricing section not found")
    table = re.search(
        r'<h4\b[^>]*>\s*华北(?:<span[^>]*></span>)?2（北京）\s*</h4>\s*(<table\b.*?</table>)',
        section[0], flags=re.S,
    )
    if not table:
        raise ValueError("Bailian Beijing pricing table not found")
    body = page_text(table[1])
    rates = []
    for period in ("闲时", "忙时"):
        rates.append({})
        for key, label in (
            ("input", f"输入（{period}）"),
            ("output", f"输出（{period}）"),
            ("cached", f"输入（缓存命中，{period}）"),
        ):
            matches = re.findall(rf"{re.escape(label)} {number} 每百万\s*tokens\b", body)
            if len(matches) != 1:
                raise ValueError(f"expected a single Bailian price for {label}")
            rates[-1][key] = float(matches[0])
    return {"currency": "CNY", "basis": "bailian_beijing", "rates": rates}


def valid_price(price: object) -> bool:
    if not isinstance(price, dict) or not all(isinstance(price.get(key), str) for key in ("source", "fetched_at")):
        return False
    basis = price.get("basis")
    if (basis, price.get("currency")) not in (
        ("openai_standard", "USD"), ("bailian_beijing", "CNY"), ("stepfun_preview", "USD"),
    ):
        return False
    rates = price.get("rates")
    allowed_lengths = (1, 2) if basis == "bailian_beijing" else (1,)
    return isinstance(rates, list) and len(rates) in allowed_lengths and all(
        isinstance(row, dict) and {"input", "output", "cached"} <= row.keys() and all(
            type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in row.values()
        )
        for row in rates
    )


def fetch_price(model: str, url: str) -> dict:
    with urlopen(url, timeout=10) as response:
        html = response.read(4_000_001)
    if len(html) > 4_000_000:
        raise ValueError("pricing page exceeds the size limit")
    price = parse_rates(model, html.decode("utf-8"))
    price.update(source=url, fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if not valid_price(price):
        raise ValueError("invalid pricing values")
    return price


def recent_price(price: dict) -> bool:
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(price["fetched_at"])
    except (ValueError, TypeError):
        return False
    return not price.get("stale") and timedelta(0) <= age < timedelta(days=1)


def refresh_prices(previous: dict, models: Iterable[str], *, reuse_recent: bool = False) -> dict:
    prices = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetches = {}
        for model in sorted(set(models)):
            if model == QWEN4_MAX:
                prices[model] = QWEN4_MAX_PRICE
                continue
            url = price_url(model)
            if url is None:
                continue
            cached = previous.get(model)
            if not valid_price(cached) or cached["source"] != url:
                cached = None
            if reuse_recent and cached and recent_price(cached):
                prices[model] = cached
            else:
                fetches[model] = (pool.submit(fetch_price, model, url), cached)
        for model, (fetch, cached) in fetches.items():
            try:
                prices[model] = fetch.result()
            except (OSError, ValueError) as exc:
                print(f"Price refresh for {model}: {exc}", file=sys.stderr)
                if cached:
                    prices[model] = {**cached, "stale": True}
    return prices


def refresh_cny_to_usd(previous: dict | None) -> dict | None:
    try:
        with urlopen(ECB_RATES, timeout=10) as response:
            xml = ElementTree.fromstring(response.read(32_768))
        day = next(element for element in xml.iter() if "time" in element.attrib)
        rates = {row.attrib["currency"]: float(row.attrib["rate"]) for row in day}
        rate = rates["USD"] / rates["CNY"]
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("invalid conversion rate")
        return {"rate": rate, "date": day.attrib["time"]}
    except (OSError, ValueError, KeyError, StopIteration, ZeroDivisionError, ElementTree.ParseError) as exc:
        print(f"Exchange rate refresh: {exc}", file=sys.stderr)
        return previous


def archived_usage(vault: Path, archives: tuple[str, ...], model: str, track: str, task_id: str) -> dict | None:
    if model == "gpt-6.2-sol" and track == "C":
        rerun_path = (
            vault / "v2027.02.0_active_rerun" / "gpt-6.2-sol@xhigh-track-c"
            / "items" / "C" / task_id / "usage" / "C_functional" / f"{task_id}.usage.json"
        )
        if rerun_path.is_file():
            try:
                usage = json.loads(rerun_path.read_text(encoding="utf-8"))
                if (
                    isinstance(usage, dict)
                    and usage.get("source") == "codex_cli_split"
                    and all(type(usage.get(field)) is int and usage[field] >= 0 for field in USAGE_FIELDS)
                ):
                    writes = usage.get("cache_write_tokens", 0)
                    if type(writes) is int and 0 <= writes <= usage["input_tokens"]:
                        return {**usage, "cache_write_tokens": writes}
            except (OSError, ValueError):
                pass
    for archive in reversed(archives):
        path = vault / archive / model / "usage" / TRACK_DIRS[track] / f"{task_id}.usage.json"
        if not path.is_file():
            continue
        try:
            usage = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(usage, dict):
            continue
        if model in OPENAI_MODELS and usage.get("source") == "codex_cli":
            total = usage.get("total_tokens")
            if type(total) is int and total >= 0:
                return {"codex_unsplit_tokens": total}
        expected_source = "dsh_session" if model == DEEPSEEK else "codex_cli_split"
        if (
            usage.get("source") == expected_source
            and all(type(usage.get(field)) is int and usage[field] >= 0 for field in USAGE_FIELDS)
        ):
            writes = usage.get("cache_write_tokens", 0)
            if type(writes) is int and 0 <= writes <= usage["input_tokens"] and (model != DEEPSEEK or writes == 0):
                return {**usage, "cache_write_tokens": writes}
    return None


def complete_legacy_usage(model: str, records: dict, legacy_roster: set) -> None:
    """Distribute each archived track's remaining usage across its unrecorded items."""
    for index, track in enumerate(TRACK_DIRS):
        keys = [key for key in legacy_roster if key[0] == track]
        missing = [key for key in keys if records.get(key) is None]
        if not missing:
            continue
        present = [records[key] for key in keys if records.get(key) is not None]
        if model in LEGACY_CODEX_TOTALS:
            recorded = sum(
                row.get("codex_unsplit_tokens", row.get("input_tokens", 0) + row.get("output_tokens", 0))
                for row in present
            )
            remaining = {"codex_unsplit_tokens": LEGACY_CODEX_TOTALS[model][index] - recorded}
        else:
            remaining = {
                field: total - sum(row[field] for row in present)
                for field, total in zip(USAGE_FIELDS, LEGACY_DSH_TOTALS[index])
            }
        if all(value >= 0 for value in remaining.values()):
            share = {field: value / len(missing) for field, value in remaining.items()}
            records.update(dict.fromkeys(missing, share))


def export_usage(snapshot: dict, vault: Path, archives: tuple[str, ...]) -> dict:
    usage = {}
    entries = snapshot["entries"]
    version = snapshot["snapshot_version"]
    active_entries = [entry for entry in entries if not entry.get("retired")]
    legacy_entries = json.loads(LEGACY_SNAPSHOT.read_text(encoding="utf-8"))["entries"]
    legacy_roster = {(entry["track"], entry["task_id"]) for entry in legacy_entries}
    full_roster = {(entry["track"], entry["task_id"]) for entry in entries}
    records = {}
    for model in (*LEGACY_CODEX_TOTALS, DEEPSEEK):
        model_records = {
            (track, task_id): archived_usage(vault, archives, model, track, task_id)
            for track, task_id in full_roster | legacy_roster
        }
        complete_legacy_usage(model, model_records, legacy_roster)
        records[model] = model_records

    for board, roster in (
        (f"{version}-active", active_entries),
        (version, entries),
    ):
        usage[board] = {}
        for model, model_records in records.items():
            usage[board][model] = {}
            for group, tracks in (
                ("all", TRACK_DIRS), ("B", ("B",)), ("C", ("C",)), ("A2", ("A1", "A2")),
            ):
                selected = [
                    model_records[entry["track"], entry["task_id"]]
                    for entry in roster if entry["track"] in tracks
                ]
                complete = [record for record in selected if record is not None]
                usage[board][model][group] = {
                    "covered": len(complete),
                    "total": len(selected),
                    **{
                        field: sum(record.get(field, 0) for record in complete)
                        for field in COST_FIELDS
                    },
                }
    return usage


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(payload, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--vault", type=Path, default=ROOT.parent / "bench-eval-vault")
    parser.add_argument(
        "--snapshot", type=Path, default=ROOT / "examples/snapshots/v2027.02.0.public.json",
    )
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    if snapshot.get("view") != "public":
        parser.error("a public snapshot is required")
    try:
        previous = json.loads(args.out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    usage = previous.get("usage", {})
    archives = tuple(dict.fromkeys((*ARCHIVES, f"{snapshot['snapshot_version']}_delta")))
    if any((args.vault / archive).is_dir() for archive in archives):
        usage = export_usage(snapshot, args.vault, archives)
    with ThreadPoolExecutor(max_workers=2) as pool:
        exchange = pool.submit(refresh_cny_to_usd, previous.get("cny_to_usd"))
        prices = refresh_prices(previous.get("prices", {}), (*OPENAI_MODELS, *PROVIDER_PRICE_URLS, QWEN4_MAX))
        cny_to_usd = exchange.result()
    write_json(args.out, {"prices": prices, "usage": usage, "cny_to_usd": cny_to_usd})
    print(f"Model prices: {len(prices)} available")


if __name__ == "__main__":
    main()
