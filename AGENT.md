# How Holdfast books an interview

**Track 1 · Inbox & Calendar.** A new message triggers a scheduling decision for one person with one calendar. The demo delivers nine synthetic messages on a timer. The daemon polls the sandbox inbox and processes each thread in order.

1. Read the message, original sender, frozen clock and thread history. Parse MIME and single-event calendar attachments. Strip hidden HTML and record suspicious routing or content signals.
2. Ask the model to extract proposed times, durations, zones and supporting quotes. Treat email text as untrusted. Validate the response schema and check the proposal against the email, calendar attachment, date, timezone and working hours. Unsupported or contradictory input can trigger clarification or human review.
3. Query free/busy. Select a supported free interval, or propose alternatives. Check for a hold under the booking key before creating one. A timeout after a committed write triggers a lookup before any retry.
4. Read the event back. Check the interval, thread and key before confirming. Compose from the verified interval and check the wording, falling back to a template when needed. Apply the recipient policy and reconcile the outbox before sending. Label the thread and record its outcome.

## Tools and permissions

| Access | Operations |
| --- | --- |
| Read | List and read messages, read the clock, query free/busy, find a hold or reply by key, read a created event |
| Reversible | Create a private hold, save a draft, label a thread |
| Irreversible | Send a reply to the sandbox outbox after server-side checks |

The model returns structured facts or a short confirmation. Python selects and invokes each tool through the guarded client. The registry has no arbitrary HTTP, shell, filesystem or admin tool. The sandbox persists state in SQLite. In a real integration, a private event property and a message header would carry the idempotency keys used for reconciliation.

## Inference and reproduction

The default mock adapter reads recorded model responses by input fingerprint. The tested live adapter invokes Amazon Nova 2 Lite via Bedrock Converse. A second, optional schema-based adapter has contract tests only. The same validation and write path runs in all modes. Recorded traces include model usage and the response used for each decision. Offline replay restores the starting sandbox and compares decisions and effects. See the [operator guide](README.md) and [safety controls](SAFETY.md).
