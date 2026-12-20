# Review an OpenCode decision and export it

Use this procedure to prepare explicit local feedback for later Strands training. It applies to preferences and reviewed route, tool, and skill choices.

## Repeated project corrections

A direct standing rule can go straight to review. For a possible recurring project correction, the assistant can submit a preference with `observation: true`. The local policy counts distinct OpenCode sessions with the same project, category, topic and wording after case and whitespace normalization. It stores hashes of the observation and session in the local policy database. This table retains no raw messages. Hashes are persistent and can reveal repeated activity.

Every second matching session can trigger classification and the existing approval form. A suggestion reflects assistant observations, so confirm that it represents your intent before accepting it. One session cannot advance the count twice. Rejecting, closing or deferring a form leaves approved preferences unchanged. A new pair is required for another automatic proposal. Changing projects or topics starts a separate count. Paraphrases are compared against approved preferences at review time but do not accumulate together.

## Review a decision and export feedback

1. In the same OpenCode session, ask to review the last model route, tool choice, or loaded skill. For example, ask **Review the model route from my previous task**.
2. Choose **Approve**, **Reject**, or **Defer** in the review form. An explicit choice creates a label. Closing the form leaves it unrecorded.
3. Export to a new file in a private directory outside the checkout.

   ```sh
   destination_dir=$(mktemp -d "$HOME/opencode-feedback.XXXXXX")
   chmod 700 "$destination_dir"
   python3 -B "$HOME/.config/rex/gateway/opencode/plugins/engram-memory/memory.py" \
     export-feedback "$destination_dir/feedback.jsonl"
   ```

The exporter refuses to overwrite an existing file. Treat preference proposals and evidence as private. Keep the export out of Git and review it before using it as fine-tuning data. See [Engram feedback for Strands](../../gateway/README.md#engram-feedback-for-strands).

## Check an export without displaying review content

Run this after the export command above, in the same shell. It reports counts by category instead of printing the proposals or evidence.

```sh
python3 - "$destination_dir/feedback.jsonl" <<'PY'
from collections import Counter
import json
from pathlib import Path
import sys

with Path(sys.argv[1]).open(encoding="utf-8") as stream:
    counts = Counter(json.loads(line)["decision_task"] for line in stream)
print(dict(sorted(counts.items())))
PY
```

A new profile may produce an empty export. If a review is missing, check that you submitted a choice and that the source task is still eligible in the same session. Deferring a proposed preference leaves the approved memory intact. Keep the exported labels separate from runtime usage logs.

[All how-to guides](../how-to.md)
