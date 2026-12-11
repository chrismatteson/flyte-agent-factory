# Lane shard admission

`flyte_agent_factory._lane_admission.Admission(store, request, cap, recover=False)`
provides a shared limit for the fast and slow launchers of one gate request.
`request` must identify that request uniquely and remain the same across both
lanes and restarts. `cap` is a positive integer or `None` for unlimited. All
callers must use the same durable state store and cap. Reopen with `recover=True`
when the record must already exist; a missing or malformed record fails closed.
Do not delete the record while any launcher or remote shard may still exist.

Before claiming submission in `_lane_recovery.Journal`, call
`acquire(run, head, lane, shard, attempt, owner, remote)` with that journal's
attempt identity and exact `RemoteExecution`. It returns `False` immediately
when full; the launcher may retry until its own deadline. A successful retry
with the same binding returns `True`, but does not authorize another create:
use the journal's `claim` and recovery protocol for that. A different owner or
remote cannot take over an attempt. An attempt already released cannot be
acquired again. The admission record retains completed bindings for this reason.

After an authoritative backend observation that the exact remote execution is
`succeeded`, `failed`, or `aborted`, call
`release(run, head, lane, shard, attempt, owner, terminal=evidence)` with a
`_lane_recovery.TerminalEvidence`. Repeating the release is safe. A timeout,
missing run, cancellation request or acknowledgement is not terminal evidence.
The component does not provide cancellation-based release: a caller must retain
the permit until terminal evidence even if it believes submission was cancelled.

A create RPC with an ambiguous result can have started a remote shard. Without
a backend guarantee that resolves or fences that create, releasing risks
exceeding the cap; retaining the permit may prevent progress indefinitely. The
launcher must recover the exact remote outcome or escalate for investigation,
not infer absence from a client timeout. The primitive bounds each admission
attempt, but cannot guarantee progress while the remote outcome remains unknown.
