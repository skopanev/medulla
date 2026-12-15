"""Hard resource caps on the container, when the host asked for one.

Why it exists: a harness that leaks inside the container took the whole machine with
it — measured at 11 GiB of private anonymous memory in one CLI, with the engine itself
holding 6 MiB. The kernel then picks its victim machine-wide, so the host loses work
that has nothing to do with that lane. An OOM kill INSIDE the container ends one step
with a harness rc, and the graph routes.

The cap is containment, never a repair. The leak belongs to whoever wrote the harness.
A cap also does nothing about a HANG: that is what the time watchdogs are for
(MEDULLA_FIRST_OUTPUT_S, MEDULLA_IDLE_OUTPUT_S, node timeout, agent.idle_timeout).

These knobs are read on the HOST, where the argv is built, and they are deliberately
ABSENT from TUNING_ENV_KEYS: that tuple travels INTO the container, where a docker flag
means nothing. The same confusion over DOCKER_HOST would have pointed the engine's own
docker client somewhere else.

A cap that was asked for and did not apply is worse than no cap: the next outage is
diagnosed against a limit nobody ever set. So this file refuses the run in all three
ways that can happen — a value docker will not take, a daemon that cannot enforce the
flag, and a reused container that already carries different limits.
"""
from __future__ import annotations

import os
import re
import subprocess

# NARROWER THAN DOCKER ON PURPOSE. go-units also reads "8GB", "8 MiB" and friends;
# this takes digits with one optional b/k/m/g. The value lands in argv, so a tight
# whitelist is worth more than accepting every spelling, and the error states the form.
_SIZE_RE = re.compile(r"^[0-9]+[bkmgBKMG]?$")
# --cpus is a decimal count of cores, not a size: "2" and "1.5" are both legal docker.
_CPUS_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

MEMORY = "MEDULLA_DOCKER_MEMORY"
SWAP = "MEDULLA_DOCKER_MEMORY_SWAP"
CPUS = "MEDULLA_DOCKER_CPUS"

_KNOBS = (
    (MEMORY, "--memory", False),
    (SWAP, "--memory-swap", True),
    (CPUS, "--cpus", False),
)

# What the daemon must be able to enforce for each knob, named as `docker info` reports
# it. A kernel without CPU CFS quota does not refuse --cpus: docker WARNS and runs the
# container uncapped, which is the silent failure this check exists to turn loud.
_CAPABILITY = {
    MEMORY: ("MemoryLimit",),
    SWAP: ("SwapLimit",),
    CPUS: ("CPUCfsQuota", "CPUCfsPeriod"),
}

# docker's own floor, and the relationship it enforces between the pair. Both are
# checked here so the error names OUR knob: docker's wording names a flag the caller
# never typed, which sends the reader to the wrong file.
_MIN_MEMORY_B = 6 * 1024 * 1024
_MULTIPLIER = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
_NANO = 1000 ** 3


def _to_bytes(value: str) -> int:
    suffix = value[-1].lower()
    if suffix in _MULTIPLIER:
        return int(value[:-1]) * _MULTIPLIER[suffix]
    return int(value)


def requested() -> dict[str, str]:
    """The knobs the host actually set, validated. Empty when nobody asked for a cap."""
    values = {key: os.environ.get(key, "").strip() for key, _, _ in _KNOBS}
    if values[SWAP] and not values[MEMORY]:
        # docker refuses it too; name WHICH pair is wrong while the names are still here
        raise SystemExit(f"error: {SWAP} needs {MEMORY} "
                         f"(docker rejects a swap limit with no memory limit)")
    for key, _, allow_unlimited in _KNOBS:
        value = values[key]
        if not value:
            continue
        if key == CPUS:
            if not _CPUS_RE.match(value) or float(value) == 0:
                raise SystemExit(f"error: {key}={value!r} is not a docker cpu count "
                                 f"(a positive decimal number of cores, e.g. 2 or 1.5)")
            continue
        if not (_SIZE_RE.match(value) or (allow_unlimited and value == "-1")):
            extra = ", or -1 for unlimited" if allow_unlimited else ""
            raise SystemExit(f"error: {key}={value!r} is not a docker size "
                             f"(digits with an optional b/k/m/g suffix{extra})")

    memory, swap = values[MEMORY], values[SWAP]
    if memory and _to_bytes(memory) < _MIN_MEMORY_B:
        raise SystemExit(f"error: {MEMORY}={memory!r} is below the 6m "
                         f"minimum that docker accepts")
    if memory and swap and swap != "-1" and _to_bytes(swap) < _to_bytes(memory):
        # Equal values turn swap off, which is what makes an OOM kill prompt. A SMALLER
        # swap limit is not a stricter cap, it is a configuration docker refuses.
        raise SystemExit(f"error: {SWAP}={swap!r} is below {MEMORY}={memory!r} "
                         f"(docker needs swap >= memory; equal values disable swap)")
    return {k: v for k, v in values.items() if v}


def resource_limit_args() -> list[str]:
    """The --memory / --memory-swap / --cpus flags, or nothing at all.

    Validation only, no daemon call: this builds argv, and a builder that talks to
    docker cannot be read in a test without one.
    """
    values = requested()
    out: list[str] = []
    for key, flag, _ in _KNOBS:
        if values.get(key):
            out.extend([flag, values[key]])
    return out


def _docker_text(args: list[str]) -> str | None:
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def assert_daemon_supports() -> None:
    """Refuse the run when the daemon cannot enforce a cap that was asked for.

    Called before anything starts, so the refusal lands before the workload rather
    than inside it. A check that could not run is not a pass: an unreadable `docker
    info` stops the run too, because the alternative is a lane that believes in a cap.
    """
    values = requested()
    if not values:
        return
    fields = ["MemoryLimit", "SwapLimit", "CPUCfsQuota", "CPUCfsPeriod"]
    fmt = " ".join("{{." + f + "}}" for f in fields)
    text = _docker_text(["info", "--format", fmt])
    parts = text.split() if text else []
    if len(parts) != len(fields):
        raise SystemExit(f"error: cannot read the docker daemon's capabilities, and "
                         f"{', '.join(sorted(values))} asked for a cap. A check that "
                         f"could not run is not a pass — fix the daemon, or unset the knob.")
    capable = dict(zip(fields, (p.lower() == "true" for p in parts)))
    for key in values:
        for field in _CAPABILITY[key]:
            if not capable[field]:
                raise SystemExit(f"error: {key} asked for a cap this docker daemon "
                                 f"cannot enforce ({field} is false). Docker would warn "
                                 f"and run UNCAPPED, so the run stops here instead.")


def _wanted_live_values(values: dict[str, str]) -> dict[str, tuple[str, int]]:
    """Requested caps as the numbers `docker inspect` reports, keyed by HostConfig field.

    SWAP is compared only when it was asked for. Docker DERIVES a swap limit from a
    lone --memory (twice the value), so an unrequested swap would read as a mismatch
    on every reuse and the refusal would mean nothing.
    """
    wanted: dict[str, tuple[str, int]] = {
        "Memory": (MEMORY, _to_bytes(values[MEMORY]) if values.get(MEMORY) else 0),
        "NanoCpus": (CPUS, int(float(values[CPUS]) * _NANO) if values.get(CPUS) else 0),
    }
    if values.get(SWAP):
        swap = values[SWAP]
        wanted["MemorySwap"] = (SWAP, -1 if swap == "-1" else _to_bytes(swap))
    return wanted


def assert_reuse_matches(container: str) -> None:
    """Refuse to reuse a container whose caps are not the ones asked for now.

    A session container outlives one run, and its limits were fixed when it started.
    Nothing in its NAME depends on them — keep.spec_digest covers the image, the mounts
    and the shadow paths — so a container created under 6g is reused unchanged when the
    host now says 8g, and the lane runs under a cap nobody can see in its own argv.

    Refusing beats recreating. A new container is a new conversation: the session the
    caller is resuming lives in the OLD one, so a silent re-create would trade a wrong
    cap for a lost dialogue.

    No knob set means no promise was made, so a capped container is reused as it is.
    The check answers "is the cap I asked for the cap I get", not "does this container
    carry a cap at all".
    """
    values = requested()
    if not values:
        return            # no cap asked for is no promise to keep, and no reason to ask docker
    wanted = _wanted_live_values(values)
    fields = sorted(wanted)
    fmt = " ".join("{{.HostConfig." + f + "}}" for f in fields)
    text = _docker_text(["inspect", "--format", fmt, container])
    parts = text.split() if text else []
    if len(parts) != len(fields):
        raise SystemExit(f"error: cannot read the limits of session container "
                         f"{container}, and {', '.join(sorted(values))} asked for a cap. "
                         f"A check that could not run is not a pass.")
    for field, raw in zip(fields, parts):
        key, want = wanted[field]
        try:
            live = int(raw)
        except ValueError:
            live = 0
        if live != want:
            raise SystemExit(
                f"error: session container {container} runs with {field}={live}, and "
                f"{key} now asks for {want}. Its limits were fixed when it started. "
                f"Change them in place (docker update {container}), remove it to start "
                f"one under the new cap (docker rm -fv {container}, which ends the "
                f"conversation inside it), or restore the previous value.")
