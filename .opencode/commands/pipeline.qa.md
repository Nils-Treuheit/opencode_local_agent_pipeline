---
description: Independently QA a synthesis on the local qwen4 judge
agent: qa-judge
model: ninfer/qwen4-35b-a3b#medium
---

Independently QA run `$ARGUMENTS`. Spot-check citations against local notes and write `reports/$ARGUMENTS/qa.json` with verdict, scores per check, findings and summary. Do not edit the synthesis.
