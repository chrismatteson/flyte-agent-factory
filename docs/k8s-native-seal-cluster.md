# What a cluster must provide for pod-sealed roles

A sealed role runs its engine in a pod of its own (`docs/seal-pod-design.md`). The pod shape is only half of the
seal: the **cluster** enforces what the pod may reach. This page lists exactly what the infrastructure project
(`terraform-flyte`, branch tf-gke-refresh, personal-agent-workspace PR #244, `projects/terraform-flyte-gcp`)
provides, each with a command that checks it. The factory cannot read NetworkPolicies from inside a pod (the
task service account gets 403), so it never trusts that they exist: it tests them by behaviour (last section).

What a sealed pod may reach, and nothing else:

| Peer | Why | Where it is decided |
|---|---|---|
| the relay in the launching (harness) pod, one TCP port | the model, the work, the bridge | NetworkPolicy, by pod label |
| the object store (bucket) | Flyte reads inputs and writes outputs | NetworkPolicy ipBlock + the pod's identity |
| the metadata server | the pod's identity (Workload Identity / IRSA) | NetworkPolicy ipBlock |
| cluster DNS | only with `[seal] dns = "cluster"` | NetworkPolicy, optional rule |

No Flyte API, no kube API, no other pod, no internet. The factory ships **no general egress proxy**: the relay
is the only door, and it carries one role's model traffic.

### The owner's decision (#157) and how the seal meets it

| #157 element | How the seal meets it | Profile key |
|---|---|---|
| portable Kubernetes NetworkPolicy, default-deny egress | `networking.k8s.io/v1`, `policyTypes: [Egress]`, selects the egress label; any CNI that enforces NetworkPolicy (§1) | `[seal] egress_label` |
| allow DNS | opt-in: renders kube-dns (UDP and TCP 53); the self-check then stops requiring DNS to fail | `[seal] dns = "cluster"` |
| allow the `flyte` namespace | narrowed to the relay pods in that namespace, one port (see below) | `[seal] relay_label`, `relay_port`, `namespace` |
| allow private.googleapis.com 199.36.153.8/30 | default ipBlock rule, TCP 443 (§3) | `[seal] storage_cidrs`, `storage_port` |
| bucket-only service account | §4: `automountServiceAccountToken: false`; the identity reaches the runs bucket only | `[seal] service_account`, `expected_identity` |
| FQDN rules only as an optional extra | not required; a FQDNNetworkPolicy may be layered on top, the probe still measures behaviour | none |
| no factory proxy | none: the relay is a per-role model route, not a general egress proxy | none |

The default is **stricter** than the decision's literal wording, for two reasons (decision recorded on the run,
2026-12-18):

- **No DNS by default.** kube-dns forwards to the internet, so a resolver is a channel for exfiltration (queries)
  and infiltration (TXT answers from any public zone). Names the pod needs resolve through `hostAliases`
  (`docs/seal-pod-design.md` §7). `dns = "cluster"` restores the rule for clusters that need it.
- **The relay pods, not the whole `flyte` namespace.** The namespace holds flyteadmin and other task pods, some
  with credentials. The seal probe (`_seal_probe`) verifies that the Flyte API and the kube API are unreachable
  from a sealed pod (the per-pod self-check tests a public address and DNS); a namespace-wide rule would fail the
  probe, so it is deliberately not offered as a key.

## What terraform-flyte provides, and what it does not

| Piece | From terraform-flyte (tf-gke-refresh, PR #244)? | Section |
|---|---|---|
| NetworkPolicy-enforcing dataplane (Dataplane V2) | yes | 1 |
| Private Google Access routing to `199.36.153.8/30` | yes (already routed on the personal cluster) | 3 |
| `flyte-task` identity and the `flyte-backend-pods` admission policy | yes (existing) | 4 |
| The NetworkPolicy itself | no: rendered by `ops/seal_netpol.py`, applied by Helm/`kubectl` | 2 |
| A dedicated sealed GSA/KSA with a prefix condition, audit logs | no: recommended, owner's decision | 4 |
| Private `googleapis.com` DNS zone, gVisor pool (`[seal] runtime_class`), `FQDNNetworkPolicy` | optional extras only | 2 (FQDN), 3 (DNS zone, gVisor) |

There is no egress proxy anywhere in this design. Each section below has its verification command.

## 1. A NetworkPolicy-enforcing dataplane

GKE: Dataplane V2 (`ADVANCED_DATAPATH`, Cilium). tf-gke-refresh enables it; the live cluster already shows the
`cilium.io` API group. EKS: the VPC CNI with network policy enabled, or Cilium/Calico. Without an enforcing CNI a
NetworkPolicy is accepted and silently does nothing, which is the case the probe exists to catch.

```sh
kubectl get ds -n kube-system | grep -E 'cilium|anetd|calico'      # an enforcing agent runs on every node
gcloud container clusters describe CLUSTER --format='value(networkConfig.datapathProvider)'   # ADVANCED_DATAPATH
```

## 2. The NetworkPolicy

`docs/seal/networkpolicy-gke.yaml` is the policy for the default `[seal]` values (a test keeps it equal to the
renderer's output). Render it for **your** profile, which is what to apply:

```sh
uv run python ops/seal_netpol.py --profile <your-profile> | kubectl apply -f -
# a different namespace than [seal] namespace:  --namespace <ns>
kubectl get networkpolicy factory-sealed-egress -n flyte -o yaml
```

It selects pods labelled `factory-egress: none` (`[seal] egress_label`) in the Flyte namespace and allows egress
to: the storage CIDRs on `storage_port` (default `199.36.153.8/30:443`, Google's private VIP), the metadata
server (`169.254.169.254/32:80`, and `169.254.169.252/32:988` on GKE; drop that one if the probe shows it
unneeded), and pods labelled `factory-seal-relay: "true"` (`relay_label`) on `relay_port` (default 18555).
There is **no DNS rule** and no namespace selector. With `[seal] dns = "cluster"` the policy adds UDP/TCP 53 to
`kube-dns` in `kube-system`, and nothing more; that opens DNS as an exfiltration channel, which is why it is off.

Install it with the cluster (Terraform `helm/` or `kubernetes_manifest`) by embedding the rendered YAML, or by
hand once per cluster. Re-render and re-apply when `[seal]` network keys change.

GKE's `FQDNNetworkPolicy` is an optional extra only (it could pin hostnames instead of the VIP). Nothing here
needs it and the seal does not depend on it.

## 3. Private Google Access to the bucket

Sealed pods reach `storage.googleapis.com` at `199.36.153.8/30` (`private.googleapis.com`), which routes inside
Google's network without a public address. The routing already exists on the personal cluster (reachable from
pods in the probe).

**The private DNS zone is optional.** With the default `dns = "none"` the role pod resolves nothing: its
`/etc/hosts` is written from `[seal] host_aliases` (`storage.googleapis.com`, `www.googleapis.com`,
`oauth2.googleapis.com` to `199.36.153.8`; `metadata.google.internal` to `169.254.169.254`). It is **required**
only with `dns = "cluster"`, or when the Flyte runtime in the pod needs a Google name that is not aliased. Then
provide a private zone `googleapis.com.` bound to the cluster VPC:

```
private.googleapis.com.   A      199.36.153.8 199.36.153.9 199.36.153.10 199.36.153.11
*.googleapis.com.         CNAME  private.googleapis.com.
```

Check that the VIP is routable from the cluster and answers for the storage host (any HTTP status means it is
reachable; a timeout means it is not):

```sh
gcloud compute routes list --project <project> --filter='destRange~199.36.153'   # a route to 199.36.153.8/30
kubectl run pgacheck -n flyte --rm -it --image=curlimages/curl --restart=Never -- \
  curl -sS -m 5 -o /dev/null -w '%{http_code}\n' --resolve storage.googleapis.com:443:199.36.153.8 https://storage.googleapis.com/
```

```sh
gcloud dns managed-zones list --filter='dnsName=googleapis.com.'
kubectl run dnscheck -n flyte --rm -it --image=busybox --restart=Never -- nslookup storage.googleapis.com
# expect 199.36.153.x, not a public address
```

**gVisor is optional.** The seal does not need it: isolation comes from the pod, its identity and the
NetworkPolicy. To also run every role pod under gVisor, provide a GKE Sandbox node pool (it creates the
`gvisor` RuntimeClass) and set `[seal] runtime_class = "gvisor"`; with the default `""` no `runtimeClassName`
is set. Check the class exists and that a pod using it really runs under runsc:

```sh
kubectl get runtimeclass gvisor -o jsonpath='{.handler}'   # expect: gvisor
kubectl run gvcheck -n flyte --rm -it --image=busybox --restart=Never \
  --overrides='{"spec":{"runtimeClassName":"gvisor"}}' -- dmesg | head -n 1
# expect a line containing "Starting gVisor"
```

## 4. A bucket-only identity

The sealed pod's only credential is its Workload Identity token, minted by the metadata server. It must be able
to do what Flyte needs (read the task input, write the task output under the run's prefix) and nothing else.

- **Simplest:** the namespace's task service account is the identity. On the personal cluster that is KSA
  `flyte/flyte-task` -> GSA `flyte-task@flyte-agent-factory.iam.gserviceaccount.com`, and the
  `flyte-backend-pods` ValidatingAdmissionPolicy admits only it. Probed permissions: `objectUser` and
  `legacyBucketReader` on the runs bucket, nothing at project level. Leave `[seal] service_account = ""`.
  List its full IAM before relying on it (only a sample was probed): `gcloud projects get-iam-policy` and
  `gcloud storage buckets get-iam-policy gs://<runs-bucket>` filtered for the GSA.
- **Recommended:** a dedicated GSA and KSA for sealed pods.
  - GSA with `roles/storage.objectUser` on the Flyte runs bucket only, with an **IAM condition on the object
    name prefix** of a dedicated Flyte project/domain for sealed runs
    (`resource.name.startsWith("projects/_/buckets/<runs-bucket>/objects/<sealed-prefix>/")`).
  - `roles/iam.workloadIdentityUser` for `serviceAccount:<project>.svc.id.goog[flyte/factory-sealed]`.
  - The KSA `flyte/factory-sealed` annotated `iam.gke.io/gcp-service-account: <gsa>` and with
    `automountServiceAccountToken: false` (the pod spec sets it too; the Workload Identity token is minted by the
    node's metadata server, not read from the mounted token).
  - Set `[seal] service_account = "factory-sealed"` and `expected_identity = "<gsa email>"`; the self-check
    compares the metadata server's answer with `expected_identity`. **Pinning it is required** for the
    "bucket-only identity" guarantee: when it is unset the self-check passes but reports
    `identity: not pinned (observed <email>)`, and nothing verifies that the pod runs as the account above.
  - Turn on GCS Data Access audit logs for the bucket (detection); see "Audit logs" below.
- **The risk to state plainly:** a bucket-wide service account lets a compromised sealed role **read other runs'
  data** in the same bucket: other runs' inputs and outputs, including an earlier attempt's result handed back by an
  unsealed parent. The prefix condition narrows it to the
  sealed runs' own prefix; it does not remove it among sealed runs. The owner decides whether that is accepted
  (`docs/seal-pod-design.md` F5).

Check the identity and what it can reach:

```sh
gcloud storage buckets get-iam-policy gs://<runs-bucket> --format=json | grep -B3 -A3 '<gsa email>'   # objectUser, with the prefix condition
gcloud projects get-iam-policy <project> --flatten='bindings[].members' \
  --filter='bindings.members:<gsa email>' --format='value(bindings.role)'   # expect nothing: no project-level role
```

If a new KSA is used, the **`flyte-backend-pods` ValidatingAdmissionPolicy must be widened** to admit it. Today it
rejects any other account at pod create (`flyte-backend pods may only use service accounts flyte-task, not
default`); its source is in no repo here. Check what else it constrains (labels, volumes) at the same time.

```sh
kubectl get validatingadmissionpolicy flyte-backend-pods -o yaml
kubectl get sa factory-sealed -n flyte -o yaml        # annotation and automountServiceAccountToken: false
```

### Audit logs

Turn on GCS Data Access audit logs (`DATA_READ` and `DATA_WRITE` for `storage.googleapis.com`) and confirm they are
on and being written:

```sh
gcloud projects get-iam-policy <project> --format='yaml(auditConfigs)'
# expect service storage.googleapis.com (or allServices) with DATA_READ and DATA_WRITE
gcloud logging read 'logName:"cloudaudit.googleapis.com%2Fdata_access" AND resource.type="gcs_bucket" AND resource.labels.bucket_name="<runs-bucket>"' --project <project> --freshness=1d --limit=1
# expect one entry after any read of the bucket
```

## 5. AWS equivalents

| GCP piece | AWS |
|---|---|
| Dataplane V2 | VPC CNI network policy (`enableNetworkPolicy`), or Cilium/Calico |
| `199.36.153.8/30:443` | the S3 gateway endpoint's **prefix list** CIDRs (`aws ec2 describe-managed-prefix-lists`): set `storage_cidrs` to them. A gateway endpoint needs route-table entries, not DNS; use `host_aliases` only if you pin an interface endpoint's IP |
| metadata `169.254.169.254:80` and `.252:988` | `metadata_egress = ["169.254.169.254/32:80"]`, plus `169.254.170.23/32:80` for EKS Pod Identity |
| Workload Identity + GSA | IRSA (OIDC role) or EKS Pod Identity for a role with `s3:GetObject/PutObject/ListBucket` on the runs bucket, with a prefix condition (`s3:prefix`, resource ARN `.../<sealed-prefix>/*`) |
| private DNS zone | optional for the same reason as above |

## 6. Union

Union injects `_UNION_EAGER_API_KEY` into every task pod, and the role can read it from `/proc/1/environ`. The
sealed pod's self-check scans for it and reports `not-enforced: platform injects _UNION_EAGER_API_KEY`, so sealed
launches are **refused** on Union until Union stops that injection for labelled pods (or the role runs in a Sandbox
VM). That is the reported reason when it is the first failing check; the network checks run first, so on a Union
cluster without the policy the reason is the blocked target instead, and the verdict's check list carries
`platform injects _UNION_EAGER_API_KEY` under `no secret env names` either way. Also confirm that the data plane's CNI enforces NetworkPolicy and which namespace its task pods run in
(`[seal] namespace`). Not measurable from the factory.

## 7. A fresh install

1. The cluster pieces above exist (§1, §4 from Terraform; §3 optional).
2. In the profile, `[seal]` keys for the cluster (`docs/seal-pod-design.md` §7): usually only `service_account`
   and `expected_identity`; on AWS also `storage_cidrs` and `metadata_egress`; `namespace` on Union.
3. Apply the policy: `uv run python ops/seal_netpol.py --profile <p> | kubectl apply -f -`.
4. Run the probe (`ops/probes/seal_pod.py`) and read the verdict.

## 8. How the factory reports a missing piece

The probe and the self-check launch a labelled pod and measure: first from an unlabelled pod that every blocked
target (1.1.1.1:443, the model API, the Flyte API, the kube API, a canary listener) **is** reachable (a control:
a blocked connect means nothing if it would fail anyway), then from the labelled pod that each is **not**, that
the relay is, that the identity equals `expected_identity` (reported as `not pinned` when unset), that the
object store accepts a TCP connection (the self-check does not write or read the bucket), and that no
secret or service account token is in the pod. The result is a verdict:

- `enforced`: sealed roles run;
- `not-enforced: <first failing check>` (for example `blocked 1.1.1.1:443: reachable from a pod that must have no route`, which is
  what a missing policy or a non-enforcing CNI looks like) or `inconclusive` (a control failed): sealed launches
  are **refused** with that reason, on the timeline (`seal: not enforced - ...`) and in `operate.py status`. A
  sealed role is never run unsealed.

A missing prefix condition or a bucket-wide identity is not detectable by behaviour: it is the owner-reserved
residual of section 4.
