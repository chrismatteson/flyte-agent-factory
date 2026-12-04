# Live evidence: a large standards set reaches a pod in the code bundle (#128)

Run on 2026-12-02 from a factory session on Union (`live_code_bundle.py` in this directory; it is the procedure,
re-runnable). It captures an incompressible standards set, stages its bundle as a deploy does, builds and uploads
the code bundle with Flyte's own `build_code_bundle` (the code path `flyte.deploy` takes for `Environment.include`),
and in a child-action pod downloads and unpacks it with Flyte's own `download_bundle`. A fresh process there, with
only `AGENT_FACTORY_PROFILE_TOML` (no local cache, no workspace `standards/`), reads the standards through
`Profile.captured_standards()`.

A real `flyte.deploy` was not used: a session must not register environments from inside its run.

```
AGENT_FACTORY_PROFILE_TOML: [browser] personal_env is ignored and will be removed; name the identity in [browser.identities.<name>] instead
[flyte] >> Bundling code...
[flyte] OK Code bundle: 167 files, 5.0 MB (compressed 2.225955009460449 MB)
[flyte] >> Uploading code bundle...
here: files=2 bytes=2415304 sha256=750bf7abe9d886c4acca86984175864c3b6e14656e488d29e69bdcd8a11208fb
here: encoded bundle 1833412 bytes (> 128 KiB: True)
here: profile text 1145 bytes
here: code bundle .../fast9e781c34a23f44ed551defee6052e888.tar.gz version 7184b68956cea49e4f8e4f1634d41269
kind: USER
[flyte] ERROR Failed to launch action: cgxme83z781f5c916inf7od8w, Code: Code.DEADLINE_EXCEEDED, Details Request timed out backing off...
[flyte] WARNING [worker-0] Backing off for 0.27s [retry 1/100] on action cgxme83z781f5c916inf7od8w due to error: Failed to launch action: Request timed out
[flyte] WARNING [worker-0] Retrying action cgxme83z781f5c916inf7od8w after backoff
pod: exit=0 pod=fgt3kqoq env_bytes=1145
{"module": "/tmp/bundle-h7lhlxdz/flyte_agent_factory/_standards_bundle.py", "files": 2, "bytes": 2415304, "sha256": "750bf7abe9d886c4acca86984175864c3b6e14656e488d29e69bdcd8a11208fb"}
EXIT 0
```

`live_code_bundle.log` beside this file is the whole output, unedited. The block above is its lines in order
without the Flyte client's `[a0]` informer warnings about other actions of the session's run (about 320 lines,
none from this script). The script prints the code bundle's object name only, not the bucket it was uploaded to.

The encoded bundle (1.8 MB, 14x the 128 KiB cap on one environment string) travelled in the code bundle; the
profile in the environment was 1,145 bytes; the pod imported the engine from the unpacked code bundle and got
the same 2.4 MB of standards back (matching sha256), and the script exited 0.

The workspace standards checked into this repository, captured with `engineering`, `security` and `ux`,
contain 25 files and occupy 195,342 bytes as JSON (82,888 encoded); `checks/ux_render.mjs` alone is 48,369
bytes. These figures describe this checkout, not a maximum. The 8 MiB limit is the factory's decoded JSON
budget, not a measured Flyte code-bundle limit. The live run above establishes delivery of that particular
2.4 MB set, not a maximum transport size. The transport tests also build and extract a code bundle with the
workspace template's JavaScript check and read it from a fresh process using the work profile.
