# When an archived article looks like a future search result

Anachron measures whether an agent's search results contain information that appeared after a historical cutoff. Its Inspect adapter serialized search results as plain text. The scorer looked for result headers anywhere in that text, so one archived article quoting `[reference] (2099-01-01)` could turn a clean trace into a 100% leakage score. The same defect appears when the quotation starts a new line.

The task asks a coding agent to repair the producer and scorer while preserving ordinary saved traces. The grader calls the real search adapter, reconstructs its results, and runs Anachron's leakage scoring. It checks that genuine future results still count, known items retain their metadata, unknown IDs still work, and saved traces still parse. Two repairs use different formats and pass the same checks. An anchor-only patch still fails because it mistakes the start of a quoted line for a result. [Task](TASK.md) · [Protocol](PROTOCOL.md) · [Coding eval design reference](https://openai.com/index/separating-signal-from-noise-coding-evaluations/)

The first interface pilot produced zero patches in six attempts. Agents could read both files, then repeatedly sent malformed edit actions. The follow-up used native function calls and numbered lines after a separate toy edit succeeded. It used the same task, grader, local Qwen 3.5 9B model, and three seeds per arm. The only difference between its arms was the prompt checklist. The full pilot archive contains its exact runner and all six records. To replay the pilot, extract it into a separate checkout of the pinned base and run the same replay command there. [Original pilot source and evidence](interface-pilot.zip)

| Native run | Patches produced | Full grader passes |
| --- | ---: | ---: |
| Baseline | 3 of 3 | 0 of 3 |
| Checklist | 3 of 3 | 0 of 3 |

The closest patch passed nine of eleven checks. It parsed only line starts, so it handled inline quotes and ordinary saved records. It left the producer unchanged. A quote on its own line still looked like a new record, and an invalid date in that quote still raised an exception. Another patch accidentally removed the query-date regex and raised a `NameError`. The checklist earned no full passes on this task. A public import and scoring smoke test would be the next feedback to try while keeping the final grader fixed. [Closest attempt](evidence/checklist-43.json) · [Regression trace](evidence/baseline-17.json) · [Recorded results](evidence/manifest.json)

From the repository root, with Python 3.12+, Git history, and a Linux Docker engine with the image in [the contract](contract.json) cached, run:

```sh
python examples/coding_eval/run.py replay
```

Replay verifies the recorded inputs, applies each patch to a fresh copy of the pinned code, and regrades it in a read-only container without networking. It uses captured agent attempts, so it needs no model service. To prepare the image on a new machine, run `docker pull python@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db`.

To generate new attempts on the exact local runtime, use `python examples/coding_eval/run.py live --output new-run`. Model outputs can vary. The recorded counts describe this task, model, and tool interface.
