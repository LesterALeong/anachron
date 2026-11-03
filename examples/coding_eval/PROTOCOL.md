# Trial protocol

This follow-up offers both arms the same public `smoke_test` tool during editing.
It checks syntax, adapter imports, and one ordinary scoring input. The tool takes
one of the existing turns, and its execution time counts against the existing
attempt deadline. It uses a separate probe and a read-only candidate snapshot.
The earlier native-tool cohort is the comparison. The task, model, settings,
seeds, order, checklist, and final grader are fixed to that cohort. Record each
smoke call and its feedback. Compare full passes and per-check outcomes across
the paired slots, with smoke use as descriptive evidence.

The archived interface pilot completed all six slots with zero usable patches.
Its action schema accepted reads but repeatedly produced malformed edit requests.
The earlier native-tool cohort changed the shared interface to Ollama function
calls with numbered lines after a successful toy edit. The interface pilot and
the two native-tool cohorts are reported separately.

The prompt checklist may help an agent repair both ends of the Inspect search result path while preserving saved transcripts. The cheapest test is one real defect, one installed model, and three matched seeds. A completed attempt earns a pass only when the frozen grader accepts every check. The controls must reject the original and the anchor-only patch, and accept the independently authored JSON and line framing patches.

Run all six scheduled attempts from the pinned commit, sequentially on the local GPU. Use the same model, generation options, tool interface, and grader in both arms. The checklist is the sole treatment. Keep the request and response evidence and patch for every attempt. A provider or grader error is recorded separately from a rejected patch, and an error never earns a pass. The schedule gets one attempt per slot. A change to the protocol or environment requires a separately labeled run. The per-turn timeout, turn cap, and Docker limits bound the cost. Model and grader infrastructure are local, with no paid provider or new model download.

Compare observed passes and paired seed outcomes on this task. When all attempts in an arm can be graded, report the fraction of observed two-attempt subsets with at least one pass and with two passes. Inspect traces to explain specific failures. If the checklist helps here, try it on a separate task before making a broader claim. If results are mixed or the attempts fail before reaching the issue, keep the original measurement and identify the next change from the traces. The replay regrades captured patches using the frozen oracle.
