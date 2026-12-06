#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd -P)
temporary=$(mktemp -d "${TMPDIR:-/tmp}/cdpx-launcher-test.XXXXXX")
trap 'rm -rf "$temporary"' EXIT HUP INT TERM
# The workspace override below is opt-in; never inherit one from the caller.
unset CDPX_WORKSPACE

mkdir -p "$temporary/bin"
cat > "$temporary/bin/docker" <<'EOF'
#!/bin/sh
# CDPX_DOCKER_LOG records every docker invocation, one per line.
if [ -n "${CDPX_DOCKER_LOG:-}" ]; then
  printf '%s\n' "$*" >> "$CDPX_DOCKER_LOG"
fi
case "$1" in
  info) exit 0 ;;
  container|inspect)
    # CDPX_STUB_RUNNING simulates a live runtime container so the
    # docker exec compile path is selected instead of docker run.
    if [ "${CDPX_STUB_RUNNING:-no}" = "yes" ]; then
      [ "$1" = "inspect" ] && printf 'true\n'
      exit 0
    fi
    exit 1
    ;;
esac
compile=no
for argument in "$@"; do
  [ "$argument" = "cdpx.runtime_config" ] && compile=yes
done
if [ "$compile" = "yes" ] && [ -n "${CDPX_TEST_LOG:-}" ]; then
  previous=""
  output=""
  for argument in "$@"; do
    printf '%s\n' "$argument" >> "$CDPX_TEST_LOG"
    [ "$previous" = "--output" ] && output=$argument
    previous=$argument
  done
  mkdir -p "$output"
  printf 'stub-fingerprint\n' > "$output/fingerprint"
  printf '86400\n' > "$output/idle-timeout"
  : > "$output/docker.args"
  : > "$output/environment.required"
  : > "$output/environment.optional"
  : > "$output/environment.set"
  printf '{"schema":"cdpx.runtime-plan/v1","stub":true}\n' > "$output/plan.json"
fi
exit 0
EOF
chmod 0755 "$temporary/bin/docker"

output=$(PATH="$temporary/bin:$PATH" CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    "$root/cdpx" --version)
printf '%s\n' "$output" | grep '"launcher_version":"0.5.0"' >/dev/null
printf '%s\n' "$output" | grep '"image":"example.invalid/cdpx@sha256:test"' >/dev/null

# The source launcher refuses to run without a baked digest.
unreleased_status=0
PATH="$temporary/bin:$PATH" "$root/cdpx" --version >/dev/null 2>&1 || unreleased_status=$?
test "$unreleased_status" -eq 2

# Bake a digest exactly as the release workflow does; the released launcher
# must resolve the pinned image, and the unreleased guard must stay intact.
digest="0000000000000000000000000000000000000000000000000000000000000000"
sed "/^DEFAULT_IMAGE=/s/__CDPX_IMAGE_DIGEST__/$digest/" "$root/cdpx" > "$temporary/cdpx-released"
chmod 0755 "$temporary/cdpx-released"
output=$(PATH="$temporary/bin:$PATH" "$temporary/cdpx-released" --version)
printf '%s\n' "$output" | grep "\"image\":\"ghcr.io/inem0o/cdpx@sha256:$digest\"" >/dev/null

# Environment variables referenced by cdpx.yaml are forwarded to the
# in-image compiler; unreferenced or unset names never are.
mkdir -p "$temporary/workspace"
cat > "$temporary/workspace/cdpx.yaml" <<'EOF'
schema: cdpx/v1
# ${CDPX_TEST_UNSET} must stay unforwarded while it is absent from the host.
runtime:
  network: "network:${CDPX_TEST_NET}"
environment:
  set:
    MODE: "literal $$ dollar"
EOF
compile_log="$temporary/compile-args"
(
    cd "$temporary/workspace"
    PATH="$temporary/bin:$PATH" \
    CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    CDPX_TEST_LOG="$compile_log" \
    CDPX_TEST_NET=stacknet \
    "$root/cdpx" runtime plan >/dev/null
)
grep -x 'run' "$compile_log" >/dev/null
grep -A1 -x -e '--env' "$compile_log" | grep -x 'CDPX_TEST_NET=stacknet' >/dev/null
grep 'CDPX_TEST_UNSET' "$compile_log" >/dev/null && exit 1

# The same forwarding reaches the in-image compiler on the docker exec
# compile path when the runtime container is already running.
exec_log="$temporary/compile-args-exec"
(
    cd "$temporary/workspace"
    PATH="$temporary/bin:$PATH" \
    CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    CDPX_TEST_LOG="$exec_log" \
    CDPX_STUB_RUNNING=yes \
    CDPX_TEST_NET=stacknet \
    "$root/cdpx" runtime plan >/dev/null
)
grep -x 'exec' "$exec_log" >/dev/null
grep -A1 -x -e '--env' "$exec_log" | grep -x 'CDPX_TEST_NET=stacknet' >/dev/null
grep 'CDPX_TEST_UNSET' "$exec_log" >/dev/null && exit 1

# Without an override the workspace is still discovered (Git root, else the
# current directory) and handed to the compiler as --root.
canonical_workspace=$(CDPATH='' cd -- "$temporary/workspace" && pwd -P)
grep -A1 -x -e '--root' "$compile_log" | grep -x "$canonical_workspace" >/dev/null

# --workspace DIR (or CDPX_WORKSPACE) selects an explicit, canonicalized
# workspace that must contain the current directory.
mkdir -p "$temporary/workspace/spike/deep" "$temporary/elsewhere"
canonical_spike=$(CDPATH='' cd -- "$temporary/workspace/spike" && pwd -P)
flag_log="$temporary/compile-args-flag"
(
    cd "$temporary/workspace/spike/deep"
    PATH="$temporary/bin:$PATH" \
    CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    CDPX_TEST_LOG="$flag_log" \
    "$root/cdpx" --workspace .. runtime plan >/dev/null
)
grep -A1 -x -e '--root' "$flag_log" | grep -x "$canonical_spike" >/dev/null
test -d "$canonical_spike/.cdpx/runtime"

env_log="$temporary/compile-args-env"
(
    cd "$temporary/workspace/spike"
    PATH="$temporary/bin:$PATH" \
    CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    CDPX_TEST_LOG="$env_log" \
    CDPX_WORKSPACE="$temporary/workspace/spike" \
    "$root/cdpx" runtime plan >/dev/null
)
grep -A1 -x -e '--root' "$env_log" | grep -x "$canonical_spike" >/dev/null

# The flag wins over the environment variable.
precedence_log="$temporary/compile-args-precedence"
(
    cd "$temporary/workspace/spike"
    PATH="$temporary/bin:$PATH" \
    CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
    CDPX_TEST_LOG="$precedence_log" \
    CDPX_WORKSPACE="$temporary/workspace/spike" \
    "$root/cdpx" --workspace="$temporary/workspace" runtime plan >/dev/null
)
grep -A1 -x -e '--root' "$precedence_log" | grep -x "$canonical_workspace" >/dev/null

# Invalid overrides are usage errors (exit 2) before any compile.
expect_usage_error() {
    status=0
    (
        cd "$1"
        shift
        PATH="$temporary/bin:$PATH" CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
            "$@" >/dev/null 2>&1
    ) || status=$?
    test "$status" -eq 2
}
expect_usage_error "$temporary/elsewhere" "$root/cdpx" --workspace "$temporary/workspace" runtime plan
expect_usage_error "$temporary/workspace" "$root/cdpx" --workspace "$temporary/missing" runtime plan
expect_usage_error "$temporary/workspace" "$root/cdpx" --workspace
expect_usage_error "$temporary/workspace" "$root/cdpx" --workspace= runtime plan
expect_usage_error "$temporary/workspace" env CDPX_WORKSPACE="$temporary/elsewhere" "$root/cdpx" runtime plan
test ! -e "$temporary/elsewhere/.cdpx"

# Help and --version are side-effect free: they create no .cdpx/ directory,
# compile no plan and never start, create or exec into a runtime container.
# In-image help runs in a throwaway container without any workspace mount.
mkdir -p "$temporary/pristine/sub"
help_log="$temporary/help-docker"
expect_side_effect_free() {
    : > "$help_log"
    (
        cd "$temporary/pristine/sub"
        PATH="$temporary/bin:$PATH" \
        CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
        CDPX_DOCKER_LOG="$help_log" \
        CDPX_WORKSPACE="$temporary/pristine" \
        "$@" >"$temporary/help-out"
    )
    test ! -e "$temporary/pristine/.cdpx"
    test ! -e "$temporary/pristine/sub/.cdpx"
    if grep -E '^(run --detach|start|exec|stop|rm)( |$)' "$help_log" >/dev/null; then
        exit 1
    fi
    if grep 'cdpx.runtime_config\|--mount' "$help_log" >/dev/null; then
        exit 1
    fi
}
for help_args in "--help" "-h" "scenario run --help" "click -h" "--workspace=. --help"; do
    # shellcheck disable=SC2086 # deliberate word splitting of the argument list
    expect_side_effect_free "$root/cdpx" $help_args
    grep -x "run --rm --network none .* --entrypoint cdpx example.invalid/cdpx@sha256:test .*-h.*" \
        "$help_log" >/dev/null
done
grep -x "run --rm .* example.invalid/cdpx@sha256:test --workspace=. --help" "$help_log" >/dev/null && exit 1
expect_side_effect_free "$root/cdpx" --version
grep '"launcher_version":"0.5.0"' "$temporary/help-out" >/dev/null
for launcher_command in init runtime "runtime stop" update; do
    # shellcheck disable=SC2086
    expect_side_effect_free "$root/cdpx" $launcher_command --help
    grep "^usage: cdpx ${launcher_command%% *}" "$temporary/help-out" >/dev/null
    test ! -s "$help_log"
done
# A --help after the `--` separator is data for the command, not a help request.
expect_usage_error "$temporary/workspace" "$root/cdpx" runtime -- --help

# REMAINDER commands (dom-diff, emulate, intercept, record) capture every
# token from their first positional on as action text: a later -h/--help is
# forwarded to the runtime with the action, never routed to the help
# container. Options taking a value (global or per command) are skipped.
forward_log="$temporary/forward-docker"
expect_forwarded() {
    : > "$forward_log"
    (
        cd "$temporary/workspace"
        PATH="$temporary/bin:$PATH" \
        CDPX_IMAGE_REF=example.invalid/cdpx@sha256:test \
        CDPX_DOCKER_LOG="$forward_log" \
        CDPX_TEST_LOG="$temporary/forward-compile" \
        "$root/cdpx" "$@" >/dev/null
    )
    if grep '^run --rm --network none ' "$forward_log" >/dev/null; then
        exit 1
    fi
    forwarded=$(grep '^exec --workdir ' "$forward_log" | tail -n 1)
    case "$forwarded" in
        *" cdpx $*") ;;
        *) exit 1 ;;
    esac
}
for help_flag in -h --help; do
    expect_forwarded dom-diff type input "$help_flag"
    expect_forwarded emulate mobile "$help_flag"
    expect_forwarded emulate mobile type input "$help_flag"
    expect_forwarded intercept --rule "*/api => 503" click button "$help_flag"
    expect_forwarded record -o journal.ndjson type input "$help_flag"
    expect_forwarded record --output journal.ndjson click "$help_flag"
    expect_forwarded --session manifest.json --timeout 5 dom-diff click "$help_flag"
    expect_forwarded dom-diff -- type input "$help_flag"
done
# Before the first positional, -h/--help is still genuine help.
for help_args in "dom-diff --help" "emulate -h" "emulate --reset --help" \
    "intercept --rule x --help" "record -o journal.ndjson -h" "record --output=x --help" \
    "--session manifest.json dom-diff -h"; do
    # shellcheck disable=SC2086
    expect_side_effect_free "$root/cdpx" $help_args
    grep "^run --rm --network none .* --entrypoint cdpx example.invalid/cdpx@sha256:test " \
        "$help_log" >/dev/null
done
