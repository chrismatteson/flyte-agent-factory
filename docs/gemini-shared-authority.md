# Gemini shared authority blocker

The bucket backend cannot safely run the current Secret operation journal. A
reservation binds an account and target, reserves operation IDs and observations,
then publishes pending records. These changes must be indivisible: conditional
writes to individual bucket keys can leave a partial reservation or allow two
contenders to make incompatible decisions. The journal rejects this backend before
submitting a Secret change. Keep that rejection until an end-to-end authority
and migration are in place.

Even an atomic journal alone does not identify an upstream account. Account IDs
are hashes of configured names; aliases of the same upstream account can have
different IDs. The reverse binding recognizes the same pinned Secret target
within one store, not credential copies in different Secrets, clusters or stores.
The deployed cluster identifier is derived from the Secret UID, so it does not
provide an independent cluster or account identity. Two separate authorities
can each accept a lease for the same upstream account without observing one
another. Neither a bucket lock nor a hash of a credential proves otherwise;
credentials may rotate or multiple credentials may identify the same account.

A viable design needs an operator-controlled, durable registry with a canonical
upstream account identity and a single, explicitly provisioned authority for
that account. All aliases and credential copies must be mapped to that identity
before admission, and all deployments must be forced to use the same authority;
unknown or conflicting mappings and unavailable registry reads must deny admission.
The authority must atomically serialize identity binding, operation ID uniqueness,
observation guards, pending records, and finish workflow transitions. One option
is a transactional database with unique constraints and serializable transactions;
a single CAS-updated aggregate object could provide atomicity only if its store
contract guarantees linearizable conditional reads and writes, durable identity,
and no independent aggregate can be created for the same account. Secret CAS
and process-death containment are still needed because the journal and Kubernetes
Secret cannot commit together. Ambiguous outcomes remain pending for reconciliation.

Migration requires a coordinated maintenance window: stop admission everywhere,
prevent old binaries and alternate stores from starting new work, establish that
all prior holders have stopped and credentials are contained, and reconcile every
pending operation and legacy binding. Inventory and resolve all aliases, Secret
copies, clusters and stores against the canonical account registry. Provision the
new authority and its bindings while admission remains disabled, then enable only
clients enforced to use it. If the inventory or containment cannot be established,
remain closed. Rolling migration with old and new authorities independently
admitting work is unsafe. Restoring or replacing an authority likewise requires
fencing the old one and reconciling state before admitting again.
