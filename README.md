# Are the Campaigns Working?

A budget allocation planner built for the **HackerRank Orchestrate Challenge – December 2026**.

## Overview
The system analyzes campaign performance data and recommends optimal budget allocations across 30 campaigns while respecting eligibility, spending limits, and primary and secondary metric constraints.

## Assets

![Project Image 1](assets/img.png)

![Project Image 2](assets/img1.png)

## Key Features
- Processes 500 scored requests.
- Applies `as_of` date-based evidence filtering.
- Enforces budget and campaign constraints.
- Optimizes primary campaign objectives.
- Generates evidence-backed recommendations.
- Validates allocation outputs.

## Project Structure

```text
hackerrank-orchestrate-december26/
├── assets/
│   ├── img.png
│   └── img1.png
├── code/
│   ├── main.py
│   ├── evaluation/
│   │   └── main.py
│   └── README.md
├── output.csv
├── evaluation.md
├── rollout-2026-12-12.jsonl
├── log.txt
└── README.md
```

## Execution

```bash
cd ~/Desktop/hackerrank-orchestrate-december26
```

Follow the instructions in `code/README.md` to run the planner and evaluator.

## Validation
- 500 evaluation checks passed.
- No missing or duplicate output rows.
- Budget reconciliation and constraint checks passed.

*Structural validation does not guarantee optimality of every recommendation.*



