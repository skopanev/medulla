"""Starting the container, and stopping it properly.

Split out of docker.py under the project's 250-line rule ($MAX_LOC). Everything here is
about the PROCESS: assembling the docker run command, attaching to it, and taking the
whole tree down on interruption — the part where a mistake leaves a container running
after the user thinks they stopped it.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

from dockerlib import box
from dockerlib import env as dockerenv
from dockerlib import limits as dockerlimits
from dockerlib import paths as dockerpaths


def terminate_process_group(proc: subprocess.Popen, force: bool = False) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(pgid, sig)
    except Exception:
        pass


def kill_container(container_name: str) -> None:
    try:
        subprocess.Popen(
            ["docker", "kill", container_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def interactive_stdio() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()



ORCHESTRATION_ENV_KEYS = (
    "MEDULLA_RUN_ID",
    "MEDULLA_PIPELINE_ID",
    "MEDULLA_BRIDGE",
)

# EVERY KNOB THE ENGINE READS FROM ITS ENVIRONMENT, so one set on the host means the
# same thing in the container. Only the three ids above travelled, so the engine INSIDE
# ran on its built-in defaults whatever the host was told. Reported from a loaded host:
# MEDULLA_FIRST_OUTPUT_S=180 was set, the inner watchdog used its 60s default, and a
# coder was killed with "no output at all in 60s" — rc=124, reason watchdog. An operator
# turned the knob and nothing moved.
#
# Forwarded by NAME, not by value: docker reads them from its own environment, so a
# value never lands in `ps`. Absent on the host means absent inside — nothing here
# invents a value or changes a default, and a real timeout still fires exactly as before.
#
# The whole class at once rather than the one that bit. The engine reads these from
# os.environ and nowhere else, so missing one leaves the same defect under another name.
# Not listed: MEDULLA_DOCKER, MEDULLA_RUNS_UNDER and MEDULLA_RUN_DIR_NAME, which
# docker.py sets for the container itself a few lines below.
TUNING_ENV_KEYS = (
    "MEDULLA_FIRST_OUTPUT_S",     # watchdog: no first byte (default 60)
    "MEDULLA_IDLE_OUTPUT_S",      # watchdog: silence after output (default 900)
    "MEDULLA_RETRY_DELAY_S",      # pause between attempts (default 2)
    "MEDULLA_SHELL",              # which shell a shell body gets (default bash)
    "MEDULLA_STREAM",             # 0 silences the live operator stream
    "MEDULLA_COLOR",              # always|never, overrides the tty check
)


def forwarded_env_values() -> dict[str, str]:
    """Values explicitly forwarded into a workflow container."""
    values = dict(dockerenv.env_values_for_run)
    values.update({key: os.environ[key]
                   for key in ORCHESTRATION_ENV_KEYS + TUNING_ENV_KEYS
                   if os.environ.get(key)})
    return values


def docker_client_env(runs_under: str | None = None,
                      run_dir_name: str | None = None) -> dict[str, str]:
    """Docker client env: forwarded values stay here, never in its argv."""
    env = os.environ.copy()
    env.update(forwarded_env_values())
    env["MEDULLA_DOCKER"] = "1"
    if runs_under:
        env["MEDULLA_RUNS_UNDER"] = runs_under
    if run_dir_name:
        env["MEDULLA_RUN_DIR_NAME"] = run_dir_name
    return env

def run_labels(workflow, run_dir_name: str | None, runs_under: str | None) -> dict:
    """What this container IS, readable with docker's own tools.

    An owner asking "how many lanes are running, and on what" had two ways to answer,
    and both were archaeology: count `medulla-*` containers and learn nothing but a
    timestamp, or `docker inspect` each one and dig the worktree out of its mount list.
    Labels are the flat answer — `docker ps --filter label=medulla.workflow=spar` — and
    they cost one flag each. Only facts known before the container starts go here;
    anything a workflow computes later belongs in its run directory, not in a label
    that would be a lie by the time it is read.
    """
    name = Path(str(workflow)).name if workflow else ""
    if name in ("workflow.yaml", "workflow.yml"):
        name = Path(str(workflow)).parent.name        # -w took a path to the file
    return {k: v for k, v in {
        "medulla.workflow": name,
        "medulla.run_dir_name": run_dir_name or "",
        "medulla.runs_under": runs_under or "",
        "medulla.workspace": str(Path.cwd()),
    }.items() if v}


def _add_host_values(items: list[str]) -> list[str]:
    """The values of any --add-host already present, in either flag list."""
    return [v for i, v in enumerate(items)
            if i > 0 and items[i - 1] == "--add-host"] + \
           [v[len("--add-host="):] for v in items if v.startswith("--add-host=")]


def build_run_command(image, volumes, args, container_name: str,
                      run_dir_name: str | None = None,
                      runs_under: str | None = None,
                      forward_env: bool = True,
                      labels: dict | None = None) -> list[str]:
    cmd = ["docker", "run", "--init", "--rm", "--name", container_name]
    cmd.extend(dockerlimits.resource_limit_args())   # host-only knobs, never forwarded
    for key, value in (labels or {}).items():
        cmd.extend(["--label", f"{key}={value}"])
    if sys.stdin.isatty():
        cmd.append("-i")
    if interactive_stdio():
        cmd.append("-t")

    # Put only names in argv; docker reads their values from its child environment.
    # This keeps values out of `ps`, but Docker still stores creation-time values in
    # Config.Env for the life of the container — inspect is not a secret boundary.
    if forward_env:
        for key in forwarded_env_values():
            cmd.extend(["-e", key])

    # host.docker.internal — THE HOST, FROM INSIDE. Docker Desktop answers that name
    # from its own DNS, so a mac never needed the flag and nobody noticed it was
    # missing. WSL and plain Linux do not: the name simply does not resolve, and a
    # connector pointed at it fails with a DNS error that says nothing about docker.
    # Reported from a WSL host, where every lane container hit it.
    #
    # host-gateway is resolved by the daemon, so the value is correct on each host
    # without us guessing an address. It needs Docker 20.10 or newer (2020).
    #
    # Skipped when the caller already mapped the name: a later --add-host for the same
    # name leaves two entries in /etc/hosts, and overriding somebody's deliberate
    # choice is not ours to do.
    if not any(a.startswith("host.docker.internal:")
               for a in _add_host_values(volumes) + _add_host_values(args)):
        cmd.extend(["--add-host", "host.docker.internal:host-gateway"])

    cmd.extend(volumes)
    # shadow: an empty tmpfs mounted OVER a workspace subpath — the more
    # specific mount wins, the container sees the dir empty, the host keeps
    # the real content. Host existence is irrelevant: tmpfs never touches it.
    for p in dockerpaths.shadow_paths_for_run:
        cmd.extend(["--tmpfs", f"/workspace/{p}"])
    cmd.extend(["-w", "/workspace"])
    # inside the container the sandbox IS the isolation: adapters (agy trust
    # preflight) key off this
    cmd.extend(["-e", "MEDULLA_DOCKER"])
    if runs_under:
        cmd.extend(["-e", "MEDULLA_RUNS_UNDER"])
    if run_dir_name:
        cmd.extend(["-e", "MEDULLA_RUN_DIR_NAME"])
    cmd.extend([image, "medulla"])
    cmd.extend(args)
    return cmd


def run_docker(image, volumes, args, runs_under: str | None = None,
               run_dir_name: str | None = None, keep_session: bool = False,
               workflow=None):
    """Run medulla in a container. keep_session: the workflow named an agent session,
    so the container is reused across nested runs and removed at the end of the
    pipeline rather than by --rm — a conversation lives in the CLI's own state inside
    $HOME, and a fresh container is a fresh conversation whatever id we hand it."""
    # Before anything starts: a cap the daemon cannot enforce would be a WARNING
    # from docker and an uncapped lane, which is the failure the knobs exist to stop.
    dockerlimits.assert_daemon_supports()
    volumes, args = box.prepare(image, volumes, args)
    if keep_session:
        # local: session_run imports build_run_command from here, and a top-level
        # import either way closes the cycle — importing session_run first (a test
        # does) then fails on a half-built module
        from dockerlib.session_run import _run_kept
        return _run_kept(image, volumes, args, runs_under, run_dir_name, workflow)
    # NAME THE CONTAINER AFTER ITS RUN. A random uuid made every panel on the machine
    # indistinguishable: `docker ps --filter name=^medulla-` answered for ALL of them,
    # so a wait could not tell its own round's death from a stranger's life, and a kill
    # by name or image hit whoever else was running. Both were measured — a lane found
    # its wait hanging while its round was already dead because other panels were up,
    # and a round died with four panelists SIGTERMed inside one second, which is the
    # shape of an external stop rather than four independent failures. I did it myself
    # to somebody else's panel with `docker kill $(docker ps -q --filter name=medulla)`.
    # The run directory name is unique, already known here, and legal in a container
    # name; falling back to a uuid keeps callers that have no run dir working.
    if run_dir_name:
        safe = "".join(c if (c.isalnum() or c in "_.-") else "-" for c in run_dir_name)
        container_name = f"medulla-{safe[:100]}"
    else:
        container_name = f"medulla-{uuid.uuid4().hex[:8]}"
    cmd = build_run_command(image, volumes, args, container_name,
                            run_dir_name=run_dir_name,
                            runs_under=runs_under,
                            labels=run_labels(workflow, run_dir_name, runs_under))

    # single subprocess path (no execvp): the temp env-file must outlive the
    # docker client's startup read; stdio inheritance keeps -it interactive
    stdin = None if sys.stdin.isatty() else subprocess.DEVNULL
    proc = subprocess.Popen(
        cmd,
        stdin=stdin,
        start_new_session=True,
        env=docker_client_env(runs_under, run_dir_name),
    )
    interrupted = {"count": 0}

    def run_sigint(signum, frame):
        interrupted["count"] += 1
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = -1
        try:
            msg = (
                f"\n[medulla] SIGINT docker.py count={interrupted['count']} "
                f"pid={proc.pid} pgid={pgid} container={container_name}\n"
            )
            os.write(2, msg.encode("utf-8", errors="replace"))
        except Exception:
            pass
        if interrupted["count"] == 1:
            print(f"\n  stopping container {container_name}...", file=sys.stderr, flush=True)
            kill_container(container_name)
            terminate_process_group(proc, force=False)
            return
        print(f"\n  force stopping container {container_name}...", file=sys.stderr, flush=True)
        kill_container(container_name)
        terminate_process_group(proc, force=True)
        sys.exit(130)

    prev = signal.signal(signal.SIGINT, run_sigint)
    try:
        proc.wait()
        if interrupted["count"] > 0:
            return 130
        return proc.returncode
    finally:
        signal.signal(signal.SIGINT, prev)
