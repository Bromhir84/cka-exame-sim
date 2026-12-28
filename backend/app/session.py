from __future__ import annotations

import asyncio
import shutil
import socket
import textwrap
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

from .cluster_images import (
    CALICO_MANIFEST,
    GATEWAY_CLASS_NAME,
    GATEWAY_CRD_MANIFEST,
    load_cached_images,
)
from .config import EXAM_DURATION_MINUTES, KIND_IMAGE, SESSIONS_DIR
from .grader import assemble_score, grade_task, run_setup
from .tasks_loader import Task, select_exam_tasks


class SessionStatus(str, Enum):
    PROVISIONING = "provisioning"
    SWITCHING = "switching"  # pausing / creating / reconnecting question clusters
    READY = "ready"
    GRADING = "grading"
    DONE = "done"
    ERROR = "error"


PROVISION_STEPS = 7
RECONNECT_STEPS = 2


@dataclass
class TaskClusterState:
    """Per-question kind cluster kept alive for the exam so work survives switches."""

    cluster_name: str
    kubeconfig: Path
    home: Path


@dataclass
class ExamSession:
    id: str
    status: SessionStatus
    cluster_name: str
    workdir: Path
    kubeconfig: Path
    created_at: datetime
    ends_at: datetime | None = None
    # Set while the clock is held (question switch and/or locked screen).
    # The deadline moves forward by this wait when every hold is released.
    timer_paused_at: datetime | None = None
    timer_pause_reasons: set[str] = field(default_factory=set)
    error: str | None = None
    score: dict | None = None
    tasks: list[Task] = field(default_factory=list)
    domain: str | None = None  # None = full multi-domain exam
    progress_step: int = 0
    progress_total: int = PROVISION_STEPS
    progress_label: str = "Queued…"
    active_task_id: str | None = None
    # Living clusters keyed by task id (work is preserved across Previous/Next)
    task_clusters: dict[str, TaskClusterState] = field(default_factory=dict)
    # Graded results keyed by task id (filled at End Exam)
    task_results: dict[str, dict] = field(default_factory=dict)
    switch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Background warm-up of the next question's cluster while the candidate works
    prefetch_task_id: str | None = None
    prefetch_label: str = ""
    prefetch_job: asyncio.Task | None = field(default=None, repr=False, compare=False)


_sessions: dict[str, ExamSession] = {}
_lock = asyncio.Lock()


# A locked screen can last a while; ignore absurd client-reported gaps.
_MAX_SCREEN_LOCK_CREDIT = 12 * 60 * 60


def hold_exam_timer(session: ExamSession, reason: str) -> None:
    """Freeze the deadline. Several reasons can hold it at once.

    A reason can already be recorded while the stamp is missing (the hold
    started before ``ends_at`` existed). Fill the stamp in that case so the
    clock cannot keep counting.
    """
    if session.ends_at is not None and session.timer_paused_at is None:
        session.timer_paused_at = datetime.now(timezone.utc)
    session.timer_pause_reasons.add(reason)


def release_exam_timer(session: ExamSession, reason: str) -> None:
    """Give back the held time once every reason has cleared."""
    session.timer_pause_reasons.discard(reason)
    if session.timer_pause_reasons:
        return
    paused_at = session.timer_paused_at
    session.timer_paused_at = None
    if paused_at is None or session.ends_at is None:
        return
    waited = datetime.now(timezone.utc) - paused_at
    if waited.total_seconds() > 0:
        session.ends_at += waited


def _pause_exam_timer(session: ExamSession) -> None:
    """Freeze the deadline while the switching-question screen is up."""
    hold_exam_timer(session, "switching")


def _resume_exam_timer(session: ExamSession) -> None:
    """Give back the time spent waiting for a cluster.

    The switching screen is still up while status is SWITCHING, so the clock
    stays frozen until the caller moves off that screen.
    """
    if session.status == SessionStatus.SWITCHING:
        return
    release_exam_timer(session, "switching")


def set_screen_lock_hold(
    session: ExamSession, hold: bool, extend_seconds: float = 0
) -> None:
    """Pause the clock while the computer is locked, then give that time back.

    ``extend_seconds`` covers a lock whose pause request never reached the
    server (the machine was already asleep). It is not applied when the hold
    was recorded, so the same wait is not added twice.
    """
    if session.status in (
        SessionStatus.DONE,
        SessionStatus.GRADING,
        SessionStatus.ERROR,
    ):
        return
    if session.ends_at is None:
        return
    if hold:
        hold_exam_timer(session, "hidden")
        return
    was_held = "hidden" in session.timer_pause_reasons
    release_exam_timer(session, "hidden")
    if was_held:
        return
    credit = max(0.0, min(float(extend_seconds), _MAX_SCREEN_LOCK_CREDIT))
    if credit > 0 and session.ends_at is not None:
        session.ends_at += timedelta(seconds=credit)


def _task_index(session: ExamSession, task_id: str) -> int:
    for i, t in enumerate(session.tasks):
        if t.id == task_id:
            return i
    raise KeyError(task_id)


def _cluster_name_for(session: ExamSession, task_id: str) -> str:
    return f"cka-{session.id}-{_task_index(session, task_id):02d}"


def home_for(workdir: Path, task_id: str) -> Path:
    """Candidate home directory for one question cluster."""
    return workdir / "home" / task_id


def kubeconfig_for(workdir: Path, task_id: str) -> Path:
    return home_for(workdir, task_id) / ".kube" / "config"


def prepare_candidate_home(workdir: Path, task_id: str) -> Path:
    """Create the question home without removing files already stored there."""
    home = home_for(workdir, task_id)
    (home / ".kube").mkdir(parents=True, exist_ok=True)
    return home


def candidate_home(session: ExamSession) -> Path:
    """Home directory of the cluster the terminal is attached to."""
    task_id = session.active_task_id
    if not task_id:
        return session.workdir
    state = session.task_clusters.get(task_id)
    if state is not None:
        return state.home
    return home_for(session.workdir, task_id)


def _kubeconfig_for(session: ExamSession, task_id: str) -> Path:
    return kubeconfig_for(session.workdir, task_id)


def _bind_active_cluster(session: ExamSession, task_id: str) -> TaskClusterState:
    state = session.task_clusters[task_id]
    session.active_task_id = task_id
    session.cluster_name = state.cluster_name
    session.kubeconfig = state.kubeconfig
    return state


def _get_task(session: ExamSession, task_id: str) -> Task:
    for t in session.tasks:
        if t.id == task_id:
            return t
    raise KeyError(task_id)


def _set_progress(session: ExamSession, step: int, label: str) -> None:
    """step is 1..PROVISION_STEPS while working; percent reflects completed prior steps."""
    session.progress_step = step
    session.progress_total = PROVISION_STEPS
    session.progress_label = label


def get_session(session_id: str) -> ExamSession | None:
    return _sessions.get(session_id)


def list_sessions() -> list[ExamSession]:
    return list(_sessions.values())


async def _run(cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return 1, f"command timed out: {' '.join(cmd)}"
    return proc.returncode or 0, (out or b"").decode("utf-8", errors="replace")


async def _run_stdin(cmd: list[str], stdin: str, timeout: int = 600) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(stdin.encode("utf-8")), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return 1, f"command timed out: {' '.join(cmd)}"
    return proc.returncode or 0, (out or b"").decode("utf-8", errors="replace")


def _kind_config(path: Path, cluster: str = "default") -> None:
    # No hostPort mappings: fixed host ports collide with other local services.
    # Questions are graded with kubectl from the exam terminal.
    nodes = (
        "  - role: control-plane\n"
        if cluster == "single-control-plane"
        else "  - role: control-plane\n  - role: worker\n"
    )
    path.write_text(
        "kind: Cluster\n"
        "apiVersion: kind.x-k8s.io/v1alpha4\n"
        "nodes:\n"
        f"{nodes}"
        "networking:\n"
        "  disableDefaultCNI: true\n"
        '  podSubnet: "192.168.0.0/16"\n',
        encoding="utf-8",
    )


async def _connect_to_kind_network() -> None:
    """Allow this backend container to reach the kind control-plane over the kind bridge."""
    container = socket.gethostname()
    code, out = await _run(
        ["docker", "network", "connect", "kind", container], timeout=30
    )
    if code != 0 and "already exists" not in out.lower() and "already connected" not in out.lower():
        # Non-fatal if network missing yet — kind create should have made it
        if "not found" in out.lower():
            return
        raise RuntimeError(f"failed to join kind network:\n{out}")


async def _export_internal_kubeconfig(cluster_name: str, kubeconfig: Path) -> None:
    code, out = await _run(
        [
            "kind",
            "export",
            "kubeconfig",
            "--name",
            cluster_name,
            "--internal",
            "--kubeconfig",
            str(kubeconfig),
        ],
        timeout=60,
    )
    if code != 0:
        raise RuntimeError(f"kind export kubeconfig --internal failed:\n{out}")


async def _wait_api(kubeconfig: Path, timeout: int = 120) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    last = ""
    while asyncio.get_event_loop().time() < deadline:
        code, out = await _run(
            ["kubectl", "--kubeconfig", str(kubeconfig), "get", "--raw", "/healthz"],
            timeout=20,
        )
        last = out
        if code == 0:
            return
        await asyncio.sleep(2)
    raise RuntimeError(f"kubernetes API did not become ready:\n{last}")


async def _wait_nodes_ready(kubeconfig: Path, timeout: int = 180) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        code, out = await _run(
            [
                "kubectl",
                "--kubeconfig",
                str(kubeconfig),
                "get",
                "nodes",
                "--no-headers",
            ],
            timeout=30,
        )
        if code == 0 and out.strip():
            lines = [ln for ln in out.strip().splitlines() if ln.strip()]
            if lines and all(" Ready" in ln or ln.split()[1] == "Ready" for ln in lines):
                return
        await asyncio.sleep(3)
    raise RuntimeError("nodes did not become Ready in time")


async def _install_calico(kubeconfig: Path) -> None:
    code, out = await _run(
        [
            "kubectl",
            "--kubeconfig",
            str(kubeconfig),
            "apply",
            "--validate=false",
            "-f",
            CALICO_MANIFEST,
        ],
        timeout=180,
    )
    if code != 0:
        raise RuntimeError(f"failed to install Calico:\n{out}")
    # wait for calico pods
    deadline = asyncio.get_event_loop().time() + 240
    while asyncio.get_event_loop().time() < deadline:
        code, out = await _run(
            [
                "kubectl",
                "--kubeconfig",
                str(kubeconfig),
                "-n",
                "kube-system",
                "wait",
                "--for=condition=Ready",
                "pod",
                "-l",
                "k8s-app=calico-node",
                "--timeout=30s",
            ],
            timeout=60,
        )
        if code == 0:
            return
        await asyncio.sleep(5)
    raise RuntimeError("Calico did not become ready")


async def _install_gateway_api(kubeconfig: Path) -> None:
    """Install Gateway API CRDs and the exam GatewayClass.

    There is no data-plane controller. Tasks are graded on Gateway and
    HTTPRoute configuration, which kubectl can create once the CRDs exist.
    """
    code, out = await _run(
        [
            "kubectl",
            "--kubeconfig",
            str(kubeconfig),
            "apply",
            "--server-side",
            "--force-conflicts",
            "-f",
            GATEWAY_CRD_MANIFEST,
        ],
        timeout=180,
    )
    if code != 0:
        raise RuntimeError(f"failed to install Gateway API CRDs:\n{out}")
    for name in (
        "gatewayclasses.gateway.networking.k8s.io",
        "gateways.gateway.networking.k8s.io",
        "httproutes.gateway.networking.k8s.io",
    ):
        code, out = await _run(
            [
                "kubectl",
                "--kubeconfig",
                str(kubeconfig),
                "wait",
                "--for=condition=Established",
                f"crd/{name}",
                "--timeout=120s",
            ],
            timeout=150,
        )
        if code != 0:
            raise RuntimeError(f"Gateway API CRD {name} was not established:\n{out}")
    manifest = textwrap.dedent(
        f"""\
        apiVersion: gateway.networking.k8s.io/v1
        kind: GatewayClass
        metadata:
          name: {GATEWAY_CLASS_NAME}
        spec:
          controllerName: exam.cka.local/gateway
          description: GatewayClass preinstalled for exam questions
        """
    )
    code, out = await _run_stdin(
        [
            "kubectl",
            "--kubeconfig",
            str(kubeconfig),
            "apply",
            "-f",
            "-",
        ],
        manifest,
        timeout=60,
    )
    if code != 0:
        raise RuntimeError(f"failed to install GatewayClass {GATEWAY_CLASS_NAME}:\n{out}")


async def _cluster_container_ids(cluster_name: str) -> list[str]:
    if not cluster_name:
        return []
    code, out = await _run(
        [
            "docker",
            "ps",
            "-q",
            "--filter",
            f"label=io.x-k8s.kind.cluster={cluster_name}",
        ],
        timeout=30,
    )
    if code != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


async def _set_cluster_paused(cluster_name: str, paused: bool) -> None:
    """Freeze inactive question clusters to cut CPU while keeping RAM state."""
    ids = await _cluster_container_ids(cluster_name)
    if not ids:
        return
    action = "pause" if paused else "unpause"
    await _run(["docker", action, *ids], timeout=60)


async def _destroy_cluster(cluster_name: str) -> None:
    if not cluster_name:
        return
    # Unpause first so kind delete can talk to the containers cleanly
    await _set_cluster_paused(cluster_name, False)
    await _run(["kind", "delete", "cluster", "--name", cluster_name], timeout=120)


async def _destroy_all_clusters(session: ExamSession) -> None:
    names = {state.cluster_name for state in session.task_clusters.values()}
    if session.cluster_name:
        names.add(session.cluster_name)
    for name in sorted(names):
        await _destroy_cluster(name)
    session.task_clusters.clear()


async def _warm_task_cluster(
    session: ExamSession,
    task: Task,
    *,
    on_progress,
) -> TaskClusterState:
    """Create kind cluster + networking + task setup. Does not bind active."""
    if task.id in session.task_clusters:
        return session.task_clusters[task.id]

    cluster_name = _cluster_name_for(session, task.id)
    home = prepare_candidate_home(session.workdir, task.id)
    kubeconfig = _kubeconfig_for(session, task.id)
    kind_cfg = session.workdir / "kind.yaml"
    _kind_config(kind_cfg, task.cluster)

    try:
        await _destroy_cluster(cluster_name)

        on_progress(1, f"Creating cluster for “{task.title}”…")
        code, out = await _run(
            [
                "kind",
                "create",
                "cluster",
                "--name",
                cluster_name,
                "--image",
                KIND_IMAGE,
                "--config",
                str(kind_cfg),
                "--kubeconfig",
                str(kubeconfig),
            ],
            timeout=300,
        )
        if code != 0:
            raise RuntimeError(f"kind create failed:\n{out}")

        on_progress(2, "Loading cached images…")
        await load_cached_images(cluster_name)

        on_progress(3, "Connecting to cluster API…")
        await _connect_to_kind_network()
        await _export_internal_kubeconfig(cluster_name, kubeconfig)
        await _wait_api(kubeconfig, timeout=180)

        on_progress(4, "Installing Calico networking…")
        await _install_calico(kubeconfig)

        on_progress(5, "Waiting for nodes to become Ready…")
        await _wait_nodes_ready(kubeconfig, timeout=300)

        on_progress(6, "Installing Gateway API…")
        await _install_gateway_api(kubeconfig)

        on_progress(7, f"Preparing question “{task.title}”…")
        await run_setup(task, kubeconfig, cluster_name, home=home)

        state = TaskClusterState(
            cluster_name=cluster_name, kubeconfig=kubeconfig, home=home
        )
        session.task_clusters[task.id] = state
        return state
    except asyncio.CancelledError:
        session.task_clusters.pop(task.id, None)
        await _destroy_cluster(cluster_name)
        raise
    except Exception:
        session.task_clusters.pop(task.id, None)
        await _destroy_cluster(cluster_name)
        raise


async def _provision_task_cluster(session: ExamSession, task: Task) -> None:
    """Create (or reuse) a cluster and make it the active terminal target."""
    await _await_prefetch_if_needed(session, task.id)
    if task.id in session.task_clusters:
        await _reconnect_task_cluster(session, task)
        return

    session.cluster_name = _cluster_name_for(session, task.id)
    session.kubeconfig = _kubeconfig_for(session, task.id)
    session.active_task_id = task.id

    await _warm_task_cluster(
        session,
        task,
        on_progress=lambda step, label: _set_progress(session, step, label),
    )
    _bind_active_cluster(session, task.id)
    _set_progress(session, PROVISION_STEPS, "Ready")


async def _reconnect_task_cluster(session: ExamSession, task: Task) -> None:
    """Resume a previously opened question cluster without wiping student work."""
    state = _bind_active_cluster(session, task.id)
    session.progress_total = RECONNECT_STEPS
    session.progress_step = 1
    session.progress_label = f"Resuming cluster for “{task.title}”…"

    await _set_cluster_paused(state.cluster_name, False)
    await _connect_to_kind_network()

    session.progress_step = 2
    session.progress_label = "Waiting for cluster API…"
    if task.allow_api_down:
        try:
            await _wait_api(state.kubeconfig, timeout=20)
        except RuntimeError:
            # The candidate may still be repairing the control plane.
            pass
    else:
        await _wait_api(state.kubeconfig, timeout=120)
    session.progress_label = "Ready"


def _next_prefetch_task_id(session: ExamSession) -> str | None:
    """Next unfinished question after the active one that still needs a cluster.

    Does not wrap to the start of the exam. The last question should not warm
    question 1 while the candidate is finishing.
    """
    if not session.active_task_id:
        return None
    try:
        start = _task_index(session, session.active_task_id) + 1
    except KeyError:
        return None
    for task in session.tasks[start:]:
        if task.id in session.task_results:
            continue
        if task.id in session.task_clusters:
            continue
        return task.id
    return None


async def _cancel_prefetch(session: ExamSession) -> None:
    job = session.prefetch_job
    session.prefetch_job = None
    target = session.prefetch_task_id
    if job and not job.done():
        job.cancel()
        try:
            await job
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass
    session.prefetch_task_id = None
    session.prefetch_label = ""
    # Drop a half-built cluster if cancel left it unregistered
    if target and target not in session.task_clusters:
        await _destroy_cluster(_cluster_name_for(session, target))


async def _await_prefetch_if_needed(session: ExamSession, task_id: str) -> None:
    """If the target is still warming in the background, wait for it."""
    if session.prefetch_task_id != task_id:
        return
    job = session.prefetch_job
    if not job:
        return
    if job.done():
        return
    session.progress_label = "Finishing prefetched cluster setup…"
    try:
        await job
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        pass


async def _prefetch_job(session_id: str, task_id: str) -> None:
    session = get_session(session_id)
    if not session:
        return
    try:
        task = _get_task(session, task_id)
        if task_id in session.task_clusters:
            session.prefetch_label = f"Next question already warm (“{task.title}”)"
            return

        def on_progress(_step: int, label: str) -> None:
            # Keep the candidate's main progress UI on the active question.
            session.prefetch_label = f"Warming next question: {label}"

        await _warm_task_cluster(session, task, on_progress=on_progress)
        state = session.task_clusters[task_id]
        await _set_cluster_paused(state.cluster_name, True)
        session.prefetch_label = f"Next question ready (“{task.title}”)"
    except asyncio.CancelledError:
        session.prefetch_label = ""
        raise
    except Exception as exc:  # noqa: BLE001
        session.prefetch_label = "Next-question prefetch failed (will create on demand)"
        # Leave a breadcrumb for logs / UI without failing the exam
        session.error = None
        _ = str(exc)
    finally:
        if session.prefetch_task_id == task_id:
            session.prefetch_job = None


def _kick_prefetch(session: ExamSession) -> None:
    """Start warming the next unfinished question while status stays ready."""
    if session.status != SessionStatus.READY:
        return
    target = _next_prefetch_task_id(session)
    if not target:
        return
    job = session.prefetch_job
    if (
        session.prefetch_task_id == target
        and job is not None
        and not job.done()
    ):
        return

    # Different target (or stale job): cancel and restart
    if job is not None and not job.done():
        job.cancel()

    task = _get_task(session, target)
    session.prefetch_task_id = target
    session.prefetch_label = f"Warming next question (“{task.title}”)…"
    session.prefetch_job = asyncio.create_task(_prefetch_job(session.id, target))


async def _provision(session: ExamSession) -> None:
    """Initial exam start: provision cluster for the first question only."""
    try:
        if not session.active_task_id:
            session.active_task_id = session.tasks[0].id
        task = _get_task(session, session.active_task_id)
        await _provision_task_cluster(session, task)
        session.ends_at = datetime.now(timezone.utc) + timedelta(
            minutes=EXAM_DURATION_MINUTES
        )
        session.status = SessionStatus.READY
        _kick_prefetch(session)
    except Exception as exc:  # noqa: BLE001
        session.status = SessionStatus.ERROR
        session.error = str(exc)
        session.progress_label = "Provisioning failed"
        await _destroy_all_clusters(session)


async def _grade_task_cluster(session: ExamSession, task_id: str) -> None:
    state = session.task_clusters.get(task_id)
    if not state:
        return
    task = _get_task(session, task_id)
    await _set_cluster_paused(state.cluster_name, False)
    if task.allow_api_down:
        try:
            await _wait_api(state.kubeconfig, timeout=15)
        except RuntimeError:
            pass
    else:
        await _wait_api(state.kubeconfig, timeout=60)
    result = await grade_task(
        task, state.kubeconfig, state.cluster_name, home=state.home
    )
    session.task_results[task.id] = result


async def create_session(domain: str | None = None) -> ExamSession:
    async with _lock:
        for s in _sessions.values():
            if s.status in (
                SessionStatus.PROVISIONING,
                SessionStatus.SWITCHING,
                SessionStatus.READY,
                SessionStatus.GRADING,
            ):
                raise RuntimeError(
                    f"An exam session is already active ({s.id}, status={s.status.value})"
                )

    try:
        tasks = select_exam_tasks(domain=domain)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    session_id = uuid.uuid4().hex[:10]
    workdir = SESSIONS_DIR / session_id
    first = tasks[0]
    session = ExamSession(
        id=session_id,
        status=SessionStatus.PROVISIONING,
        cluster_name="",
        workdir=workdir,
        kubeconfig=kubeconfig_for(workdir, first.id),
        created_at=datetime.now(timezone.utc),
        tasks=tasks,
        domain=domain,
        active_task_id=first.id,
    )
    session.cluster_name = _cluster_name_for(session, first.id)
    _sessions[session_id] = session
    asyncio.create_task(_provision(session))
    return session


async def _switch_task(session_id: str, task_id: str) -> None:
    session = get_session(session_id)
    if not session:
        return
    async with session.switch_lock:
        session = get_session(session_id)
        if not session:
            return
        if session.active_task_id == task_id and session.status == SessionStatus.READY:
            return
        session.status = SessionStatus.SWITCHING
        session.error = None
        _pause_exam_timer(session)
        leaving_id = session.active_task_id
        try:
            session.progress_step = 1
            session.progress_label = "Parking current question cluster…"
            if leaving_id and leaving_id in session.task_clusters:
                leaving = session.task_clusters[leaving_id]
                await _set_cluster_paused(leaving.cluster_name, True)

            if session.prefetch_task_id == task_id:
                await _await_prefetch_if_needed(session, task_id)
            elif session.prefetch_task_id:
                await _cancel_prefetch(session)

            task = _get_task(session, task_id)
            if task_id in session.task_clusters:
                await _reconnect_task_cluster(session, task)
            else:
                await _provision_task_cluster(session, task)
            session.status = SessionStatus.READY
            _resume_exam_timer(session)
            _kick_prefetch(session)
        except Exception as exc:  # noqa: BLE001
            session.status = SessionStatus.ERROR
            _resume_exam_timer(session)
            session.error = str(exc)
            session.progress_label = "Question switch failed"
            # Keep other question clusters; only drop a half-created target if needed
            if task_id not in session.task_clusters:
                await _destroy_cluster(_cluster_name_for(session, task_id))


async def activate_task(session_id: str, task_id: str) -> ExamSession:
    """Start switching to another question (async). Poll session until status=ready."""
    session = get_session(session_id)
    if not session:
        raise KeyError("session not found")
    if session.status == SessionStatus.SWITCHING:
        return session
    if session.status != SessionStatus.READY:
        raise RuntimeError(
            f"cannot switch questions while status={session.status.value}"
        )
    _get_task(session, task_id)
    if task_id in session.task_results:
        raise RuntimeError(
            "that question is already finished (grade saved, cluster removed)"
        )
    if session.active_task_id == task_id:
        return session

    session.status = SessionStatus.SWITCHING
    session.error = None
    _pause_exam_timer(session)
    warming = (
        task_id in session.task_clusters
        or session.prefetch_task_id == task_id
    )
    session.progress_step = 1
    session.progress_total = RECONNECT_STEPS if warming else PROVISION_STEPS
    if task_id in session.task_clusters:
        session.progress_label = "Resuming previous question cluster…"
    elif session.prefetch_task_id == task_id:
        session.progress_label = "Finishing prefetched cluster setup…"
    else:
        session.progress_label = "Provisioning next question cluster…"
    asyncio.create_task(_switch_task(session_id, task_id))
    return session


FINISH_STEPS = 3


def _next_unfinished_task_id(session: ExamSession, after_id: str) -> str | None:
    """Next unfinished question after after_id. Does not wrap to earlier ones."""
    try:
        start = _task_index(session, after_id) + 1
    except KeyError:
        return None
    for task in session.tasks[start:]:
        if task.id not in session.task_results:
            return task.id
    return None


def _start_exam_grading(session: ExamSession) -> None:
    """Grade every remaining open cluster and publish the score."""
    session.active_task_id = None
    session.cluster_name = ""
    session.status = SessionStatus.GRADING
    session.error = None
    session.progress_step = 0
    session.progress_total = max(1, len(session.task_clusters) or len(session.tasks))
    session.progress_label = "Starting grading…"
    _resume_exam_timer(session)
    asyncio.create_task(_grade_session(session.id, True))


async def _finish_task_job(session_id: str, task_id: str) -> None:
    session = get_session(session_id)
    if not session:
        return
    async with session.switch_lock:
        session = get_session(session_id)
        if not session:
            return
        session.status = SessionStatus.SWITCHING
        session.error = None
        _pause_exam_timer(session)
        was_active = session.active_task_id == task_id
        try:
            session.progress_total = FINISH_STEPS
            session.progress_step = 1
            session.progress_label = "Grading question (result hidden until End Exam)…"
            await _grade_task_cluster(session, task_id)

            session.progress_step = 2
            session.progress_label = "Removing question cluster…"
            state = session.task_clusters.pop(task_id, None)
            if state:
                await _destroy_cluster(state.cluster_name)
            elif was_active and session.cluster_name:
                await _destroy_cluster(session.cluster_name)

            session.progress_step = 3
            if was_active:
                next_id = _next_unfinished_task_id(session, task_id)
                if next_id:
                    session.progress_label = "Opening next unfinished question…"
                    if session.prefetch_task_id == next_id:
                        await _await_prefetch_if_needed(session, next_id)
                    elif session.prefetch_task_id:
                        await _cancel_prefetch(session)
                    task = _get_task(session, next_id)
                    if next_id in session.task_clusters:
                        await _reconnect_task_cluster(session, task)
                    else:
                        await _provision_task_cluster(session, task)
                    session.status = SessionStatus.READY
                    _resume_exam_timer(session)
                    _kick_prefetch(session)
                else:
                    # Last question in the set. Grade the exam instead of
                    # wrapping back to an earlier question.
                    await _cancel_prefetch(session)
                    _start_exam_grading(session)
            else:
                session.progress_label = "Question finished (grade saved)"
                session.status = SessionStatus.READY
                _resume_exam_timer(session)
                if session.active_task_id:
                    _kick_prefetch(session)
        except Exception as exc:  # noqa: BLE001
            session.status = SessionStatus.ERROR
            _resume_exam_timer(session)
            session.error = str(exc)
            session.progress_label = "Finish question failed"


async def finish_task(session_id: str, task_id: str) -> ExamSession:
    """Grade one question, save result quietly, destroy its cluster (async)."""
    session = get_session(session_id)
    if not session:
        raise KeyError("session not found")
    if session.status == SessionStatus.SWITCHING:
        return session
    if session.status != SessionStatus.READY:
        raise RuntimeError(
            f"cannot finish a question while status={session.status.value}"
        )
    _get_task(session, task_id)
    if task_id in session.task_results:
        raise RuntimeError("that question is already finished")
    if task_id not in session.task_clusters:
        raise RuntimeError("open this question’s cluster before finishing it")

    session.status = SessionStatus.SWITCHING
    session.error = None
    _pause_exam_timer(session)
    session.progress_step = 1
    session.progress_total = FINISH_STEPS
    session.progress_label = "Finishing question…"
    asyncio.create_task(_finish_task_job(session_id, task_id))
    return session


async def _cleanup_after_exam(session_id: str) -> None:
    try:
        await destroy_session(session_id, delete_record=False)
    except Exception:  # noqa: BLE001
        pass


async def _grade_session(session_id: str, cleanup: bool) -> None:
    session = get_session(session_id)
    if not session:
        return

    try:
        # Already-finished questions keep their saved results; only grade living clusters
        remaining = [t for t in session.tasks if t.id in session.task_clusters]
        pre_finished = len(session.task_results)
        total = max(1, len(remaining))
        session.progress_total = total
        session.progress_step = 0
        if pre_finished:
            session.progress_label = (
                f"Using {pre_finished} saved finish result(s); grading open clusters…"
            )
        else:
            session.progress_label = "Grading opened questions…"

        for i, task in enumerate(remaining, start=1):
            session.progress_step = i - 1
            session.progress_label = f"Grading “{task.title}” ({i}/{len(remaining)})…"
            try:
                await _grade_task_cluster(session, task.id)
            except Exception:  # noqa: BLE001
                # Keep going so one bad cluster does not wipe the whole report
                pass

        session.progress_step = total
        session.progress_label = "Assembling score report…"
        session.score = assemble_score(session.tasks, session.task_results)
        session.progress_label = "Grading complete"
        session.status = SessionStatus.DONE
        if cleanup:
            asyncio.create_task(_cleanup_after_exam(session_id))
    except Exception as exc:  # noqa: BLE001
        session.error = str(exc)
        session.status = SessionStatus.READY


async def start_end_session(session_id: str, cleanup: bool = True) -> ExamSession:
    session = get_session(session_id)
    if not session:
        raise KeyError("session not found")
    if session.status == SessionStatus.DONE and session.score:
        return session
    if session.status in (SessionStatus.PROVISIONING, SessionStatus.SWITCHING):
        raise RuntimeError("session still provisioning / switching questions")
    if session.status == SessionStatus.ERROR:
        raise RuntimeError(session.error or "session failed")
    if session.status == SessionStatus.GRADING:
        return session

    session.status = SessionStatus.GRADING
    session.error = None
    session.progress_step = 0
    session.progress_total = max(1, len(session.task_clusters) or len(session.tasks))
    session.progress_label = "Starting grading…"
    await _cancel_prefetch(session)
    asyncio.create_task(_grade_session(session_id, cleanup))
    return session


async def end_session(session_id: str, cleanup: bool = True) -> dict:
    session = await start_end_session(session_id, cleanup=cleanup)
    if session.status == SessionStatus.DONE and session.score:
        return session.score
    deadline = asyncio.get_event_loop().time() + 600
    while asyncio.get_event_loop().time() < deadline:
        session = get_session(session_id)
        if not session:
            raise RuntimeError("session disappeared while grading")
        if session.status == SessionStatus.DONE and session.score:
            return session.score
        if session.status == SessionStatus.READY and session.error:
            raise RuntimeError(session.error)
        await asyncio.sleep(0.5)
    raise RuntimeError("grading timed out")


async def destroy_session(session_id: str, delete_record: bool = True) -> None:
    session = get_session(session_id)
    if not session:
        return
    await _cancel_prefetch(session)
    await _destroy_all_clusters(session)
    if session.workdir.exists():
        shutil.rmtree(session.workdir, ignore_errors=True)
    if delete_record:
        _sessions.pop(session_id, None)


def session_public(session: ExamSession) -> dict:
    now = datetime.now(timezone.utc)
    # The switching screen must freeze the deadline even if the hold was lost.
    if (
        session.status == SessionStatus.SWITCHING
        and session.ends_at is not None
        and session.timer_paused_at is None
    ):
        hold_exam_timer(session, "switching")
    # Switching screen, or the page is hidden because the computer is locked.
    timer_paused = (
        session.timer_paused_at is not None
        or session.status == SessionStatus.SWITCHING
    )
    remaining = None
    if session.ends_at:
        if timer_paused and session.timer_paused_at:
            basis = session.timer_paused_at
        else:
            basis = now
        remaining = max(0, int((session.ends_at - basis).total_seconds()))
    total = max(1, session.progress_total)
    if session.status == SessionStatus.DONE:
        percent = 100
    elif session.status in (SessionStatus.PROVISIONING, SessionStatus.SWITCHING):
        percent = int(round(100 * max(0, session.progress_step - 1) / total))
    elif session.status == SessionStatus.GRADING:
        percent = int(round(100 * session.progress_step / total))
    elif session.status == SessionStatus.READY:
        percent = 100
    else:
        percent = int(round(100 * session.progress_step / total))
    return {
        "session_id": session.id,
        "status": session.status.value,
        "cluster_name": session.cluster_name,
        "created_at": session.created_at.isoformat(),
        "ends_at": session.ends_at.isoformat() if session.ends_at else None,
        "remaining_seconds": remaining,
        "timer_paused": timer_paused,
        "error": session.error,
        "score": session.score,
        "task_ids": [t.id for t in session.tasks],
        "domain": session.domain,
        "active_task_id": session.active_task_id,
        "opened_task_ids": sorted(session.task_clusters.keys()),
        # IDs only — scores stay hidden until End Exam (status=done)
        "finished_task_ids": sorted(session.task_results.keys()),
        "prefetch": {
            "task_id": session.prefetch_task_id,
            "label": session.prefetch_label,
            "active": bool(
                session.prefetch_job is not None and not session.prefetch_job.done()
            ),
        },
        "progress": {
            "step": session.progress_step,
            "total": session.progress_total,
            "label": session.progress_label,
            "percent": percent,
        },
    }
