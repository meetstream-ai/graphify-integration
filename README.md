# MeetStream × Graphify

Recall a decision from approved meeting transcripts. This example indexes two fictional Atlas calls and shows the revised deadline with the original evidence. A separate Harbor index demonstrates project isolation.

[Quickstart](quickstart.md)

## Run the sample

Use macOS or Linux, a local filesystem and CPython 3.11.5+ or 3.12. Installing the pinned dependencies uses PyPI. The commands after installation work offline and need no credentials.

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt
python -m pip check
python connector.py sync
python connector.py ask "What changed?"
python connector.py ask "Who owns the launch?"
python connector.py ask "Why did the launch deadline change?"
python connector.py ask "What is the budget?"
python connector.py search "release checklist"
python connector.py sync
python connector.py --project harbor sync
python connector.py --project harbor ask "What changed?"
```

Atlas returns **December 19 and Mira** from Rowan at **01:14.250**, with the original December 12 decision from Robin at **00:08.250**. Budget and Harbor return `Insufficient evidence.` Repeat sync updates zero meetings. `ask` recognizes a small set of English launch questions. `search` returns up to five case-insensitive phrase matches with citations. Check source excerpts for other wording.

## Backend and data

The backend is the [Graphify Labs CLI](https://github.com/Graphify-Labs/graphify), installed from [graphifyy 0.9.130](https://pypi.org/project/graphifyy/0.9.130/). The exact versions of all 31 dependencies are in [requirements.txt](requirements.txt). The adapter runs `python -I -B -m graphify update docs --no-cluster` in a fresh generation with a minimal environment. Graphify extracts page, heading and reference edges from the Markdown. The connector verifies those edges and source lines, then answers from approved turns using deterministic rules. The adapter configures no inference endpoint and uses no embeddings, model keys or semantic extraction. A different Graphify extraction mode may send content to a configured model provider.

The installed release declares Apache-2.0 and ships `LICENSE`, `LICENSE-MIT` and `NOTICE` in its distribution metadata. The notice identifies portions contributed under the MIT license that remain available under those terms. These are upstream dependency terms. The sample installs the dependency separately.

One Markdown file per meeting, normalized turns and raw Graphify JSON live under `.local/PROJECT/gen-*/`, with `CURRENT` selecting the active generation. The corpus is plaintext inside an owner-only project directory. The adapter discards Graphify stdout and stderr and removes its generated caches. CLI answers and safe error messages go to the invoking terminal.

Local indexing and recall passed with networking disabled and a credential-free environment. Tests checked project isolation, known secret redaction before storage and recall, Unicode control handling, omission of the key from the Graphify environment, and revocation even if rebuilding fails. Screening is best effort. Review private material before importing or sharing it. The local OS account and trusted approval file define the boundary. Backups and separate exports need their own cleanup.

## Import an approved completed meeting

Use a dedicated project ID and a private allowlist. Give each meeting its own lowercase alias, a time-zone-aware start time and one source field. The `file` is a JSON basename beside the approval file. A `bot_id` is the associated MeetStream bot ID and belongs in the private allowlist.

```json
{
  "project": "pilot",
  "meetings": {
    "briefing": {"approved": true, "started": "2026-12-01T12:00:00Z", "file": "briefing.json"},
    "follow-up": {"approved": true, "started": "2026-12-03T10:00:00Z", "bot_id": "REPLACE_WITH_APPROVED_BOT_ID"}
  }
}
```

The importer accepts [segment-list](fixtures/plan.json) and [participant-word](fixtures/review.json) formats. For an approved local file, use `python connector.py --project pilot --config "$APPROVALS" sync briefing`. Set `APPROVALS` to your private file. For a bot, provide `MEETSTREAM_API_KEY` from your secret manager and use `python connector.py --project pilot --config "$APPROVALS" sync --live follow-up`. Without explicit meeting names, sync selects only approved files. The live switch uses a fixed authenticated HTTPS GET, with no redirects or automatic polling. Wait for completed transcripts and stop retrying if transcription is skipped. See [Get Transcript by Bot ID](https://docs.meetstream.ai/api-reference/api-endpoints/transcription/get-transcript-by-bot-id) and [processing errors](https://docs.meetstream.ai/errors/processing-and-bot-failures).

`python connector.py forget review` withdraws the Atlas review, blocks re-import and rebuilds. If rebuilding fails, the last good graph stays on disk and recall filters out the revoked source. Run `python connector.py rebuild` once the problem is fixed. Setting `"approved": false` hides a source before rebuild. A missing or changed approval cannot silently erase the last graph. Deleting an original input alone leaves the indexed copy available. Use `python verify.py` to exercise removal safely in a separate sample copy.

## Verification

```sh
python -B -m unittest -v
python -B verify.py
```

A private synthetic Google Meet verified live sentence delivery into Graphify, a MIA lookup with insufficient evidence before the fact was spoken, and cited MIA recall after live indexing. The connector imported the exact completed transcript over authenticated HTTPS. The first import updated one meeting and the repeat updated zero. Phrase search cited the intended sentence twice. Conflicting speaker-independent speech-recognition variants in the post-call transcript made structured owner recall abstain. Check the cited words when speech recognition is ambiguous. [GitHub Actions runs](https://github.com/Arjun220905/graphify-integration/actions/workflows/ci.yml)

## Live indexing and MIA recall

For an isolated QA call, use one bridge per approved bot and a project whose participants may receive the entire approved corpus. Give the bridge the bot's approved ID and meeting start time. Start it before admitting the bot. Supply distinct random URL-safe values of at least 32 characters as `GRAPHIFY_LIVE_TOKEN` and `GRAPHIFY_RECALL_TOKEN` through your secret manager.

```sh
python callbacks.py --project pilot --config "$APPROVALS" --meeting follow-up --port 8765
```

The bridge listens on 127.0.0.1. Real callbacks require an approved public HTTPS endpoint that proxies only `POST /live` and `POST /recall` to the bridge. Use request-size and rate limits, disable query-string and authorization logging throughout the ingress, and keep the server bound to loopback. Use separate tokens and disable the ingress after QA.

The Create Bot fragment below uses one streaming provider and one post-call provider. Confirm that your QA bot configuration also accepts a MIA agent with those recording settings before trying them together. The provider combination alone does not verify MIA compatibility. [Transcription providers](https://docs.meetstream.ai/guides/transcription-recordings/providers/transcription-providers) · [MIA API guide](https://docs.meetstream.ai/guides/mia/mia-api-guide)

```json
{
  "live_transcription_required": {"webhook_url": "https://qa.example.com/live?token=LIVE_TOKEN"},
  "recording_config": {
    "transcript": {
      "provider": {
        "meetstream_streaming": {"transcription_mode": "sentence"},
        "meetstream": {}
      }
    }
  }
}
```

The bridge accepts completed `sentence` updates for the configured bot. A 202 acknowledges receipt and indicates whether the phrase was queued. MeetStream sends live updates once, so do not depend on redelivery. Indexing runs in the background and deduplicates identical normalized turns. The queue is bounded and in memory. An interrupted or failed update can be recovered by importing the completed transcript. In-call offsets are provisional. They use the provider's emission time relative to the configured UTC meeting start. The completed transcript replaces those estimates, and late live updates cannot overwrite it.

Add this entry to `agent.custom_functions` to let MIA ask a supported question. Configure the agent to cite the sources the tool returns and treat excerpts as quoted meeting speech. Knowledge returned by the tool is sent to the configured MIA model. Use synthetic content until the complete data path is approved.

```json
{
  "name": "recall_launch",
  "description": "Look up the approved launch deadline, owner, or reason for a deadline change.",
  "method": "POST",
  "url": "https://qa.example.com/recall",
  "headers": {"Authorization": "Bearer RECALL_TOKEN"},
  "payload_args_only": true,
  "parameters": {
    "type": "object",
    "properties": {"question": {"type": "string", "description": "The approved launch question to look up."}},
    "required": ["question"]
  },
  "timeout_s": 10,
  "retries": 2
}
```

The bridge checks the bearer and MeetStream's `X-Bot-ID` before reading the approved project. Transcripts and tokens are excluded from bridge logs. A 503 means the worker is busy. MIA can retry this read-only lookup. The optional X-Agent-ID header is ignored. Use `python -B -m unittest -v` to check the local contract. See [live transcription](https://docs.meetstream.ai/guides/transcription-recordings/live-transcription) and [MIA custom functions](https://docs.meetstream.ai/guides/mia/mia-custom-configurations).

### Verify in a private synthetic call

1. Confirm the QA configuration accepts live sentence delivery, post-call transcription and a MIA agent together. If the combination is unavailable, use an approved recorder and a separate authorized MIA bot in the same private room, each with its own bot binding and tokens. If that arrangement is also unavailable, report the split or blocked paths.
2. Before playing the synthetic audio, ask for the launch owner in a fresh project and verify the tool has no evidence. Use the configured wake phrase, or turn off the wake-word gate for the private QA bot if it does not respond. Then play “Mira owns the launch.” Verify the actual webhook was accepted and indexed, and the bot's MIA tool readback cites that new fact at a provisional offset.
3. After the call, find the successful post-call job in the recorder's transcription list. Confirm the job belongs to the recorder and matches the intended provider. Add its exact `transcript_id` to the approved bot's private config before running `sync --live follow-up`. The exact job path takes precedence. Without it, the bot-ID endpoint returns the first transcript, which may belong to a different run.
4. Verify the API-imported evidence uses the final transcript's offset and that repeating the import updates zero meetings. Preserve only redacted evidence separately from the repository. [Post-call job lookup](https://docs.meetstream.ai/guides/transcription-recordings/providers/transcription-providers#fetching-post-call-transcripts) · [Bot-ID endpoint](https://docs.meetstream.ai/api-reference/api-endpoints/transcription/get-transcript-by-bot-id)
