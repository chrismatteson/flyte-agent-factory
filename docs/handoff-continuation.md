# Durable author handoff continuation

Queue removal after acceptance and restoration after a conclusive refusal now use a durable
before/after transition. Startup finishes an interrupted transition before inspecting the handoff.
`sending` and `accepted` still block restart unless reconciled: engine completion correlation and
the complete operator-reconciliation crash protocol remain separate work. The transition tests cover
queue writes on either side of a crash; exhaustive process-loss and adapter-boundary coverage remains.

This patch is intentionally incremental. It retains the destination marker and a copy of the
submitted work, and blocks restart when submission may have run. It does not yet complete delivery:
accepted handoffs remain blocked on restart and there is no operator recovery flow for them.

1. Give the session a durable delivery journal with pending, sending, accepted and completed states,
   including the exact batch and destination identity. Commit the sending state before submission,
   preserve later queued messages independently, and make every checkpoint boundary idempotent.
2. Connect completion to each real engine: Claude's successful result event, Codex's turn.completed
   and successful exit, and Gemini's successful semantic result. Correlate the signal to the submitted
   batch and persist completion before clearing the destination marker. A refusal must restore only
   the refused batch, in order. A crash without a conclusive signal must remain blocked.
3. Add an explicit, audited operator reconciliation path for ambiguous execution, tied to the journal
   contents, so a resolved handoff can continue without guessing or replaying side effects.
4. Exercise real AuthorSession and engine adapters through process loss at every write, acceptance,
   refusal and completion boundary, including new messages arriving during delivery and repeated
   restarts. Run the full fast and slow checks and have verify review the result.

## Remaining implementation plan

The current `sending` and `accepted` records are deliberately fail-closed; they are not proof of
completion. Keep that behavior until the entire recovery protocol and its crash tests are in place.

- Persist a batch identifier, exact submitted text and pending items, and destination identity before
  submission. Serialize batch selection with `AuthorSession.submit`, and keep messages received later
  separate. Make restart recovery of every journal and pending-file write idempotent.
- Correlate completion to that batch at the engine boundary. Claude has both stream and PTY startup
  paths: only a successful structured result can establish completion; do not infer it from terminal
  idleness. Codex needs both `turn.completed` and successful process exit. Gemini needs its successful
  semantic result. A result from another queued or autonomous turn must not complete this batch.
- Persist completion before removing the destination marker. Restore only the recorded batch on a
  conclusive refusal, ahead of later messages, without duplicating it after a crash.
- Provide an operator reconciliation operation bound to the exact journal identity and batch, with a
  durable audit record of the decision. Define and test ordering between the audit record, resolution,
  pending messages and marker removal; an interrupted reconciliation must remain safe to retry.
- Exercise real session and adapter paths offline with process loss around every write and outcome,
  including concurrent messages and repeated restarts. Run fast and slow checks and hand the changes
  to verify for independent review.
