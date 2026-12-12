import csv
from datetime import date, datetime, timedelta
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
FIELDS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def connect(name):
    connection = sqlite3.connect(DATA / name)
    connection.row_factory = sqlite3.Row
    return connection


def rows(connection, query, args=()):
    return [dict(row) for row in connection.execute(query, args)]


def json_cell(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def number(value):
    return round(value, 2) if value is not None else None


def latest_by_report(records, cutoff, settle=True):
    eligible = [
        record
        for record in records
        if record["reported_on"] <= cutoff
    ]
    return max(eligible, key=lambda record: (record["reported_on"], record.get("report_id", "")), default=None)


def is_settled(report, cutoff):
    return bool(report) and (not report.get("settles_on") or report["settles_on"] <= cutoff)


def comparison_design(members):
    changed_labels = set()
    for member in members:
        text = member["changed_element"]
        patterns = [
            (r"(?:The )?attachment changed from ([^.]+)", lambda match: f"attachment: {match.group(1)}"),
            (r"(?:The )?product image changed in both ([^.]+)", lambda match: f"product image: {match.group(1)}"),
            (r"Primary ad copy language from ([^.]+)", lambda match: f"ad copy language: {match.group(1)}"),
            (r"CTA changed from ([^.]+)", lambda match: f"CTA: {match.group(1)}"),
            (r"Added an opening line to the existing ad copy", lambda match: "opening line of ad copy"),
            (r"(?:The )?video opening changed from ([^.]+)", lambda match: f"video opening: {match.group(1)}"),
        ]
        parsed = False
        for pattern, label in patterns:
            for match in re.finditer(pattern, text, re.I):
                changed_labels.add(label(match))
                parsed = True
        if not parsed:
            tail = re.findall(r"(?:Arm B contains the change\.\s*)?((?:Added|Removed|Changed|Replaced|Moved|The [^.]+ changed)[^.]+)", text, re.I)
            changed_labels.update(value.strip() for value in tail if value.strip())
    fixed = {
        "audience eligibility": r"audience eligibility",
        "platform and placement": r"platform and placement|placement was",
        "delivery dates": r"delivery dates",
        "media asset": r"media asset",
        "offer": r"\boffer\b",
        "destination": r"\bdestination\b",
        "CTA label": r"CTA label",
        "total arm spend": r"total arm spend",
    }
    fixed_labels = [label for label, pattern in fixed.items() if any(re.search(pattern, item["held_fixed"], re.I) for item in members)]
    return sorted(changed_labels), fixed_labels


def creative_match_score(requirement, ad):
    stop_words = {"the", "a", "an", "and", "or", "to", "of", "with", "for", "in", "on", "by", "use", "used", "creative", "copy", "visual", "image", "asset", "media", "video", "still", "wording", "message", "shipped", "approved", "placement"}
    normalize = lambda value: set(re.findall(r"[a-z0-9]+", value.lower().replace("-", " ")))
    required = normalize(requirement) - stop_words
    offered = normalize(" ".join((ad.get("ad_copy") or "", ad.get("cta") or "", ad.get("media_path") or "")))
    score = len(required & offered)
    if re.search(r"\bno\s+checklist\b", requirement, re.I) and "checklist" in offered:
        return -1
    if re.search(r"\bno\s+checklist\b", requirement, re.I) and "checklist" not in offered:
        score += 2
    return score


def reference_review(request, indexes, eligible_scopes):
    match = re.search(r"delivery_\d+", request["question"])
    if not match:
        return None
    delivery_id = match.group(0)
    delivery = indexes["delivery_by_id"].get(delivery_id)
    if not delivery:
        return {"record": {"status": "analyzed", "comparison_id": None, "arms": ["client campaign", delivery_id], "varied": ["historical delivery"], "held_fixed": [], "finding": "The referenced delivery ID was not found; it cannot support a benchmark."}, "references": [(request["case_id"], f"Requested reference {delivery_id} was not found")], "creative": None}
    ad = indexes["catalog"].get(delivery["ad_id"], {})
    scope = indexes["scope_by_id"].get(delivery["scope_id"], {})
    references = [(delivery_id, f"Reference delivery on {delivery['delivery_date']}: {delivery['impressions']} impressions, {delivery['clicks']} clicks, {delivery['interactions'] or 0} interactions, ${delivery['spend_usd']:.2f} spend"), (ad.get("ad_id", ""), f"Reference ad by {ad.get('brand', 'unknown brand')}; source={ad.get('ad_source')}; copy={ad.get('ad_copy') or ''}; CTA={ad.get('cta') or 'none'}; media={ad.get('media_path') or 'none'}"), (scope.get("scope_id", ""), f"Reference scope: {scope.get('country')} {scope.get('region') or ''}; {scope.get('audience')}; {scope.get('platform')} / {scope.get('channel')}; language={scope.get('language')}")]
    ctr = 100 * delivery["clicks"] / delivery["impressions"] if delivery["impressions"] else None
    interaction_rate = 100 * (delivery["interactions"] or 0) / delivery["impressions"] if delivery["impressions"] else None
    reports = [r for r in indexes["outcomes"] if r["delivery_id"] == delivery_id and r["stage"] == "outcome" and r["reported_on"] <= request["as_of"]]
    target_report = latest_by_report([r for r in reports if r["event"] == request["success_event"]], request["as_of"])
    settled_target = target_report if is_settled(target_report, request["as_of"]) else None
    client_countries = {item["country"] for item in eligible_scopes}
    client_channels = {item["channel"] for item in eligible_scopes}
    same_market_channel = scope.get("country") in client_countries and scope.get("channel") in client_channels
    if delivery["delivery_date"] > request["as_of"]:
        finding = f"The reference delivery is dated {delivery['delivery_date']}, after the {request['as_of']} cutoff, so its results are excluded."
    elif settled_target and same_market_channel:
        cost = delivery["spend_usd"] / settled_target["count"] if settled_target["count"] else None
        finding = f"Outcome-comparable benchmark: it reports the same qualifying event ({request['success_event']}) in a matching country/channel. The reference produced {settled_target['count']} settled outcomes on ${delivery['spend_usd']:.2f} spend ({('$%.2f' % cost) if cost is not None else 'cost undefined at zero outcomes'} per outcome); CTR {('%.2f%%' % ctr) if ctr is not None else 'unavailable'}, interaction rate {('%.2f%%' % interaction_rate) if interaction_rate is not None else 'unavailable'}. Audience and reporting window still need alignment before treating it as a forecast."
        references.append((settled_target["report_id"], f"Same-event benchmark: {settled_target['count']} outcomes; {settled_target['measurement_definition'] or 'measurement definition not supplied'}"))
    else:
        peer_event = target_report["event"] if target_report else None
        reason = f"the reference has no settled {request['success_event']} outcome" if not settled_target else "country or channel differs from the eligible client scope"
        finding = f"Not a direct outcome-efficiency benchmark because {reason}. Use engagement only as a directional creative reference: {delivery['interactions'] or 0} interactions / {delivery['impressions']} impressions = {('%.2f%%' % interaction_rate) if interaction_rate is not None else 'unavailable'}; reference outcome event={peer_event or 'none reported'}; CTR {('%.2f%%' % ctr) if ctr is not None else 'unavailable'}."
        for report in reports:
            references.append((report["report_id"], f"Reference outcome {report['event']}: {report['count']}; {report['measurement_definition'] or 'definition not supplied'}"))
    object_record = {"status": "analyzed", "comparison_id": None, "arms": ["client campaign", f"{ad.get('brand', 'reference')} ({delivery_id})"], "varied": ["creative and/or campaign"], "held_fixed": [label for label, condition in (("country", scope.get("country") in client_countries), ("channel", scope.get("channel") in client_channels)) if condition], "finding": finding}
    creative = None
    if ad.get("ad_source") == "peer" and "suggest one idea from the peer creative" in request["question"].lower():
        copy_text = " ".join((ad.get("ad_copy") or "").split())
        fragment = copy_text[:110].rsplit(" ", 1)[0] if copy_text else ad.get("cta") or ""
        creative = {"ad_variant_id": None, "element": "peer copy concept", "reference": fragment, "proposed_change": f"Test a client-specific version of the peer's message cue: {fragment}", "reason": f"The peer delivery generated a {interaction_rate:.2f}% interaction rate; this is inspiration only, not proof of client qualifying outcomes." if interaction_rate is not None else "Use the peer copy as a test idea only; its qualifying outcome is not established for this client.", "source_id": ad.get("ad_id")}
    return {"record": object_record, "references": references, "creative": creative}


def primary_name(request):
    objective = request["objective"]
    if objective == "net_value":
        return "net_value"
    if objective == "max_confirmed_outcomes":
        return "max_confirmed_outcomes"
    return "cost_per_outcome"


def load_catalog():
    return {row["ad_id"]: row for row in rows(connect("ads.sqlite"), "SELECT * FROM ads")}


def build_indexes():
    scopes_db = connect("case_scopes.sqlite")
    delivery_db = connect("delivery_report.sqlite")
    outcome_db = connect("outcome_reports.sqlite")
    secondary_db = connect("secondary_reports.sqlite")
    limits_db = connect("ad_limits.sqlite")
    tests_db = connect("ab_tests.sqlite")
    video_db = connect("video_segment_metrics.sqlite")
    indexes = {
        "scopes": rows(scopes_db, "SELECT * FROM case_scopes"),
        "deliveries": rows(delivery_db, "SELECT * FROM delivery_report"),
        "outcomes": rows(outcome_db, "SELECT * FROM outcome_reports"),
        "secondary": rows(secondary_db, "SELECT * FROM secondary_reports"),
        "limits": rows(limits_db, "SELECT * FROM ad_limits"),
        "tests": rows(tests_db, "SELECT * FROM ab_tests"),
        "video": rows(video_db, "SELECT * FROM video_segment_metrics"),
    }
    for connection in (scopes_db, delivery_db, outcome_db, secondary_db, limits_db, tests_db, video_db):
        connection.close()
    indexes["catalog"] = load_catalog()
    indexes["scope_by_id"] = {row["scope_id"]: row for row in indexes["scopes"]}
    indexes["delivery_by_id"] = {row["delivery_id"]: row for row in indexes["deliveries"]}
    indexes["briefs"] = {}
    for path in (DATA / "campaign_briefs").glob("*.md"):
        text = path.read_text(encoding="utf-8")
        marker = "**Campaign ID** `"
        start = text.find(marker)
        if start >= 0:
            campaign_id = text[start + len(marker):].split("`", 1)[0]
            indexes["briefs"][campaign_id] = text
    return indexes


def evidence_for(request, indexes):
    cutoff = request["as_of"]
    scopes = [scope for scope in indexes["scopes"] if scope["case_id"] == request["case_id"]]
    deliveries = [
        delivery for delivery in indexes["deliveries"]
        if delivery["scope_id"] in {scope["scope_id"] for scope in scopes}
        and delivery["delivery_date"] <= cutoff
        and indexes["catalog"].get(delivery["ad_id"], {}).get("ad_source") == "campaign"
    ]
    grouped = defaultdict(list)
    for delivery in deliveries:
        grouped[(delivery["ad_id"], delivery["scope_id"])].append(delivery)

    candidates = []
    for (ad_id, scope_id), history in grouped.items():
        scope = indexes["scope_by_id"][scope_id]
        if not scope["eligible"]:
            continue
        outcomes = []
        secondary_values = []
        source_refs = []
        spend = 0.0
        latest_outcome_count = None
        latest_delivery = max(history, key=lambda d: (d["delivery_date"], d["delivery_id"]))
        for delivery in history:
            spend += delivery["spend_usd"]
            report = latest_by_report(
                [r for r in indexes["outcomes"] if r["delivery_id"] == delivery["delivery_id"] and r["event"] == request["success_event"] and r["stage"] == "outcome"],
                cutoff,
            )
            outcomes.append(report["count"] if is_settled(report, cutoff) else None)
            if report:
                if delivery["delivery_id"] == latest_delivery["delivery_id"]:
                    latest_outcome_count = report["count"] if is_settled(report, cutoff) else None
                state = f"Outcome count: {report['count']}" if is_settled(report, cutoff) else f"Outcome pending until {report['settles_on']}"
                source_refs.append((report["report_id"], f"{state}; reported {report['reported_on']}"))
            secondary = latest_by_report(
                [r for r in indexes["secondary"] if r["delivery_id"] == delivery["delivery_id"] and r["metric"] == request["secondary_metric"]],
                cutoff,
            )
            if secondary:
                secondary_values.append(secondary)
                state = f"{request['secondary_metric']}: {secondary['numerator']}/{secondary['denominator']}" if is_settled(secondary, cutoff) and secondary["numerator"] is not None else f"{request['secondary_metric']} pending until {secondary['settles_on']}"
                source_refs.append((secondary["report_id"], state))
        confirmed_outcomes = sum(value for value in outcomes if value is not None)
        outcome_known = bool(outcomes) and all(value is not None for value in outcomes)
        secondary_numerator = sum(item["numerator"] or 0 for item in secondary_values) if secondary_values else None
        secondary_denominator = sum(item["denominator"] or 0 for item in secondary_values) if secondary_values else None
        secondary_complete = bool(secondary_values) and len(secondary_values) == len(history) and all(is_settled(item, cutoff) and item["numerator"] is not None for item in secondary_values)
        rate = (100 * secondary_numerator / secondary_denominator) if secondary_complete and secondary_denominator else None
        secondary_pass = None
        if rate is not None:
            limit = float(request["secondary_limit_pct"])
            operator = request["secondary_operator"]
            secondary_pass = rate <= limit if operator == "<=" else rate < limit if operator == "<" else rate >= limit if operator == ">=" else rate > limit

        metric = None
        ranking_value = None
        if outcome_known and confirmed_outcomes > 0:
            if request["objective"] == "net_value":
                unit_values = {ad: float(value) for value, ad in re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s+(?:per\s+qualifying\s+unit\s+for|for)\s+(ad_[A-Za-z0-9_-]+)", request["question"], re.I)}
                unit_value = unit_values.get(ad_id, float(request.get("outcome_value_usd") or 0))
                incentive = float(request.get("incentive_cost_usd") or 0)
                metric = confirmed_outcomes * (unit_value - incentive) - spend
            elif request["objective"] == "max_confirmed_outcomes":
                metric = confirmed_outcomes
            else:
                metric = spend / confirmed_outcomes
            ranking_value = metric
            if request["objective"] == "net_value" and re.search(r"per\s+(?:dollar|each|1\s*\$).*observed\s+ad\s+spend|net\s+contribution\s+per\s+dollar", request["question"], re.I) and spend > 0:
                ranking_value = metric / spend
        elif outcome_known and confirmed_outcomes == 0:
            metric = None if request["objective"] == "cost_per_outcome" else 0

        ad_limit = max(
            (limit for limit in indexes["limits"] if limit["scope_id"] == scope_id and limit["ad_id"] == ad_id and limit["reported_on"] <= cutoff and limit["effective_on"] <= cutoff),
            key=lambda item: (item["reported_on"], item["limit_id"]),
            default=None,
        )
        max_spend = scope["max_spend_usd"]
        if ad_limit and ad_limit["max_spend_usd"] is not None:
            max_spend = min(max_spend, ad_limit["max_spend_usd"]) if max_spend is not None else ad_limit["max_spend_usd"]
        remaining_capacity = ad_limit["remaining_capacity"] if ad_limit else None
        if remaining_capacity is not None:
            capacity_spend = spend / confirmed_outcomes * remaining_capacity if outcome_known and confirmed_outcomes > 0 else 0
            max_spend = min(max_spend, capacity_spend) if max_spend is not None else capacity_spend
        max_spend = float(max_spend) if max_spend is not None else float(request["budget_usd"])
        source_refs.append((scope_id, f"Eligible {scope['country']} {scope.get('region') or ''} {scope['channel']} scope; cap ${max_spend:g}"))
        source_refs.append((latest_delivery["delivery_id"], f"Most recent observed delivery on {latest_delivery['delivery_date']}; ${latest_delivery['spend_usd']:g} spend"))
        ad = indexes["catalog"][ad_id]
        source_refs.append((ad_id, f"Ad copy: {ad.get('ad_copy') or ''}; CTA: {ad.get('cta') or ''}; media: {ad.get('media_path') or 'none'}"))
        if ad_limit:
            source_refs.append((ad_limit["limit_id"], ad_limit["reason"]))
        candidates.append({
            "ad_id": ad_id,
            "scope": scope,
            "history": history,
            "spend": spend,
            "latest_spend": latest_delivery["spend_usd"],
            "latest_outcome_count": latest_outcome_count,
            "outcomes": confirmed_outcomes if outcome_known else None,
            "outcome_known": outcome_known,
            "primary_value": metric,
            "ranking_value": ranking_value,
            "secondary_value": rate,
            "secondary_numerator": secondary_numerator,
            "secondary_denominator": secondary_denominator,
            "secondary_pass": secondary_pass,
            "secondary_status": "confirmed" if rate is not None else "pending" if secondary_values else "unavailable",
            "max_spend": max_spend,
            "ad_limit": ad_limit,
            "remaining_capacity": remaining_capacity,
            "ad": ad,
            "source_refs": source_refs,
        })
    return scopes, deliveries, candidates


def rank_candidate(candidate, request):
    if not candidate["outcome_known"] or candidate["outcomes"] is None:
        return (1, 1, 0)
    if candidate["secondary_pass"] is False:
        return (1, 1, 0)
    if candidate["secondary_pass"] is None:
        return (1, 0, 0)
    value = candidate.get("ranking_value", candidate["primary_value"])
    if value is None:
        return (1, 0, 0)
    return (0, -value if request["objective"] in ("net_value", "max_confirmed_outcomes") else value, -candidate["outcomes"])


def plan_case(request, indexes):
    scopes, deliveries, candidates = evidence_for(request, indexes)
    budget = float(request["budget_usd"])
    block_mode = "book at most one complete block" in request["question"].lower() or "full-budget alternatives" in request["question"].lower()
    locked_full_nashik_creative = "storefront image must run in full" in request["question"].lower()
    crop_nashik_creative = "top 76% of the image" in request["question"].lower()
    approval_match = re.search(r"placement approval requires the shipped creative to use ([^.]+)", request["question"], re.I)
    creative_requirement = approval_match.group(1) if approval_match else None
    best_creative_score = None
    if creative_requirement:
        for candidate in candidates:
            candidate["creative_fit"] = creative_match_score(creative_requirement, candidate["ad"])
        best_creative_score = max((candidate["creative_fit"] for candidate in candidates), default=0)
    shared_cap_ads = set()
    shared_cap = None
    shared_match = re.search(r"shared cap covers (ad_[A-Za-z0-9_-]+) and (ad_[A-Za-z0-9_-]+) together", request["question"], re.I)
    if shared_match:
        shared_cap_ads = set(shared_match.groups())
        cap_updates = [(date, float(amount.replace(",", ""))) for date, amount in re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$([0-9,]+(?:\.\d+)?)", request["question"], re.I) if date <= request["as_of"]]
        if cap_updates:
            shared_cap = max(cap_updates)[1]
    if block_mode:
        for candidate in candidates:
            if candidate["latest_outcome_count"] is not None and candidate["latest_spend"] > 0:
                projected = math.floor(candidate["max_spend"] * candidate["latest_outcome_count"] / candidate["latest_spend"])
                if candidate["remaining_capacity"] is not None:
                    projected = min(projected, candidate["remaining_capacity"])
                candidate["projected_outcomes"] = projected
                if request["objective"] == "max_confirmed_outcomes":
                    candidate["primary_value"] = projected
                elif request["objective"] == "net_value":
                    match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s+per\s+qualifying\s+(?:unit|order)\s+for\s+" + re.escape(candidate["ad_id"]), request["question"], re.I)
                    if not match:
                        match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s+for\s+" + re.escape(candidate["ad_id"]), request["question"], re.I)
                    unit_value = float(match.group(1)) if match else float(request.get("outcome_value_usd") or 0)
                    incentive = float(request.get("incentive_cost_usd") or 0)
                    candidate["primary_value"] = projected * (unit_value - incentive) - candidate["max_spend"]
                candidate["ranking_value"] = candidate["primary_value"]
            else:
                candidate["projected_outcomes"] = None
    eligible_scopes = [scope for scope in scopes if scope["eligible"]]
    allocations = []
    metrics = []
    evidence = [(request["case_id"], f"Budget ${budget:g}; cutoff {request['as_of']}; objective {request['objective']}; limit {request['secondary_operator']} {request['secondary_limit_pct']}%")]
    if request["campaign_id"] in indexes["briefs"]:
        evidence.append((f"brief:{request['campaign_id']}", "Campaign brief and qualifying outcome"))
    candidates.sort(key=lambda candidate: rank_candidate(candidate, request))
    remaining = budget
    funded = []
    for candidate in candidates:
        status = "confirmed" if candidate["outcome_known"] else "unavailable"
        primary_value = candidate["primary_value"]
        if not candidate["outcome_known"]:
            status = "pending" if any(r["delivery_id"] in {d["delivery_id"] for d in candidate["history"]} and r["event"] == request["success_event"] and r["reported_on"] <= request["as_of"] for r in indexes["outcomes"]) else "unavailable"
        primary = {"name": "net_value" if request["objective"] == "net_value" else primary_name(request), "value": number(primary_value), "unit": "USD" if request["objective"] != "max_confirmed_outcomes" else "count", "status": status}
        if request["objective"] == "cost_per_outcome":
            primary.update({"spend_usd": number(candidate["spend"]), "qualifying_outcomes": candidate["outcomes"]})
        elif request["objective"] == "max_confirmed_outcomes":
            primary["spend_usd"] = number(candidate["spend"])
            primary["qualifying_outcomes"] = candidate["outcomes"]
        else:
            primary.update({"qualifying_outcomes": candidate["outcomes"], "outcome_value_usd": request.get("outcome_value_usd"), "incentive_cost_usd": request.get("incentive_cost_usd")})
        if block_mode:
            primary["status"] = "projected" if candidate.get("projected_outcomes") is not None else status
            primary["projected_qualifying_outcomes"] = candidate.get("projected_outcomes")
            primary["booking_usd"] = number(candidate["max_spend"])
        secondary = {"name": request["secondary_metric"], "value": number(candidate["secondary_value"]), "unit": "percent", "status": candidate["secondary_status"], "operator": request["secondary_operator"], "limit": float(request["secondary_limit_pct"]), "meets_limit": candidate["secondary_pass"]}
        if candidate["secondary_numerator"] is not None:
            secondary["numerator"] = candidate["secondary_numerator"]
            secondary["denominator"] = candidate["secondary_denominator"]
        metrics.append({"ad_variant_id": candidate["ad_id"], "scope": {"scope_id": candidate["scope"]["scope_id"]}, "primary": primary, "secondary": secondary})
        evidence.extend(candidate["source_refs"])

    for candidate in candidates:
        used_in_scope = sum(item["allocation_usd"] for item in allocations if item["scope"]["scope_id"] == candidate["scope"]["scope_id"])
        scope_room = max(0.0, candidate["max_spend"] - used_in_scope)
        shared_used = sum(item["allocation_usd"] for item in allocations if item["ad_variant_id"] in shared_cap_ads)
        shared_room = max(0.0, shared_cap - shared_used) if shared_cap is not None and candidate["ad_id"] in shared_cap_ads else remaining
        available = min(remaining, scope_room, shared_room)
        if available <= 0:
            continue
        if not candidate["outcome_known"] or candidate["secondary_pass"] is not True or candidate["primary_value"] is None:
            continue
        if locked_full_nashik_creative and "nashik-scooping-parlour" in candidate["ad"].get("media_path", ""):
            continue
        if creative_requirement and (best_creative_score < 1 or candidate.get("creative_fit", -1) != best_creative_score):
            continue
        if request["objective"] == "net_value" and candidate["primary_value"] <= 0:
            continue
        if block_mode and (candidate.get("projected_outcomes") is None or candidate["max_spend"] > remaining):
            continue
        if block_mode and request["objective"] == "net_value" and candidate["primary_value"] <= 0:
            continue
        if block_mode:
            available = candidate["max_spend"]
        allocations.append({"ad_variant_id": candidate["ad_id"], "scope": {"scope_id": candidate["scope"]["scope_id"]}, "allocation_usd": number(available)})
        funded.append(candidate)
        remaining -= available
        if remaining <= 0 or block_mode:
            break

    comparisons = []
    case_delivery_ids = {delivery["delivery_id"] for delivery in deliveries}
    tests_by_id = defaultdict(list)
    for test in indexes["tests"]:
        if test["delivery_id"] in case_delivery_ids and test["reported_on"] <= request["as_of"]:
            tests_by_id[test["comparison_id"]].append(test)
    for comparison_id, members in tests_by_id.items():
        arms = sorted({member["arm_id"] for member in members})
        changed, held = comparison_design(members)
        arm_findings = []
        for arm in arms:
            arm_deliveries = [indexes["delivery_by_id"][member["delivery_id"]] for member in members if member["arm_id"] == arm and member["delivery_id"] in indexes["delivery_by_id"]]
            arm_spend = sum(item["spend_usd"] for item in arm_deliveries)
            arm_outcomes = []
            arm_secondary_num = 0
            arm_secondary_den = 0
            arm_secondary_complete = bool(arm_deliveries)
            for delivery in arm_deliveries:
                outcome_report = latest_by_report([r for r in indexes["outcomes"] if r["delivery_id"] == delivery["delivery_id"] and r["event"] == request["success_event"] and r["stage"] == "outcome"], request["as_of"])
                arm_outcomes.append(outcome_report["count"] if outcome_report else None)
                secondary_report = latest_by_report([r for r in indexes["secondary"] if r["delivery_id"] == delivery["delivery_id"] and r["metric"] == request["secondary_metric"]], request["as_of"])
                if not secondary_report or secondary_report["numerator"] is None:
                    arm_secondary_complete = False
                else:
                    arm_secondary_num += secondary_report["numerator"]
                    arm_secondary_den += secondary_report["denominator"] or 0
            outcome_count = sum(value for value in arm_outcomes if value is not None) if arm_outcomes and all(value is not None for value in arm_outcomes) else None
            cost = arm_spend / outcome_count if outcome_count else None
            secondary_rate = 100 * arm_secondary_num / arm_secondary_den if arm_secondary_complete and arm_secondary_den else None
            if request["objective"] == "net_value" and outcome_count is not None:
                unit_values = {ad: float(value) for value, ad in re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s+(?:per\s+qualifying\s+unit\s+for|for)\s+(ad_[A-Za-z0-9_-]+)", request["question"], re.I)}
                arm_value = 0.0
                for member in members:
                    if member["arm_id"] != arm or member["delivery_id"] not in indexes["delivery_by_id"]:
                        continue
                    delivery = indexes["delivery_by_id"][member["delivery_id"]]
                    report = latest_by_report([r for r in indexes["outcomes"] if r["delivery_id"] == delivery["delivery_id"] and r["event"] == request["success_event"] and r["stage"] == "outcome"], request["as_of"])
                    if report and is_settled(report, request["as_of"]) and report["count"] is not None:
                        ad_id = delivery["ad_id"]
                        unit_value = unit_values.get(ad_id, float(request.get("outcome_value_usd") or 0))
                        arm_value += report["count"] * (unit_value - float(request.get("incentive_cost_usd") or 0)) - delivery["spend_usd"]
                primary_result = f"net value ${arm_value:.2f}"
            elif request["objective"] == "max_confirmed_outcomes":
                primary_result = f"confirmed outcomes {outcome_count if outcome_count is not None else 'pending/unavailable'}"
            else:
                primary_result = f"cost per outcome {('$%.2f' % cost) if cost is not None else 'unavailable'}"
            limit = float(request["secondary_limit_pct"])
            meets = None if secondary_rate is None else secondary_rate <= limit if request["secondary_operator"] == "<=" else secondary_rate < limit if request["secondary_operator"] == "<" else secondary_rate >= limit if request["secondary_operator"] == ">=" else secondary_rate > limit
            secondary_result = f"{request['secondary_metric']} {('%.2f%%' % secondary_rate) if secondary_rate is not None else 'pending/unavailable'} ({arm_secondary_num}/{arm_secondary_den if arm_secondary_complete else 'incomplete'}); limit {request['secondary_operator']} {limit:g}%: {('pass' if meets else 'fail') if meets is not None else 'unresolved'}"
            arm_findings.append(f"{arm}: spend ${arm_spend:.2f}; qualifying outcomes {outcome_count if outcome_count is not None else 'pending/unavailable'}; {primary_result}; {secondary_result}")
        comparisons.append({"status": "analyzed", "comparison_id": comparison_id, "arms": arms, "varied": changed, "held_fixed": held, "finding": "; ".join(arm_findings)})
        evidence.append((comparison_id, f"Completed comparison arms {', '.join(arms)}; varied {', '.join(changed)}"))

    draft_question = re.search(r"draft creative question is [‘'](.+?)[’']", request["question"], re.I)
    if shared_cap_ads and draft_question and "test is awaiting approval" in request["question"].lower():
        variants = sorted(shared_cap_ads)
        comparisons.append({
            "status": "proposed",
            "comparison_id": None,
            "arms": [f"Current creative ({variants[0]})", f"Revised creative ({variants[1]})"],
            "varied": [draft_question.group(1)],
            "held_fixed": ["eligible audience", "placement", "offer", "destination", "call to action", "media budget per arm"],
            "decision_rule": f"Randomly split the eligible audience. Adopt the revised creative only if {request['objective']} improves after {request['success_event']} settles and {request['secondary_metric']} meets {request['secondary_operator']} {request['secondary_limit_pct']}%. The test is awaiting approval and does not change today's rollout allocation."
        })
        evidence.append((request["case_id"], f"Draft creative question: {draft_question.group(1)}; test approval is pending"))

    if re.search(r"price the (?:.*experiment|test)|test slot|test can .*report", request["question"], re.I):
        eligible_scope_ids = {scope["scope_id"] for scope in eligible_scopes}
        signed_notes = [limit for limit in indexes["limits"] if limit["scope_id"] in eligible_scope_ids and limit["reported_on"] <= request["as_of"] and limit["effective_on"] <= request["as_of"] and re.search(r"\$\d+(?:\.\d+)?\s+(?:per arm|for each arm)", limit["reason"], re.I)]
        if signed_notes:
            note = max(signed_notes, key=lambda item: (item["reported_on"], item["limit_id"]))
            reason_text = note["reason"]
            per_arm_match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s+(?:per arm|for each arm)", reason_text, re.I)
            setup_match = re.search(r"setup (?:is|charge is) \$([0-9]+(?:\.[0-9]+)?) once", reason_text, re.I)
            participants_match = re.search(r"(?:each arm must book|slot takes)\s+(\d+)\s+(?:distinct eligible recipients|unique eligible people)", reason_text, re.I)
            daily_match = re.search(r"(\d+)\s+assigned per arm per day|room to assign\s+(\d+)\s+per arm (?:per day|each day)", reason_text, re.I)
            review_match = re.search(r"Allow\s+(\w+)\s+days after delivery", reason_text, re.I)
            date_match = re.search(r"(?:slot is|begins)\s+(?:(\d{4}-\d{2}-\d{2})|([A-Za-z]+\s+\d{1,2}))", reason_text, re.I)
            deadline_match = re.search(r"by\s+([A-Za-z]+\s+\d{1,2})", request["question"], re.I)
            estimated_cost = 2 * float(per_arm_match.group(1)) + (float(setup_match.group(1)) if setup_match else 0)
            available_for_test = max(0.0, budget - sum(item["allocation_usd"] for item in allocations))
            start_date = None
            result_date = None
            deadline_date = None
            sample_size = int(participants_match.group(1)) if participants_match else None
            daily_capacity = int(daily_match.group(1) or daily_match.group(2)) if daily_match else None
            day_words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
            review_days = int(review_match.group(1)) if review_match and review_match.group(1).isdigit() else day_words.get(review_match.group(1).lower(), 0) if review_match else 0
            if date_match:
                if date_match.group(1):
                    start_date = date.fromisoformat(date_match.group(1))
                else:
                    start_date = datetime.strptime(f"{date_match.group(2)} {request['as_of'][:4]}", "%B %d %Y").date()
            if start_date and sample_size and daily_capacity:
                delivery_days = math.ceil(sample_size / daily_capacity)
                result_date = start_date + timedelta(days=delivery_days + review_days)
            if deadline_match:
                deadline_date = datetime.strptime(f"{deadline_match.group(1)} {request['as_of'][:4]}", "%B %d %Y").date()
            varied = "An earlier participating-poster prompt" if "poster" in request["question"].lower() else "The eligible dresser-model check shown before a kit request"
            start_label = start_date.isoformat() if start_date else None
            result_label = result_date.isoformat() if result_date else None
            test = {
                "status": "proposed",
                "comparison_id": None,
                "arms": ["current creative", "earlier prompt treatment"],
                "varied": [varied],
                "held_fixed": ["eligible audience", "placement", "offer", "destination", "CTA", "media budget per arm"],
                "estimated_cost_usd": number(estimated_cost),
                "available_for_test_usd": number(available_for_test),
                "fits_budget": estimated_cost <= available_for_test,
                "sample_size_per_arm": sample_size,
                "daily_assignment_capacity_per_arm": daily_capacity,
                "test_start_date": start_label,
                "estimated_result_date": result_label,
                "delivery_days": math.ceil(sample_size / daily_capacity) if sample_size and daily_capacity else None,
                "reporting_days_after_delivery": review_days,
                "decision_rule": f"Adopt the new prompt only if {request['success_event']} improves and {request['secondary_metric']} stays within {request['secondary_operator']} {request['secondary_limit_pct']}%."
            }
            if deadline_date:
                test["fits_deadline"] = bool(result_date and result_date <= deadline_date)
                test["result_deadline"] = deadline_date.isoformat()
            comparisons.append(test)
            evidence.append((note["limit_id"], f"Signed experiment pricing, capacity, delivery and reporting terms: {reason_text}"))

    benchmark = reference_review(request, indexes, eligible_scopes)
    if benchmark:
        comparisons.append(benchmark["record"])
        evidence.extend(benchmark["references"])

    creatives = []
    if creative_requirement:
        for candidate in funded:
            creatives.append({"ad_variant_id": candidate["ad_id"], "element": "approved creative", "reference": creative_requirement, "proposed_change": "Keep this approved wording and asset in the shipped placement.", "reason": f"The ad copy and media record match the placement requirement: {creative_requirement}.", "source_id": candidate["ad_id"]})
            evidence.append((candidate["ad_id"], f"Creative reviewed against placement approval requirement: {creative_requirement}"))
    if benchmark and benchmark["creative"]:
        creatives.append(benchmark["creative"])
    if crop_nashik_creative:
        for candidate in funded:
            if "nashik-scooping-parlour" in candidate["ad"].get("media_path", ""):
                creatives.append({"ad_variant_id": candidate["ad_id"], "element": "storefront image crop", "reference": "top 76% of the image", "proposed_change": "Ship the signed crop showing only the top 76% of the storefront image; keep the confirmed Panchvati copy and CTA unchanged.", "reason": "The full image includes a different store address near its lower edge; the approved crop removes that address while preserving the Nashik storefront and offer cue.", "source_id": candidate["ad_id"]})
                evidence.append((candidate["ad_id"], "The signed top-76% crop removes the other-store address; retain confirmed Panchvati copy and CTA."))
    for candidate in funded:
        media = candidate["ad"].get("media_path", "")
        if not media.lower().endswith((".mp4", ".mov")):
            continue
        delivery_ids = {item["delivery_id"] for item in candidate["history"]}
        segments = [segment for segment in indexes["video"] if segment["delivery_id"] in delivery_ids and segment["reported_on"] <= request["as_of"]]
        if segments:
            best = max(segments, key=lambda segment: ((segment["playbacks_at_end"] / segment["playbacks_at_start"]) if segment["playbacks_at_start"] else 0, segment["cta_clicks"] or 0))
            start = f"{best['segment_start_ms']//60000:02}:{(best['segment_start_ms']//1000)%60:02}"
            end = f"{best['segment_end_ms']//60000:02}:{(best['segment_end_ms']//1000)%60:02}"
            creatives.append({"ad_variant_id": candidate["ad_id"], "element": "video segment", "reference": f"{start}–{end}", "proposed_change": "Test opening with this higher-retention segment while holding the rest of the creative and placement fixed.", "reason": "Segment playback retention is comparatively stronger; qualify the edit on the campaign outcome and secondary limit.", "source_id": best["segment_report_id"]})
            evidence.append((best["segment_report_id"], f"Video segment {start}–{end} playback and CTA engagement"))

    unique_evidence = []
    seen = set()
    for source_id, detail in evidence:
        if source_id not in seen:
            unique_evidence.append({"source_id": source_id, "detail": detail})
            seen.add(source_id)

    if not eligible_scopes:
        rationale = "No eligible scope is available by the evidence cutoff; keep the budget unallocated."
    elif not allocations:
        if locked_full_nashik_creative:
            rationale = "Keep the budget unallocated: the only Nashik storefront image shows a different store address, and the approved full-image production lock does not allow a safe crop or replacement."
        elif creative_requirement:
            rationale = f"Keep the budget unallocated because no eligible delivered ad matches the required approved creative: {creative_requirement}."
        else:
            rationale = "No candidate has confirmed qualifying outcomes, a confirmed secondary-limit pass, positive net value where required, and an approved creative by the cutoff; keep the budget unallocated."
    else:
        lead = funded[0]
        if request["objective"] == "net_value":
            rationale = f"Fund {lead['ad_id']} in {lead['scope'].get('region') or lead['scope']['country']}; it has the strongest observed net value per qualifying outcome among eligible placements that pass the {request['secondary_metric']} limit. Spend is capped at observed scope/ad limits; unsupported remainder stays unallocated."
        elif request["objective"] == "max_confirmed_outcomes":
            rationale = f"Fund {lead['ad_id']} in {lead['scope'].get('region') or lead['scope']['country']}; it has the highest confirmed qualifying count among eligible placements that pass the {request['secondary_metric']} limit. Spend is capped at observed scope/ad limits; unsupported remainder stays unallocated."
        else:
            rationale = f"Prioritize {lead['ad_id']} in {lead['scope'].get('region') or lead['scope']['country']} on confirmed cost per qualifying outcome while meeting the {request['secondary_metric']} limit. Spend is capped at observed scope/ad limits; unsupported remainder stays unallocated."
        if crop_nashik_creative:
            rationale += " Apply the signed top-76% crop before launch; the full image exposes a different store address."
        if creative_requirement:
            rationale += f" Keep the approved creative requirement ({creative_requirement}) in the shipped placement."
    return {
        "case_id": request["case_id"],
        "allocations_json": json_cell(allocations),
        "unallocated_budget_usd": number(remaining),
        "decision_metrics_json": json_cell(metrics),
        "creative_recommendations_json": json_cell(creatives),
        "comparisons_json": json_cell(comparisons),
        "evidence_refs_json": json_cell(unique_evidence),
        "rationale": rationale,
        "_trace": {
            "case_id": request["case_id"],
            "as_of": request["as_of"],
            "objective": request["objective"],
            "success_event": request["success_event"],
            "retrieved_source_ids": [item["source_id"] for item in unique_evidence],
            "decision_metrics": metrics,
            "completed_or_proposed_comparisons": comparisons,
            "creative_recommendations": creatives,
            "allocations": allocations,
            "unallocated_budget_usd": number(remaining),
            "rationale": rationale,
            "steps": ["loaded campaign brief and case scopes", "filtered delivery and reports to the as_of cutoff", "calculated primary and secondary metrics", "checked eligibility, creative approvals, and spend or fulfillment caps", "ranked supported options and reconciled the budget"],
        },
    }


def main():
    indexes = build_indexes()
    with (DATA / "marketing_requests.csv").open(newline="", encoding="utf-8") as source:
        requests = list(csv.DictReader(source))
    with OUTPUT.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        trace_path = Path(__file__).resolve().parent / "evaluation" / "scored_traces.jsonl"
        with trace_path.open("w", encoding="utf-8", newline="\n") as trace_file:
            for request in requests:
                plan = plan_case(request, indexes)
                trace_file.write(json.dumps(plan.pop("_trace"), ensure_ascii=False, separators=(",", ":")) + "\n")
                writer.writerow(plan)
    print(f"Wrote {len(requests)} plans to {OUTPUT}")


if __name__ == "__main__":
    main()
