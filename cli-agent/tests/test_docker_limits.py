"""The host-side container caps: MEDULLA_DOCKER_MEMORY[_SWAP] and _CPUS."""
import pytest
from dockerlib import limits, process

KNOBS = ("MEDULLA_DOCKER_MEMORY", "MEDULLA_DOCKER_MEMORY_SWAP", "MEDULLA_DOCKER_CPUS")


@pytest.fixture(autouse=True)
def _no_inherited_knobs(monkeypatch):
    """A knob set in the shell that runs the suite must not decide what it asserts."""
    for key in KNOBS:
        monkeypatch.delenv(key, raising=False)


def test_unset_leaves_the_argv_byte_identical(dockerpy, monkeypatch):
    monkeypatch.delenv("MEDULLA_DOCKER_MEMORY", raising=False)
    monkeypatch.delenv("MEDULLA_DOCKER_MEMORY_SWAP", raising=False)
    monkeypatch.delenv("MEDULLA_DOCKER_CPUS", raising=False)
    cmd = dockerpy.build_run_command("img", [], ["-w", "x"], "c1")
    assert "--memory" not in cmd and "--memory-swap" not in cmd
    assert limits.resource_limit_args() == []


def test_pair_reaches_both_container_kinds(dockerpy, monkeypatch):
    # The lane and the session container share one builder, so one pass covers both.
    # forward_env=False is exactly how session_run.py calls it.
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "8g")
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "8g")
    for kwargs in ({}, {"forward_env": False}):
        cmd = dockerpy.build_run_command("img", [], ["-w", "x"], "c1", **kwargs)
        i = cmd.index("--memory")
        assert cmd[i + 1] == "8g"
        j = cmd.index("--memory-swap")
        assert cmd[j + 1] == "8g"


def test_swap_accepts_minus_one_but_memory_does_not(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "4g")
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "-1")
    assert limits.resource_limit_args() == ["--memory", "4g", "--memory-swap", "-1"]
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "-1")
    with pytest.raises(SystemExit, match="MEDULLA_DOCKER_MEMORY"):
        limits.resource_limit_args()


def test_a_bad_size_stops_the_run(monkeypatch):
    # A dropped limit reads as a cap that holds, so it raises instead of passing on.
    monkeypatch.delenv("MEDULLA_DOCKER_MEMORY_SWAP", raising=False)
    for bad in ("8 g", "8gb", "eight", "8g; rm -rf /", "--privileged"):
        monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", bad)
        with pytest.raises(SystemExit, match="is not a docker size"):
            limits.resource_limit_args()


def test_memory_below_the_docker_floor_is_refused(monkeypatch):
    monkeypatch.delenv("MEDULLA_DOCKER_MEMORY_SWAP", raising=False)
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "4m")
    with pytest.raises(SystemExit, match="below the 6m minimum"):
        limits.resource_limit_args()
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "6m")       # the floor itself passes
    assert limits.resource_limit_args() == ["--memory", "6m"]


def test_swap_smaller_than_memory_is_refused(monkeypatch):
    # docker refuses it, and a smaller swap limit is not a stricter cap.
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "8g")
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "4g")
    with pytest.raises(SystemExit, match="is below MEDULLA_DOCKER_MEMORY"):
        limits.resource_limit_args()
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "16g")  # larger is allowed
    assert limits.resource_limit_args()[-1] == "16g"
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "8192m")  # units are compared
    assert limits.resource_limit_args()[-1] == "8192m"


def test_swap_alone_is_refused_by_name(monkeypatch):
    monkeypatch.delenv("MEDULLA_DOCKER_MEMORY", raising=False)
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "8g")
    with pytest.raises(SystemExit, match="needs MEDULLA_DOCKER_MEMORY"):
        limits.resource_limit_args()


def test_the_knobs_never_travel_into_the_container(monkeypatch):
    # They steer the HOST docker client. Inside the container a docker flag means
    # nothing, and the same confusion over DOCKER_HOST aimed the client elsewhere.
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "8g")
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "8g")
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "2")
    for key in ("MEDULLA_DOCKER_MEMORY", "MEDULLA_DOCKER_MEMORY_SWAP", "MEDULLA_DOCKER_CPUS"):
        assert key not in process.TUNING_ENV_KEYS
        assert key not in process.forwarded_env_values()


# ── CPUs ────────────────────────────────────────────────────────────────────

def test_cpus_reaches_the_argv_as_a_decimal_count(dockerpy, monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "2")
    cmd = dockerpy.build_run_command("img", [], ["-w", "x"], "c1")
    assert cmd[cmd.index("--cpus") + 1] == "2"
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "1.5")       # fractional cores are docker's own
    assert limits.resource_limit_args() == ["--cpus", "1.5"]


def test_a_bad_cpu_count_stops_the_run(monkeypatch):
    # Zero cores is not "no cap", it is a value docker refuses — and reading it as
    # "unlimited" would hand back the uncapped lane the knob was set to prevent.
    for bad in ("0", "0.0", "two", "-1", "2.0.1", "2;rm -rf /", "--privileged", "1e3"):
        monkeypatch.setenv("MEDULLA_DOCKER_CPUS", bad)
        with pytest.raises(SystemExit, match="is not a docker cpu count"):
            limits.resource_limit_args()
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", " 2 ")       # whitespace is stripped, as for sizes
    assert limits.resource_limit_args() == ["--cpus", "2"]


def test_cpus_needs_no_memory_unlike_swap(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "2")
    assert limits.resource_limit_args() == ["--cpus", "2"]


# ── the daemon must be able to enforce what was asked ───────────────────────

def _info(monkeypatch, answer):
    seen = []
    def fake(args):
        seen.append(args)
        return answer
    monkeypatch.setattr(limits, "_docker_text", fake)
    return seen


def test_no_knob_asks_the_daemon_nothing(monkeypatch):
    seen = _info(monkeypatch, "true true true true")
    limits.assert_daemon_supports()
    assert seen == [], "an unset cap must not cost a docker call"


def test_a_daemon_that_cannot_enforce_the_cap_stops_the_run(monkeypatch):
    # Docker does not refuse --cpus without CFS quota: it warns and runs UNCAPPED.
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "2")
    _info(monkeypatch, "true true false true")
    with pytest.raises(SystemExit, match="CPUCfsQuota is false"):
        limits.assert_daemon_supports()
    _info(monkeypatch, "true true true true")
    limits.assert_daemon_supports()                        # all four capable: no refusal


def test_each_knob_is_checked_against_its_own_capability(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "6g")
    _info(monkeypatch, "false true true true")
    with pytest.raises(SystemExit, match="MemoryLimit is false"):
        limits.assert_daemon_supports()
    _info(monkeypatch, "true false true true")
    limits.assert_daemon_supports()      # swap unasked, so its capability is not ours
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "6g")
    _info(monkeypatch, "true false true true")
    with pytest.raises(SystemExit, match="SwapLimit is false"):
        limits.assert_daemon_supports()


def test_an_unreadable_daemon_is_not_a_pass(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "6g")
    for answer in (None, "", "true true"):
        _info(monkeypatch, answer)
        with pytest.raises(SystemExit, match="could not run is not a pass"):
            limits.assert_daemon_supports()


# ── a reused session container must carry the caps asked for now ────────────

def test_reuse_with_no_knob_asks_docker_nothing(monkeypatch):
    seen = _info(monkeypatch, "0 0 0")
    limits.assert_reuse_matches("medulla-sess-x")
    assert seen == []


def test_reuse_under_a_different_cap_is_refused(monkeypatch):
    # The container's limits were fixed at creation and its NAME does not depend on
    # them, so without this check the lane runs under 6g while the host says 8g.
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "8g")
    _info(monkeypatch, f"{6 * 1024 ** 3} 0")               # fields: Memory NanoCpus
    with pytest.raises(SystemExit, match="medulla-sess-x runs with Memory="):
        limits.assert_reuse_matches("medulla-sess-x")
    _info(monkeypatch, f"{8 * 1024 ** 3} 0")
    limits.assert_reuse_matches("medulla-sess-x")          # the same cap reuses silently


def test_reuse_compares_cpus_in_nanocpus(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_CPUS", "2")
    _info(monkeypatch, "0 2000000000")
    limits.assert_reuse_matches("medulla-sess-x")
    _info(monkeypatch, "0 1000000000")
    with pytest.raises(SystemExit, match="NanoCpus="):
        limits.assert_reuse_matches("medulla-sess-x")


def test_an_underived_swap_is_not_compared(monkeypatch):
    # docker DERIVES a swap limit from a lone --memory (twice the value). Comparing a
    # swap nobody asked for would refuse every reuse, and the refusal would mean nothing.
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "6g")
    seen = _info(monkeypatch, f"{6 * 1024 ** 3} 0")
    limits.assert_reuse_matches("medulla-sess-x")
    assert "MemorySwap" not in " ".join(seen[0])
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY_SWAP", "6g")
    seen = _info(monkeypatch, f"{6 * 1024 ** 3} {6 * 1024 ** 3} 0")
    limits.assert_reuse_matches("medulla-sess-x")
    assert "MemorySwap" in " ".join(seen[0])


def test_an_unreadable_container_is_not_a_pass(monkeypatch):
    monkeypatch.setenv("MEDULLA_DOCKER_MEMORY", "6g")
    _info(monkeypatch, None)
    with pytest.raises(SystemExit, match="could not run is not a pass"):
        limits.assert_reuse_matches("medulla-sess-x")
