# Campaign allocation agent

The solution uses Python's standard library and the supplied CSV, Markdown, and SQLite files. From the repository root, run:

```bash
python3 code/main.py
python3 code/evaluation/main.py
```

`main.py` writes one CSV row per scored request to `output.csv` and one scored decision record per request to `evaluation/scored_traces.jsonl`. It selects client ads only in eligible case scopes, uses the latest reports published by `as_of` while preserving unsettled results as pending, ranks the requested objective, applies scope/ad/fulfillment caps, and leaves unsupported or non-positive net-value spend unallocated. It reports source IDs, analyzes completed test arms, checks reference deliveries for outcome and audience/market comparability, prices signed test proposals against rollout balance and deadlines, and filters explicit creative approval requirements. It uses supplied video-segment engagement only when recommending a funded video's opening.

The evaluator checks case coverage and output structure, evidence IDs, funded-candidate metrics and secondary-limit passes, budget reconciliation, scope eligibility, spend caps, and rationale presence. It also compares allocations and unallocated budgets against the 37 official worked plans. These deterministic checks do not certify causal claims or independently validate every visual interpretation. The planner makes no model/API calls, so its token usage and model cost are zero and the run is deterministic for fixed inputs.
