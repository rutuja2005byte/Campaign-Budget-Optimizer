import csv
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
REPORT = Path(__file__).resolve().parent / "evaluation.md"
TRACES = Path(__file__).resolve().parent / "scored_traces.jsonl"
sys.path.insert(0, str(ROOT / "code"))
import main as planner


def main():
    with (DATA / "marketing_requests.csv").open(newline="", encoding="utf-8") as source:
        requests = {row["case_id"]: row for row in csv.DictReader(source)}
    with OUTPUT.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        plans = list(reader)
        output_fields = reader.fieldnames
    scope_db = sqlite3.connect(DATA / "case_scopes.sqlite")
    scopes = {row[0]: (row[1], bool(row[2]), row[3]) for row in scope_db.execute("SELECT scope_id, case_id, eligible, max_spend_usd FROM case_scopes")}
    limits_db = sqlite3.connect(DATA / "ad_limits.sqlite")
    limits = {}
    for scope_id, ad_id, max_spend, remaining, effective, reported in limits_db.execute("SELECT scope_id, ad_id, max_spend_usd, remaining_capacity, effective_on, reported_on FROM ad_limits"):
        limits.setdefault((scope_id, ad_id), []).append((max_spend, remaining, effective, reported))
    valid_sources = set(requests)
    valid_sources.update(scopes)
    for database, table, field in [
        ("delivery_report.sqlite", "delivery_report", "delivery_id"),
        ("outcome_reports.sqlite", "outcome_reports", "report_id"),
        ("secondary_reports.sqlite", "secondary_reports", "report_id"),
        ("ad_limits.sqlite", "ad_limits", "limit_id"),
        ("ab_tests.sqlite", "ab_tests", "comparison_id"),
        ("video_segment_metrics.sqlite", "video_segment_metrics", "segment_report_id"),
        ("ads.sqlite", "ads", "ad_id"),
    ]:
        connection = sqlite3.connect(DATA / database)
        valid_sources.update(row[0] for row in connection.execute(f"SELECT DISTINCT {field} FROM {table}"))
        connection.close()
    valid_sources.update(f"brief:{row['campaign_id']}" for row in requests.values())
    verdicts = []
    case_counts = Counter(plan.get("case_id") for plan in plans)
    with TRACES.open(encoding="utf-8") as source:
        traces = [json.loads(line) for line in source if line.strip()]
    trace_by_case = {item.get("case_id"): item for item in traces}
    for plan in plans:
        case_id = plan.get("case_id")
        errors = []
        request = requests.get(case_id)
        if request is None:
            errors.append("case_id is not in the scored request file")
            budget = 0
        else:
            budget = float(request["budget_usd"])
        if case_counts.get(case_id) != 1:
            errors.append("case_id is missing or duplicated in output")
        trace = trace_by_case.get(case_id)
        if not trace:
            errors.append("scored decision trace is missing")
        if output_fields != ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]:
            errors.append("output header does not match the required contract")
        try:
            allocations = json.loads(plan["allocations_json"])
            metrics = json.loads(plan["decision_metrics_json"])
            creatives = json.loads(plan["creative_recommendations_json"])
            comparisons = json.loads(plan["comparisons_json"])
            evidence = json.loads(plan["evidence_refs_json"])
            if not all(isinstance(value, list) for value in (allocations, metrics, creatives, comparisons, evidence)):
                errors.append("JSON columns must contain arrays")
            elif not all(isinstance(item, dict) for collection in (allocations, metrics, creatives, comparisons, evidence) for item in collection):
                errors.append("JSON arrays must contain objects")
        except (ValueError, KeyError, TypeError):
            allocations, metrics, creatives, comparisons, evidence = [], [], [], [], []
            errors.append("one or more JSON columns are invalid")
        if trace and trace.get("retrieved_source_ids") != [item.get("source_id") for item in evidence if isinstance(item, dict)]:
            errors.append("scored trace evidence does not match the output citations")
        try:
            unallocated = float(plan["unallocated_budget_usd"])
            allocated = sum(float(item["allocation_usd"]) for item in allocations)
            if abs(allocated + unallocated - budget) > 0.011:
                errors.append("allocations and unallocated budget do not reconcile")
            if unallocated < -0.001 or allocated < -0.001:
                errors.append("budget contains a negative amount")
        except (ValueError, KeyError, TypeError):
            errors.append("budget fields are invalid")
            allocated = 0
        allocation_by_scope = {}
        metric_keys = {(item.get("ad_variant_id"), item.get("scope", {}).get("scope_id")): item for item in metrics if isinstance(item, dict)}
        for reference in evidence:
            if not isinstance(reference, dict) or reference.get("source_id") not in valid_sources:
                errors.append(f"evidence reference is malformed or unknown: {reference.get('source_id') if isinstance(reference, dict) else reference}")
        for item in allocations:
            scope_id = item.get("scope", {}).get("scope_id")
            allocation_by_scope[scope_id] = allocation_by_scope.get(scope_id, 0) + float(item.get("allocation_usd", 0))
            scope = scopes.get(scope_id)
            if not scope or scope[0] != case_id or not scope[1]:
                errors.append(f"allocation uses ineligible or foreign scope {scope_id}")
                continue
            metric = metric_keys.get((item.get("ad_variant_id"), scope_id))
            if not metric:
                errors.append(f"allocation lacks matching decision metrics for {item.get('ad_variant_id')} / {scope_id}")
            elif metric.get("secondary", {}).get("meets_limit") is not True:
                errors.append(f"allocation lacks a confirmed secondary-limit pass for {item.get('ad_variant_id')} / {scope_id}")
            elif metric.get("primary", {}).get("status") not in ("confirmed", "projected"):
                errors.append(f"allocation lacks settled primary evidence for {item.get('ad_variant_id')} / {scope_id}")
            cap = scope[2]
            applicable_limits = [entry for entry in limits.get((scope_id, item.get("ad_variant_id")), []) if entry[2] <= request["as_of"] and entry[3] <= request["as_of"]]
            if applicable_limits:
                latest = max(applicable_limits, key=lambda entry: (entry[3], entry[2]))
                if latest[0] is not None:
                    cap = min(cap, latest[0]) if cap is not None else latest[0]
            if cap is not None and float(item["allocation_usd"]) > float(cap) + 0.01:
                errors.append(f"allocation exceeds available cap for {item.get('ad_variant_id')} / {scope_id}")
        for scope_id, scope_total in allocation_by_scope.items():
            scope = scopes.get(scope_id)
            if scope and scope[2] is not None and scope_total > float(scope[2]) + 0.01:
                errors.append(f"combined allocations exceed scope cap for {scope_id}")
        if request and not plan.get("rationale", "").strip():
            errors.append("rationale is empty")
        verdict = "PASS" if not errors else "FAIL"
        reason = "Evidence references resolve; funded variants have matching metrics and a confirmed secondary-limit pass; budget and eligibility/cap checks pass." if not errors else "; ".join(dict.fromkeys(errors))
        verdicts.append((case_id, verdict, reason))
    missing = sorted(set(requests) - {row[0] for row in verdicts})
    duplicates = len(verdicts) - len({row[0] for row in verdicts})
    sample_requests = list(csv.DictReader((DATA / "sample_marketing_requests.csv").open(newline="", encoding="utf-8")))
    sample_output = {row["case_id"]: row for row in csv.DictReader((DATA / "sample_output.csv").open(newline="", encoding="utf-8"))}
    benchmark_matches = 0
    benchmark_budget_matches = 0
    benchmark_indexes = planner.build_indexes()
    for request in sample_requests:
        generated = planner.plan_case(request, benchmark_indexes)
        expected = sample_output[request["case_id"]]
        normalize = lambda cell: sorted((item["ad_variant_id"], item["scope"]["scope_id"], round(float(item["allocation_usd"]), 2)) for item in json.loads(cell))
        benchmark_matches += normalize(generated["allocations_json"]) == normalize(expected["allocations_json"])
        benchmark_budget_matches += abs(float(generated["unallocated_budget_usd"]) - float(expected["unallocated_budget_usd"])) <= 0.01
    with REPORT.open("w", encoding="utf-8", newline="\n") as target:
        target.write("# Evaluation\n\n")
        target.write("Deterministic checks cover scored-case coverage, JSON parsing, evidence-reference resolution, funded-candidate metric support, secondary-limit passes, budget reconciliation, scope ownership, spend caps, and rationale presence. The official sample plans are also checked for allocation and unallocated-budget agreement. These checks do not establish causal attribution or independently validate visual interpretations.\n\n")
        target.write(f"Scored requests: {len(requests)}; output rows: {len(plans)}; trace rows: {len(traces)}; missing cases: {len(missing)}; duplicate rows: {duplicates}.\n\n")
        target.write(f"Official benchmark: {len(sample_requests)} sample cases; allocation matches: {benchmark_matches}/{len(sample_requests)}; unallocated-budget matches: {benchmark_budget_matches}/{len(sample_requests)}.\n\n")
        target.write("| case_id | verdict | reason |\n|---|---|---|\n")
        for case_id, verdict, reason in verdicts:
            target.write(f"| {case_id} | {verdict} | {reason.replace('|', '/')} |\n")
        if missing:
            target.write("\nMissing case IDs: " + ", ".join(missing) + "\n")
    print(f"Evaluated {len(verdicts)} plans; {sum(row[1] == 'PASS' for row in verdicts)} passed, {sum(row[1] == 'FAIL' for row in verdicts)} failed; {duplicates} duplicates, {len(missing)} missing.")


if __name__ == "__main__":
    main()
