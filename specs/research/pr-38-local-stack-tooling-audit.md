# PR #38 local stack tooling: best-practice audit

> Research conducted on 2026-07-31 | Depth: standard | Sources: 12 | Tone: analyst | Audience: technical | Data density: balanced | Mode: unassisted

## Executive summary

PR #38 solves a real operator problem, but its original implementation treated successful command
launch as successful system startup. The most important corrections are to make configuration
mandatory and effective before any service starts, bound every readiness wait, return a failing exit
status when readiness is not achieved, and stop only the host process this checkout recorded as its
own. Those changes turn the scripts from convenience aliases into dependable lifecycle tooling.

The repository already has two important layers that the PR should not replace. `stack-up.sh` and
`stack-down.sh` own generic Compose lifecycle behavior, while `make chartsearchai-local` is the
canonical build, configuration, and real-path verification workflow. The new `local-stack-*` pair is
best organized as a documented fast-resume layer over those commands: it starts Docker and the
host-native router, explicitly forbids image builds, delegates Compose work, and preserves named
volumes on teardown.

## Scope and method

The audit covered the two PR scripts, their interaction with the current Compose file and router
launcher, existing Make/README conventions, testability, process ownership, readiness semantics,
and CI linting. Sources were restricted to primary documentation from Docker, GNU Bash, POSIX,
Homebrew, Google, and the ShellCheck project. This is an operational tooling review; it does not
change provider selection, model behavior, clinical evidence, retrieval, or validation semantics.

## Key findings

### Configuration must be explicit and validated before mutation

Docker Compose supports an explicit `--env-file`, defines interpolation precedence, and provides
`docker compose config --quiet` specifically to validate the fully resolved model without printing
it [1][2]. The original launcher made `.env.chartsearch` optional and sourced it only after starting
llama-router. As a result, a fresh router could ignore `LLAMA_MODEL_DIR` and
`LLAMA_ROUTER_MODELS_MAX`, while Compose could use unintended defaults or fail on the required hub
revision.

The corrected workflow fails before mutation when `.env.chartsearch` is absent, loads the
operator-owned environment before host startup, derives `HUB_BUILD_REVISION` from the pinned target,
and validates Compose before starting the router. It also passes the env-file path through the shared
stack scripts. The environment file remains a trusted local shell configuration, consistent with the
existing launchers; it must not be accepted from an untrusted checkout.

### Readiness is part of success, and every wait needs a deadline

Docker distinguishes a running container from a ready one and uses health checks to express
readiness [3]. Current Compose exposes `up --wait` and `--wait-timeout`, returning failure when the
project does not reach running/healthy state [4]. The original script had an unbounded Docker daemon
loop, a 15-second router loop that silently fell through, and a five-minute backend loop that emitted
only a warning before reporting “Stack is up.”

The shared `stack-up.sh` now delegates readiness to Compose with a configurable bounded timeout and
propagates failure. The local launcher separately bounds Docker and router startup, shows the router
log on failure, and cleans up a router that it started during a failed attempt. This preserves a
useful diagnostic partial Compose state while preventing a failed helper from claiming success.

### The resume path should state and enforce its no-build contract

Compose documents `--no-build` as the option that prevents image builds during `up` [4]. Relying on a
comment alone leaves the behavior vulnerable to future Compose-file policy changes. The fast path now
passes `--no-build` explicitly. Missing images therefore fail with an actionable signal and direct
the operator back to `make chartsearchai-local`, which remains responsible for build/provenance
verification and real integration setup.

### Platform automation should prefer supported interfaces and fail portably

Docker Desktop exposes a supported `docker desktop start` command for automation [5]. On older macOS
installations, launching the application remains a practical compatibility fallback. On other
platforms, attempting macOS `open` is incorrect; the safe behavior is to report that the Docker
daemon must be started externally. Homebrew's documented `brew shellenv` output is the supported way
to make its binaries visible to a script [6].

The corrected launcher uses the Docker Desktop CLI when present, limits the macOS application
fallback to Darwin, and fails immediately elsewhere. Its Docker wait is bounded and configurable.
Homebrew environment loading occurs only when required commands are missing, so a caller's explicit
tool overrides remain testable and predictable.

### Process shutdown must be ownership-scoped

POSIX `kill(pid, 0)` is the standard existence/permission check for a specific process, and a
positive PID targets exactly that process [7]. Bash also documents PID-based `kill` and `wait`
semantics for non-interactive shells [8]. The original `pkill -f` pattern could terminate a router
started by another checkout or operator and provided no durable ownership record.

The launcher now records its `llama-server` PID and log under the already-ignored
`artifacts/llama-router/` runtime area. Teardown verifies that the PID command line names both
`llama-server` and this checkout's router preset before sending a signal. Missing, stale, invalid, or
unrelated PIDs are not killed. A router found listening but not recorded by this checkout is treated
as externally managed and left running.

### Shell tooling needs the same review surface as application code

Google's shell guidance recommends Bash for small orchestration utilities, consistent quoting,
function-local variables, explicit return checks, and reconsidering shell when control flow becomes
complex [9]. ShellCheck statically detects quoting, conditional, command, and portability defects and
is intended for CI integration [10]. The GNU Bash manual also documents the limitations of traps and
non-interactive job control, which supports using `nohup`, explicit PIDs, and direct cleanup rather
than relying on an interactive `disown` assumption [8][11].

The project now syntax-checks and behavior-tests the lifecycle scripts, runs ShellCheck 0.11.0 from
an immutable container digest for the four affected shared/local scripts in CI, and exposes stable
Make targets. If this resume workflow grows beyond orchestration into configuration transformation
or more complex process supervision, it should move to a structured implementation rather than
continuing to enlarge the Bash layer.

## Audit disposition

| Original issue | Risk | Disposition |
|---|---|---|
| Missing `.env.chartsearch` continued with defaults | Wrong tags, ports, or recreated containers | Fail fast; pass explicit env file; validate resolved Compose model |
| Router configuration loaded after router launch | Wrong model directory/residency policy | Load/export configuration before any host process starts |
| Docker wait could hang forever and invoked macOS tooling everywhere | Indefinite run or confusing platform failure | Supported Desktop CLI first, Darwin-only fallback, bounded wait |
| Router readiness loop silently fell through | Stack reported ready with unusable inference | Bounded probe, log tail, nonzero exit, cleanup of newly started PID |
| Backend timeout produced only a warning | Automation could treat an unhealthy stack as success | Compose-native health wait with propagated failure |
| `pkill -f` stopped matching processes globally | Cross-checkout/operator process termination | PID file plus command-line ownership verification |
| Resume contract said “no rebuild” but did not enforce it | Unexpected work or source/image drift | Explicit `--no-build` |
| Hub build revision was not exported | Compose interpolation/build identity failure | Derive and export pinned target revision |
| Raw scripts had no stable project entrypoint or tests | Poor discoverability and regression risk | Make targets, README boundary, pytest behavior suite, ShellCheck CI |

## Residual risks and follow-up threshold

The PID file is an ownership record, not a concurrency lock. Two simultaneous `local-stack-up`
invocations could still race before one router becomes reachable. The current checks make that race
fail safely, but repeated real-world concurrent use would justify a per-checkout lock.

The scripts verify operational readiness, not product correctness. A successful fast resume does not
replace `make chartsearchai-local`, the relay probe, retrieval checks, or validation evidence. This
boundary is intentional and is now documented beside the commands.

## References

| # | Confidence | Source | Type | Notes |
|---|---|---|---|---|
| 1 | 🟢 High | Docker. [Set, use, and manage variables in a Compose file with interpolation](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/) | Official documentation | Defines env-file use and precedence |
| 2 | 🟢 High | Docker. [`docker compose config`](https://docs.docker.com/reference/cli/docker/compose/config/) | Official CLI reference | Defines resolved-model validation and `--quiet` |
| 3 | 🟢 High | Docker. [Control startup and shutdown order in Compose](https://docs.docker.com/compose/how-tos/startup-order/) | Official documentation | Distinguishes running from healthy/ready |
| 4 | 🟢 High | Docker. [`docker compose up`](https://docs.docker.com/reference/cli/docker/compose/up/) | Official CLI reference | Defines `--wait`, `--wait-timeout`, and `--no-build` |
| 5 | 🟢 High | Docker. [Use the Docker Desktop CLI](https://docs.docker.com/desktop/features/desktop-cli/) | Official documentation | Defines supported Desktop start automation |
| 6 | 🟢 High | Homebrew. [`brew shellenv`](https://docs.brew.sh/Manpage.html#shellenv-shell) | Official CLI reference | Defines environment initialization and idempotence |
| 7 | 🟢 High | The Open Group. [`kill()`](https://pubs.opengroup.org/onlinepubs/009604499/functions/kill.html) | POSIX specification | Defines PID targeting and signal 0 checks |
| 8 | 🟢 High | GNU. [Bash Reference Manual: Job Control Builtins](https://www.gnu.org/software/bash/manual/html_node/Job-Control-Builtins.html) | Language reference | Defines PID-based `kill`, `wait`, and `disown` behavior |
| 9 | 🟢 High | Google. [Shell Style Guide](https://google.github.io/styleguide/shellguide.html) | Maintainer style guide | Shell scope, structure, quoting, and return handling |
| 10 | 🟢 High | ShellCheck. [Project documentation](https://github.com/koalaman/shellcheck) | Primary project documentation | Static-analysis purpose and CI integration |
| 11 | 🟢 High | GNU. [Bash Reference Manual: Signals](https://www.gnu.org/software/bash/manual/html_node/Signals.html) | Language reference | Non-interactive signal and asynchronous-command behavior |
| 12 | 🟢 High | Docker. [`docker compose down`](https://docs.docker.com/reference/cli/docker/compose/down/) | Official CLI reference | Named-volume preservation and explicit removal flag |
