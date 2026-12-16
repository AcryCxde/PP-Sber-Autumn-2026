"""ContainerManager: восстановление токенов, наблюдение, уборка контейнеров и срок хранения томов."""

import asyncio
import io
import tarfile
import time

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.containers import ContainerError, ContainerManager, _docker_time
from backend.runner_app import RunnerBridge, create_runner_app
from backend.runner_transport import RunnerTransport
from backend.tests.fake_docker import FakeDocker, unpack


VOLUMES = {"proj-p1", "ctsec-p1", "ctseed-p1"}


def make_manager(tmp_path, docker, transport=None, **overrides):
    transport = transport or RunnerTransport(tmp_path / "transport.db")
    context = tmp_path / "context"
    context.mkdir(exist_ok=True)
    (context / "README.md").write_text("demo", encoding="utf-8")
    settings = Settings(
        anthropic_auth_token="test-anthropic-token-0123456789",
        runner_secret_file=tmp_path / "gateway.secret",
        runner_context_dir=context,
        runner_idle_timeout_seconds=600,
        runner_connect_timeout_seconds=180,
        runner_volume_retention_seconds=overrides.pop("retention", 3600),
        **overrides,
    )
    return ContainerManager(settings, RunnerBridge(transport), transport, client=docker, environ={})


@pytest.fixture
def setup(tmp_path):
    docker = FakeDocker()
    manager = make_manager(tmp_path, docker)
    return manager, manager.transport, docker


def test_tokens_are_stable_per_project_and_restored_after_restart(setup, tmp_path):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    assert manager.token("p1") != manager.token("p2")
    again = make_manager(tmp_path, docker, transport)
    assert again.token("p1") == manager.token("p1")
    assert asyncio.run(again.restore()) == ["p1"]
    assert again.bridge._tokens == {"p1": manager.token("p1")}
    assert again.last_activity("p1") == manager.last_activity("p1")


def test_idle_container_is_removed_but_volumes_are_kept(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    now = time.time()
    asyncio.run(manager.supervise_once(now=now + 599))
    assert docker.removed_containers == []
    asyncio.run(manager.supervise_once(now=now + 601))
    assert docker.stopped == ["ct-p1"] and docker.removed_containers == ["ct-p1"]
    assert set(docker.volumes._items) == VOLUMES
    assert "p1" not in manager.bridge._tokens
    status = manager.describe("p1")
    assert status["state"] == "missing" and status["volumes_kept"] is True


def test_next_message_recreates_container_from_kept_volumes(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    first = docker.containers.get("ct-p1")
    asyncio.run(manager.retire("p1"))
    assert asyncio.run(manager.ensure_running("p1")) is True
    second = docker.containers.get("ct-p1")
    assert second is not first
    assert second.kwargs["volumes"] == first.kwargs["volumes"]
    # Тома не пересоздавались, контекст скопирован один раз, секреты переписаны заново.
    assert sorted(docker.created_volumes) == sorted(VOLUMES)
    archives = [path for helper in docker.containers.helpers for path, _ in helper.archives]
    assert archives == ["/secrets", "/seed", "/secrets"]
    secrets = unpack(docker.containers.helpers[1].archives[0][1])
    assert secrets["gateway_token"][0].decode().strip() == manager.token("p1")
    assert manager.bridge._tokens == {"p1": manager.token("p1")}


def test_stopped_container_is_recreated_on_current_image(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    first = docker.containers.get("ct-p1")
    first.exit(1)
    asyncio.run(manager.ensure_running("p1"))
    assert first.removed and docker.containers.get("ct-p1") is not first


def test_volumes_are_removed_after_retention_from_last_activity(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    now = time.time()
    asyncio.run(manager.supervise_once(now=now + 601))
    asyncio.run(manager.supervise_once(now=now + 3599))
    assert set(docker.volumes._items) == VOLUMES
    asyncio.run(manager.supervise_once(now=now + 3601))
    assert docker.volumes._items == {}
    assert manager.last_activity("p1") is None


def test_zero_retention_keeps_volumes_forever(tmp_path):
    docker = FakeDocker()
    manager = make_manager(tmp_path, docker, retention=0)
    asyncio.run(manager.ensure_running("p1"))
    asyncio.run(manager.supervise_once(now=time.time() + 10 * 365 * 86400))
    assert docker.removed_containers == ["ct-p1"]
    assert set(docker.volumes._items) == VOLUMES


def test_retention_counts_from_persisted_activity_after_backend_restart(setup, tmp_path):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    asyncio.run(manager.retire("p1"))
    restarted = make_manager(tmp_path, docker, transport)
    asyncio.run(restarted.restore())
    asyncio.run(restarted.supervise_once(now=manager.last_activity("p1") + 3601))
    assert docker.volumes._items == {}


def test_discard_closes_active_run_and_removes_everything(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    transport.message("p1", "run-1", "c1", "go")
    asyncio.run(manager.discard("p1", reason="conversation_deleted"))
    assert transport.events("p1", "run-1")[-1]["payload"] == {"code": "conversation_deleted"}
    assert docker.removed_containers == ["ct-p1"] and docker.volumes._items == {}


def test_restart_after_idle_does_not_expire_new_run(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    transport.hello("p1")  # runner был подключён, потом контейнер удалён по простою
    asyncio.run(manager.retire("p1"))
    asyncio.run(manager.ensure_running("p1"))
    transport.message("p1", "run-1", "c1", "go")
    assert transport.expire(now=time.time() + 3600) == []
    assert docker.started == ["ct-p1", "ct-p1"]


def test_active_run_is_kept_but_fails_when_runner_never_connects(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    transport.message("p1", "run-1", "c1", "go")
    now = time.time()
    asyncio.run(manager.supervise_once(now=now + 170))
    assert transport.status("p1", "run-1")["status"] == "queued"
    asyncio.run(manager.supervise_once(now=now + 1_000))
    assert docker.removed_containers == []
    assert transport.events("p1", "run-1")[-1]["payload"] == {"code": "runner_connect_timeout"}


def test_runner_exit_with_rejected_secret_fails_active_run(setup):
    manager, transport, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    transport.message("p1", "run-1", "c1", "go")
    docker.containers.get("ct-p1").exit(78)
    asyncio.run(manager.supervise_once())
    assert transport.events("p1", "run-1")[-1]["payload"] == {"code": "runner_config_rejected"}
    status = manager.describe("p1")
    assert status["state"] == "exited" and status["exit_code"] == 78


def _archive(path: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(path)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _directory_archive(path: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(path)
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    return buffer.getvalue()


def _pax_archive(path: str, data: bytes, metadata: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo(path)
        info.size = len(data)
        info.pax_headers = metadata
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.mark.parametrize("data", [b"under", b"x" * 8])
def test_read_file_returns_regular_member_within_limit(setup, data):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    docker.containers.get("ct-p1").files["/workspace/project/artifact.txt"] = data

    assert asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8)) == data


def test_read_file_rejects_member_larger_than_limit(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    docker.containers.get("ct-p1").files["/workspace/project/artifact.txt"] = b"x" * 9

    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))


def test_read_file_accepts_bounded_pax_metadata_for_a_512_character_path(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    archive = _pax_archive("a" * 512, b"content", {"comment": "x" * 2048})
    container.get_archive = lambda path: ([archive], {"size": len(archive)})

    assert asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8)) == b"content"


def test_read_file_rejects_excessive_tar_metadata_before_unbounded_buffering(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    archive = _pax_archive("artifact.txt", b"x", {"comment": "x" * (64 * 1024)})
    container.get_archive = lambda path: ([archive], {"size": len(archive)})

    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))


def test_read_file_stops_consuming_archive_after_budget(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    consumed: list[bytes] = []
    first = b"x" * (8 + 10 * 1024 + 1)

    def get_archive(path):
        def chunks():
            consumed.append(first)
            yield first
            raise AssertionError("archive generator was consumed after its budget")
        return chunks(), {"size": 0}

    container.get_archive = get_archive
    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))
    assert consumed == [first]


def test_read_file_translates_get_archive_failure(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")

    def get_archive(path):
        raise RuntimeError("daemon unavailable")

    container.get_archive = get_archive
    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))


def test_read_file_translates_archive_iterator_failure(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")

    def get_archive(path):
        def chunks():
            raise RuntimeError("connection reset")
            yield b""  # pragma: no cover
        return chunks(), {"size": 0}

    container.get_archive = get_archive
    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))


@pytest.mark.parametrize("archive", [b"not a tar archive", _directory_archive("directory")])
def test_read_file_rejects_malformed_or_missing_regular_member(setup, archive):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    container.get_archive = lambda path: ([archive], {"size": len(archive)})

    with pytest.raises(ContainerError, match="artifact_unreadable"):
        asyncio.run(manager.read_file("p1", "artifact.txt", max_bytes=8))


def test_docker_timestamps():
    assert _docker_time("0001-01-01T00:00:00Z") is None
    assert _docker_time("2026-10-25T10:00:00.123456789Z") == pytest.approx(1792922400.123456)


def test_bridge_tokens_are_dynamic_and_late_events_do_not_break_connection(tmp_path):
    transport = RunnerTransport(tmp_path / "transport.db")
    app = create_runner_app(transport, {})
    bridge = app.state.runner_bridge
    hello = {"v": 1, "type": "hello", "project_id": "p1", "runner_version": "0.1",
             "last_seq": 0, "session_id": None}
    headers = {"Authorization": "Bearer test-token-p1-0123456789"}
    transport.message("p1", "run-1", "c1", "go")
    transport.abandon("p1", "run-1", "runner_exited")
    with TestClient(app) as client:
        bridge.register("p1", "test-token-p1-0123456789")
        with pytest.raises(ValueError):
            bridge.register("p2", "test-token-p1-0123456789")
        with client.websocket_connect("/v1/runner", headers=headers) as ws:
            ws.send_json(hello)
            assert ws.receive_json()["type"] == "welcome"
            ws.send_json({"v": 1, "type": "event", "journal_seq": 7, "event": {
                "event_id": "00000000-0000-0000-0000-000000000007", "project_id": "p1",
                "run_id": "run-1", "occurred_at": "2026-10-25T10:00:00Z",
                "type": "message.created", "payload": {"role_id": None, "text": "late"}}})
            ws.send_json({"v": 1, "type": "heartbeat", "phase": "idle", "health": "ok",
                          "last_progress_at": 1.0})
            deadline = time.time() + 5
            while transport.project_state("p1")["phase"] != "idle":
                assert time.time() < deadline
                time.sleep(0.01)
            # Close the protocol session before TestClient tears down its portal.
            ws.close()
            while bridge.is_connected("p1"):
                assert time.time() < deadline
                time.sleep(0.01)
        assert transport.hello("p1") == 7
        bridge.revoke("p1")
        with pytest.raises(Exception):
            with client.websocket_connect("/v1/runner", headers=headers) as ws:
                ws.send_json(hello)
                ws.receive_json()


def test_materials_wait_until_runner_creates_project_dir(setup):
    from docker.errors import NotFound

    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    attempts = []
    original = container.put_archive

    def put_archive(path, data):
        # Первые попытки — до seed_project: каталога /workspace/project ещё нет.
        attempts.append(path)
        if len(attempts) < 3:
            raise NotFound("Could not find the file /workspace/project")
        return original(path, data)

    container.put_archive = put_archive
    asyncio.run(manager.write_files("p1", "materials", {"a.md": b"x"}))

    assert len(attempts) == 3
    [(path, archive)] = container.archives
    assert path == "/workspace/project" and unpack(archive)["materials/a.md"][0] == b"x"


def test_materials_give_up_when_project_dir_never_appears(setup):
    from docker.errors import NotFound

    from backend.containers import ContainerError

    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")

    def put_archive(path, data):
        raise NotFound("missing")

    container.put_archive = put_archive
    with pytest.raises(ContainerError, match="runner_project_missing"):
        asyncio.run(manager.write_files("p1", "materials", {"a.md": b"x"}, wait_seconds=0.6))


def test_material_replacement_waits_until_runner_creates_project_dir(setup):
    from types import SimpleNamespace

    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    attempts = []
    original = container.exec_run

    def exec_run(command):
        attempts.append(command)
        if len(attempts) < 3:
            return SimpleNamespace(exit_code=1)
        return original(command)

    container.exec_run = exec_run
    asyncio.run(manager.replace_materials("p1", {}, wait_seconds=2))

    assert len(attempts) == 3
    assert unpack(container.archives[-1][1]) == {}


def test_material_replacement_gives_up_when_project_dir_never_appears(setup):
    from types import SimpleNamespace

    from backend.containers import ContainerError

    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get("ct-p1")
    container.exec_run = lambda command: SimpleNamespace(exit_code=1)

    with pytest.raises(ContainerError, match="runner_project_missing"):
        asyncio.run(manager.replace_materials("p1", {}, wait_seconds=0.6))


def test_reused_runner_replaces_only_managed_materials(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get(manager.names("p1")["container"])
    container.files["/workspace/project/materials/old.md"] = b"deselected"
    container.files["/workspace/project/report.md"] = b"agent artifact"
    asyncio.run(manager.replace_materials("p1", {}))
    assert "/workspace/project/materials/old.md" not in container.files
    assert container.files["/workspace/project/report.md"] == b"agent artifact"
    assert unpack(container.archives[-1][1]) == {}


def test_material_replacement_rejects_path_escape_before_cleanup(setup):
    manager, _, docker = setup
    asyncio.run(manager.ensure_running("p1"))
    container = docker.containers.get(manager.names("p1")["container"])
    container.files["/workspace/project/materials/old.md"] = b"keep"
    with pytest.raises(ContainerError, match="materials_invalid_path"):
        asyncio.run(manager.replace_materials("p1", {"../report.md": b"bad"}))
    assert container.files["/workspace/project/materials/old.md"] == b"keep"
