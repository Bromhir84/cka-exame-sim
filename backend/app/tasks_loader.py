from __future__ import annotations

import random
from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from pathlib import Path
import yaml

from .config import TASKS_DIR

DOMAIN_LABELS = {
    "architecture": "Cluster Architecture, Installation & Configuration",
    "workloads": "Workloads & Scheduling",
    "networking": "Services & Networking",
    "storage": "Storage",
    "troubleshooting": "Troubleshooting",
}


@dataclass
class Slot:
    domain: str
    weight: int


@dataclass
class Task:
    id: str
    title: str
    domain: str
    weight: int
    prompt: str
    dir: Path
    # "single-control-plane" is one node that is both control plane and worker.
    cluster: str = "default"
    # The question may leave the API down until the candidate repairs it.
    allow_api_down: bool = False

    @property
    def domain_label(self) -> str:
        return DOMAIN_LABELS.get(self.domain, self.domain)

    def to_public_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "domain": self.domain,
            "domain_label": self.domain_label,
            "weight": self.weight,
            "prompt": self.prompt,
        }


def _read_catalog(tasks_dir: Path) -> dict:
    catalog_path = tasks_dir / "catalog.yaml"
    if not catalog_path.exists():
        raise FileNotFoundError(f"Task catalog not found: {catalog_path}")
    with catalog_path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_slots(tasks_dir: Path | None = None) -> list[Slot]:
    root = tasks_dir or TASKS_DIR
    catalog = _read_catalog(root)
    raw = catalog.get("slots") or []
    if not raw:
        raise ValueError("catalog.yaml must define slots")
    slots = [Slot(domain=s["domain"], weight=int(s["weight"])) for s in raw]
    total = sum(s.weight for s in slots)
    if total != 100:
        raise ValueError(f"Slot weights must sum to 100, got {total}")
    for s in slots:
        if s.domain not in DOMAIN_LABELS:
            raise ValueError(f"Unknown slot domain: {s.domain}")
    return slots


def _load_task_dir(task_id: str, root: Path) -> Task:
    task_dir = root / task_id
    meta_path = task_dir / "task.yaml"
    prompt_path = task_dir / "prompt.md"
    if not meta_path.exists():
        raise FileNotFoundError(f"Missing {meta_path}")
    with meta_path.open(encoding="utf-8") as f:
        meta = yaml.safe_load(f) or {}
    domain = meta["domain"]
    if domain not in DOMAIN_LABELS:
        raise ValueError(f"Task {task_id} has unknown domain: {domain}")
    prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""
    # Weight in YAML is ignored for exams; slots assign weight at selection time.
    weight = int(meta.get("weight") or 0)
    cluster = str(meta.get("cluster") or "default")
    if cluster not in ("default", "single-control-plane"):
        raise ValueError(f"Task {task_id} has unknown cluster: {cluster}")
    return Task(
        id=meta.get("id", task_id),
        title=meta["title"],
        domain=domain,
        weight=weight,
        prompt=prompt,
        dir=task_dir,
        cluster=cluster,
        allow_api_down=bool(meta.get("allow_api_down")),
    )


def load_bank(tasks_dir: Path | None = None) -> list[Task]:
    root = tasks_dir or TASKS_DIR
    catalog = _read_catalog(root)
    task_ids: list[str] = catalog.get("bank") or catalog.get("tasks") or []
    if not task_ids:
        raise ValueError("catalog.yaml must define a bank of tasks")
    tasks = [_load_task_dir(tid, root) for tid in task_ids]
    ids = [t.id for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate task ids in bank")
    return tasks


def validate_catalog(tasks_dir: Path | None = None) -> None:
    root = tasks_dir or TASKS_DIR
    slots = load_slots(root)
    bank = load_bank(root)
    pools: dict[str, int] = Counter(t.domain for t in bank)
    needed: dict[str, int] = Counter(s.domain for s in slots)
    for domain, count in needed.items():
        have = pools.get(domain, 0)
        if have < count:
            raise ValueError(
                f"Domain {domain}: need at least {count} bank tasks for slots, have {have}"
            )
    for t in bank:
        for name in ("setup.sh", "grade.sh", "prompt.md", "task.yaml"):
            if not (t.dir / name).exists():
                raise FileNotFoundError(f"Missing {t.dir / name}")


def bank_summary(tasks_dir: Path | None = None) -> dict:
    root = tasks_dir or TASKS_DIR
    slots = load_slots(root)
    bank = load_bank(root)
    by_domain: dict[str, dict] = {}
    pools: dict[str, list[Task]] = defaultdict(list)
    for t in bank:
        pools[t.domain].append(t)
    for domain, label in DOMAIN_LABELS.items():
        tasks = pools.get(domain, [])
        by_domain[domain] = {
            "domain": domain,
            "label": label,
            "count": len(tasks),
            "titles": [t.title for t in tasks],
        }
    return {
        "count": len(bank),
        "slots": len(slots),
        "slot_weight_total": sum(s.weight for s in slots),
        "by_domain": list(by_domain.values()),
        "note": (
            f"{len(bank)}-question bank · {len(slots)} drawn per exam · "
            "official domain weights preserved"
        ),
    }


# This repair is longer than the other troubleshooting questions, so when it
# is drawn it takes a larger share of that domain's points.
MIGRATED_NODE_TASK = "113-migrated-control-plane"


def _distribute_weights(n: int) -> list[int]:
    """Split 100 points across n tasks as evenly as possible."""
    if n <= 0:
        raise ValueError("need at least one task to distribute weights")
    return _split_points(100, n)


def _split_points(total: int, n: int) -> list[int]:
    if n <= 0:
        raise ValueError("need at least one task to split points")
    base, rem = divmod(total, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def _weight_migrated_node(selected: list[Task]) -> None:
    """Give the migrated-node question more points than the other troubleshooting ones."""
    heavy = next((task for task in selected if task.id == MIGRATED_NODE_TASK), None)
    if heavy is None:
        return
    peers = [
        task
        for task in selected
        if task.domain == "troubleshooting" and task.id != heavy.id
    ]
    if not peers:
        return
    total = heavy.weight + sum(task.weight for task in peers)
    heavy.weight = max(task.weight for task in peers) + 4
    # Leave at least one point for every other troubleshooting question.
    heavy.weight = min(heavy.weight, total - len(peers))
    shares = _split_points(total - heavy.weight, len(peers))
    for task, share in zip(peers, shares, strict=True):
        task.weight = share


def select_exam_tasks(
    tasks_dir: Path | None = None,
    rng: random.Random | None = None,
    domain: str | None = None,
) -> list[Task]:
    """Full exam: one unused bank task per slot with official slot weights.

    Domain practice: all bank tasks for that domain, equalized weights summing to 100.
    """
    root = tasks_dir or TASKS_DIR
    bank = load_bank(root)
    rng = rng or random.Random()

    if domain is not None:
        if domain not in DOMAIN_LABELS:
            raise ValueError(f"Unknown domain: {domain}")
        pool = [t for t in bank if t.domain == domain]
        if not pool:
            raise ValueError(f"No tasks in domain: {domain}")
        rng.shuffle(pool)
        weights = _distribute_weights(len(pool))
        selected: list[Task] = []
        for base, weight in zip(pool, weights, strict=True):
            task = copy(base)
            task.weight = weight
            selected.append(task)
        _weight_migrated_node(selected)
        return selected

    slots = load_slots(root)
    pools: dict[str, list[Task]] = defaultdict(list)
    for t in bank:
        pools[t.domain].append(t)
    for d in pools:
        rng.shuffle(pools[d])

    used: set[str] = set()
    selected = []
    for slot in slots:
        pool = [t for t in pools[slot.domain] if t.id not in used]
        if not pool:
            raise RuntimeError(
                f"No remaining bank tasks for domain {slot.domain}"
            )
        base = pool[0]
        used.add(base.id)
        task = copy(base)
        task.weight = slot.weight
        selected.append(task)
    _weight_migrated_node(selected)
    return selected


# Back-compat alias used nowhere critical after migration
def load_tasks(tasks_dir: Path | None = None) -> list[Task]:
    return select_exam_tasks(tasks_dir)
