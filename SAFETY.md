# Safety and trust boundaries

Run Holdfast on a trusted local machine with synthetic mail. The sandbox and monitor bind to loopback. Local processes under the same user can read the database, call admin endpoints or edit traces. The sandbox is single-user and has no account isolation.

| Control | Enforcement | How to check |
| --- | --- | --- |
| Reply policy | The guarded client checks the original sender and allowed domain. A confirmation requires a matching private hold read-back. Blocked sends become drafts. | Set `SEND_MODE=draft` and run the happy demo in a fresh working directory. |
| Sender review | When a non-scheduling email lists a Reply-To on a different domain from From, Holdfast flags the thread and labels it for human review. The operator can verify the sender through a trusted channel. | Open the [case 02 trace](tests/trap-pack/sender-review/02-urgent-from-the-ceo.jsonl) in the monitor and select **Attention**. |
| Budget | Each email has a step limit and at most two model calls. The run checks the projected token cost before dispatch. Unknown usage keeps its reservation. | The monitor and JSONL show spend and remaining budget. The safety tests cover pre-dispatch rejection. |
| Live monitoring | The loopback monitor streams audit events and exposes reasons, policy decisions and budget. Requests to stop a run require its current token and pass an origin check. | Open the printed monitor URL during the demo. |
| Kill and recovery | The stop flag survives process exit. Cancellation interrupts an in-flight sandbox request. A synchronous provider call may finish remotely after cancellation. Holdfast discards its result. Resume looks up prior writes before repeating them. | Follow the delayed-write exercise in the [README](README.md). |
| Audit | Each JSON line includes a sequence number and a hash linking it to the previous record. Validation requires a terminal event. Git preserves the published copy. | Run `python -m holdfast audit check <trace>` and `python -m holdfast replay <trace>`. |

## Security review

- SQLite statements bind external values as parameters. The dashboard writes event data using DOM text nodes. It restricts scripts and connections to the same origin.
- The delivery endpoint caps streamed mail at 512 KiB and parses MIME. Raw messages stay in SQLite. Attachment names never become server-side file paths. Mail content cannot direct a network fetch. Pack inputs must match a pinned digest and stay under the selected directory.
- The sandbox checks allowed hosts and rejects cross-origin writes. The monitor also checks the run token. The web services expose no paid inference endpoint. Credentials and provider calls stay in the Python process. Git ignores local environment files and runtime state. Trace evidence can include model output and synthetic scheduling details. Use only synthetic data when recording.
- Password hashing, MFA, password reset throttles, account ownership checks, database row-level policies, cookie sessions, JWT signing, default account passwords and webhook signatures do not apply to this local single-user service. There is no public frontend build or source-map deployment. Access by another local process is within the sandbox's trust boundary.
- The audit chain detects edits relative to a trusted copy. Anyone with write access to the entire trace can replace the file and recompute its hashes.

On 28 November 2026, a dependency audit with `pip-audit` found no known vulnerabilities in the installed runtime and optional provider dependencies. The local editable project was excluded from the advisory lookup. A separate pattern scan checked commit metadata, tracked paths, historical file contents and the working tree for credential patterns and private keys.
