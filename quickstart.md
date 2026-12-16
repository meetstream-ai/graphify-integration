# Recall an earlier decision

Install the dependencies using the [README](README.md). Run all commands from the Graphify directory.

1. Run `python connector.py sync` to index the two fictional Atlas calls.
2. Run `python connector.py ask "What changed?"`. The launch moved from December 12 to December 19 and Mira now owns it. Compare [the correction at 01:14.250](fixtures/review.json) and [the original at 00:08.250](fixtures/plan.json).
3. Ask `python connector.py ask "What is the budget?"`. The graph has no supporting evidence. Try `python connector.py search "release checklist"` to find matching words in the transcript.
4. Run `python -B verify.py` to try replay, isolation and withdrawal in a disposable copy.

## Try a fictional QA transcript

```sh
python connector.py --project qa --config fixtures/qa.json sync
python connector.py --project qa --config fixtures/qa.json search "blue notebook"
python connector.py --project qa --config fixtures/qa.json rebuild
python connector.py --project qa --config fixtures/qa.json search "blue notebook"
python connector.py search "blue notebook"
```

Both QA searches cite `qa/qa-call#t=21-2` at 00:21.000. Atlas returns no match. The [fixture](fixtures/qa-call.json) contains invented speech.

For a private QA call, see [Live indexing and MIA recall](README.md#live-indexing-and-mia-recall). The bridge requires an approved bot and HTTPS ingress for vendor callbacks.
