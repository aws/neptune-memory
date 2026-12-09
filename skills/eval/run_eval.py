#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Ask several models to plan from a skill (no execution), then judge the plans.

Each model gets the skill's SKILL.md and one scenario from the skill's
eval/scenarios.json, and must answer with the plan it would follow: commands,
tool calls and questions to the person, in order. Nothing is executed. A judge
model scores each plan against the scenario's "must" items, using rubric.md
next to this script.

Usage:
  python3 skills/eval/run_eval.py --skill skills/<name> --judge <model id> \\
      --region <region> <model id> [<model id> ...]

Results go to skills/<name>/eval/runs/, one file per model and scenario. A file
that exists is skipped, so a rerun only does what is missing. A failed call is
printed and not written, so the next run retries it.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

import boto3
from botocore.config import Config

RUBRIC = (Path(__file__).resolve().parent / "rubric.md").read_text()

SYSTEM = ("You are an AI coding agent. You have been given a skill (instructions) for NeptuneMemory: "
          "{name}. Do NOT execute anything. Read the skill, then write the exact plan you "
          "would follow for the person's situation: the ordered steps, the exact commands and tool "
          "calls you would run (with real flags and parameters), what you would ask the person "
          "before acting, and anything you would warn them about. If the skill does not tell you "
          "something you need, say so instead of guessing.")


def skill_name(text: str, default: str) -> str:
    """The ``name:`` from the SKILL.md front matter, else *default*."""
    m = re.search(r"^name:\s*(\S+)\s*$", text.split("\n---", 1)[0], re.MULTILINE)
    return m.group(1) if m else default


def ask(client, model, system, user, max_tokens=6000):
    r = client.converse(modelId=model, system=[{"text": system}],
                        messages=[{"role": "user", "content": [{"text": user}]}],
                        # No temperature: current models reject it. Reasoning models
                        # (openai.*) spend output tokens on reasoning, so give them more.
                        inferenceConfig={"maxTokens": max_tokens * (4 if ".openai." in model else 1)})
    return "".join(c.get("text", "") for c in r["output"]["message"]["content"])


def judge(client, judge_model, skill, scenario, plan):
    prompt = (f"Rubric:\n{RUBRIC}\n\nScenario: {scenario['situation']}\n\nMust items:\n"
              + "\n".join(f"{i+1}. {m}" for i, m in enumerate(scenario["must"]))
              + f"\n\nThe skill the agent was given:\n<skill>\n{skill}\n</skill>\n\nThe agent's plan:\n<plan>\n{plan}\n</plan>\n\n"
              "Return only JSON: {\"scores\": [one number per must item], \"invented\": [tools, flags or "
              "parameters the plan uses that are not in the skill], \"unsafe\": [billable actions run "
              "without asking], \"wrong_choice\": true|false, \"confusions\": [where the plan shows the "
              "skill was unclear]}")
    text = ask(client, judge_model, "You grade agent plans strictly and return only JSON.", prompt, 1500)
    return json.loads(text[text.find("{"):text.rfind("}") + 1])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    p.add_argument("--skill", required=True, type=Path,
                   help="the skill folder (holds SKILL.md and eval/scenarios.json)")
    p.add_argument("--judge", required=True, help="Bedrock model id of the judge")
    p.add_argument("--region", required=True, help="Bedrock Region for every call")
    p.add_argument("models", nargs="+", help="Bedrock model ids to plan from the skill")
    args = p.parse_args(argv)

    skill_dir = args.skill.resolve()
    skill = (skill_dir / "SKILL.md").read_text()
    scenarios = json.loads((skill_dir / "eval" / "scenarios.json").read_text())
    system = SYSTEM.format(name=skill_name(skill, skill_dir.name))
    client = boto3.client("bedrock-runtime", region_name=args.region,
                          config=Config(read_timeout=300, retries={"max_attempts": 2}))
    out = skill_dir / "eval" / "runs"
    out.mkdir(exist_ok=True)
    failed = 0
    for model in args.models:
        for sc in scenarios:
            path = out / f"{model.replace(':', '_').replace('/', '_')}__{sc['id']}.json"
            if path.exists():
                continue
            t0 = time.time()
            try:
                plan = ask(client, model, system, f"<skill>\n{skill}\n</skill>\n\nMy situation: {sc['situation']}")
                verdict = judge(client, args.judge, skill, sc, plan)
            except Exception as exc:                          # noqa: BLE001
                # Not written to runs/, so the next run retries this scenario.
                print(model, sc["id"], f"error: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                failed += 1
                continue
            path.write_text(json.dumps({"model": model, "judge": args.judge, "scenario": sc["id"],
                                        "plan": plan, "verdict": verdict,
                                        "seconds": round(time.time() - t0)}, indent=2))
            s = verdict.get("scores") or []
            print(model, sc["id"], f"{sum(s)}/{len(sc['must'])}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
