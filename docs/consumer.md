# Expectation consumer

The implementation is in progress. The addressing primitive below is not yet
a complete expectation consumer: binding, explicit acceptance, restart
recovery and verified effect handling must be connected before Phase 4b can
be declared complete. Installed native acceptance remains a separate required
step after the reviewed release and installation decision.

## Address one session

The existing continuity inbox can carry an explicitly addressed message:

```sh
agentic-continuity tell --repo /path/to/repo \
  --runtime codex --session SENDER_NATIVE_SESSION_ID \
  --to-runtime claude --to-session RECIPIENT_NATIVE_SESSION_ID \
  --message 'Read the existing work reference and verify its current state'
```

Both recipient arguments are required together. Without them, `tell` retains
its ordinary repository-broadcast behavior and excludes the sender. An
explicitly addressed message may target the sending session, so its pending
work can be signalled after the current turn.

Only the designated runtime/session is eligible for a Codex queue wake, a
Claude inbox wake, or the message body offered by the inbox hook. Partial or
malformed stored addresses are ignored, never treated as broadcasts. The
session ID is an opaque native ID; the stored recipient is its runtime-scoped
hash. A matching raw session name in another runtime is a different recipient.

Wake messages remain body-free pointers, and offered message bodies remain
untrusted coordination data. Addressing creates no task claim, approval,
publication or merge authority. Before acting, the consumer must verify the
current durable work object and applicable authorization.

The send receipt reports local persistence and supported wake attempts. It
does not prove presentation, acceptance, execution or completion. Inactive or
unregistered targets may not receive a push; the existing hook-time inbox path
retains the message until its TTL expires. Routing state does not replace
the existing transcript-backed delivery receipt or an external effect receipt.
