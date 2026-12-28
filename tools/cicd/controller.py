"""Installed, release-independent k3s controller. Receives only verified release JSON."""

import copy
import fcntl
import hashlib
from http.cookies import SimpleCookie
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from tools.cicd.cold_backup import (
    ColdBackup, DeploymentFailure, atomic_json, checked, failure_details,
)
from tools.cicd.release import Release, _json
from tools.cicd.verify_release import (
    GitHubAPI,
    PREFIX,
    commit_sha,
    require,
    verify_release,
)

CONFIG = Path("/etc/coreteams-deploy/controller.json")
STATE = Path("/var/lib/coreteams-deploy/controller")
ACTIVE = {
    "preparing",
    "closing",
    "snapshot",
    "backup_ready",
    "rehearsing",
    "rehearsed",
    "migrating",
    "starting",
    "opening",
    "restoring",
    "reopening_source",
}


# Pulls get a single, pre-drain wall-clock budget, not one full budget per image.
IMAGE_PREFETCH_SECONDS = 1800
JOB_START_SECONDS = 120
JOB_EXECUTION_SECONDS = 300
SERVICE_SECONDS = 10800  # Recovery must not be killed at the former one-hour boundary.
SUBMIT_SECONDS = 6600   # Below the workflow's 120 minutes; only the waiter is stopped.


def command_label(args):
    executable = Path(args[0]).name
    if executable == "kubectl":
        options = iter(args[1:])
        verb = "unknown"
        for argument in options:
            if argument in {"-n", "--namespace", "--kubeconfig", "--context"}:
                next(options, None)
            elif not argument.startswith("-"):
                verb = argument
                break
        return "kubectl-" + (verb if verb in {
            "get", "apply", "patch", "scale", "wait", "exec", "logs", "delete",
        } else "other")
    if executable == "k3s" and args[1:3] in (["crictl", "inspect"], ["crictl", "inspecti"]):
        return "cri-" + args[2]
    return executable if executable == "systemctl" else "other"


def run(args, *, data=None, timeout=60):
    label = command_label(args)
    try:
        result = subprocess.run(
            args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise DeploymentFailure({"command": label, "category": "timeout"}) from None
    except OSError:
        raise DeploymentFailure({"command": label, "category": "launch"}) from None
    if result.returncode:
        raise DeploymentFailure({
            "command": label, "category": "exit", "exit_code": result.returncode,
        })
    return result.stdout


def prefetch_never_started(status):
    if "started" in status and status["started"] is not False:
        return False
    for field in ("state", "lastState"):
        state = status.get(field, {})
        if not isinstance(state, dict) or "running" in state:
            return False
        if "terminated" not in state:
            continue
        terminated = state["terminated"]
        # containerd reports a failed pre-exec start as StartError/128. Kubelet
        # serializes its zero startedAt as the Unix epoch; any other/missing
        # timestamp is ambiguous. Messages are neither evidence nor diagnostics.
        if not (isinstance(terminated, dict)
                and terminated.get("reason") == "StartError"
                and type(terminated.get("exitCode")) is int and terminated["exitCode"] == 128
                and terminated.get("startedAt") == "1970-01-01T00:00:00Z"
                and ("signal" not in terminated or
                     (type(terminated["signal"]) is int and terminated["signal"] == 0))):
            return False
    return True


def ancestor(api, old, new):
    if old == new:
        return True
    result = api.get(f"{PREFIX}/compare/{commit_sha(old)}...{commit_sha(new)}")
    return (
        result.get("status") == "ahead"
        and result.get("merge_base_commit", {}).get("sha") == old
    )


class Host:
    def __init__(self, config, directory):
        self.config, self.directory = config, directory
        self.kube = [
            "kubectl",
            "--kubeconfig=" + config["kubeconfig"],
            "-n",
            config.get("namespace", "coreteams"),
            "--request-timeout=30s",
        ]

    def prefetch(self, release, source, db_image):
        """Kubelet pulls with existing Secret refs; an empty mount prevents exec.

        Even a hostile image cannot provide the requested executable: the entire
        absolute command directory is shadowed by a fresh read-only emptyDir.
        CRI evidence, not CreateContainerError or messages, establishes success.
        """
        deadline = time.monotonic() + IMAGE_PREFETCH_SECONDS

        def cri(*args):
            remaining = deadline - time.monotonic()
            require(remaining > 0, "Image prefetch budget exhausted")
            return json.loads(run(["k3s", "crictl", *args], timeout=min(30, remaining)))

        with checked("preflight", "image-runtime"):
            pods = self.get("pods")["items"]
            nodes = set()
            for app in ("backend", "frontend", "db", "s3"):
                matching = [p for p in pods if p["metadata"].get("labels", {}).get("app") == app]
                require(len(matching) == 1, "Expected one runtime pod")
                pod = matching[0]
                require(not pod["metadata"].get("deletionTimestamp"), "Runtime pod terminating")
                require(pod["status"]["phase"] == "Running", "Runtime pod not running")
                nodes.add(pod["spec"]["nodeName"])
                for status in pod["status"]["containerStatuses"]:
                    require(status.get("ready"), "Runtime container not ready")
                    identifier = status["containerID"]
                    require(re.fullmatch(r"containerd://[0-9a-f]{64}", identifier) is not None,
                            "Unsupported runtime")
                    local = cri("inspect", identifier.split("://")[1])["status"]
                    require(local["id"] == identifier.split("://")[1], "Wrong local CRI")
                    require(local["labels"]["io.kubernetes.pod.uid"] == pod["metadata"]["uid"],
                            "Wrong local pod identity")
            require(len(nodes) == 1, "Only single-node deployment is supported")
            node = nodes.pop()
            for name in ("backend", "frontend", "db", "s3"):
                spec = source[name]["spec"]["template"]["spec"]
                require(not spec.get("nodeName") or spec["nodeName"] == node, "Unexpected node binding")
                # Preserve source snapshots; pin only candidate/temporary Pods.
                require(not spec.get("nodeSelector") and not spec.get("affinity"),
                        "Unsupported scheduling scope")
                require(len(spec["containers"]) == 1,
                        "Unsupported sidecar image scope")
                require(spec["containers"][0].get("imagePullPolicy", "IfNotPresent") in {"IfNotPresent", "Never"},
                        "Only cached image startup is supported")

        init_evidence = []
        for app in ("backend", "frontend", "db", "s3"):
            with checked("preflight", "init-images-" + app):
                spec = source[app]["spec"]["template"]["spec"]
                initializers = spec.get("initContainers", [])
                pod = next(p for p in pods if p["metadata"].get("labels", {}).get("app") == app)
                statuses = pod["status"].get("initContainerStatuses", [])
                names = [container["name"] for container in initializers]
                require(len(set(names)) == len(names), "Duplicate init container")
                require(len(statuses) == len(names) and
                        {status["name"] for status in statuses} == set(names),
                        "Incomplete init status scope")
                for index, container in enumerate(initializers):
                    # Native sidecar initializers are not completed one-shot init.
                    require(not container.get("restartPolicy"), "Unsupported init restart policy")
                    require(container.get("imagePullPolicy", "IfNotPresent") in {"IfNotPresent", "Never"},
                            "Unsupported init pull policy")
                    status = next(s for s in statuses if s["name"] == container["name"])
                    terminated = status.get("state", {}).get("terminated", {})
                    require(type(terminated.get("exitCode")) is int and terminated["exitCode"] == 0
                            and not status.get("state", {}).get("running")
                            and not status.get("state", {}).get("waiting"),
                            "Init container did not complete successfully")
                    reference = container["image"]
                    require(re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*(?:@sha256:[0-9a-f]{64})?", reference) is not None,
                            "Unsupported init reference")
                    immutable = status["imageID"].removeprefix("docker-pullable://")
                    require(re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}", immutable) is not None,
                            "Missing immutable init identity")
                    cached = cri("inspecti", reference)["status"]
                    require(immutable in cached.get("repoDigests", []) and
                            re.fullmatch(r"sha256:[0-9a-f]{64}", cached.get("id", "")) is not None,
                            "Init cache differs from completed runtime")
                    # Preserve existing init specs/commands/tags. Prove the tag
                    # still resolves to the completed immutable image before drain.
                    filename = "image-init-" + app + "-" + str(index) + ".json"
                    atomic_json(self.directory / filename, {
                        "reference": reference, "immutable_reference": immutable, "cri_id": cached["id"],
                    })
                    init_evidence.append(filename)
        atomic_json(self.directory / "init-images.json", {"files": init_evidence})

        # source() rejects non-CLI executor: the published runner is not executed
        # in this runtime and must not be pulled into an unrelated Docker daemon.
        targets = [(name, image.repository + "@" + image.digest,
                    source[name]["spec"]["template"]["spec"].get("imagePullSecrets", []))
                   for name, image in release.images.items() if name in {"backend", "frontend"}]
        with checked("preflight", "source-s3-cache"):
            # SeaweedFS can be a locally imported image with no repoDigests.
            # Bind its existing tag to the running config ID; do not pull it.
            s3_ref = source["s3"]["spec"]["template"]["spec"]["containers"][0]["image"]
            require(re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*(?:@sha256:[0-9a-f]{64})?", s3_ref) is not None,
                    "Unsupported S3 reference")
            s3_pod = next(p for p in pods if p["metadata"].get("labels", {}).get("app") == "s3")
            s3_id = s3_pod["status"]["containerStatuses"][0]["imageID"]
            s3_local = cri("inspecti", s3_ref)["status"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", s3_local["id"]) is not None,
                    "Invalid S3 config identity")
            if "@sha256:" in s3_id:
                require(s3_id in s3_local.get("repoDigests", []), "S3 cache digest mismatch")
                s3_ref = s3_id
                source["s3"]["spec"]["template"]["spec"]["containers"][0]["image"] = s3_id
            else:
                require(s3_id == s3_local["id"] and s3_local.get("repoTags"), "S3 cache identity mismatch")
            atomic_json(self.directory / "image-source-s3.json", {
                "reference": s3_ref, "cri_id": s3_local["id"], "local_only": "@sha256:" not in s3_ref,
            })
        for name in ("backend", "frontend", "db"):
            reference = db_image if name == "db" else self.image(name)
            targets.append(("source-" + name, reference,
                            source[name]["spec"]["template"]["spec"].get("imagePullSecrets", [])))
        for name in ("backend", "frontend", "db"):
            # Pin recovery to the observed runtime, never the original mutable tag.
            reference = next(ref for label, ref, _ in targets if label == "source-" + name)
            source[name]["spec"]["template"]["spec"]["containers"][0]["image"] = reference
        self.apply({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "coreteams-release-prefetch"},
            "spec": {"podSelector": {"matchLabels": {"coreteams-release": "prefetch"}},
                     "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": []},
        })
        for label, reference, secrets in targets:
            with checked("preflight", "image-" + label):
                require(re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}", reference) is not None,
                        "Immutable image reference required")
                try:
                    cached = cri("inspecti", reference)["status"]
                except DeploymentFailure as error:
                    if error.details.get("category") != "exit":
                        raise
                    require(not label.startswith("source-"), "Source image cache missing")
                else:
                    require(reference in cached["repoDigests"] and
                            re.fullmatch(r"sha256:[0-9a-f]{64}", cached.get("id", "")) is not None,
                            "Cached image identity mismatch")
                    atomic_json(self.directory / ("image-" + label + ".json"), {
                        "reference": reference, "cri_id": cached["id"],
                    })
                    continue
                name = "coreteams-release-prefetch-" + label
                self.apply({
                    "apiVersion": "v1", "kind": "Pod",
                    "metadata": {"name": name, "labels": {"coreteams-release": "prefetch"}},
                    "spec": {
                        "nodeName": node, "restartPolicy": "Never",
                        "automountServiceAccountToken": False, "enableServiceLinks": False,
                        "activeDeadlineSeconds": IMAGE_PREFETCH_SECONDS,
                        "imagePullSecrets": secrets,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": 1000},
                        "volumes": [{"name": "no-exec", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}],
                        "containers": [{
                            "name": "prefetch", "image": reference, "imagePullPolicy": "IfNotPresent",
                            "command": ["/coreteams-no-exec/never"], "args": [],
                            "workingDir": "/", "env": [],
                            "volumeMounts": [{"name": "no-exec", "mountPath": "/coreteams-no-exec", "readOnly": True}],
                            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                "capabilities": {"drop": ["ALL"]}},
                            "resources": {"requests": {"cpu": "1m", "memory": "8Mi"},
                                          "limits": {"cpu": "10m", "memory": "16Mi"}},
                        }],
                    },
                })
                while time.monotonic() < deadline:
                    pod = self.get("pod", name)
                    statuses = pod.get("status", {}).get("containerStatuses", [])
                    require(all(prefetch_never_started(c) for c in statuses),
                            "Prefetch command unexpectedly executed")
                    # No exception messages from CRI are ever exposed. A missing
                    # cache entry is transient while kubelet is still pulling.
                    try:
                        inspection = cri("inspecti", reference)["status"]
                    except DeploymentFailure as error:
                        if error.details.get("category") != "exit":
                            raise
                    else:
                        require(reference in inspection["repoDigests"], "CRI digest mismatch")
                        require(re.fullmatch(r"sha256:[0-9a-f]{64}", inspection.get("id", "")) is not None,
                                "Missing CRI config identity")
                        # CI image_id may be the Docker manifest ID. CRI id is
                        # the config digest, not comparable to that field.
                        atomic_json(self.directory / ("image-" + label + ".json"), {
                            "reference": reference, "cri_id": inspection["id"],
                        })
                        break
                    waiting = next((c.get("state", {}).get("waiting", {}).get("reason") for c in statuses), None)
                    if waiting in {"ErrImagePull", "ImagePullBackOff", "InvalidImageName"}:
                        raise DeploymentFailure({"category": "image-pull"})
                    time.sleep(2)
                else:
                    raise DeploymentFailure({"category": "timeout"})
        return node

    def job_diagnostic(self, name):
        """Allowlist only; never persist API message, command or environment."""
        pods = self.get("pods")["items"]
        result = []
        for pod in pods:
            labels = pod["metadata"].get("labels", {})
            if labels.get("job-name") != name:
                continue
            for status in pod.get("status", {}).get("containerStatuses", []):
                state = status.get("state", {})
                waiting = state.get("waiting", {}).get("reason")
                entry = {}
                if waiting in {"ErrImageNeverPull", "ErrImagePull", "ImagePullBackOff", "CreateContainerError", "ContainerCreating"}:
                    entry["waiting"] = waiting
                terminated = state.get("terminated", {})
                if type(terminated.get("exitCode")) is int:
                    entry["exit_code"] = terminated["exitCode"]
                if terminated.get("reason") in {"Completed", "Error", "OOMKilled", "DeadlineExceeded"}:
                    entry["reason"] = terminated["reason"]
                result.append(entry)
        return result

    def verify_cached_images(self):
        # Legacy attempts have six base images and no init inventory. New attempts
        # durably list every completed init so lost/missing evidence fails closed.
        expected = {"image-" + label + ".json" for label in (
            "backend", "frontend", "source-backend", "source-frontend", "source-db", "source-s3",
        )}
        inventory = self.directory / "init-images.json"
        if inventory.exists():
            initializers = json.loads(inventory.read_text())["files"]
            require(isinstance(initializers, list) and all(
                isinstance(name, str) and re.fullmatch(r"image-init-(backend|frontend|db|s3)-[0-9]+[.]json", name)
                for name in initializers), "Invalid init image inventory")
            require(len(set(initializers)) == len(initializers), "Duplicate init image evidence")
            expected.update(initializers)
        paths = {path.name: path for path in self.directory.glob("image-*.json")}
        require(set(paths) == expected, "Incomplete image cache evidence")
        for path in sorted(paths.values()):
            evidence = json.loads(path.read_text())
            inspection = json.loads(run(
                ["k3s", "crictl", "inspecti", evidence["reference"]], timeout=30,
            ))["status"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", inspection["id"]) is not None,
                    "Invalid CRI config identity")
            require(inspection["id"] == evidence["cri_id"], "Image cache changed")
            if not evidence.get("local_only"):
                immutable = evidence.get("immutable_reference", evidence["reference"])
                require(immutable in inspection["repoDigests"], "Image cache lost exact digest")

    def cleanup_prefetch(self):
        self.k("delete", "pods", "-l", "coreteams-release=prefetch",
               "--ignore-not-found=true", "--wait=true", "--timeout=60s", timeout=70)
        self.k("delete", "networkpolicy", "coreteams-release-prefetch",
               "--ignore-not-found=true", "--wait=false", timeout=60)
        # NetworkPolicy RBAC deliberately has no watch. --ignore-not-found
        # returns empty stdout only for NotFound; auth/API errors still fail closed.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if not self.k("get", "networkpolicy", "coreteams-release-prefetch",
                          "--ignore-not-found=true", "-o", "name", timeout=min(30, remaining)).strip():
                return
            time.sleep(1)
        raise DeploymentFailure({"stage": "preflight", "check": "prefetch-policy-cleanup", "category": "timeout"})

    def k(self, *args, data=None, timeout=60):
        return run([*self.kube, *args], data=data, timeout=timeout)

    def get(self, kind, name=None):
        return json.loads(self.k("get", kind, *([name] if name else []), "-o", "json"))

    def apply(self, resource):
        self.k("apply", "-f", "-", data=json.dumps(resource).encode())

    def patch(self, kind, name, patch):
        self.k("patch", kind, name, "--type=merge", "-p", json.dumps(patch))

    def gate(self, opened):
        self.patch(
            "service",
            "frontend",
            {
                "spec": {
                    "selector": {
                        "app": "frontend" if opened else "coreteams-release-closed"
                    }
                }
            },
        )
        # Observe the endpoint controller in both directions before proceeding.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            subsets = self.get("endpoints", "frontend").get("subsets", [])
            ready = any(subset.get("addresses") for subset in subsets)
            if ready == opened:
                return
            time.sleep(1)
        raise RuntimeError("Traffic gate endpoint timeout")

    def scale(self, name, replicas):
        self.k("scale", "deployment/" + name, "--replicas=" + str(replicas))
        deadline = time.monotonic() + self.config.get("readiness_seconds", 180)
        while time.monotonic() < deadline:
            pods = self.get("pods")["items"]
            matching = [
                p for p in pods if p["metadata"].get("labels", {}).get("app") == name
            ]
            deployment = self.get("deployment", name)
            observed = deployment.get("status", {})
            if (
                replicas == 0
                and not matching
                and observed.get("observedGeneration", 0)
                >= deployment["metadata"]["generation"]
                and observed.get("replicas", 0) == 0
            ):
                return
            ready = (
                observed.get("observedGeneration", 0)
                >= deployment["metadata"]["generation"]
                and observed.get("updatedReplicas") == replicas
                and observed.get("readyReplicas") == replicas
            )
            if (
                replicas
                and ready
                and len(matching) == replicas
                and all(
                    not p["metadata"].get("deletionTimestamp")
                    and any(
                        c["type"] == "Ready" and c["status"] == "True"
                        for c in p.get("status", {}).get("conditions", [])
                    )
                    for p in matching
                )
            ):
                return
            time.sleep(2)
        raise RuntimeError("Deployment readiness timeout: " + name)

    def stop(self):
        for name in ("frontend", "backend", "s3", "db"):
            self.scale(name, 0)

    def start_storage(self):
        for name in ("db", "s3"):
            self.scale(name, 1)

    def source(self):
        result = {}
        for name in ("backend", "frontend", "db", "s3"):
            d = self.get("deployment", name)
            require(
                d["spec"]["replicas"] == 1, "Expected healthy single-replica source"
            )
            result[name] = {"spec": d["spec"]}
        backend = result["backend"]["spec"]["template"]["spec"]["containers"][0]
        require(
            any(
                e.get("name") == "EXECUTOR" and e.get("value") == "cli"
                for e in backend["env"]
            ),
            "Only CLI writer drain is supported",
        )
        # Refuse unrelated writer pods before accepting backup scope.
        for pod in self.get("pods")["items"]:
            if pod["metadata"].get("labels", {}).get("app") not in {
                "backend",
                "frontend",
                "db",
                "s3",
            }:
                require(
                    pod["status"]["phase"] in {"Succeeded", "Failed"},
                    "Unexpected writer pod",
                )
        return result

    def assert_release(self, current):
        release = Release.parse(json.dumps(current))
        for name in ("backend", "frontend"):
            expected = (
                release.images[name].repository + "@" + release.images[name].digest
            )
            actual = self.get("deployment", name)["spec"]["template"]["spec"][
                "containers"
            ][0]["image"]
            require(actual == expected, "Installed images differ from recorded release")
            require(self.image(name) == expected, "Running images differ from recorded release")

    def image(self, name):
        pods = [
            p
            for p in self.get("pods")["items"]
            if p["metadata"].get("labels", {}).get("app") == name
        ]
        require(len(pods) == 1, "Expected one image identity")
        image = pods[0]["status"]["containerStatuses"][0]["imageID"].removeprefix(
            "docker-pullable://"
        )
        require("@sha256:" in image, "Missing immutable image identity")
        return image

    def source_start(self, source):
        for name in ("backend", "frontend", "db", "s3"):
            spec = copy.deepcopy(source[name]["spec"])
            spec["replicas"] = 0
            self.k(
                "patch",
                "deployment",
                name,
                "--type=json",
                "-p",
                json.dumps([{"op": "replace", "path": "/spec", "value": spec}]),
            )
        self.start_storage()
        self.scale("backend", 1)
        self.scale("frontend", 1)
        self.smoke(public=False)

    def candidate_start(self, release):
        for name in ("backend", "frontend"):
            current = self.get("deployment", name)["spec"]["template"]["spec"][
                "containers"
            ][0]
            current["image"] = (
                release.images[name].repository + "@" + release.images[name].digest
            )
            if name == "backend":
                current["env"] = [
                    e
                    for e in current.get("env", [])
                    if e["name"] != "DATABASE_MIGRATIONS"
                ]
                current["env"].append(
                    {"name": "DATABASE_MIGRATIONS", "value": "verify"}
                )
            self.patch(
                "deployment",
                name,
                {
                    "spec": {
                        "template": {
                            "metadata": {
                                "annotations": {
                                    "coreteams/release-sha": release.context.sha
                                }
                            },
                            "spec": {"containers": [current]},
                        }
                    }
                },
            )
            self.scale(name, 1)

    def pod_ip(self, app):
        pods = self.get("pods")["items"]
        selected = [
            p
            for p in pods
            if p["metadata"].get("labels", {}).get("app") == app
            and p.get("status", {}).get("phase") == "Running"
            and not p["metadata"].get("deletionTimestamp")
        ]
        require(len(selected) == 1, "Expected one running pod")
        return selected[0]["status"]["podIP"]

    def smoke(self, public=False):
        backend = (
            self.config["public_origin"]
            if public
            else "http://" + self.pod_ip("backend") + ":8000"
        )
        frontend = backend if public else "http://" + self.pod_ip("frontend")
        # Existing dedicated accounts; routine sign-in avoids expiring fixed smoke cookies.
        with checked("smoke", "identities"):
            identities = json.loads(Path(self.config["smoke_identities"]).read_text())
            for role in ("admin", "user"):
                identity = identities[role]
                require(isinstance(identity["email"], str) and isinstance(identity["password"], str)
                        and isinstance(identity["id"], (str, int)), "Invalid smoke identity")
        sessions = {}
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for role in ("admin", "user"):
            identity = identities[role]
            request = urllib.request.Request(
                backend + "/api/auth/login",
                data=json.dumps(
                    {"email": identity["email"], "password": identity["password"]}
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with checked("smoke", "login-" + role):
                with opener.open(request, timeout=15) as response:
                    require(response.status == 200, "Smoke account sign-in failed")
                    account = json.loads(response.read(65536))
                    require(
                        account["id"] == identity["id"] and account["role"] == role,
                        "Smoke account role/identity changed",
                    )
                    cookies = SimpleCookie()
                    for header in response.headers.get_all("Set-Cookie", []):
                        cookies.load(header)
                    sessions[role + "_session"] = cookies["coreteams_session"].value
        overview = "/api/admin/v1/overview?active_page=2147483647&attention_page=2147483647&page_size=1"
        checks = [
            (frontend, "/", 200, None),
            (frontend, "/product/", 200, None),
            (backend, "/api/auth/me", 401, None),
            (backend, overview, 401, None),
            (backend, overview, 403, sessions["user_session"]),
            (backend, overview, 200, sessions["admin_session"]),
            (
                backend,
                "/api/admin/v1/users?page=2147483647&page_size=1",
                200,
                sessions["admin_session"],
            ),
            (backend, "/api/scenarios", 200, sessions["user_session"]),
        ]
        for index, (origin, path, expected, cookie) in enumerate(checks):
            with checked("smoke", "http-" + str(index)):
                headers = {"Cookie": "coreteams_session=" + cookie} if cookie else {}
                request = urllib.request.Request(origin + path, headers=headers)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    response = opener.open(request, timeout=15)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    require(response.status == expected, "HTTP auth smoke failed")
                    body = response.read(1024 * 1024 + 1)
                    require(len(body) <= 1024 * 1024, "HTTP smoke response too large")
                    if expected == 200 and path.startswith("/api/"):
                        require(
                            isinstance(json.loads(body), (dict, list)), "Invalid API JSON"
                        )

    def db_exec(self, args, *, clone=False):
        target = "pod/coreteams-release-db" if clone else "deployment/db"
        return self.k("exec", target, "--", *args, timeout=180)

    def schema(self, *, clone=False):
        body = self.db_exec(
            [
                "pg_dump",
                "-U",
                "coreteams",
                "-d",
                "coreteams",
                "--schema-only",
                "--no-owner",
                "--no-privileges",
            ],
            clone=clone,
        )
        lines = [
            line
            for line in body.splitlines()
            if not line.startswith((b"\\restrict ", b"\\unrestrict ", b"--"))
        ]
        return hashlib.sha256(b"\n".join(lines)).hexdigest()

    def rehearsal(self, state, backup):
        # Same physical server build and PGDATA, isolated from production network.
        self.cleanup()
        template = copy.deepcopy(state["source"]["db"]["spec"]["template"]["spec"])
        if state.get("node"):
            template["nodeName"] = state["node"]
        template["automountServiceAccountToken"] = False
        template["restartPolicy"] = "Never"
        template["volumes"] = [
            {
                "name": "data",
                "hostPath": {
                    "path": str(backup / Path(self.config["volumes"]["db"]).name),
                    "type": "Directory",
                },
            }
        ]
        template["containers"][0]["image"] = state["db_image"]
        if state.get("node"):
            template["containers"][0]["imagePullPolicy"] = "Never"
        template["containers"][0]["readinessProbe"]["exec"]["command"] = [
            "pg_isready",
            "-h",
            "127.0.0.1",
            "-U",
            "coreteams",
            "-d",
            "coreteams",
        ]
        self.apply(
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"name": "coreteams-release-database"},
                "spec": {
                    "podSelector": {"matchLabels": {"coreteams-release": "database"}},
                    "policyTypes": ["Ingress", "Egress"],
                    "egress": [],
                    "ingress": [
                        {
                            "from": [
                                {
                                    "podSelector": {
                                        "matchLabels": {
                                            "coreteams-release": "rehearsal"
                                        }
                                    }
                                }
                            ],
                            "ports": [{"protocol": "TCP", "port": 5432}],
                        }
                    ],
                },
            }
        )
        self.apply(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "coreteams-release-db",
                    "labels": {"coreteams-release": "database"},
                },
                "spec": template,
            }
        )
        self.k(
            "wait",
            "--for=condition=Ready",
            "pod/coreteams-release-db",
            "--timeout=180s",
            timeout=190,
        )
        ip = self.get("pod", "coreteams-release-db")["status"]["podIP"]
        # DATABASE_URL stays secretKeyRef; replace only host inside the container.
        self.job("plan", state, clone_ip=ip)
        self.job("upgrade", state, clone_ip=ip)
        self.job("check-models", state, clone_ip=ip)
        return self.schema(clone=True)

    def job(self, mode, state, clone_ip=None):
        name = "coreteams-release-" + ("rehearsal-" if clone_ip else "live-") + mode
        selector = {"coreteams-release": "database"} if clone_ip else {"app": "db"}
        label = "rehearsal" if clone_ip else "live"
        if not clone_ip:
            # The standing DB policy permits only backend. Admit the migration
            # Job separately, preserving that policy and the job's egress filter.
            self.apply(
                {
                    "apiVersion": "networking.k8s.io/v1",
                    "kind": "NetworkPolicy",
                    "metadata": {"name": "coreteams-release-live-db-ingress"},
                    "spec": {
                        "podSelector": {"matchLabels": selector},
                        "policyTypes": ["Ingress"],
                        "ingress": [
                            {
                                "from": [
                                    {
                                        "podSelector": {
                                            "matchLabels": {"coreteams-release": "live"}
                                        }
                                    }
                                ],
                                "ports": [{"protocol": "TCP", "port": 5432}],
                            }
                        ],
                    },
                }
            )
        self.apply(
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"name": "coreteams-release-" + label},
                "spec": {
                    "podSelector": {"matchLabels": {"coreteams-release": label}},
                    "policyTypes": ["Ingress", "Egress"],
                    "ingress": [],
                    "egress": [
                        {
                            "to": [{"podSelector": {"matchLabels": selector}}],
                            "ports": [{"protocol": "TCP", "port": 5432}],
                        }
                    ],
                },
            }
        )
        # No retry of an existing Job whose COMMIT outcome might be unknown.
        listing = self.get("jobs")["items"]
        existing = next((j for j in listing if j["metadata"]["name"] == name), None)
        if existing:
            require(
                existing["metadata"]["annotations"]["coreteams/attempt"]
                == state["attempt"],
                "Job attempt mismatch",
            )
        else:
            release = Release.parse(json.dumps(state["release"]))
            env = [
                {
                    "name": "RELEASE_MANIFEST",
                    "value": json.dumps(state["release"], separators=(",", ":")),
                },
                {
                    "name": "DATABASE_URL",
                    "valueFrom": {
                        "secretKeyRef": {"name": "postgres", "key": "DATABASE_URL"}
                    },
                },
            ]
            # Use the selected pod in both modes. Job network rules require no
            # DNS access and do not depend on Service DNAT ordering.
            command = [
                "python",
                "-c",
                "import os,sys,signal;signal.signal(signal.SIGALRM,lambda *_:os._exit(124));"
                "signal.alarm(300);from sqlalchemy.engine import make_url;"
                'u=make_url(os.environ["DATABASE_URL"]);'
                'os.environ["DATABASE_URL"]=u.set(host=sys.argv[1],port=5432).render_as_string(hide_password=False);'
                'sys.argv=["backend.migrate",sys.argv[2]];'
                "from backend.migrate import main;main()",
                clone_ip or self.pod_ip("db"),
                mode,
            ]
            self.apply(
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {
                        "name": name,
                        "labels": {"coreteams-release": "job"},
                        "annotations": {"coreteams/attempt": state["attempt"]},
                    },
                    "spec": {
                        "backoffLimit": 0,
                        # Bounds scheduling/startup separately from the watchdog
                        # that starts when the container actually executes.
                        "activeDeadlineSeconds": JOB_START_SECONDS + JOB_EXECUTION_SECONDS,
                        "template": {
                            "metadata": {"labels": {"coreteams-release": label}},
                            "spec": {
                                **({"nodeName": state["node"]} if state.get("node") else {}),
                                "restartPolicy": "Never",
                                "automountServiceAccountToken": False,
                                "securityContext": {
                                    "runAsUser": 1000,
                                    "runAsNonRoot": True,
                                },
                                "imagePullSecrets": state["source"]["backend"]["spec"][
                                    "template"
                                ]["spec"].get("imagePullSecrets", []),
                                "containers": [
                                    {
                                        "name": "migration",
                                        "image": release.backend.repository
                                        + "@"
                                        + release.backend.digest,
                                        "command": command,
                                        "imagePullPolicy": "Never" if state.get("node") else "IfNotPresent",
                                        "env": env,
                                        "resources": {
                                            "requests": {
                                                "cpu": "100m",
                                                "memory": "256Mi",
                                            },
                                            "limits": {"cpu": "1", "memory": "768Mi"},
                                        },
                                        "securityContext": {
                                            "allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]},
                                        },
                                    }
                                ],
                            },
                        },
                    },
                }
            )
        deadline = time.monotonic() + JOB_START_SECONDS + JOB_EXECUTION_SECONDS + 30
        while time.monotonic() < deadline:
            job = self.get("job", name)
            conditions = job.get("status", {}).get("conditions", [])
            completed = any(
                c["type"] == "Complete" and c["status"] == "True" for c in conditions
            )
            failed = any(
                c["type"] == "Failed" and c["status"] == "True" for c in conditions
            )
            if completed or failed:
                # Persist safe status before logs: a container may never start,
                # and raw Kubernetes messages/logs can contain DB credentials.
                reasons = [c.get("reason") for c in conditions
                           if c.get("reason") in {"DeadlineExceeded", "BackoffLimitExceeded", "PodFailurePolicy"}]
                try:
                    containers = self.job_diagnostic(name)
                except Exception:
                    containers = []
                atomic_json(self.directory / (name + ".status.json"), {
                    "result": "complete" if completed else "failed", "mode": mode, "reasons": reasons,
                    "containers": containers,
                })
                # Preserve the existing private log contract for operator/isolated
                # acceptance evidence. Never include log contents in diagnostics.
                try:
                    log = self.k("logs", "job/" + name, "--all-containers=true")
                    log_path = self.directory / (name + ".log")
                    with log_path.open("wb") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(log)
                except Exception:
                    pass
                if failed:
                    raise DeploymentFailure({"stage": "migration", "check": mode, "category": "job-failed"})
                return
            time.sleep(2)
        try:
            containers = self.job_diagnostic(name)
        except Exception:
            containers = []
        atomic_json(self.directory / (name + ".status.json"), {
            "result": "timeout", "mode": mode, "containers": containers,
        })
        raise DeploymentFailure({"stage": "migration", "check": mode, "category": "timeout"})

    def cleanup(self):
        self.k(
            "delete",
            "jobs",
            "-l",
            "coreteams-release=job",
            "--ignore-not-found=true",
            "--wait=true",
            timeout=90,
        )
        # Job deletion acknowledgement precedes garbage collection of its Pods.
        # Wait explicitly before source() or restoring persistent data.
        self.k("delete", "pods", "-l", "coreteams-release in (rehearsal,live)",
               "--ignore-not-found=true", "--wait=true", "--timeout=60s", timeout=70)
        self.k(
            "delete",
            "pod",
            "coreteams-release-db",
            "--ignore-not-found=true",
            "--wait=true",
            timeout=90,
        )


class Controller:
    def __init__(self, config, root=STATE, host_class=Host):
        self.config, self.root, self.host_class = config, root, host_class
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "state.json"
        self.reload()

    def reload(self):
        self.state = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"phase": "idle", "current": self.config["initial_release"]}
        )

    def save(self, phase, **fields):
        self.state.update(fields)
        self.state.update(phase=phase, updated_at=time.time())
        atomic_json(self.path, self.state)
        print("release phase: " + phase, flush=True)

    def deploy(self, release, api):
        with (self.root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.reload()
            return self.locked(release, api)

    def locked(self, release, api):
        s = self.state
        # Finish/reconcile a pinned operation before admitting any newer target.
        if s["phase"] in ACTIVE:
            pinned = Release.parse(json.dumps(s["release"]))
            try:
                self.execute(pinned)
            except Exception:
                # A completed recovery has proven the old release healthy. Admit the
                # requested retry directly, without requiring a second button press.
                if self.state["phase"] != "failed":
                    raise
            s = self.state
        current = s["current"]
        host = self.host_class(self.config, self.root)
        if release.context.sha == current["sha"]:
            host.assert_release(current)
            host.smoke(public=True)
            print("release already installed and healthy", flush=True)
            return
        if ancestor(api, release.context.sha, current["sha"]):
            print("release superseded by installed descendant", flush=True)
            return
        require(
            ancestor(api, current["sha"], release.context.sha),
            "Refused unrelated release/downgrade",
        )
        attempt = str(time.time_ns())
        directory = self.root / attempt
        directory.mkdir(mode=0o700)
        host = self.host_class(self.config, directory)
        try:
            with checked("preflight", "cleanup"):
                host.cleanup_prefetch()
                host.cleanup()
            with checked("preflight", "installed-release"):
                host.assert_release(current)
            with checked("preflight", "source"):
                source = host.source()
                # Prefetch pins recovery images in source; compare live specs to
                # the untouched tags/configuration, not that recovery snapshot.
                raw_source = copy.deepcopy(source)
            with checked("preflight", "backup"):
                ColdBackup(self.config).preflight(self.root)
            with checked("preflight", "memory"):
                self.memory_preflight()
            with checked("preflight", "public-smoke"):
                host.smoke(public=True)
            with checked("preflight", "db-image"):
                db_image = host.image("db")
            with checked("preflight", "prefetch"):
                node = host.prefetch(release, source, db_image)
            # Pulling can consume both disk and RAM; repeat checks before drain.
            with checked("preflight", "post-pull-cleanup"):
                host.cleanup_prefetch()
            with checked("preflight", "post-pull-resources"):
                ColdBackup(self.config).preflight(self.root)
                self.memory_preflight()
            with checked("preflight", "post-pull-source"):
                host.assert_release(current)
                require(host.source() == raw_source, "Source changed during prefetch")
                host.verify_cached_images()
        except Exception as error:
            diagnostic = failure_details(error)
            atomic_json(directory / "preflight.json", {"result": "failed", "error": diagnostic})
            try:
                host.cleanup_prefetch()
            except Exception as cleanup_error:
                atomic_json(directory / "cleanup.json", failure_details(cleanup_error))
            raise
        finally:
            self.preflight_retention()
        source["db"]["spec"]["template"]["spec"]["containers"][0]["image"] = db_image
        self.save(
            "preparing",
            release=release.to_dict(),
            attempt=attempt,
            source=source,
            raw_source=raw_source,
            db_image=db_image,
            node=node,
            directory=str(directory),
            previous=current,
            error=None,
            error_detail=None,
            backup_verified=False,
            schema=None,
        )
        self.execute(release)

    @staticmethod
    def memory_preflight():
        available = int(next(
            line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith("MemAvailable:")
        ))
        require(available >= 1024 * 1024, "Insufficient free memory before drain")

    def execute(self, release):
        s = self.state
        directory = Path(s["directory"])
        host = self.host_class(self.config, directory)
        backup = ColdBackup(self.config)
        if s["phase"] == "preparing":
            # No traffic has closed yet. Recheck after recovery as well as fresh
            # admission; legacy pinned snapshots cannot prove the original spec.
            try:
                if s.get("node"):
                    with checked("preparing", "image-cache"):
                        host.verify_cached_images()
                with checked("preparing", "source"):
                    require("raw_source" in s, "Missing original source; repeat preflight")
                    host.assert_release(s["previous"])
                    require(host.source() == s["raw_source"], "Source changed before closing")
            except Exception as error:
                self.save("failed", current=s["previous"], error=type(error).__name__,
                          error_detail=failure_details(error))
                atomic_json(directory / "preflight.json", {
                    "result": "failed", "error": failure_details(error),
                })
                raise
        try:
            phase = s["phase"]
            if phase in {"restoring", "reopening_source"}:
                self.rollback(host, backup, directory)
                raise RuntimeError("Interrupted release restored; retry deployment")
            if phase in {"preparing", "closing", "snapshot"}:
                self.save("closing")
                host.gate(False)
                host.stop()
                self.save("snapshot")
                readback = backup.create(directory)
                self.save("backup_ready", backup_verified=True)
                phase = "backup_ready"
            if phase in {"backup_ready", "rehearsing"}:
                self.save("rehearsing")
                # Re-extract before any repetition; never migrate an uncertain clone twice.
                host.cleanup()
                readback = backup.decrypt(directory)
                schema = host.rehearsal(s, readback)
                self.save("rehearsed", schema=schema)
                phase = "rehearsed"
            if phase in {"rehearsed", "migrating"}:
                host.start_storage()
                self.save("migrating")
                host.job("upgrade", s)
                host.job("verify", s)
                require(
                    host.schema() == s["schema"],
                    "Live schema differs from successful rehearsal",
                )
                self.save("starting")
                phase = "starting"
            if phase == "starting":
                host.candidate_start(release)
                host.smoke(public=False)
                host.job("record", s)
                host.cleanup()
                # Durable boundary: after this point user writes may have occurred.
                self.save("opening")
                phase = "opening"
            if phase == "opening":
                host.smoke(public=False)
                host.gate(True)
                host.smoke(public=True)
                self.save("succeeded", current=release.to_dict(), error=None, error_detail=None)
                try:
                    self.prune_readback(directory)
                    self.retention()
                except OSError:
                    print(
                        "release succeeded; backup cleanup will be retried", flush=True
                    )
        except Exception as error:
            if s["phase"] == "opening":
                self.save("opening", error=type(error).__name__, error_detail=failure_details(error))
                # Never restore an old snapshot after traffic might have opened.
                raise
            if s["phase"] not in {
                "restoring",
                "reopening_source",
                "failed",
                "succeeded",
            }:
                self.save("restoring", error=type(error).__name__, error_detail=failure_details(error))
                self.rollback(host, backup, directory)
            raise

    def rollback(self, host, backup, directory):
        if self.state["phase"] != "reopening_source":
            host.gate(False)
            host.stop()
            host.cleanup()
            if self.state.get("backup_verified"):
                backup.restore(directory)
            host.source_start(self.state["source"])
            self.save("reopening_source")
        host.gate(True)
        host.smoke(public=True)
        self.save("failed", current=self.state["previous"])
        atomic_json(directory / "result.json", self.state)
        self.prune_readback(directory)

    @staticmethod
    def prune_readback(directory):
        if (directory / "readback").exists():
            shutil.rmtree(directory / "readback")

    def preflight_retention(self):
        """Best-effort evidence-only cleanup, independent of backup retention."""
        try:
            keep = max(1, int(self.config.get("preflight_retention", 5)))
            protected = Path(self.state["directory"]) if self.state.get("directory") else None
            attempts = []
            for directory in self.root.iterdir():
                if (not directory.name.isdecimal() or directory.is_symlink()
                        or not directory.is_dir() or directory == protected):
                    continue
                files = list(directory.iterdir())
                # Never recurse: backup archives (including partials), readback,
                # unknown files and symlinks make the entire attempt ineligible.
                if not files or any(
                    path.is_symlink() or not path.is_file() or not re.fullmatch(
                        r"(?:preflight|cleanup|init-images|image-(?:backend|frontend|source-(?:backend|frontend|db|s3)|init-(?:backend|frontend|db|s3)-[0-9]+))[.]json",
                        path.name,
                    ) for path in files
                ):
                    continue
                if not (directory / "preflight.json").is_file():
                    continue
                try:
                    evidence = json.loads((directory / "preflight.json").read_text())
                except ValueError:
                    continue
                if (not isinstance(evidence, dict) or evidence.get("result") != "failed"
                        or not isinstance(evidence.get("error"), dict)
                        or evidence["error"].get("stage") not in {"preflight", "preparing"}):
                    continue
                attempts.append((directory, files))
            attempts.sort(key=lambda attempt: int(attempt[0].name))
            for directory, files in attempts[:-keep]:
                for path in files:
                    path.unlink()
                directory.rmdir()  # A newly added unknown file is never removed.
        except (OSError, ValueError, TypeError):
            # Stop after the first filesystem/configuration failure. In particular
            # retention must not hide the original admission error or affect traffic.
            print("preflight evidence cleanup deferred", flush=True)

    def retention(self):
        attempts = sorted(
            (p for p in self.root.iterdir() if p.is_dir() and p.name.isdecimal()),
            key=lambda p: int(p.name),
        )
        attempts = [p for p in attempts if (p / "backup.json").is_file()]
        for directory in attempts[: -self.config.get("retention", 5)]:
            shutil.rmtree(directory)


def controller_active_state():
    with checked("submit", "show"):
        active_state = run(
            ["systemctl", "show", "coreteams-deploy.service", "-p", "ActiveState", "--value"]
        ).decode().strip()
        require(active_state in {
            "inactive", "failed", "activating", "active", "reloading",
            "deactivating", "maintenance", "refreshing",
        }, "Unexpected controller ActiveState")
        return active_state


def inactive_controller_loaded():
    # show also resolves installed, unloaded units: only list-units proves residency.
    with checked("submit", "list-units"):
        rows = run([
            "systemctl", "list-units", "--all", "--full", "--plain", "--no-legend",
            "--no-pager", "coreteams-deploy.service",
        ]).decode().splitlines()
        require(len(rows) <= 1, "Unexpected controller unit enumeration")
        if not rows:
            return False
        # Built-in columns: UNIT LOAD ACTIVE SUB DESCRIPTION (description may contain spaces).
        columns = rows[0].split(maxsplit=4)
        require(len(columns) == 5 and columns[:4] == [
            "coreteams-deploy.service", "loaded", "inactive", "dead",
        ], "Unexpected controller unit enumeration")
        return True


def submit(config):
    raw = sys.stdin.buffer.read(16385)
    require(len(raw) <= 16384, "Request too large")
    request = _json(raw.decode())
    require(
        isinstance(request, dict)
        and set(request) == {"schema", "release"}
        and request["schema"] == 2,
        "Invalid deploy envelope",
    )
    supplied = Release.parse(json.dumps(request["release"]))
    token = Path(config["github_token"]).read_text().strip()
    api = GitHubAPI(token)
    verified = verify_release(
        str(supplied.context.workflow_run_id),
        supplied.context.sha,
        api=api,
        allow_master_descendant=True,
    )
    require(
        verified == supplied, "Release differs from independently verified artifact"
    )
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        deadline = time.monotonic() + SUBMIT_SECONDS
        while True:
            active_state = controller_active_state()
            if active_state in {"inactive", "failed"}:
                break
            require(time.monotonic() < deadline, "Controller busy; retry from GitHub")
            time.sleep(3)
        reset_needed = active_state == "failed" or inactive_controller_loaded()
        atomic_json(STATE / "request.json", supplied.to_dict())
        # Loaded inactive units retain the start-limit counter and still need reset.
        if reset_needed:
            with checked("submit", "reset-failed"):
                try:
                    run(["systemctl", "reset-failed", "coreteams-deploy.service"])
                except DeploymentFailure as error:
                    # GC may unload an inactive unit after enumeration. Tolerate only
                    # an ordinary reset exit with fresh idle AND non-resident evidence.
                    if (active_state != "inactive" or error.details.get("category") != "exit"
                            or type(error.details.get("exit_code")) is not int
                            or error.details["exit_code"] <= 0
                            or controller_active_state() != "inactive"
                            or inactive_controller_loaded()):
                        raise
        # A systemd service survives SSH disconnects. Candidate code never runs on the host.
        with checked("submit", "start"), subprocess.Popen(
            ["systemctl", "start", "coreteams-deploy.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as waiter:
            last_phase = None
            while waiter.poll() is None:
                if time.monotonic() >= deadline:
                    waiter.kill()  # Only the waiter; systemd keeps the controller running.
                    raise RuntimeError(
                        "Controller still running; retry checks existing operation"
                    )
                path = STATE / "state.json"
                phase = (
                    json.loads(path.read_text())["phase"] if path.exists() else "queued"
                )
                if phase != last_phase:
                    print("release phase: " + phase, flush=True)
                    last_phase = phase
                time.sleep(3)
            require(
                waiter.returncode == 0,
                "Server release failed; inspect controller journal",
            )
        print("release installed or superseded successfully")


def main():
    os.umask(0o077)
    try:
        require(os.geteuid() == 0, "Installed controller requires root")
        config = json.loads(CONFIG.read_text())
        if sys.argv[1:] == ["--execute"]:
            release = Release.parse((STATE / "request.json").read_text())
            # Already authenticated and pinned by submit. No freshness recheck mid-operation.
            api = GitHubAPI(Path(config["github_token"]).read_text().strip())
            Controller(config).deploy(release, api)
        else:
            require(not sys.argv[1:], "No remote command arguments accepted")
            submit(config)
    except Exception as error:
        print("deployment failed: " + type(error).__name__, file=sys.stderr)
        print("deployment detail: " + json.dumps(failure_details(error), sort_keys=True), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
