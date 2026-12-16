# Local role prompts (copied from codex_opencode_pipeline)

Local-only role prompts for the OCLAP local implementation stack (qwen / inkling / gemma4 / gpt-oss-20b).
Cloud GPT planner/researcher/final-goal-alignment roles are intentionally not copied.

| Prompt | Use |
|---|---|
| `implementer.txt` | Bounded production-code implementation (local Qwen). |
| `test-author.txt` | Independent real-behavior tests (local Inkling). |
| `reviewer.txt` | Local review/adjudication support (Inkling over local critique evidence). |
| `local-critic.txt` | Independent local critic (gpt-oss-20b text / gemma4 multimodal). |
| `local-critic-synthesis.txt` | Inkling adjudicates local critic reports against evidence. |
| `verifier.txt` | Real-application verification / evidence capture. |

Runtime note: model IDs/routes are defined by the harness + `config/routing.json`/executor; this repo's OCLAP routing uses Qwen4 primary with Qwen3.8 fallback behind Qwen4/Qwen3.6.
