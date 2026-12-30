"""The `[seal]` table of the profile: the pod-shape keys, validated."""

from __future__ import annotations

from pathlib import Path

import pytest

from flyte_agent_factory import _profile, _profile_policy

WORK = (Path(__file__).parent / "profiles" / "work.toml").read_text()


def parse(body: str) -> _profile_policy.Seal:
    return _profile.parse(WORK + f"\n[seal]\n{body}\n", "x.toml").seal


def test_the_defaults_are_the_designs():
    seal = _profile.parse(WORK, "x.toml").seal
    assert seal == _profile_policy.Seal()
    assert (seal.egress_label, seal.relay_label, seal.relay_port) == (
        "factory-egress=none", "factory-seal-relay=true", 18555,
    )  # fmt: skip
    assert (seal.namespace, seal.service_account, seal.expected_identity, seal.runtime_class) == (
        "flyte",
        "",
        "",
        "",
    )
    assert (seal.run_as_user, seal.dns, seal.storage_port) == (1000, "none", 443)
    assert seal.storage_cidrs == ("199.36.153.8/30",)
    assert seal.metadata_egress == ("169.254.169.254/32:80", "169.254.169.252/32:988")
    assert (seal.probe_ttl_s, seal.author_sync_s, seal.author_interruptible) == (3600, 300, False)
    assert dict(seal.host_aliases)["199.36.153.8"] == (
        "storage.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com",
    )  # fmt: skip
    assert dict(seal.host_aliases)["169.254.169.254"] == ("metadata.google.internal",)


def test_every_key_is_read():
    seal = parse(
        'workspace_repo = "o/n"\negress_label = "x.io/e=1"\nrelay_label = "r=2"\nrelay_port = 20000\n'
        'namespace = "union"\nservice_account = "sealed-sa"\n'
        'expected_identity = "g@p.iam.gserviceaccount.com"\n'
        'runtime_class = "gvisor"\nrun_as_user = 2000\ndns = "cluster"\n'
        'host_aliases = { "10.0.0.1" = ["a.example.com", "b"] }\n'
        'storage_cidrs = ["10.1.0.0/16", "fd00::/8"]\nstorage_port = 8443\n'
        'metadata_egress = ["169.254.169.254/32:80"]\nprobe_ttl_s = 60\nauthor_sync_s = 30\n'
        "author_interruptible = true\n"
    )
    assert seal == _profile_policy.Seal(
        workspace_repo="o/n",
        egress_label="x.io/e=1",
        relay_label="r=2",
        relay_port=20000,
        namespace="union",
        service_account="sealed-sa",
        expected_identity="g@p.iam.gserviceaccount.com",
        runtime_class="gvisor",
        run_as_user=2000,
        dns="cluster",
        host_aliases=(("10.0.0.1", ("a.example.com", "b")),),
        storage_cidrs=("10.1.0.0/16", "fd00::/8"),
        storage_port=8443,
        metadata_egress=("169.254.169.254/32:80",),
        probe_ttl_s=60,
        author_sync_s=30,
        author_interruptible=True,
    )


def test_an_empty_host_alias_table_means_no_aliases():
    assert parse("host_aliases = {}").host_aliases == ()


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ('egress_label = "nokey"', "egress_label"),
        ('egress_label = "a=b=c"', "egress_label"),
        ('egress_label = "a="', "egress_label"),
        ('egress_label = "-a=b"', "egress_label"),
        ('relay_label = "a b=c"', "relay_label"),
        ('relay_label = "Bad_Prefix/x=y"', "relay_label"),
        ("relay_label = 3", "relay_label"),
        ("relay_port = 0", "relay_port"),
        ("relay_port = 70000", "relay_port"),
        ("relay_port = 65535", "relay_port"),
        ('relay_port = "18555"', "relay_port"),
        ("relay_port = true", "relay_port"),
        ('namespace = "Not_Valid"', "namespace"),
        (f'namespace = "{"x" * 64}"', "namespace"),
        ("namespace = 1", "namespace"),
        ('service_account = "UPPER"', "service_account"),
        ('runtime_class = "has space"', "runtime_class"),
        ("expected_identity = 1", "expected_identity"),
        ("run_as_user = 0", "run_as_user"),
        ("run_as_user = -1", "run_as_user"),
        ('dns = "yes"', "dns"),
        ("host_aliases = []", "host_aliases"),
        ('host_aliases = { "not-an-ip" = ["a"] }', "host_aliases"),
        ('host_aliases = { "10.0.0.1" = [] }', "host_aliases"),
        ('host_aliases = { "10.0.0.1" = ["bad name"] }', "host_aliases"),
        ('host_aliases = { "10.0.0.1" = "a" }', "host_aliases"),
        ('storage_cidrs = ["10.0.0.0/33"]', "storage_cidrs"),
        ('storage_cidrs = ["nope"]', "storage_cidrs"),
        ("storage_cidrs = []", "storage_cidrs"),
        ('storage_cidrs = "10.0.0.0/8"', "storage_cidrs"),
        ("storage_port = 0", "storage_port"),
        ('metadata_egress = ["169.254.169.254/32"]', "metadata_egress"),
        ('metadata_egress = ["169.254.169.254/32:0"]', "metadata_egress"),
        ('metadata_egress = ["169.254.169.254/32:99999"]', "metadata_egress"),
        ('metadata_egress = ["nope:80"]', "metadata_egress"),
        ("metadata_egress = [80]", "metadata_egress"),
        ("probe_ttl_s = 0", "probe_ttl_s"),
        ("author_sync_s = 0", "author_sync_s"),
        ('author_interruptible = "no"', "author_interruptible"),
    ],
)
def test_bad_values_are_rejected_naming_the_key(body, key):
    with pytest.raises(_profile.ProfileError, match=rf"\[seal\] {key}"):
        parse(body)


def test_an_unknown_key_is_still_an_error():
    with pytest.raises(_profile.ProfileError, match=r"unknown key\(s\) in \[seal\]: mechanism"):
        parse('mechanism = "jail"')


def test_split_host_port():
    assert _profile_policy.split_host_port("169.254.169.254/32:80") == ("169.254.169.254/32", 80)
    for bad in ("", "x", ":80", "x:", "x:0", "x:65536", "x:a"):
        with pytest.raises(ValueError, match="host:port"):
            _profile_policy.split_host_port(bad)
