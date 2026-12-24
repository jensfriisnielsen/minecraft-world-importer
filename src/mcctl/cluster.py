"""Everything mcctl does against the Kubernetes API."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.stream import stream

from mcctl.settings import WORLD_KEY, WORLD_PREFIX

DEPLOYMENT = "minecraft"
DEFAULTS_CM = "minecraft-defaults"
ACTIVE_CM = "minecraft-active"
POD_SELECTOR = "app=minecraft"
WORLD_LABEL = "minecraft/world"
HELPER_IMAGE = os.environ.get("HELPER_IMAGE", "docker.io/library/busybox:1.37")


class ClusterError(Exception):
    """Something went wrong on the cluster; the message is shown to the user."""


def info(msg: str) -> None:
    print(f"==> {msg}", file=sys.stderr)


def _kubeconfig() -> str | None:
    """None means: let the client use $KUBECONFIG (possibly a list)."""
    if os.environ.get("KUBECONFIG"):
        return None
    # Without KUBECONFIG, kubectl silently uses ~/.kube/config, which on a
    # laptop often points at a completely different cluster.
    for candidate in (Path.home() / ".kube/kilenflex.yaml", Path.home() / ".kube/config"):
        if candidate.is_file():
            return str(candidate)
    raise ClusterError(
        "no kubeconfig found (checked $KUBECONFIG, ~/.kube/kilenflex.yaml, ~/.kube/config); "
        "create one with: just kubeconfig > ~/.kube/kilenflex.yaml"
    )


def _not_found(exc: ApiException) -> bool:
    return exc.status == 404


@dataclass
class Cluster:
    namespace: str = "games"
    pvc: str = "minecraft-data"
    node: str = "kilenflex"
    core: client.CoreV1Api = field(init=False)
    apps: client.AppsV1Api = field(init=False)
    batch: client.BatchV1Api = field(init=False)

    def __post_init__(self) -> None:
        path = _kubeconfig()
        try:
            config.load_kube_config(config_file=path)
        except config.ConfigException as exc:
            raise ClusterError(f"cannot load kubeconfig: {exc}") from exc
        self.core = client.CoreV1Api()
        self.apps = client.AppsV1Api()
        self.batch = client.BatchV1Api()
        # Refuse to touch any cluster that is not kilenflex.
        try:
            self.core.read_node(self.node)
        except ApiException as exc:
            where = path or os.environ.get("KUBECONFIG")
            raise ClusterError(
                f"refusing to continue: the cluster in {where} has no node "
                f"{self.node!r}, so it is not kilenflex "
                f"(API said: {exc.status} {exc.reason})"
            ) from exc

    # --- ConfigMaps -------------------------------------------------------

    def cm(self, name: str) -> dict[str, str] | None:
        try:
            obj = self.core.read_namespaced_config_map(name, self.namespace)
        except ApiException as exc:
            if _not_found(exc):
                return None
            raise
        return dict(obj.data or {})

    def write_cm(self, name: str, data: dict[str, str], world: str) -> None:
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self.namespace,
                labels={
                    "app": "minecraft",
                    "app.kubernetes.io/part-of": "minecraft",
                    "app.kubernetes.io/managed-by": "mcctl",
                    WORLD_LABEL: world,
                },
            ),
            data=dict(sorted(data.items())),
        )
        try:
            # A PUT without resourceVersion replaces the whole map, so removed
            # keys disappear too.
            self.core.replace_namespaced_config_map(name, self.namespace, body)
        except ApiException as exc:
            if not _not_found(exc):
                raise
            self.core.create_namespaced_config_map(self.namespace, body)

    def delete_cm(self, name: str) -> None:
        try:
            self.core.delete_namespaced_config_map(name, self.namespace)
        except ApiException as exc:
            if not _not_found(exc):
                raise

    def defaults(self) -> dict[str, str]:
        return self.cm(DEFAULTS_CM) or {}

    def world_names(self) -> list[str]:
        items = self.core.list_namespaced_config_map(
            self.namespace, label_selector=WORLD_LABEL
        ).items
        return sorted(
            i.metadata.name.removeprefix(WORLD_PREFIX)
            for i in items
            if i.metadata.name.startswith(WORLD_PREFIX)
        )

    def active_world(self) -> str | None:
        """Mirrors what the Deployment resolves: minecraft-active over the
        defaults. Falls back to the pre-MC_WORLD key so a cluster that still
        carries old ConfigMaps (or old manifests) is read correctly."""
        active, defaults = self.cm(ACTIVE_CM) or {}, self.defaults()
        return (
            active.get(WORLD_KEY)
            or defaults.get(WORLD_KEY)
            or active.get("WORLD")
            or defaults.get("WORLD")
        )

    # --- Deployment / pods ------------------------------------------------

    def deployment(self) -> client.V1Deployment | None:
        try:
            return self.apps.read_namespaced_deployment(DEPLOYMENT, self.namespace)
        except ApiException as exc:
            if _not_found(exc):
                return None
            raise

    def server_container(self) -> client.V1Container | None:
        dep = self.deployment()
        if dep is None:
            return None
        return next(
            (c for c in dep.spec.template.spec.containers if c.name == "server"), None
        )

    def replicas(self) -> int:
        dep = self.deployment()
        return (dep.spec.replicas or 0) if dep else 0

    def scale(self, replicas: int) -> None:
        self.apps.patch_namespaced_deployment_scale(
            DEPLOYMENT, self.namespace, {"spec": {"replicas": replicas}}
        )

    def pods(self) -> list[client.V1Pod]:
        return self.core.list_namespaced_pod(
            self.namespace, label_selector=POD_SELECTOR
        ).items

    def save_all(self) -> None:
        """Best effort: flush the world before the pod goes away."""
        for pod in self.pods():
            if pod.status.phase != "Running":
                continue
            try:
                stream(
                    self.core.connect_get_namespaced_pod_exec,
                    pod.metadata.name,
                    self.namespace,
                    container="server",
                    command=["rcon-cli", "save-all", "flush"],
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                )
            except Exception:  # noqa: BLE001 - itzg also saves on SIGTERM
                pass

    def wait_pods_gone(self, names: set[str] | None = None, timeout: int = 300) -> None:
        """Wait until the given pods (default: all server pods) no longer exist.

        Pass names when the Deployment is still scaled up: it replaces a
        deleted pod immediately, so "no server pods at all" never happens.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = {p.metadata.name for p in self.pods()}
            if names is not None:
                remaining &= names
            if not remaining:
                return
            if time.monotonic() > deadline:
                raise ClusterError(
                    f"timed out waiting for {', '.join(sorted(remaining))} to stop"
                )
            time.sleep(2)

    def wait_ready(self, timeout: int = 900, poll: float = 3) -> None:
        """Wait for a server pod to become Ready; fail fast if it crashes."""
        info("waiting for the server (a cold world load takes a minute or two)")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for pod in self.pods():
                if pod.metadata.deletion_timestamp:
                    continue
                conditions = pod.status.conditions or []
                if any(c.type == "Ready" and c.status == "True" for c in conditions):
                    info("server is up")
                    return
                problem = _startup_failure(pod)
                if problem:
                    raise ClusterError(
                        f"the server is not starting ({problem}). Last log lines of "
                        f"{pod.metadata.name}:\n{self.pod_logs(pod)}"
                    )
            time.sleep(poll)
        raise ClusterError(
            "server did not become ready; inspect with: just logs\n" + self.server_logs()
        )

    def pod_logs(self, pod: client.V1Pod, tail: int = 40) -> str:
        """Logs of the server container; of the crashed run if it restarted."""
        status = _server_status(pod)
        attempts = [True, False] if status and status.restart_count else [False]
        for previous in attempts:
            try:
                return self.core.read_namespaced_pod_log(
                    pod.metadata.name,
                    self.namespace,
                    container="server",
                    tail_lines=tail,
                    previous=previous,
                )
            except ApiException:
                continue
        return "(no logs available)"

    def server_logs(self, tail: int = 40) -> str:
        for pod in self.pods():
            return self.pod_logs(pod, tail)
        return ""

    def server_image(self) -> str:
        container = self.server_container()
        return container.image if container else ""

    def set_image(self, image: str) -> None:
        """Patch the server container's image. A template change makes the
        Deployment (Recreate) replace its pod by itself."""
        self.apps.patch_namespaced_deployment(
            DEPLOYMENT,
            self.namespace,
            {"spec": {"template": {"spec": {"containers": [{"name": "server", "image": image}]}}}},
        )

    def restart(self, image: str | None = None) -> None:
        """Replace the server pod so it re-reads the ConfigMaps (env is only
        read at pod start); with image, by rolling out that image instead."""
        self.save_all()
        old = {p.metadata.name for p in self.pods()}
        if image:
            self.set_image(image)
        else:
            self.core.delete_collection_namespaced_pod(
                self.namespace, label_selector=POD_SELECTOR
            )
        self.wait_pods_gone(old)

    def stop(self) -> None:
        if self.replicas():
            info("stopping the server")
            self.save_all()
            self.scale(0)
        self.wait_pods_gone()

    # --- one-off jobs on the PVC -----------------------------------------

    def run_pvc_job(
        self,
        name: str,
        script: str,
        env: dict[str, str],
        timeout: int = 600,
        image: str = HELPER_IMAGE,
    ) -> str:
        """Run `sh -c script` in `image` (busybox) with the PVC root at /pvc."""
        self._delete_job(name)
        job = client.V1Job(
            metadata=client.V1ObjectMeta(name=name, namespace=self.namespace),
            spec=client.V1JobSpec(
                backoff_limit=0,
                ttl_seconds_after_finished=3600,
                template=client.V1PodTemplateSpec(
                    spec=client.V1PodSpec(
                        restart_policy="Never",
                        containers=[
                            client.V1Container(
                                name="helper",
                                image=image,
                                command=["sh", "-c", script],
                                env=[client.V1EnvVar(name=k, value=v) for k, v in env.items()],
                                volume_mounts=[
                                    client.V1VolumeMount(name="data", mount_path="/pvc")
                                ],
                            )
                        ],
                        volumes=[
                            client.V1Volume(
                                name="data",
                                persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                                    claim_name=self.pvc
                                ),
                            )
                        ],
                    )
                ),
            ),
        )
        self.batch.create_namespaced_job(self.namespace, job)

        deadline = time.monotonic() + timeout
        while True:
            status = self.batch.read_namespaced_job_status(name, self.namespace).status
            if status.succeeded:
                break
            if status.failed or time.monotonic() > deadline:
                logs = self._job_logs(name)
                raise ClusterError(f"job/{name} failed:\n{logs}")
            time.sleep(2)
        logs = self._job_logs(name)
        self._delete_job(name)
        return logs

    def _job_logs(self, name: str) -> str:
        pods = self.core.list_namespaced_pod(
            self.namespace, label_selector=f"job-name={name}"
        ).items
        out = []
        for pod in pods:
            try:
                out.append(self.core.read_namespaced_pod_log(pod.metadata.name, self.namespace))
            except ApiException:
                pass
        return "".join(out)

    def _delete_job(self, name: str) -> None:
        try:
            self.batch.delete_namespaced_job(
                name, self.namespace, propagation_policy="Foreground"
            )
        except ApiException as exc:
            if not _not_found(exc):
                raise
            return
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                self.batch.read_namespaced_job(name, self.namespace)
            except ApiException as exc:
                if _not_found(exc):
                    return
                raise
            time.sleep(1)


# Waiting reasons that will not resolve by themselves.
_FATAL_WAITING = frozenset(
    {
        "CrashLoopBackOff",
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
        "RunContainerError",
    }
)


def _server_status(pod: client.V1Pod) -> client.V1ContainerStatus | None:
    return next(
        (s for s in (pod.status.container_statuses or []) if s.name == "server"), None
    )


def _startup_failure(pod: client.V1Pod) -> str | None:
    """Why a starting server pod will not come up, or None if it may still."""
    status = _server_status(pod)
    if status is None:
        return None
    waiting = status.state.waiting if status.state else None
    if waiting and waiting.reason in _FATAL_WAITING:
        return waiting.reason
    # A fresh pod that already restarted has crashed during startup: itzg
    # exits on configuration errors, and they repeat on every attempt.
    if status.restart_count:
        terminated = status.last_state.terminated if status.last_state else None
        code = f", exit code {terminated.exit_code}" if terminated else ""
        return f"container restarted {status.restart_count}x{code}"
    return None
