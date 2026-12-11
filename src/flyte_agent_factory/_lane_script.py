"""The shell script run by a test lane container."""

from flyte_agent_factory import _lane_shards

SETUP_FAILED = 70
CPU_MAX_VAR = "AGENT_FACTORY_CPU_MAX_FILE"

#: The container's whole job. Arguments: inputs dir, outputs dir, Terraform zip URL and sha256, and tail size.
#: The pytest arguments (`pytest_args`) start with the shard's selection (`_lane_shards.build_shard_args`);
#: with none, the shard is the whole lane.
#: gitleaks and tflint come baked into the image (`_scanners`): the lane never fetches them.
#: It always exits 0 so that the result is reported; the lane's own exit code is the `code` output.
#: A task input arrives as the file /var/inputs/<name>, an output is the file /var/outputs/<name>.
_LANE_SCRIPT = f"""
in=$1 out=$2 tf_url=$3 tf_sha=$4 tail_bytes=$5
mode=pytest
[[ ! -s $in/mode ]] || mode=$(<"$in/mode")
mkdir -p "$out"
work=$(mktemp -d "${{TMPDIR:-/tmp}}/test-lane-XXXXXX")
export PATH="$work/bin:$PATH" UV_CACHE_DIR="$work/uv-cache" UV_PYTHON_DOWNLOADS=never
# The benchmark check uses this cache when the directory exists. The image has none, and without one every
# `terraform init` downloads the AWS provider again.
cache=${{TF_PLUGIN_CACHE_DIR:-/opt/bench-terraform/plugin-cache}}
[[ -d $cache ]] || {{ mkdir -p "$work/plugin-cache"; export TF_PLUGIN_CACHE_DIR="$work/plugin-cache"; }}

install_terraform() {{
  command -v terraform >/dev/null && return 0
  python3 - "$tf_url" "$tf_sha" "$work/bin" <<'PY'
import hashlib, io, os, sys, urllib.request, zipfile
url, sha, dest = sys.argv[1:]
data = urllib.request.urlopen(url, timeout=120).read()
if hashlib.sha256(data).hexdigest() != sha:
    sys.exit("terraform zip: checksum differs from the pinned one")
os.makedirs(dest, exist_ok=True)
zipfile.ZipFile(io.BytesIO(data)).extract("terraform", dest)
os.chmod(os.path.join(dest, "terraform"), 0o755)
PY
}}

# The tree tar carries no `.git`; the history bundle gives the tree its HEAD back, index at HEAD and the
# working tree as packed, so tests that read git (tracked files, HEAD) see what they see in the pod.
restore_history() {{
  git init -q && git fetch -q "$in/history" HEAD && git update-ref HEAD FETCH_HEAD && git reset -q
}}

# Without a history (no bundle, or a checkout with no commit), tests still read the repository: one commit
# tracking every packed file, forced past ignore rules, as the checkout tracks them. No user config.
commit_packed_tree() {{
  local git=(git -c user.name=test-lane -c user.email=test-lane@invalid -c commit.gpgsign=false)
  GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 "${{git[@]}}" init -q &&
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 "${{git[@]}}" add -A -f &&
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 "${{git[@]}}" commit -q --no-verify -m "test lane tree"
}}

setup() {{
  mkdir "$work/tree" && tar xzf "$in/tree" -C "$work/tree" && cd "$work/tree" &&
    {{ if [[ -s $in/history ]]; then restore_history; else commit_packed_tree; fi; }} &&
    {{
      if [[ $mode == pytest ]]; then
        uv sync --frozen && install_terraform
      elif [[ -f uv.lock ]]; then
        uv sync --frozen
      fi
    }}
}}

# `-n auto` counts the node's CPUs (16 here), not the pod's quota: 16 workers on 2 CPUs. xdist reads this.
# Keep in step with `_lane_shards.read_cpu_allowance`; the module is not importable before the venv exists.
if [[ -z ${{PYTEST_XDIST_AUTO_NUM_WORKERS:-}} ]]; then
  workers=$(python3 - "${{{CPU_MAX_VAR}:-/sys/fs/cgroup/cpu.max}}" <<'PY'
import os, sys
count = len(os.sched_getaffinity(0))
try:
    quota, period = open(sys.argv[1]).read().split()[:2]
    if quota != "max":
        count = min(count, int(int(quota) / int(period) + 0.5))
except (OSError, ValueError, ZeroDivisionError):
    pass
print(max(1, count))
PY
  ) && [[ -n $workers ]] && export PYTEST_XDIST_AUTO_NUM_WORKERS=$workers
fi

# A shard keeps its own files of what pytest collects through this plugin (`_lane_shards.build_shard_args`).
mkdir -p "$work/plugin"
cat >"$work/plugin/{_lane_shards.PLUGIN_MODULE}.py" <<'PY'
{_lane_shards.PLUGIN_SOURCE}PY

# Null-separated, so an argument with a space or a quote reaches pytest (or the command) as it was given.
mapfile -d '' args < <(
  python3 -c 'import json, sys; sys.stdout.write(chr(0).join(json.load(open(sys.argv[1]))))' "$in/pytest_args"
)
{{
  setup || {{ echo "test-lane: setup failed" >&2; exit {SETUP_FAILED}; }}
  if [[ $mode == pytest ]]; then
    PYTHONPATH="src:$work/plugin" .venv/bin/python -m pytest "${{args[@]}}" -n auto -p no:cacheprovider \\
      "--junitxml=$out/junit"
  else
    [[ ! -d .venv/bin ]] || export PATH="$PWD/.venv/bin:$PATH" VIRTUAL_ENV="$PWD/.venv"
    AGENT_FACTORY_LANE_JUNIT="$out/junit" "${{args[@]}}"
  fi
}} 2>&1 | tee "$work/log"
code=${{PIPESTATUS[0]}}
# For sizing the shards from a real run: SECONDS is the script's own wall time.
peak=$(cat /sys/fs/cgroup/memory.peak 2>/dev/null) && peak="$((peak / 1048576)) MiB" || peak="n/a"
echo "test-lane: wall ${{SECONDS}}s, peak memory $peak, ${{PYTEST_XDIST_AUTO_NUM_WORKERS:-?}} workers" |
  tee -a "$work/log"
printf '%s' "$code" >"$out/code"
tail -c "$tail_bytes" "$work/log" >"$out/tail"
[[ -e $out/junit ]] || : >"$out/junit"
exit 0
"""
