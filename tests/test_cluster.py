"""Pod lifecycle logic of Cluster against a fake CoreV1Api.

Regression tests for two bugs seen on kilenflex: `restart` hung because the
Deployment replaces a deleted pod immediately, and `wait_ready` sat out its
whole timeout on a pod in CrashLoopBackOff.
"""

from types import SimpleNamespace as NS

import pytest

from mcctl import cluster as C


def pod(name, *, ready=False, restarts=0, waiting=None, exit_code=None, deleting=False):
    status = NS(
        name="server",
        restart_count=restarts,
        state=NS(waiting=NS(reason=waiting) if waiting else None),
        last_state=NS(terminated=NS(exit_code=exit_code) if exit_code is not None else None),
    )
    return NS(
        metadata=NS(name=name, deletion_timestamp="now" if deleting else None),
        status=NS(
            phase="Running",
            conditions=[NS(type="Ready", status="True" if ready else "False")],
            container_statuses=[status],
        ),
    )


class FakeCore:
    """Server pods behind a Deployment with replicas=1: deleting the pod makes
    the ReplicaSet create a new one at once, while the old one terminates for
    a few polls."""

    def __init__(self, pods, logs="log line"):
        self.pods = list(pods)
        self.logs = logs
        self.terminating = 0
        self.log_calls = []

    def list_namespaced_pod(self, namespace, label_selector):
        if self.terminating:
            self.terminating -= 1
            if not self.terminating:
                self.pods = [p for p in self.pods if not p.metadata.deletion_timestamp]
        return NS(items=list(self.pods))

    def delete_collection_namespaced_pod(self, namespace, label_selector):
        for p in self.pods:
            p.metadata.deletion_timestamp = "now"
        self.pods.append(pod("minecraft-new"))
        self.terminating = 3

    def read_namespaced_pod_log(self, name, namespace, **kwargs):
        self.log_calls.append(kwargs)
        return self.logs

    def connect_get_namespaced_pod_exec(self, *a, **k):  # save_all is best effort
        raise RuntimeError("no exec in tests")


def make_cluster(core):
    c = object.__new__(C.Cluster)  # skip kubeconfig loading / node check
    c.namespace, c.pvc, c.node = "games", "minecraft-data", "kilenflex"
    c.core = core
    return c


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(C.time, "sleep", lambda _: None)


def test_restart_returns_although_a_replacement_pod_exists():
    core = FakeCore([pod("minecraft-old", ready=True)])
    make_cluster(core).restart()
    assert [p.metadata.name for p in core.pods] == ["minecraft-new"]


def test_wait_pods_gone_by_name_times_out_on_stuck_pod(monkeypatch):
    core = FakeCore([pod("minecraft-old", deleting=True)])
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(C.time, "monotonic", lambda: next(clock))
    with pytest.raises(C.ClusterError, match="minecraft-old"):
        make_cluster(core).wait_pods_gone({"minecraft-old"}, timeout=300)


def test_wait_ready_succeeds_and_ignores_terminating_pods():
    core = FakeCore([pod("old", ready=True, deleting=True), pod("new", ready=True)])
    make_cluster(core).wait_ready(timeout=5)


def test_wait_ready_fails_fast_on_crashloop_with_previous_logs():
    core = FakeCore(
        [pod("new", restarts=4, waiting="CrashLoopBackOff", exit_code=1)],
        logs="[init] [ERROR] World file/directory ingenting is missing",
    )
    with pytest.raises(C.ClusterError) as err:
        make_cluster(core).wait_ready(timeout=900)
    assert "CrashLoopBackOff" in str(err.value)
    assert "ingenting is missing" in str(err.value)
    assert core.log_calls[0]["previous"] is True


def test_wait_ready_fails_on_first_restart_before_backoff():
    core = FakeCore([pod("new", restarts=1, exit_code=1)])
    with pytest.raises(C.ClusterError, match="restarted 1x, exit code 1"):
        make_cluster(core).wait_ready(timeout=900)


def test_wait_ready_keeps_waiting_while_starting(monkeypatch):
    core = FakeCore([pod("new")])
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(C.time, "monotonic", lambda: next(clock))
    with pytest.raises(C.ClusterError, match="did not become ready"):
        make_cluster(core).wait_ready(timeout=300)
