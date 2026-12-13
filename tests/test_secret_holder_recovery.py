"""A crashed holder is recovered from Kubernetes pod identity, never from expiry alone."""

import copy
import secrets
from typing import Any

import pytest
from kubernetes.client.exceptions import ApiException

from flyte_agent_factory import (
    _account_safety,
    _secret_credentials,
    _secret_holder_pod,
    _session_config,
    gemini_lease,
)
from flyte_agent_factory._secret_account_lease import (
    LEASE_TTL_SECONDS,
    RECOVERY_GRACE_SECONDS,
    LeaseError,
    SecretAccountLease,
)
from flyte_agent_factory._secret_operation_journal import Journal
from tests.test_secret_account_lease import FakeAPI
from tests.test_secret_account_lease import stores as stores
from tests.test_secret_recovery import Clock

DEAD_AFTER = LEASE_TTL_SECONDS + RECOVERY_GRACE_SECONDS
ACCOUNT = _account_safety.account_id("acct")
ENV = {"HOSTNAME": "agent-0", "POD_NAMESPACE": "factory", "POD_UID": "pod-uid-1"}
# The replacement pod that starts after the crash.
ENV2 = {"HOSTNAME": "agent-1", "POD_NAMESPACE": "factory", "POD_UID": "pod-uid-9"}


class PodAPI(FakeAPI):
    """The Secret API plus pod reads."""

    def __init__(self):
        super().__init__()
        self.pod: dict[str, Any] = {
            "metadata": {"uid": "pod-uid-1"},
            "status": {"phase": "Running", "container_statuses": [{"name": "agent", "restart_count": 2}]},
        }
        self.pod_error = None

    def read_namespaced_pod(self, name, namespace):
        assert namespace == "factory"
        if name == "agent-1":
            return {
                "metadata": {"uid": "pod-uid-9"},
                "status": {"phase": "Running", "container_statuses": [{"name": "agent", "restart_count": 0}]},
            }
        assert name == "agent-0"
        if self.pod_error is not None:
            raise self.pod_error
        return copy.deepcopy(self.pod)


def crashed_holder(store, api, clock):
    """A first pod acquires through `_secret_credentials` and then crashes: no renewal, no release."""
    lease = SecretAccountLease(api, "namespace", "secret", "uid-1", clock=clock)
    journal = Journal(store, cluster="a" * 64)
    first = _secret_credentials.acquire(journal, ACCOUNT, lease, env=ENV, clock=lease._clock)
    first._stop_heartbeat()  # the pod is gone: nothing renews
    return journal, lease


def second_start(journal, lease):
    credentials = _secret_credentials.acquire(journal, ACCOUNT, lease, env=ENV2, clock=lease._clock)
    credentials._stop_heartbeat()
    return credentials


def test_acquire_records_the_pod_in_the_same_write(stores):
    api, clock = PodAPI(), Clock()
    _, lease = crashed_holder(stores[0], api, clock)
    held = lease.read()
    assert held.state == "held"
    assert held.holder_pod == '["factory","agent-0","pod-uid-1","agent",2]'


def test_unidentifiable_pod_records_nothing(stores):
    api, clock = PodAPI(), Clock()
    api.pod["status"]["container_statuses"] = []
    _, lease = crashed_holder(stores[0], api, clock)
    assert lease.read().holder_pod == ""


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda api: setattr(api, "pod_error", ApiException(status=404)), id="not found"),
        pytest.param(lambda api: api.pod["metadata"].update(uid="pod-uid-2"), id="different uid"),
        pytest.param(lambda api: api.pod["status"].update(phase="Succeeded"), id="succeeded"),
        pytest.param(lambda api: api.pod["status"].update(phase="Failed"), id="failed"),
        pytest.param(
            lambda api: api.pod["status"]["container_statuses"][0].update(restart_count=3), id="restarted"
        ),
    ],
)
def test_each_proof_of_death_recovers_the_lease(stores, change):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    change(api)
    second_start(journal, lease)
    assert lease.read().holder_pod == '["factory","agent-1","pod-uid-9","agent",0]'


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda api: None, id="same running pod"),
        pytest.param(lambda api: setattr(api, "pod_error", ApiException(status=403)), id="forbidden"),
        pytest.param(lambda api: setattr(api, "pod_error", ApiException(status=500)), id="server error"),
        pytest.param(lambda api: setattr(api, "pod_error", OSError("down")), id="network"),
        pytest.param(lambda api: api.pod["status"].update(container_statuses=[]), id="no container status"),
        pytest.param(lambda api: api.pod["metadata"].update(uid=None), id="no uid"),
    ],
)
def test_no_proof_leaves_the_lease_held(stores, change):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    change(api)
    before = lease.read()
    with pytest.raises(LeaseError):
        second_start(journal, lease)
    assert lease.read() == before


def test_unexpired_lease_is_not_recovered_even_if_the_pod_is_gone(stores):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += DEAD_AFTER - 1
    api.pod_error = ApiException(status=404)
    with pytest.raises(LeaseError):
        second_start(journal, lease)
    assert lease.read().state == "held"


def test_lease_without_recorded_pod_stays_manual(stores):
    api, clock = PodAPI(), Clock()
    lease = SecretAccountLease(api, "namespace", "secret", "uid-1", clock=clock)
    journal = Journal(stores[0], cluster="a" * 64)
    journal.acquire(ACCOUNT, lease, lease.read(), secrets.token_hex(32))
    clock.now += DEAD_AFTER + 1
    api.pod_error = ApiException(status=404)
    with pytest.raises(LeaseError):
        second_start(journal, lease)


def test_malformed_recorded_pod_is_refused_by_the_lease():
    api = PodAPI()
    api.secret["data"]["holder_pod"] = "bm90IGpzb24="  # not JSON
    with pytest.raises(LeaseError):
        SecretAccountLease(api, "namespace", "secret", "uid-1").read()


def test_recovery_replaces_the_recorded_pod_with_the_new_holders(stores):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    api.pod_error = ApiException(status=404)
    second_start(journal, lease)
    assert lease.read().holder_pod == '["factory","agent-1","pod-uid-9","agent",0]'


# The operator command.


def operator_setup(stores, expired=True):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += (DEAD_AFTER + 1) if expired else 1
    return api, clock, journal, lease


def reset(journal, lease, holder, monkeypatch, clock, reason="pod deleted by hand"):
    monkeypatch.setenv(_session_config.GEMINI_ACCOUNT_ENV, "acct")
    return gemini_lease.main(
        ["reset", "--account", "acct", "--confirm-holder", holder, "--reason", reason, "--operator", "ops"],
        authority=(journal, lease),
        clock=clock,
    )


def test_operator_reset_frees_an_expired_lease_and_logs_who_and_why(stores, monkeypatch):
    api, clock, journal, lease = operator_setup(stores)
    holder = lease.read().holder
    api.pod_error = OSError("API unreachable: automatic recovery cannot prove anything")
    assert reset(journal, lease, holder, monkeypatch, clock) == 0
    assert lease.read().state == "free"
    audit = [k for k in stores[0].snapshot(fresh=True).list("secret-lease-reset") if True]
    assert len(audit) == 1
    body = stores[0].snapshot(fresh=True).read(audit[0]).decode()
    assert '"operator":"ops"' in body and "pod deleted by hand" in body and holder in body


def test_operator_reset_refuses_a_wrong_holder(stores, monkeypatch, capsys):
    api, clock, journal, lease = operator_setup(stores)
    assert reset(journal, lease, "b" * 64, monkeypatch, clock) == 1
    assert lease.read().state == "held"
    assert "not the one confirmed" in capsys.readouterr().err
    assert stores[0].snapshot(fresh=True).list("secret-lease-reset") == []


def test_operator_reset_refuses_a_live_lease(stores, monkeypatch, capsys):
    api, clock, journal, lease = operator_setup(stores, expired=False)
    assert reset(journal, lease, lease.read().holder, monkeypatch, clock) == 1
    assert lease.read().state == "held"
    assert "has not expired" in capsys.readouterr().err
    assert stores[0].snapshot(fresh=True).list("secret-lease-reset") == []


def test_operator_reset_needs_a_reason(stores, monkeypatch):
    api, clock, journal, lease = operator_setup(stores)
    assert reset(journal, lease, lease.read().holder, monkeypatch, clock, reason=" ") == 1
    assert lease.read().state == "held"


@pytest.mark.parametrize("error", [RuntimeError("client bug"), KeyError("status"), IndexError("empty")])
def test_unexpected_client_errors_prove_nothing_and_leave_the_lease_held(stores, error):
    api, clock = PodAPI(), Clock()
    journal, lease = crashed_holder(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    api.pod_error = error
    before = lease.read()
    with pytest.raises(LeaseError):
        second_start(journal, lease)
    assert lease.read() == before


@pytest.mark.parametrize("error", [RuntimeError("client bug"), KeyError("status"), IndexError("empty")])
def test_holder_is_dead_is_false_for_unexpected_client_errors(error):
    api = PodAPI()
    api.pod_error = error
    recorded = '["factory","agent-0","pod-uid-1","agent",2]'
    assert _secret_holder_pod.holder_is_dead(api, recorded) is False


@pytest.mark.parametrize("error", [RuntimeError("client bug"), KeyError("status"), IndexError("empty")])
def test_discover_is_none_for_unexpected_client_errors(error):
    api = PodAPI()
    api.pod_error = error
    assert _secret_holder_pod.discover(api, ENV) is None


class ExplodingPod:
    """A pod object whose fields raise as a client with a changed schema might."""

    @property
    def metadata(self):
        raise KeyError("metadata")


def test_a_pod_that_cannot_be_read_field_by_field_proves_nothing():
    class API:
        def read_namespaced_pod(self, name, namespace):
            return ExplodingPod()

    assert _secret_holder_pod.holder_is_dead(API(), '["factory","agent-0","pod-uid-1","agent",2]') is False
    assert _secret_holder_pod.discover(API(), ENV) is None
