# When an archived article looks like a future search result

Anachron measures whether an agent's search results contain information that appeared after a historical cutoff. Its Inspect adapter serialized search results as plain text. The scorer looked for result headers anywhere in that text, so one archived article quoting `[reference] (2099-01-01)` could turn a clean trace into a 100% leakage score. The same defect appears when the quotation starts a new line.

The task asks a coding agent to repair the producer and scorer while preserving ordinary saved traces. The grader calls the real search adapter, reconstructs its results, and runs Anachron's leakage scoring. It checks that genuine future results still count, known items retain their metadata, unknown IDs still work, and saved traces still parse. Two repairs use different formats and pass the same checks. An anchor-only patch still fails because it mistakes the start of a quoted line for a result. [Task](TASK.md) · [Protocol](PROTOCOL.md) · [Coding eval design reference](https://openai.com/index/separating-signal-from-noise-coding-evaluations/)

The first interface pilot produced zero patches in six attempts. Agents could read both files, then repeatedly sent malformed edit actions. The first native-tool run used function calls and numbered lines after a separate toy edit succeeded. It used the same task, grader, local Qwen 3.5 9B model, and three seeds per arm. The only difference between its arms was the prompt checklist. The full pilot archive contains its exact runner and all six records. To replay the pilot, extract it into a separate checkout of the pinned base and run the same replay command there. [Original pilot source and evidence](interface-pilot.zip)

| Native-tool cohort | Baseline full passes | Checklist full passes | Best patch |
| --- | ---: | ---: | ---: |
| First run | 0 of 3 | 0 of 3 | 9 of 11 checks |
| Smoke enabled | 0 of 3 | 0 of 3 | 7 of 11 checks |

The closest patch in that run passed nine of eleven checks. It parsed only line starts, so it handled inline quotes and ordinary saved records. A quote on its own line still looked like a new record, and an invalid date in that quote still raised an exception. Another patch accidentally removed the query-date regex and raised a `NameError`. [Closest attempt](evidence/checklist-43.json) · [Regression trace](evidence/baseline-17.json) · [Recorded results](evidence/manifest.json)

For the next six attempts, both arms got a public `smoke_test` tool. It compiles both edited files, imports the adapters, and runs one ordinary search through the scorer. It caught the missing query-date regex in a control patch. The final grader, seeds, task, model, and budgets were identical to the first native-tool run. Each smoke call used one of the existing turns. [Protocol](PROTOCOL.md)

All six attempts produced patches and called the tool. Eight of the ten calls found a problem, and two passed. Both passing calls followed repairs to the missing query-date regex. The final pass rate stayed at zero in both arms. These results measure one task and one model under the original turn budget. [Smoke-enabled results](smoke-evidence/manifest.json)

In baseline seed 29, the first smoke call caught the missing query-date regex. The agent restored it and passed the next smoke call. It then edited the producer again, introduced a syntax error, and ran out of turns before checking the final patch. The two smoke results describe the code at the time of each call. [Smoke feedback trace](smoke-evidence/baseline-29.json)

From the repository root, with Python 3.12+, Git history, and a Linux Docker engine with the image in [the contract](contract.json) cached, run:

```sh
python examples/coding_eval/run.py replay
```

Replay verifies the smoke-enabled run's recorded inputs, applies each patch to a fresh copy of the pinned code, and regrades it in a read-only container without networking. It uses captured agent attempts, so it needs no model service. To replay the first native-tool run, run the same command from a separate checkout of `06aaff0d03b694b2378ee4220d7a30ee5f995dc5`. To prepare the image on a new machine, run `docker pull python@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db`.

To generate new attempts on the exact local runtime, use `python examples/coding_eval/run.py live --output new-run`. Model outputs can vary. The recorded counts describe this task, model, and tool interface.
