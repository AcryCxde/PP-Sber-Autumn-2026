"""Failure boundaries and crash reconciliation of the installed controller."""

import copy
import json
from pathlib import Path

import pytest

from tools.cicd import controller as module
from tools.cicd.release import Release
from tools.cicd.tests.test_verify_release import manifest


class API:
    def get(self, path):
        old, new = path.rsplit("/", 1)[1].split("...")
        return {
            "status": "ahead" if old < new else "behind",
            "merge_base_commit": {"sha": min(old, new)},
        }


@pytest.fixture
def system(tmp_path, monkeypatch):
    source = manifest()
    source["sha"] = "0" * 39 + "1"
    target = Release.parse(json.dumps(manifest()))
    record = {
        "events": [], "fail": None,
        "source": {
            name: {"spec": {"template": {"spec": {"containers": [{"image": name + ":old"}]}}}}
            for name in ("db", "s3", "backend", "frontend")
        },
    }

    class Backup:
        def __init__(self, config):
            pass

        def preflight(self, path):
            record["events"].append("preflight")

        def create(self, path):
            record["events"].append("backup")
            return path

        def decrypt(self, path):
            return path

        def restore(self, path):
            record["events"].append("restore")

    class Host:
        def __init__(self, config, directory):
            pass

        def assert_release(self, current):
            pass

        def event(self, name):
            record["events"].append(name)
            if record["fail"] == name:
                raise RuntimeError("injected " + name)

        def source(self):
            return copy.deepcopy(record["source"])

        def prefetch(self, release, source, db_image):
            self.event("prefetch")
            for name in ("backend", "frontend", "db", "s3"):
                source[name]["spec"]["template"]["spec"]["containers"][0]["image"] = self.image(name)
            return "node"

        def cleanup_prefetch(self):
            pass

        def verify_cached_images(self):
            pass

        def image(self, name):
            return name + "@sha256:" + "c" * 64

        def smoke(self, public=False):
            self.event("public" if public else "private")

        def gate(self, opened):
            self.event("open" if opened else "close")

        def stop(self):
            self.event("stop")

        def start_storage(self):
            self.event("storage")

        def rehearsal(self, state, readback):
            self.event("rehearsal")
            return "schema"

        def job(self, mode, state):
            self.event(mode)

        def schema(self):
            return "schema"

        def candidate_start(self, release):
            self.event("candidate")

        def cleanup(self):
            self.event("cleanup")

        def source_start(self, source):
            self.event("source")

    monkeypatch.setattr(module, "ColdBackup", Backup)
    # Portable unit tests; real resource checks run against Linux during acceptance.
    original_read = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *a, **kw: (
            "MemAvailable: 2097152 kB"
            if str(path) == "/proc/meminfo"
            else original_read(path, *a, **kw)
        ),
    )
    config = {"initial_release": source}

    def controller():
        return module.Controller(config, tmp_path, Host)

    return controller, target, record, tmp_path


def test_success_and_same_sha_noop(system):
    factory, release, record, _ = system
    factory().deploy(release, API())
    assert factory().state["current"] == release.to_dict()
    record["events"].clear()
    factory().deploy(release, API())
    assert record["events"] == ["public"]


@pytest.mark.parametrize(
    "failure,restores",
    [("rehearsal", True), ("upgrade", True), ("candidate", True), ("backup", False)],
)
def test_failure_before_open_restores_source(system, failure, restores):
    factory, release, record, _ = system
    if failure == "backup":
        # Inject before backup-ready: there must be no restore of an incomplete archive.
        original = module.ColdBackup.create

        def fail(self, path):
            raise RuntimeError("interrupted backup")

        module.ColdBackup.create = fail
    else:
        record["fail"] = failure
    with pytest.raises(RuntimeError):
        factory().deploy(release, API())
    assert factory().state["phase"] == "failed"
    assert ("restore" in record["events"]) == restores
    assert "source" in record["events"]
    if failure == "backup":
        module.ColdBackup.create = original


def test_failure_after_open_never_restores_old_user_data(system):
    factory, release, record, _ = system
    record["fail"] = "open"
    with pytest.raises(RuntimeError):
        factory().deploy(release, API())
    assert factory().state["phase"] == "opening"
    assert "restore" not in record["events"]
    record["fail"] = None
    record["events"].clear()
    factory().deploy(release, API())
    assert factory().state["phase"] == "succeeded"
    assert "upgrade" not in record["events"] and "restore" not in record["events"]


def test_interrupted_live_job_is_reconciled_without_repeating_backup(system):
    factory, release, record, root = system
    factory().deploy(release, API())
    state = factory().state
    state["phase"] = "migrating"
    (root / "state.json").write_text(json.dumps(state))
    record["events"].clear()
    factory().deploy(release, API())
    assert "upgrade" in record["events"]  # Host waits for the same named Job.
    assert "backup" not in record["events"] and "rehearsal" not in record["events"]
    assert factory().state["phase"] == "succeeded"


def test_late_release_cannot_downgrade_completed_descendant(system):
    factory, release, record, _ = system
    factory().deploy(release, API())
    stale = copy.deepcopy(release.to_dict())
    stale["sha"] = "1" * 40
    record["events"].clear()
    factory().deploy(Release.parse(json.dumps(stale)), API())
    assert record["events"] == []
    assert factory().state["current"] == release.to_dict()


@pytest.fixture
def submission(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    from tools.cicd.cold_backup import atomic_json

    release = Release.parse(json.dumps(manifest()))
    token = tmp_path / "token"
    token.write_text("test-only")
    state = tmp_path / "state"
    state.mkdir()
    atomic_json(state / "state.json", {"phase": "succeeded"})
    monkeypatch.setattr(module, "STATE", state)
    monkeypatch.setattr(module, "GitHubAPI", lambda token: object())
    monkeypatch.setattr(module, "verify_release", lambda *args, **kw: release)
    monkeypatch.setattr(
        module.sys,
        "stdin",
        SimpleNamespace(
            buffer=io.BytesIO(
                json.dumps({"schema": 2, "release": release.to_dict()}).encode()
            )
        ),
    )
    previous = b'{"previous":"pending request"}'
    (state / "request.json").write_bytes(previous)
    record = SimpleNamespace(
        config={"github_token": str(token)}, release=release, state=state,
        previous=previous, calls=[], returncode=0, running=False, killed=False,
    )

    class Waiter:
        def __init__(self, args, **kwargs):
            record.calls.append(args[1])
            with (state / "submit.lock").open("a") as other, pytest.raises(BlockingIOError):
                module.fcntl.flock(other, module.fcntl.LOCK_EX | module.fcntl.LOCK_NB)
            assert json.loads((state / "request.json").read_text()) == release.to_dict()
            assert args == ["systemctl", "start", "coreteams-deploy.service"]
            assert kwargs == {"stdout": module.subprocess.DEVNULL, "stderr": module.subprocess.DEVNULL}
            self.returncode = record.returncode

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return None if record.running else self.returncode

        def kill(self):
            record.killed = True

    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(module.subprocess, "Popen", Waiter)
    return record


INACTIVE_UNIT = b"coreteams-deploy.service loaded inactive dead CoreTeams deployment controller\n"
LIST_UNITS = [
    "systemctl", "list-units", "--all", "--full", "--plain", "--no-legend",
    "--no-pager", "coreteams-deploy.service",
]


@pytest.mark.parametrize("busy", ["activating", "active", "reloading", "deactivating", "maintenance", "refreshing"])
@pytest.mark.parametrize("ready", ["inactive", "failed"])
def test_submission_waits_before_replacing_pending_request(submission, monkeypatch, busy, ready):
    s = submission
    observations = iter((busy, ready))

    def command(args):
        s.calls.append(args[1])
        if args[1] == "show":
            assert (s.state / "request.json").read_bytes() == s.previous
            return (next(observations) + "\n").encode()
        if args[1] == "list-units":
            assert args == LIST_UNITS
            assert (s.state / "request.json").read_bytes() == s.previous
            return INACTIVE_UNIT
        assert args == ["systemctl", "reset-failed", "coreteams-deploy.service"]
        assert json.loads((s.state / "request.json").read_text()) == s.release.to_dict()
        return b""

    monkeypatch.setattr(module, "run", command)
    module.submit(s.config)
    assert s.calls == ["show", "show", *(["list-units"] if ready == "inactive" else []), "reset-failed", "start"]


@pytest.mark.parametrize("loaded", [False, True])
def test_submission_resets_only_resident_inactive_unit(submission, monkeypatch, loaded):
    s = submission

    def command(args):
        s.calls.append(args[1])
        if args[1] == "show":
            # show lazily resolves installed units, regardless of manager residency.
            assert args == ["systemctl", "show", "coreteams-deploy.service", "-p", "ActiveState", "--value"]
            return b"inactive\n"
        if args[1] == "list-units":
            assert args == LIST_UNITS
            return INACTIVE_UNIT if loaded else b""
        assert loaded and args == ["systemctl", "reset-failed", "coreteams-deploy.service"]
        return b""

    monkeypatch.setattr(module, "run", command)
    module.submit(s.config)
    assert s.calls == ["show", "list-units", *(["reset-failed"] if loaded else []), "start"]


@pytest.mark.parametrize("fresh_state,resident,starts", [
    (b"inactive\n", False, True),
    (b"inactive\n", True, False),
    (b"failed\n", False, False),
    (b"active\n", False, False),
    (b"activating\n", False, False),
])
def test_submission_reset_exit_requires_fresh_idle_unloaded_evidence(
    submission, monkeypatch, fresh_state, resident, starts,
):
    s = submission
    states = iter((b"inactive\n", fresh_state))
    rows = iter((INACTIVE_UNIT, INACTIVE_UNIT if resident else b""))

    def command(args):
        s.calls.append(args[1])
        if args[1] == "show":
            return next(states)
        if args[1] == "list-units":
            assert args == LIST_UNITS
            return next(rows)
        assert args == ["systemctl", "reset-failed", "coreteams-deploy.service"]
        raise module.DeploymentFailure({"command": "systemctl", "category": "exit", "exit_code": 1})

    monkeypatch.setattr(module, "run", command)
    if starts:
        module.submit(s.config)
    else:
        with pytest.raises(module.DeploymentFailure) as error:
            module.submit(s.config)
        assert error.value.details == {
            "stage": "submit", "check": "reset-failed", "command": "systemctl", "category": "exit", "exit_code": 1,
        }
    assert s.calls == [
        "show", "list-units", "reset-failed", "show",
        *(["list-units"] if fresh_state == b"inactive\n" else []),
        *(["start"] if starts else []),
    ]


@pytest.mark.parametrize("rows", [
    b"\n", b"secret external status\n", INACTIVE_UNIT * 2,
    INACTIVE_UNIT.replace(b"coreteams-deploy.service", b"other.service"),
    INACTIVE_UNIT.replace(b"loaded", b"not-found"),
    INACTIVE_UNIT.replace(b"inactive", b"active"),
    INACTIVE_UNIT.replace(b"dead", b"running"),
    b"coreteams-deploy.service loaded inactive dead\n",
    b"UNIT LOAD ACTIVE SUB DESCRIPTION\n" + INACTIVE_UNIT,
    b"\xe2\x97\x8f " + INACTIVE_UNIT,
])
@pytest.mark.parametrize("after_reset", [False, True])
def test_submission_unexpected_enumeration_is_fail_closed(submission, monkeypatch, rows, after_reset):
    s = submission
    enumerations = iter((INACTIVE_UNIT, rows) if after_reset else (rows,))

    def command(args):
        s.calls.append(args[1])
        if args[1] == "show":
            return b"inactive\n"
        if args[1] == "list-units":
            return next(enumerations)
        assert args[1] == "reset-failed"
        raise module.DeploymentFailure({"command": "systemctl", "category": "exit", "exit_code": 1})

    monkeypatch.setattr(module, "run", command)
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {"stage": "submit", "check": "list-units", "category": "validation"}
    assert "secret" not in str(error.value)
    assert "start" not in s.calls
    request = (s.state / "request.json").read_bytes()
    if after_reset:
        assert json.loads(request) == s.release.to_dict()
    else:
        assert request == s.previous


@pytest.mark.parametrize("active_state", [b"", b"unknown\n", b"inactive\nfailed\n", b"secret external status\n"])
def test_submission_rejects_unexpected_state_without_replacing_request(submission, monkeypatch, active_state):
    s = submission
    monkeypatch.setattr(module, "run", lambda args: s.calls.append(args[1]) or active_state)
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {"stage": "submit", "check": "show", "category": "validation"}
    assert "secret" not in str(error.value)
    assert s.calls == ["show"]
    assert (s.state / "request.json").read_bytes() == s.previous


@pytest.mark.parametrize("operation", ["show", "list-units", "reset-failed"])
def test_submission_systemctl_error_stops_before_start(submission, monkeypatch, operation):
    s = submission

    def command(args, **kwargs):
        s.calls.append(args[1])
        return module.subprocess.CompletedProcess(
            args, 1 if args[1] == operation else 0,
            b"inactive\n" if operation == "list-units" else b"failed\n",
            b"secret external error",
        )

    monkeypatch.setattr(module.subprocess, "run", command)
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {
        "stage": "submit", "check": operation, "command": "systemctl", "category": "exit", "exit_code": 1,
    }
    assert "secret" not in str(error.value)
    assert s.calls == (["show"] if operation == "show" else ["show", operation])
    request = (s.state / "request.json").read_bytes()
    if operation in {"show", "list-units"}:
        assert request == s.previous
    else:
        assert json.loads(request) == s.release.to_dict()


@pytest.mark.parametrize("active_state", [b"inactive\n", b"failed\n"])
@pytest.mark.parametrize("failure", ["timeout", "launch", "signal"])
def test_submission_reset_abnormal_failure_never_uses_unload_fallback(
    submission, monkeypatch, active_state, failure,
):
    s = submission

    def command(args, **kwargs):
        s.calls.append(args[1])
        assert kwargs == {
            "input": None, "stdout": module.subprocess.PIPE,
            "stderr": module.subprocess.PIPE, "timeout": 60,
        }
        if args[1] == "reset-failed":
            if failure == "timeout":
                raise module.subprocess.TimeoutExpired(args, 60, stderr=b"secret external error")
            if failure == "launch":
                raise OSError("secret external error")
            return module.subprocess.CompletedProcess(args, -15, b"", b"secret external error")
        return module.subprocess.CompletedProcess(
            args, 0, active_state if args[1] == "show" else INACTIVE_UNIT, b"",
        )

    monkeypatch.setattr(module.subprocess, "run", command)
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    expected = {
        "stage": "submit", "check": "reset-failed", "command": "systemctl",
        "category": "exit" if failure == "signal" else failure,
    }
    if failure == "signal":
        expected["exit_code"] = -15
    assert error.value.details == expected
    assert "secret" not in str(error.value)
    assert s.calls == ["show", *(["list-units"] if active_state == b"inactive\n" else []), "reset-failed"]


@pytest.mark.parametrize("operation", ["show", "list-units"])
def test_submission_unload_fallback_observation_failure_stops_start(submission, monkeypatch, operation):
    s = submission
    reset_attempted = False

    def command(args, **kwargs):
        nonlocal reset_attempted
        s.calls.append(args[1])
        fails = args[1] == "reset-failed" or (reset_attempted and args[1] == operation)
        reset_attempted |= args[1] == "reset-failed"
        return module.subprocess.CompletedProcess(
            args, 1 if fails else 0,
            b"inactive\n" if args[1] == "show" else INACTIVE_UNIT,
            b"secret external error",
        )

    monkeypatch.setattr(module.subprocess, "run", command)
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {
        "stage": "submit", "check": operation, "command": "systemctl", "category": "exit", "exit_code": 1,
    }
    assert "secret" not in str(error.value)
    assert s.calls == ["show", "list-units", "reset-failed", "show", *(["list-units"] if operation == "list-units" else [])]


@pytest.mark.parametrize("busy", ["activating", "active", "reloading", "deactivating", "maintenance", "refreshing"])
def test_submission_busy_deadline_preserves_pending_request(submission, monkeypatch, busy):
    s = submission
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + module.SUBMIT_SECONDS))
    monkeypatch.setattr(module, "run", lambda args: s.calls.append(args[1]) or busy.encode())
    with pytest.raises(ValueError, match="Controller busy"):
        module.submit(s.config)
    assert clock[0] == module.SUBMIT_SECONDS
    assert s.calls == ["show", "show"]
    assert (s.state / "request.json").read_bytes() == s.previous


def test_submission_start_failure_is_safely_identified(submission, monkeypatch):
    s = submission
    s.returncode = 1
    monkeypatch.setattr(module, "run", lambda args: b"inactive\n" if args[1] == "show" else b"")
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {"stage": "submit", "check": "start", "category": "validation"}
    assert s.calls == ["start"]


def test_submission_waiter_deadline_only_kills_waiter(submission, monkeypatch):
    s = submission
    s.running = True
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + module.SUBMIT_SECONDS))
    monkeypatch.setattr(module, "run", lambda args: s.calls.append(args[1]) or (b"inactive\n" if args[1] == "show" else b""))
    with pytest.raises(module.DeploymentFailure) as error:
        module.submit(s.config)
    assert error.value.details == {"stage": "submit", "check": "start", "category": "runtime"}
    assert clock[0] == module.SUBMIT_SECONDS
    assert s.killed
    assert s.calls == ["show", "list-units", "start"]
    assert json.loads((s.state / "request.json").read_text()) == s.release.to_dict()


def test_interrupted_restore_finishes_and_retries_in_one_request(system):
    factory, release, record, root = system
    factory().deploy(release, API())
    state = factory().state
    state["phase"] = "restoring"
    (root / "state.json").write_text(json.dumps(state))
    record["events"].clear()
    factory().deploy(release, API())
    assert record["events"].index("restore") < record["events"].index("backup")
    assert factory().state["phase"] == "succeeded"
    assert factory().state["current"] == release.to_dict()


def test_drain_waits_until_deployment_observed_zero_replicas(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    monkeypatch.setattr(host, "k", lambda *args: b"")
    observations = []

    def get(kind, name=None):
        if kind == "pods":
            return {"items": []}
        observations.append(kind)
        return {
            "metadata": {"generation": 2},
            "status": {"observedGeneration": min(len(observations), 2), "replicas": 0},
        }

    monkeypatch.setattr(host, "get", get)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    host.scale("backend", 0)
    assert observations == ["deployment", "deployment"]


def test_retry_after_source_gate_reopens_preserves_new_writes(system):
    factory, release, record, root = system
    factory().deploy(release, API())
    state = factory().state
    state["phase"] = "reopening_source"
    (root / "state.json").write_text(json.dumps(state))

    record["events"].clear()
    old = Release.parse(json.dumps(state["previous"]))
    factory().deploy(old, API())

    assert factory().state["current"] == old.to_dict()
    assert record["events"] == ["open", "public", "public"]


def test_retention_failure_after_public_open_keeps_release(system, monkeypatch):
    factory, release, record, _ = system

    def fail_retention(self):
        raise OSError("retention failure")

    monkeypatch.setattr(module.Controller, "retention", fail_retention)
    factory().deploy(release, API())

    assert factory().state["current"] == release.to_dict()
    assert "restore" not in record["events"]


def test_live_job_has_narrow_ingress_to_db_and_targets_pod_ip(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    resources = []
    monkeypatch.setattr(host, "apply", resources.append)
    monkeypatch.setattr(host, "pod_ip", lambda app: "10.42.1.10")
    monkeypatch.setattr(host, "k", lambda *args: b"")
    monkeypatch.setattr(
        host,
        "get",
        lambda kind, name=None: (
            {"items": []}
            if name is None
            else {"status": {"conditions": [{"type": "Complete", "status": "True"}]}}
        ),
    )
    host.job(
        "upgrade",
        {
            "release": manifest(),
            "attempt": "1",
            "source": {"backend": {"spec": {"template": {"spec": {}}}}},
        },
    )

    ingress, egress, job = resources
    assert ingress["spec"]["podSelector"]["matchLabels"] == {"app": "db"}
    assert ingress["spec"]["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {"coreteams-release": "live"}}}],
            "ports": [{"protocol": "TCP", "port": 5432}],
        }
    ]
    assert egress["spec"]["egress"][0]["to"] == [
        {"podSelector": {"matchLabels": {"app": "db"}}}
    ]
    assert job["spec"]["template"]["spec"]["containers"][0]["command"][-2:] == [
        "10.42.1.10",
        "upgrade",
    ]


@pytest.mark.parametrize("phase", ["idle", "failed", "succeeded"])
@pytest.mark.parametrize("failure", ["public", "prefetch"])
def test_preflight_failure_preserves_state_and_traffic(system, phase, failure):
    factory, release, record, root = system
    state = factory().state
    state["phase"] = phase
    (root / "state.json").write_text(json.dumps(state))
    before = (root / "state.json").read_bytes()
    record["fail"] = failure
    with pytest.raises(module.DeploymentFailure):
        factory().deploy(release, API())
    assert (root / "state.json").read_bytes() == before
    assert not {"close", "stop", "backup", "restore"} & set(record["events"])
    evidence = list(root.glob("*/preflight.json"))
    assert len(evidence) == 1
    assert json.loads(evidence[0].read_text())["error"]["stage"] == "preflight"
    record["fail"] = None
    factory().deploy(release, API())
    assert factory().state["phase"] == "succeeded"


@pytest.mark.parametrize("phase", ["idle", "failed", "succeeded"])
@pytest.mark.parametrize("change", ["env", "initContainers", "volumes"])
def test_source_drift_during_prefetch_preserves_state_and_allows_retry(system, monkeypatch, phase, change):
    factory, release, record, root = system
    c = factory()
    c.save(phase)
    before = (root / "state.json").read_bytes()
    original = c.host_class.prefetch

    def prefetch(self, release, source, db_image):
        node = original(self, release, source, db_image)
        spec = record["source"]["backend"]["spec"]["template"]["spec"]
        if change == "env":
            spec["containers"][0]["env"] = [{"name": "OPERATOR", "value": "private-value"}]
        else:
            spec[change] = [{"name": "operator-change"}]
        return node

    monkeypatch.setattr(c.host_class, "prefetch", prefetch)
    with pytest.raises(module.DeploymentFailure) as failure:
        c.deploy(release, API())
    assert failure.value.details == {"stage": "preflight", "check": "post-pull-source", "category": "validation"}
    assert "private-value" not in str(failure.value)
    assert (root / "state.json").read_bytes() == before
    assert not {"close", "stop", "backup", "restore", "source"} & set(record["events"])
    monkeypatch.setattr(c.host_class, "prefetch", original)
    factory().deploy(release, API())
    state = factory().state
    assert state["phase"] == "succeeded"
    assert state["raw_source"] == record["source"]


def test_raw_source_is_not_the_pinned_recovery_snapshot(system):
    factory, release, record, _ = system
    factory().deploy(release, API())
    state = factory().state
    assert state["phase"] == "succeeded"
    assert state["raw_source"] == record["source"]
    for name in ("backend", "frontend", "db", "s3"):
        raw = state["raw_source"][name]["spec"]["template"]["spec"]["containers"][0]
        pinned = state["source"][name]["spec"]["template"]["spec"]["containers"][0]
        assert raw["image"] == name + ":old"
        assert pinned["image"] == name + "@sha256:" + "c" * 64


def test_recovered_preparing_compares_original_tags_not_pins(system, monkeypatch):
    factory, release, record, _ = system
    c = factory()
    monkeypatch.setattr(c, "execute", lambda release: None)
    c.deploy(release, API())
    assert c.state["phase"] == "preparing"
    assert c.state["source"] != c.state["raw_source"]
    record["events"].clear()
    factory().deploy(release, API())
    assert factory().state["phase"] == "succeeded"
    assert "prefetch" not in record["events"]  # Resume, not a new admission.
    assert "close" in record["events"]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("node", [None, "node"])
def test_preparing_source_failure_never_rolls_back_and_retries(system, legacy, node):
    factory, release, record, root = system
    c = factory()
    directory = root / "1"
    directory.mkdir()
    raw_source = copy.deepcopy(record["source"])
    fields = {} if legacy else {"raw_source": raw_source}
    c.save("preparing", release=release.to_dict(), previous=c.state["current"], node=node,
           source=raw_source, directory=str(directory), **fields)
    previous = copy.deepcopy(c.state["previous"])
    record["source"]["frontend"]["spec"]["template"]["spec"]["volumes"] = [{"name": "operator-change"}]
    with pytest.raises(module.DeploymentFailure) as failure:
        factory().execute(release)
    state = factory().state
    assert state["phase"] == "failed"
    assert state["current"] == previous
    assert state["error_detail"] == failure.value.details
    assert failure.value.details == {"stage": "preparing", "check": "source", "category": "validation"}
    assert not {"close", "stop", "backup", "restore", "source"} & set(record["events"])
    # Recreate interrupted preparing so locked() must reconcile and admit a fresh
    # attempt in one request, including legacy state with only pinned source.
    state["phase"] = "preparing"
    (root / "state.json").write_text(json.dumps(state))
    factory().deploy(release, API())
    assert factory().state["phase"] == "succeeded"
    assert factory().state["raw_source"] == record["source"]
    assert record["events"].index("prefetch") < record["events"].index("close")
    assert "restore" not in record["events"] and "source" not in record["events"]


def test_preparing_compares_source_after_cache_verification(system, monkeypatch):
    factory, release, record, _ = system
    c = factory()
    calls = [0]
    original = c.host_class.verify_cached_images

    def verify(self):
        original(self)
        calls[0] += 1
        if calls[0] == 2:  # First check is post-pull, second is preparing.
            record["source"]["db"]["spec"]["template"]["spec"]["volumes"] = [{"name": "new-data"}]

    monkeypatch.setattr(c.host_class, "verify_cached_images", verify)
    with pytest.raises(module.DeploymentFailure) as failure:
        c.deploy(release, API())
    assert failure.value.details["stage"] == "preparing"
    assert c.state["phase"] == "failed"
    assert not {"close", "stop", "backup", "restore", "source"} & set(record["events"])


def test_retry_after_rollback_runs_new_prefetch(system):
    factory, release, record, _ = system
    record["fail"] = "upgrade"
    with pytest.raises(RuntimeError):
        factory().deploy(release, API())
    assert factory().state["phase"] == "failed"
    record["fail"] = None
    record["events"].clear()
    factory().deploy(release, API())
    assert record["events"].index("prefetch") < record["events"].index("close")
    assert factory().state["phase"] == "succeeded"


def test_safe_command_diagnostic_drops_all_external_text(monkeypatch):
    import subprocess
    secret = "https://user:password@example.invalid/?token=secret"
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 42, b"", secret.encode()))
    with pytest.raises(module.DeploymentFailure) as failure:
        with module.checked("preflight", "test-command"):
            module.run(["kubectl", "--kubeconfig=" + secret, "get", secret])
    assert failure.value.details == {"stage": "preflight", "check": "test-command",
                                     "command": "kubectl-get", "category": "exit", "exit_code": 42}
    assert secret not in str(failure.value)


def test_retention_ignores_empty_preflight_attempts(system):
    factory, _, _, root = system
    c = factory()
    c.config["retention"] = 1
    for number in ("1", "2", "3"):
        (root / number).mkdir()
    (root / "1" / "backup.json").write_text("{}")
    c.retention()
    assert (root / "1" / "backup.json").exists()


def test_failed_preflight_evidence_has_independent_retention(system):
    factory, release, record, root = system
    c = factory()
    c.config["preflight_retention"] = 2
    c.config["retention"] = 1
    archive = root / "1"
    archive.mkdir()
    (archive / "backup.json").write_text("{}")
    record["fail"] = "prefetch"
    for _ in range(4):
        with pytest.raises(module.DeploymentFailure):
            c.deploy(release, API())
    evidence = list(root.glob("*/preflight.json"))
    assert len(evidence) == 2
    assert (archive / "backup.json").exists()
    assert c.state["phase"] == "idle"
    assert not {"close", "stop", "backup", "restore"} & set(record["events"])


@pytest.mark.parametrize("protected", [
    "active", "empty", "backup.json", "backup.age", "backup.age.partial", "readback",
    "unknown.json", "symlink-file", "symlink-directory", "malformed", "nonterminal", "wrong-stage",
])
def test_preflight_retention_never_removes_protected_attempts(system, protected):
    factory, _, _, root = system
    c = factory()
    c.config["preflight_retention"] = 1
    evidence = {"result": "failed", "error": {"stage": "preflight"}}
    old = root / "1"
    old.mkdir()
    marker = old / "preflight.json"
    marker.write_text(json.dumps(evidence))
    if protected == "active":
        c.save("preparing", directory=str(old))
    elif protected == "empty":
        marker.unlink()
    elif protected == "readback":
        (old / protected).mkdir()
        (old / protected / "data").write_text("keep")
    elif protected == "symlink-file":
        (old / "image-backend.json").symlink_to(marker)
    elif protected == "symlink-directory":
        target = root / "outside-attempts"
        old.rename(target)
        old.symlink_to(target, target_is_directory=True)
    elif protected == "malformed":
        marker.write_text("{invalid")
    elif protected == "nonterminal":
        marker.write_text(json.dumps({"result": "running", "error": {"stage": "preflight"}}))
    elif protected == "wrong-stage":
        marker.write_text(json.dumps({"result": "failed", "error": {"stage": "migration"}}))
    else:
        (old / protected).write_text("keep")
    before = {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}
    for number in ("2", "3"):
        directory = root / number
        directory.mkdir()
        (directory / "preflight.json").write_text(json.dumps(evidence))
        (directory / "image-init-backend-0.json").write_text("{}")
        (directory / "init-images.json").write_text("{}")
        (directory / "cleanup.json").write_text("{}")
    c.preflight_retention()
    assert old.is_dir()
    assert {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()} == before
    assert not (root / "2").exists()
    assert (root / "3" / "preflight.json").exists()


def test_preflight_retention_error_does_not_mask_admission_failure(system, monkeypatch):
    factory, release, record, root = system
    c = factory()
    c.config["preflight_retention"] = 1
    for number in ("1", "2"):
        directory = root / number
        directory.mkdir()
        (directory / "preflight.json").write_text(json.dumps({
            "result": "failed", "error": {"stage": "preflight"},
        }))
    failures = []

    def no_unlink(path, *args, **kwargs):
        failures.append(path)
        raise OSError("private filesystem details")

    monkeypatch.setattr(Path, "unlink", no_unlink)
    record["fail"] = "prefetch"
    with pytest.raises(module.DeploymentFailure) as failure:
        c.deploy(release, API())
    assert failure.value.details["check"] == "prefetch"
    assert len(failures) == 1  # Stop on the first failure, no retry loop.
    assert c.state["phase"] == "idle"
    assert len(list(root.glob("*/preflight.json"))) == 3


@pytest.fixture
def image_host(tmp_path, monkeypatch):
    release = Release.parse(json.dumps(manifest()))
    source = {}
    pods = []
    refs = {}
    for index, name in enumerate(("backend", "frontend", "db", "s3"), 1):
        ref = (release.images[name].repository + "@sha256:" + str(index) * 64
               if name in {"backend", "frontend"} else "docker.io/library/postgres@sha256:" + "3" * 64)
        if name == "s3":
            ref = "chrislusf/seaweedfs:4.50"
        refs[name] = ref
        source[name] = {"spec": {"template": {"spec": {
            "containers": [{"image": ref, "imagePullPolicy": "IfNotPresent"}],
            "imagePullSecrets": [{"name": "existing-pull"}] if name in {"backend", "frontend"} else [],
        }}}}
        pods.append({"metadata": {"uid": name, "labels": {"app": name}},
                     "spec": {"nodeName": "node"}, "status": {"phase": "Running", "containerStatuses": [{
                         "ready": True, "containerID": "containerd://" + str(index) * 64,
                         "imageID": "sha256:" + "9" * 64 if name == "s3" else ref,
                     }]}})
    host = module.Host({"kubeconfig": "unused", "namespace": "isolation"}, tmp_path)
    resources, commands, cache = [], [], {}
    for name, ref in refs.items():
        cache[ref] = {"id": "sha256:" + "9" * 64, "repoDigests": [] if name == "s3" else [ref],
                      "repoTags": ["docker.io/" + ref] if name == "s3" else []}
    waiting = {"reason": "CreateContainerError", "message": "secret raw message"}
    def apply(resource):
        resources.append(resource)
        if resource["kind"] == "Pod" and waiting["reason"] == "CreateContainerError":
            ref = resource["spec"]["containers"][0]["image"]
            # Config ID deliberately differs from CI image_id/manifest digest.
            cache[ref] = {"id": "sha256:" + "f" * 64, "repoDigests": [ref]}
    def run(args, **kw):
        commands.append(args)
        assert args[:2] == ["k3s", "crictl"]
        if args[2] == "inspect":
            index = int(args[3][0]) - 1
            return json.dumps({"status": {"id": args[3], "labels": {"io.kubernetes.pod.uid": pods[index]["metadata"]["uid"]}}}).encode()
        if args[3] not in cache:
            raise module.DeploymentFailure({"command": "k3s", "category": "exit", "exit_code": 1})
        return json.dumps({"status": cache[args[3]]}).encode()
    monkeypatch.setattr(module, "run", run)
    monkeypatch.setattr(host, "apply", apply)
    monkeypatch.setattr(host, "image", lambda name: refs[name])
    monkeypatch.setattr(host, "get", lambda kind, name=None: {"items": pods} if kind == "pods" else {
        "status": {"containerStatuses": [{"state": {"waiting": waiting}}]}})
    return host, release, source, refs, resources, commands, waiting, cache


def test_exact_prefetch_never_executes_candidate_or_pulls_runner(image_host):
    host, release, source, refs, resources, commands, _, _ = image_host
    assert host.prefetch(release, source, refs["db"]) == "node"
    host.verify_cached_images()
    policy = resources[0]
    assert policy["spec"]["ingress"] == policy["spec"]["egress"] == []
    candidates = [r for r in resources if r["kind"] == "Pod"]
    assert len(candidates) == 2  # already cached source images need no temporary Pod
    for resource, name in zip(candidates, ("backend", "frontend")):
        spec = resource["spec"]
        container = spec["containers"][0]
        assert container["image"] == release.images[name].repository + "@" + release.images[name].digest
        assert spec["nodeName"] == "node" and not spec["automountServiceAccountToken"]
        assert spec["imagePullSecrets"] == [{"name": "existing-pull"}]
        assert container["command"] == ["/coreteams-no-exec/never"]
        assert container["volumeMounts"][0]["mountPath"] == "/coreteams-no-exec"
        assert container["volumeMounts"][0]["readOnly"]
        assert "emptyDir" in spec["volumes"][0] and "hostPath" not in str(spec)
        assert not container["env"] and "envFrom" not in container
    assert all("runner" not in str(c) and "pull" not in c for c in commands)
    assert all(c[:2] == ["k3s", "crictl"] for c in commands)
    assert source["s3"]["spec"]["template"]["spec"]["containers"][0]["image"] == refs["s3"]


@pytest.fixture
def start_error_image_host(image_host, monkeypatch):
    host = image_host[0]
    status = {
        "started": False,
        "state": {"terminated": {
            "exitCode": 128, "reason": "StartError",
            "startedAt": "1970-01-01T00:00:00Z",
            "finishedAt": "2026-12-23T12:00:00Z",
            "message": "secret raw message",
        }},
        "lastState": {},
    }
    original_get = host.get
    monkeypatch.setattr(host, "get", lambda kind, name=None: (
        original_get(kind, name) if kind == "pods"
        else {"status": {"containerStatuses": [status]}}
    ))
    return image_host, status


@pytest.mark.parametrize("field", ["state", "lastState", "both"])
@pytest.mark.parametrize("signal", [None, 0])
@pytest.mark.parametrize("message", [None, "unrelated text"])
def test_prefetch_accepts_only_preexec_start_error_with_cri_cache(
        start_error_image_host, field, signal, message):
    image_host, status = start_error_image_host
    host, release, source, refs, _, _, _, _ = image_host
    terminated = status["state"]["terminated"]
    if signal is not None:
        terminated["signal"] = signal
    if message is None:
        terminated.pop("message")
    else:
        terminated["message"] = message
    if field == "lastState":
        status["lastState"] = status["state"]
        status["state"] = {"waiting": {"reason": "CreateContainerError"}}
    elif field == "both":
        status["lastState"] = copy.deepcopy(status["state"])
    assert host.prefetch(release, source, refs["db"]) == "node"
    host.verify_cached_images()
    evidence = json.loads((host.directory / "image-backend.json").read_text())
    assert evidence == {
        "reference": release.images["backend"].repository + "@" + release.images["backend"].digest,
        "cri_id": "sha256:" + "f" * 64,
    }


@pytest.mark.parametrize("evidence", ["missing", "wrong-digest", "invalid-config"])
def test_prefetch_start_error_is_not_cache_evidence(start_error_image_host, monkeypatch, evidence):
    image_host, _ = start_error_image_host
    host, release, source, refs, _, _, _, cache = image_host
    original_apply = host.apply
    def apply(resource):
        original_apply(resource)
        if resource["kind"] == "Pod":
            reference = resource["spec"]["containers"][0]["image"]
            if evidence == "missing":
                cache.pop(reference)
            elif evidence == "wrong-digest":
                cache[reference]["repoDigests"] = [refs["backend"]]
            else:
                cache[reference]["id"] = "sha256:invalid"
    monkeypatch.setattr(host, "apply", apply)
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 600))
    with pytest.raises(module.DeploymentFailure) as error:
        host.prefetch(release, source, refs["db"])
    assert error.value.details["check"] == "image-backend"
    assert error.value.details["category"] == ("timeout" if evidence == "missing" else "validation")
    assert not (host.directory / "image-backend.json").exists()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("field", ["state", "lastState"])
@pytest.mark.parametrize("unsafe", [
    {"running": {}},
    {"terminated": {}},
    {"terminated": {"exitCode": 0, "reason": "Completed"}},
    {"terminated": {"exitCode": 1, "reason": "Error"}},
    *({"terminated": {"exitCode": 128, "reason": "StartError", **change}} for change in (
        {},  # A missing timestamp is not proof of no execution.
        {"startedAt": None},
        {"startedAt": 0},
        {"startedAt": "unknown"},
        {"startedAt": "0001-01-01T00:00:00Z"},
        {"startedAt": "2026-12-23T12:00:00Z"},
        {"startedAt": "1970-01-01T00:00:00Z", "exitCode": "128"},
        {"startedAt": "1970-01-01T00:00:00Z", "exitCode": 127},
        {"startedAt": "1970-01-01T00:00:00Z", "reason": "Error"},
        {"startedAt": "1970-01-01T00:00:00Z", "signal": 9},
        {"startedAt": "1970-01-01T00:00:00Z", "signal": "0"},
        {"startedAt": "1970-01-01T00:00:00Z", "signal": False},
        {"startedAt": "1970-01-01T00:00:00Z", "signal": None},
    )),
])
def test_prefetch_rejects_execution_or_ambiguous_state(start_error_image_host, field, unsafe):
    image_host, status = start_error_image_host
    host, release, source, refs, _, _, _, _ = image_host
    status[field] = copy.deepcopy(unsafe)
    if field == "lastState":
        status["state"] = {"waiting": {"reason": "CreateContainerError"}}
    # Even a plausible free-form error cannot override structured evidence.
    if "terminated" in status[field]:
        status[field]["terminated"]["message"] = "exec /coreteams-no-exec/never: no such file or directory"
    with pytest.raises(module.DeploymentFailure) as error:
        host.prefetch(release, source, refs["db"])
    assert error.value.details["check"] == "image-backend"
    assert not (host.directory / "image-backend.json").exists()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("started", [True, 1, 0, "false", None])
def test_prefetch_rejects_started_or_ill_typed_flag(start_error_image_host, started):
    image_host, status = start_error_image_host
    host, release, source, refs, _, _, _, _ = image_host
    status["started"] = started
    with pytest.raises(module.DeploymentFailure):
        host.prefetch(release, source, refs["db"])
    assert not (host.directory / "image-backend.json").exists()


def test_prefetch_checks_all_container_statuses(start_error_image_host, monkeypatch):
    image_host, status = start_error_image_host
    host, release, source, refs, _, _, _, _ = image_host
    original_get = host.get
    def get(kind, name=None):
        pod = original_get(kind, name)
        if kind == "pod":
            pod["status"]["containerStatuses"].append({"lastState": {"running": {}}})
        return pod
    monkeypatch.setattr(host, "get", get)
    with pytest.raises(module.DeploymentFailure):
        host.prefetch(release, source, refs["db"])
    assert not (host.directory / "image-backend.json").exists()


def test_prefetch_pull_failure_is_not_create_error_success(image_host):
    host, release, source, refs, _, _, waiting, _ = image_host
    waiting["reason"] = "ErrImagePull"
    with pytest.raises(module.DeploymentFailure) as error:
        host.prefetch(release, source, refs["db"])
    assert error.value.details["check"] == "image-backend"
    assert error.value.details["category"] == "image-pull"
    assert "secret" not in str(error.value)


def test_missing_cached_image_fails_closed_before_drain(image_host):
    host, release, source, refs, _, _, _, cache = image_host
    host.prefetch(release, source, refs["db"])
    cache.pop(refs["db"])
    with pytest.raises(module.DeploymentFailure):
        host.verify_cached_images()


def test_job_failure_saves_safe_status_even_without_logs(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    monkeypatch.setattr(host, "apply", lambda r: None)
    monkeypatch.setattr(host, "pod_ip", lambda a: "10.1.1.1")
    monkeypatch.setattr(host, "get", lambda kind, name=None: {"items": []} if name is None else {
        "status": {"conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded", "message": "password"}]}})
    def no_logs(*a, **kw):
        raise RuntimeError("credentials")
    monkeypatch.setattr(host, "k", no_logs)
    with pytest.raises(module.DeploymentFailure, match="job-failed"):
        host.job("upgrade", {"release": manifest(), "attempt": "1",
                             "source": {"backend": {"spec": {"template": {"spec": {}}}}}})
    evidence = json.loads(next(tmp_path.glob("*.status.json")).read_text())
    assert evidence["reasons"] == ["DeadlineExceeded"]
    assert "password" not in str(evidence)


def test_smoke_malformed_identities_is_safely_identified(tmp_path):
    identity = tmp_path / "identities"
    identity.write_text('{"password":"do-not-leak" BROKEN')
    host = module.Host({"kubeconfig": "unused", "public_origin": "http://unused",
                        "smoke_identities": str(identity)}, tmp_path)
    with pytest.raises(module.DeploymentFailure) as error:
        host.smoke(public=True)
    assert error.value.details == {"stage": "smoke", "check": "identities", "category": "validation"}
    assert "do-not-leak" not in str(error.value)



def test_consecutive_release_preserves_prefetch_admission(system):
    factory, release, record, _ = system
    factory().deploy(release, API())
    next_data = release.to_dict()
    next_data["sha"] = "f" * 40
    record["events"].clear()
    factory().deploy(Release.parse(json.dumps(next_data)), API())
    assert record["events"].index("prefetch") < record["events"].index("close")
    assert factory().state["current"]["sha"] == "f" * 40


def test_prefetch_supports_digest_s3_and_existing_never_policy(image_host):
    host, release, source, refs, _, _, _, cache = image_host
    s3 = "docker.io/library/s3@sha256:" + "8" * 64
    source["s3"]["spec"]["template"]["spec"]["containers"][0]["image"] = s3
    cache[s3] = {"id": "sha256:" + "9" * 64, "repoDigests": [s3]}
    original_get = host.get
    def get(kind, name=None):
        value = original_get(kind, name)
        if kind == "pods":
            value["items"][-1]["status"]["containerStatuses"][0]["imageID"] = s3
        return value
    host.get = get
    source["backend"]["spec"]["template"]["spec"]["containers"][0]["imagePullPolicy"] = "Never"
    host.prefetch(release, source, refs["db"])
    host.verify_cached_images()


def test_prefetch_timeout_is_bounded_and_safe(image_host, monkeypatch):
    host, release, source, refs, _, _, waiting, _ = image_host
    waiting["reason"] = "ContainerCreating"
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 600))
    with pytest.raises(module.DeploymentFailure) as error:
        host.prefetch(release, source, refs["db"])
    assert error.value.details["category"] == "timeout"
    assert clock[0] == module.IMAGE_PREFETCH_SECONDS


def test_cleanup_explicitly_drains_job_pods(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    calls = []
    monkeypatch.setattr(host, "k", lambda *a, **kw: calls.append((a, kw)))
    host.cleanup()
    assert calls[0][0][1] == "jobs"
    assert calls[1][0][1] == "pods"
    assert calls[1][0][3] == "coreteams-release in (rehearsal,live)"
    assert "--wait=true" in calls[1][0]


def test_timeout_budgets_and_installer_unit_are_consistent():
    from tools.cicd import install_controller
    text = Path(install_controller.__file__).read_text()
    assert "TimeoutStartSec={service_seconds}" in text
    assert ".format(service_seconds=SERVICE_SECONDS)" in text
    assert module.IMAGE_PREFETCH_SECONDS > 8 * 60 + 42
    assert module.IMAGE_PREFETCH_SECONDS < module.SUBMIT_SECONDS < 120 * 60 < module.SERVICE_SECONDS
    assert module.JOB_START_SECONDS + module.JOB_EXECUTION_SECONDS == 420


def test_preparing_cache_failure_never_closes_traffic(system, monkeypatch):
    factory, release, record, root = system
    c = factory()
    directory = root / "1"
    directory.mkdir()
    c.save("preparing", release=release.to_dict(), previous=c.state["current"], node="node",
           raw_source=copy.deepcopy(record["source"]), directory=str(directory))
    def missing(self):
        raise RuntimeError("credentials not to be exposed")
    monkeypatch.setattr(c.host_class, "verify_cached_images", missing)
    with pytest.raises(module.DeploymentFailure):
        c.execute(release)
    assert c.state["phase"] == "failed"
    assert not {"close", "stop", "backup", "restore"} & set(record["events"])


@pytest.fixture
def init_image_host(image_host):
    host, _, source, _, _, _, _, cache = image_host
    immutable = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
    spec = source["backend"]["spec"]["template"]["spec"]
    spec["initContainers"] = [
        {"name": name, "image": "busybox:1.36", "imagePullPolicy": "IfNotPresent",
         "command": ["sh", "-c", "original-init-command"]}
        for name in ("fix-perms", "wait-db")
    ]
    pods = host.get("pods")["items"]
    pods[0]["status"]["initContainerStatuses"] = [
        {"name": name, "imageID": immutable, "ready": False,
         "state": {"terminated": {"exitCode": 0}}, "containerID": "containerd://" + "a" * 64}
        for name in ("fix-perms", "wait-db")
    ]
    cache["busybox:1.36"] = {"id": "sha256:" + "b" * 64, "repoDigests": [immutable],
                              "repoTags": ["docker.io/library/busybox:1.36"]}
    return image_host


def test_production_completed_init_images_are_verified_without_execution(init_image_host):
    host, release, source, refs, resources, commands, _, _ = init_image_host
    before = copy.deepcopy(source["backend"]["spec"]["template"]["spec"]["initContainers"])
    host.prefetch(release, source, refs["db"])
    host.verify_cached_images()
    assert source["backend"]["spec"]["template"]["spec"]["initContainers"] == before
    evidence = list(host.directory.glob("image-init-*.json"))
    assert len(evidence) == 2
    for path in evidence:
        data = json.loads(path.read_text())
        assert data["reference"] == "busybox:1.36"
        assert data["immutable_reference"].startswith("docker.io/library/busybox@sha256:")
        assert path.stat().st_mode & 0o777 == 0o600
    assert len([r for r in resources if r["kind"] == "Pod"]) == 2
    assert all("initContainers" not in r["spec"] for r in resources if r["kind"] == "Pod")
    assert all(c[:3] in (["k3s", "crictl", "inspect"], ["k3s", "crictl", "inspecti"]) for c in commands)


@pytest.mark.parametrize("failure", ["failed", "running", "missing-status", "tag-drift", "missing-cache", "always", "sidecar"])
def test_init_image_preflight_fails_closed(init_image_host, failure):
    host, release, source, refs, resources, _, _, cache = init_image_host
    statuses = host.get("pods")["items"][0]["status"]["initContainerStatuses"]
    if failure == "failed":
        statuses[0]["state"]["terminated"]["exitCode"] = 1
    elif failure == "running":
        statuses[0]["state"] = {"running": {}}
    elif failure == "missing-status":
        statuses.pop()
    elif failure == "tag-drift":
        cache["busybox:1.36"]["repoDigests"] = ["docker.io/library/busybox@sha256:" + "c" * 64]
    elif failure == "missing-cache":
        cache.pop("busybox:1.36")
    else:
        container = source["backend"]["spec"]["template"]["spec"]["initContainers"][0]
        container["imagePullPolicy" if failure == "always" else "restartPolicy"] = "Always"
    with pytest.raises(module.DeploymentFailure) as error:
        host.prefetch(release, source, refs["db"])
    assert error.value.details["check"] == "init-images-backend"
    assert not resources  # no pull or candidate/initializer execution


@pytest.mark.parametrize("failure", ["tag-drift", "config-drift", "missing-cache", "missing-evidence"])
def test_init_evidence_is_rechecked_before_closing(init_image_host, failure):
    host, release, source, refs, _, _, _, cache = init_image_host
    host.prefetch(release, source, refs["db"])
    if failure == "tag-drift":
        cache["busybox:1.36"]["repoDigests"] = []
    elif failure == "config-drift":
        cache["busybox:1.36"]["id"] = "sha256:" + "c" * 64
    elif failure == "missing-cache":
        cache.pop("busybox:1.36")
    else:
        next(host.directory.glob("image-init-*.json")).unlink()
    with pytest.raises((ValueError, module.DeploymentFailure)):
        host.verify_cached_images()


def test_legacy_no_init_cache_evidence_remains_supported(image_host):
    host, release, source, refs, _, _, _, _ = image_host
    host.prefetch(release, source, refs["db"])
    (host.directory / "init-images.json").unlink()
    host.verify_cached_images()


def test_prefetch_policy_cleanup_polls_get_without_watch(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    calls = []
    observations = iter((b"networkpolicy.networking.k8s.io/coreteams-release-prefetch\n", b""))
    def command(*args, **kwargs):
        calls.append(args)
        return next(observations) if args[0] == "get" else b""
    monkeypatch.setattr(host, "k", command)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    host.cleanup_prefetch()
    assert "--wait=false" in calls[1]
    assert calls[2][0] == calls[3][0] == "get"
    assert all("--watch" not in args and "watch" not in args for args in calls)
    assert "--ignore-not-found=true" in calls[2]


def test_prefetch_policy_cleanup_timeout_is_bounded(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 30))
    monkeypatch.setattr(host, "k", lambda *a, **kw: b"still-present" if a[0] == "get" else b"")
    with pytest.raises(module.DeploymentFailure) as error:
        host.cleanup_prefetch()
    assert error.value.details["category"] == "timeout"
    assert clock[0] == 60


def test_prefetch_policy_cleanup_api_failure_is_not_notfound(tmp_path, monkeypatch):
    host = module.Host({"kubeconfig": "unused"}, tmp_path)
    def command(*args, **kwargs):
        if args[0] == "get":
            raise module.DeploymentFailure({"category": "exit", "exit_code": 1})
        return b""
    monkeypatch.setattr(host, "k", command)
    with pytest.raises(module.DeploymentFailure):
        host.cleanup_prefetch()
