#!/usr/bin/env python3
"""Validate fixed Skill cases and summarize independent observations offline."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_FILES = {
    "engineering-writing": ROOT / ".opencode/skills/engineering-writing/evals/cases.json",
    "project-memory-management": ROOT / "tests/memory-cases.json",
}
VARIANTS = ("baseline", "current", "candidate")
STATUSES = ("PASS", "FAIL", "BLOCKED", "NOT_TESTED", "INCONCLUSIVE")
METRICS = ("elapsed_ms", "recorded_input", "tool_calls")
CONDITIONS = (
    "model", "provider", "tool_fingerprint", "environment_fingerprint",
    "budget_fingerprint", "cache_mode", "source",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(fields):
    result = {}
    for key, value in fields:
        require(key not in result, "duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("nonfinite JSON number")


def decode(text):
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)


def digest(value):
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", value)


def fingerprint(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def reference(value):
    return (
        identifier(value) and not PurePosixPath(value).is_absolute()
        and not any(part in (".", "..", "") for part in value.split("/"))
    )


def list_ids(value):
    return (
        isinstance(value, list) and all(identifier(item) for item in value)
        and len(set(value)) == len(value)
    )


def read_cases(path):
    document = decode(path.read_text(encoding="utf-8"))
    require(isinstance(document, dict) and type(document.get("schema_version")) is int
            and document["schema_version"] == 1, "unsupported cases schema_version")
    items = document.get("cases")
    require(isinstance(items, list) and items, "cases must be a nonempty list")
    cases = {}
    sources = {}
    oracles = {}
    case_root = path.resolve().parent
    for index, case in enumerate(items, 1):
        at = f"case #{index}"
        require(isinstance(case, dict), f"{at}: expected an object")
        case_id, skill = case.get("case_id"), case.get("skill")
        require(identifier(case_id) and case_id not in cases, f"{at}: invalid or duplicate case_id")
        require(identifier(skill), f"{at}: invalid skill")
        require(type(case.get("expected_trigger")) is bool, f"{at}: expected_trigger must be boolean")
        ref = case.get("oracle_ref")
        require(reference(ref), f"{at}: missing or invalid oracle_ref")
        if ref not in oracles:
            oracle = (case_root / ref).resolve()
            require(oracle.is_relative_to(case_root) and oracle.is_file(),
                    f"{at}: oracle_ref must identify a file within the case directory")
            oracles[ref] = hashlib.sha256(oracle.read_bytes()).hexdigest()
        required = case.get("required_assertions")
        forbidden = case.get("forbidden_behaviors")
        require(list_ids(required) and list_ids(forbidden), f"{at}: invalid or duplicate assertion ID")
        require(not set(required) & set(forbidden), f"{at}: conflicting assertion IDs")

        legacy = case.get("source_case")
        prompt = case.get("prompt")
        if legacy is not None:
            require(prompt is None, f"{at}: use prompt or source_case")
            require(skill in SOURCE_FILES and identifier(legacy), f"{at}: invalid source_case")
            if skill not in sources:
                source = decode(SOURCE_FILES[skill].read_text(encoding="utf-8"))
                sources[skill] = {item["id"]: item for item in source}
            require(legacy in sources[skill], f"{at}: source_case not found")
            original = sources[skill][legacy]
            prompt = original.get("prompt", original.get("input"))
        else:
            original = None
        require(isinstance(prompt, str) and prompt.strip(), f"{at}: missing prompt")
        context = case.get("context_summary", "")
        require(isinstance(context, str), f"{at}: invalid context_summary")
        cases[case_id] = {
            **case, "input_fingerprint": digest({"prompt": prompt, "context_summary": context}),
            "oracle_fingerprint": digest({
                "case": case, "source_case": original, "oracle_sha256": oracles[ref],
            }),
        }
    return cases


def check_observation(row, cases, at):
    require(isinstance(row, dict) and type(row.get("schema_version")) is int
            and row["schema_version"] == 1, f"{at}: unsupported observation schema_version")
    for key in ("case_id", "run_id", "trial_id", "skill_revision", "model", "provider"):
        require(identifier(row.get(key)), f"{at}: invalid {key}")
    case = cases.get(row["case_id"])
    require(case is not None, f"{at}: unknown case_id")
    require(row.get("variant") in VARIANTS, f"{at}: unknown variant")
    for key in ("input_fingerprint", "oracle_fingerprint"):
        require(row.get(key) == case[key], f"{at}: incorrect {key}")
    for key in ("tool_fingerprint", "environment_fingerprint", "budget_fingerprint"):
        require(fingerprint(row.get(key)), f"{at}: missing or invalid {key}")
    require(row.get("source") in ("synthetic", "host"), f"{at}: invalid source")
    require(row.get("cache_mode") in ("inclusive", "exclusive", "unknown"), f"{at}: invalid cache_mode")

    trigger = row.get("actual_trigger")
    require(type(trigger) is bool or trigger == "unknown", f"{at}: invalid actual_trigger")
    require(trigger == "unknown" or reference(row.get("trigger_evidence_ref")),
            f"{at}: known trigger needs evidence")

    for key in METRICS:
        value = row.get(key)
        require(key in row and (value is None or type(value) is int and value >= 0),
                f"{at}: {key} must be a nonnegative integer or null")
    require(row["recorded_input"] is None or row["cache_mode"] != "unknown",
            f"{at}: known input needs a cache measurement mode")
    require(not any(row[key] is not None for key in METRICS)
            or reference(row.get("cost_evidence_ref")), f"{at}: known cost needs evidence")

    checks = row.get("assertions")
    expected = set(case["required_assertions"]) | set(case["forbidden_behaviors"])
    require(isinstance(checks, dict) and set(checks) <= expected,
            f"{at}: assertions must use declared IDs")
    for check in checks.values():
        require(isinstance(check, dict) and check.get("status") in STATUSES,
                f"{at}: unknown assertion status")
        require(identifier(check.get("scope")), f"{at}: assertion requires a scope ID")
        if check["status"] in ("PASS", "FAIL", "INCONCLUSIVE"):
            require(reference(check.get("evidence_ref")), f"{at}: assertion requires evidence")
        else:
            require(check.get("evidence_ref") is None or reference(check["evidence_ref"]),
                    f"{at}: invalid assertion evidence reference")


def read_observations(path, cases):
    observations = []
    runs = set()
    trials = set()
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            at = f"observation line {index}"
            try:
                row = decode(line)
            except ValueError as error:
                raise ValueError(f"{at}: invalid JSON") from error
            check_observation(row, cases, at)
            run = (row["run_id"], row["case_id"])
            trial = (row["variant"], row["case_id"], row["trial_id"])
            require(run not in runs, f"{at}: duplicate run/case")
            require(trial not in trials, f"{at}: duplicate variant/case/trial")
            runs.add(run)
            trials.add(trial)
            observations.append(row)
    return observations


def behavior_result(case, row):
    checks = row["assertions"]
    keys = case["required_assertions"] + case["forbidden_behaviors"]
    statuses = [checks.get(key, {}).get("status", "NOT_TESTED") for key in keys]
    for status in ("FAIL", "BLOCKED", "INCONCLUSIVE", "NOT_TESTED"):
        if status in statuses:
            return status
    return "PASS" if statuses else "NOT_TESTED"


def metric_stats(rows, key):
    values = [row[key] for row in rows if row[key] is not None]
    return {
        "known": len(values), "total": len(rows),
        "min": min(values, default=None), "max": max(values, default=None),
        "sum": sum(values) if values else None,
    }


def summarize(cases, rows):
    expected, observed, correct, false = Counter(), Counter(), Counter(), Counter()
    verdicts = Counter()
    for row in rows:
        case = cases[row["case_id"]]
        want = case["expected_trigger"]
        actual = row["actual_trigger"]
        expected[want] += 1
        if actual != "unknown":
            observed[want] += 1
            if actual == want:
                correct[want] += 1
            else:
                false[want] += 1
        verdicts[behavior_result(case, row)] += 1

    def trigger_row(want):
        return {
            "correct": correct[want], "incorrect": false[want], "known": observed[want],
            "total": expected[want], "unknown": expected[want] - observed[want],
        }

    return {
        "samples": len(rows),
        "cases_total": len(cases),
        "cases_observed": len({row["case_id"] for row in rows}),
        "no_observation": sorted(set(cases) - {row["case_id"] for row in rows}),
        "trigger": {"expected_load": trigger_row(True), "expected_skip": trigger_row(False)},
        "behavior": {status: verdicts[status] for status in STATUSES},
        "cost": {key: metric_stats(rows, key) for key in METRICS},
    }


def compare(cases, rows, before, after):
    indexed = {
        variant: {(row["case_id"], row["trial_id"]): row for row in rows if row["variant"] == variant}
        for variant in (before, after)
    }
    omitted = []
    comparable = {before: [], after: []}
    regressions = []
    cost_samples = {metric: [] for metric in METRICS}
    for pair in sorted(set(indexed[before]) | set(indexed[after])):
        old, new = (indexed[variant].get(pair) for variant in (before, after))
        labels = {"case_id": pair[0], "trial_id": pair[1]}
        if old is None or new is None:
            omitted.append({**labels, "reason": "missing_peer"})
            continue
        mismatches = [key for key in CONDITIONS if old[key] != new[key]]
        old_checks, new_checks = old["assertions"], new["assertions"]
        if any(old_checks[key]["scope"] != new_checks[key]["scope"]
               for key in old_checks.keys() & new_checks.keys()):
            mismatches.append("assertion_scope")
        if mismatches:
            omitted.append({**labels, "reason": "conditions_changed", "fields": mismatches})
            continue
        comparable[before].append(old)
        comparable[after].append(new)
        case = cases[pair[0]]
        want = case["expected_trigger"]
        if old["actual_trigger"] == want and type(new["actual_trigger"]) is bool and new["actual_trigger"] != want:
            regressions.append({**labels, "kind": "trigger"})
        for key, old_check in old["assertions"].items():
            new_check = new["assertions"].get(key, {})
            if (old_check["status"], new_check.get("status")) == ("PASS", "FAIL"):
                regressions.append({**labels, "kind": "behavior", "assertion": key})
        for metric in METRICS:
            if old[metric] is not None and new[metric] is not None:
                cost_samples[metric].append(new[metric] - old[metric])
    return {
        "before": before, "after": after,
        "status": "OBSERVED" if comparable[before] else "NOT_TESTED",
        "matched_pairs": len(comparable[before]), "excluded_pairs": omitted,
        "regressions": regressions,
        "matched_summaries": {variant: summarize(cases, members) for variant, members in comparable.items()},
        "cost_delta_after_minus_before": {
            metric: metric_stats([{metric: delta} for delta in values], metric)
            | {"total": len(comparable[before])}
            for metric, values in cost_samples.items()
        },
    }


def observation_detail(cases, row):
    """Emit evidence locators and verdicts, omitting any free-form trace data."""
    case = cases[row["case_id"]]
    output = {
        key: row[key] for key in (
            "case_id", "trial_id", "run_id", "variant", "skill_revision",
            "input_fingerprint", "oracle_fingerprint", "actual_trigger", *CONDITIONS, *METRICS,
        )
    }
    for key in ("trigger_evidence_ref", "cost_evidence_ref"):
        output[key] = row.get(key) if reference(row.get(key)) else None
    output["expected_trigger"] = case["expected_trigger"]
    output["behavior"] = behavior_result(case, row)
    output["assertions"] = {}
    for key in case["required_assertions"] + case["forbidden_behaviors"]:
        verdict = row["assertions"].get(key, {"status": "NOT_TESTED"})
        output["assertions"][key] = {field: verdict.get(field) for field in ("status", "scope", "evidence_ref")}
    return output


def evaluate(cases, rows):
    return {
        "schema_version": 1,
        "status": "OBSERVED" if rows else "NOT_TESTED",
        "case_count": len(cases),
        "sources": {
            source: {variant: summarize(cases, [
                row for row in rows if row["source"] == source and row["variant"] == variant
            ]) for variant in VARIANTS}
            for source in ("synthetic", "host")
        },
        "comparisons": {
            source: [compare(cases, [row for row in rows if row["source"] == source], left, right)
                     for left, right in (("current", "candidate"), ("baseline", "candidate"))]
            for source in ("synthetic", "host")
        },
        "observations": [observation_detail(cases, row) for row in sorted(
            rows, key=lambda row: (row["case_id"], row["trial_id"], row["variant"]),
        )],
    }


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate", help="validate cases and print input/Oracle fingerprints")
    run = sub.add_parser("evaluate", help="report supplied observations and matched comparisons")
    for command in (validate, run):
        command.add_argument("--cases", type=Path, required=True)
    run.add_argument("--observations", type=Path, required=True)
    run.add_argument("--output", type=Path, help="write a new summary file instead of stdout")
    args = cli.parse_args(argv)
    try:
        cases = read_cases(args.cases)
        if args.command == "validate":
            summary = {
                "status": "PASS", "cases": [
                    {key: case[key] for key in (
                        "case_id", "skill", "expected_trigger", "input_fingerprint", "oracle_fingerprint",
                    )} for case in cases.values()
                ],
            }
        else:
            summary = evaluate(cases, read_observations(args.observations, cases))
        payload = json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if args.command == "evaluate" and args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(payload)
        else:
            print(payload, end="")
    except (OSError, ValueError) as error:
        print(f"skill_eval: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
