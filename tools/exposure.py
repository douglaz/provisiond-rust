#!/usr/bin/env python3
"""W11 synthetic outage worksheet. PRV-13/13a/44/45 describe the contract inputs."""

import argparse
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from math import ceil
from pathlib import Path
import re
import sys


HOURS = (1, 6, 24, 72)
CATEGORIES = {
    "credential_recovery": "Credential recovery",
    "quarantined_operations": "Quarantined operations",
    "delayed_funding_or_credits": "Delayed funding or credits",
    "unresolved_work": "Unresolved work",
}
TABLE_START = "<!-- exposure:begin -->"
TABLE_END = "<!-- exposure:end -->"


def number(value, field):
    try:
        if type(value) not in (str, int, Decimal):
            raise ValueError
        decimal = Decimal(value)
        if not decimal.is_finite() or decimal < 0:
            raise ValueError
        return Fraction(decimal)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field}: expected a finite non-negative number") from None


def count(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field}: expected a non-negative integer")
    return value


def read_input(path):
    # Nonstandard JSON NaN/Infinity reach the field validator with their field names.
    return json.loads(path.read_text(), parse_float=Decimal, parse_constant=Decimal)


def effective_hour(entry, field):
    value = entry["effective_hour"]
    return None if value is None else number(value, f"{field}.effective_hour")


def inputs(data):
    hours = data["scenarios"]["hours"]
    if not isinstance(hours, list) or any(type(hour) is not int or hour not in HOURS for hour in hours):
        raise ValueError(f"scenarios.hours: unknown scenario in {hours!r}")
    if tuple(hours) != HOURS:
        raise ValueError(f"scenarios.hours: expected {list(HOURS)} in that order")

    fleet = {}
    for name, item in data["fleet"].items():
        field = f"fleet.{name}"
        if not isinstance(item.get("billing"), dict):
            raise ValueError(f"{field}.billing: missing billing rule")
        billing = item["billing"]
        mode = billing.get("rule")
        if mode not in ("elapsed", "whole_unit"):
            raise ValueError(f"{field}.billing.rule: unknown billing rule {mode!r}")
        unit = number(billing["unit_hours"], f"{field}.billing.unit_hours")
        if (mode == "whole_unit") != (unit > 0):
            raise ValueError(f"{field}.billing.unit_hours: whole_unit requires a positive unit and elapsed requires zero")
        pricing = item["pricing"]
        currency = pricing["currency"]
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError(f"{field}.pricing.currency: expected three uppercase letters")
        period = number(pricing["rate_period_hours"], f"{field}.pricing.rate_period_hours")
        if period == 0:
            raise ValueError(f"{field}.pricing.rate_period_hours: expected a positive period")
        parent = item.get("attached_to")
        amount_key = "count" if parent is None else "per_machine"
        fleet[name] = {
            "currency": currency,
            "hourly_rate": number(pricing["rate_minor"], f"{field}.pricing.rate_minor") / period,
            "fee": number(pricing["fixed_fee_minor"], f"{field}.pricing.fixed_fee_minor"),
            "fee_due": number(pricing["fee_due_hour"], f"{field}.pricing.fee_due_hour"),
            "unit": unit,
            "floor": number(billing["first_unit_floor_minor"], f"{field}.billing.first_unit_floor_minor"),
            "scheduled": effective_hour(item["scheduled_stop"], f"{field}.scheduled_stop"),
            "parent": parent,
            "amount": count(item[amount_key], f"{field}.{amount_key}"),
        }
    for name, item in fleet.items():
        parent = item["parent"]
        if parent is not None and (parent not in fleet or fleet[parent]["parent"] is not None):
            raise ValueError(f"fleet.{name}.attached_to: unknown machine kind {parent!r}")
    normal_stops = {}
    for name, stop in data["normal_schedule"].items():
        if name not in fleet:
            raise ValueError(f"normal_schedule.{name}: resource absent from fleet")
        normal_stops[name] = effective_hour(stop, f"normal_schedule.{name}")

    sizes = data["pilot_sizes"]["counts"]
    if not isinstance(sizes, list) or not sizes or any(count(n, "pilot_sizes.counts") == 0 for n in sizes):
        raise ValueError("pilot_sizes.counts: expected positive machine counts")
    machines = [name for name, item in fleet.items() if item["parent"] is None]
    if not machines:
        raise ValueError("fleet: at least one machine kind is required")

    disruption = {}
    for key in CATEGORIES:
        entry = data["disruption"][key]
        observed = entry["duration_from"]
        seconds = None
        if observed != "scenario_hours":
            measurement = data["measurements"][observed]["seconds"]
            if measurement is not None:
                seconds = number(measurement, f"measurements.{observed}.seconds")
        disruption[key] = (count(entry["count"], f"disruption.{key}.count"), observed, seconds)
    return hours, fleet, normal_stops, sizes, machines, disruption


def cost(item, hours, *stops):
    # PRV-13/45: each subject has its own effective stop. PRV-44: model the
    # selected contract's elapsed/whole units and the first unit's price floor.
    elapsed = min((hours, *(stop for stop in stops if stop is not None)))
    # PRV-13b and LDG-38: only a machine owes the prepaid first unit at an onset stop.
    fee = item["fee"] if item["fee_due"] == 0 or item["fee_due"] < elapsed else 0
    rate, unit, floor = item["hourly_rate"], item["unit"], item["floor"]
    if not unit:
        running = floor + elapsed * rate
    elif elapsed or item["parent"] is None:
        unit_price = unit * rate
        subsequent_units = max(0, ceil(elapsed / unit) - 1)
        running = max(floor, unit_price) + subsequent_units * unit_price
    else:
        running = floor
    return running + fee


def money(fleet, normal_stops, hours, machine_counts):
    gross, normal = {}, {}
    for name, item in fleet.items():
        if item["parent"] is None:
            quantity = machine_counts.get(name, 0)
        else:
            quantity = machine_counts.get(item["parent"], 0) * item["amount"]
        if quantity == 0:
            continue
        currency, scheduled = item["currency"], item["scheduled"]
        gross[currency] = gross.get(currency, 0) + quantity * cost(item, hours, scheduled)
        normal[currency] = normal.get(currency, 0) + quantity * cost(item, hours, scheduled, normal_stops.get(name))
    return {
        "gross_minor": {currency: ceil(value) for currency, value in gross.items()},
        "incremental_minor": {currency: ceil(value - normal[currency]) for currency, value in gross.items()},
    }


def calculate(data):
    hours, fleet, normal_stops, sizes, machines, disruption = inputs(data)
    inventory = {name: fleet[name]["amount"] for name in machines}
    scenarios = []
    for hour in hours:
        impacts = {}
        for key, (quantity, source, seconds) in disruption.items():
            duration = hour * 3600 if source == "scenario_hours" else seconds
            impacts[key] = {
                "count": quantity,
                "duration_seconds": "unknown" if duration is None else ceil(duration),
            }
        scenarios.append({"hours": hour, **money(fleet, normal_stops, Fraction(hour), inventory), "disruption": impacts})
    pilot = [
        {"kind": name, "machines": quantity, "hours": hour,
         **money(fleet, normal_stops, Fraction(hour), {name: quantity})}
        for hour in hours for name in machines for quantity in sizes
    ]
    return {"scenarios": scenarios, "pilot_comparisons": pilot}


def format_money(amounts):
    return ", ".join(f"{value} {currency}" for currency, value in sorted(amounts.items())) or "0"


def render(result):
    lines = [
        "| Outage (h) | Gross provider cost (native minor units) | Incremental outage cost (native minor units) |",
        "|---:|---:|---:|",
    ]
    for row in result["scenarios"]:
        lines.append(f"| {row['hours']} | {format_money(row['gross_minor'])} | {format_money(row['incremental_minor'])} |")
    lines.extend([
        "",
        "| Outage (h) | Customer-visible disruption | Count | Duration per item (s) |",
        "|---:|---|---:|---:|",
    ])
    for row in result["scenarios"]:
        for key, impact in row["disruption"].items():
            lines.append(f"| {row['hours']} | {CATEGORIES[key]} | {impact['count']} | {impact['duration_seconds']} |")
    lines.extend([
        "",
        "| Outage (h) | Machine kind | Machines | Gross (native minor units) | Incremental (native minor units) |",
        "|---:|---|---:|---:|---:|",
    ])
    for row in result["pilot_comparisons"]:
        lines.append(f"| {row['hours']} | {row['kind']} | {row['machines']} | {format_money(row['gross_minor'])} | {format_money(row['incremental_minor'])} |")
    return "\n".join(lines) + "\n"


def normalize(text):
    return text.strip("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--output", type=Path, default=Path("evidence/w11/exposure.json"))
    parser.add_argument("--check-page", type=Path, help="compare tables without writing a result")
    args = parser.parse_args()
    try:
        result = calculate(read_input(args.inputs))
        tables = render(result)
        if args.check_page:
            page = args.check_page.read_text()
            if page.count(TABLE_START) != 1 or page.count(TABLE_END) != 1:
                raise ValueError("page: expected one pair of exposure table markers")
            _, _, marked = page.partition(TABLE_START)
            actual, end, _ = marked.partition(TABLE_END)
            if not end or normalize(actual) != normalize(tables):
                raise ValueError("page: exposure tables differ from calculator output")
        else:
            args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
            sys.stdout.write(tables)
    except KeyError as error:
        parser.exit(1, f"exposure: missing input {error}\n")
    except (OSError, TypeError, ValueError) as error:
        parser.exit(1, f"exposure: {error}\n")


if __name__ == "__main__":
    main()
