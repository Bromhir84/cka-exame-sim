"""The migrated control-plane question outweighs the other troubleshooting questions."""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tasks_loader import MIGRATED_NODE_TASK, select_exam_tasks  # noqa: E402

TASKS = Path(__file__).resolve().parents[2] / "tasks"


class MigratedNodeWeightTests(unittest.TestCase):
    def test_full_exam_gives_the_migrated_node_more_weight(self) -> None:
        found = False
        for seed in range(400):
            drawn = select_exam_tasks(TASKS, rng=random.Random(seed))
            heavy = next((task for task in drawn if task.id == MIGRATED_NODE_TASK), None)
            if heavy is None:
                continue
            found = True
            peers = [
                task
                for task in drawn
                if task.domain == "troubleshooting" and task.id != heavy.id
            ]
            self.assertTrue(peers)
            self.assertTrue(all(heavy.weight > task.weight for task in peers))
            self.assertEqual(sum(task.weight for task in drawn), 100)
            self.assertEqual(
                sum(task.weight for task in drawn if task.domain == "troubleshooting"),
                30,
            )
            break
        self.assertTrue(found, "migrated-node question was not drawn in 400 seeds")

    def test_troubleshooting_practice_gives_the_migrated_node_more_weight(self) -> None:
        drawn = select_exam_tasks(
            TASKS, rng=random.Random(1), domain="troubleshooting"
        )
        heavy = next(task for task in drawn if task.id == MIGRATED_NODE_TASK)
        peers = [task for task in drawn if task.id != heavy.id]
        self.assertTrue(all(heavy.weight > task.weight for task in peers))
        self.assertEqual(sum(task.weight for task in drawn), 100)

    def test_other_exams_keep_the_official_troubleshooting_weights(self) -> None:
        for seed in range(80):
            drawn = select_exam_tasks(TASKS, rng=random.Random(seed))
            if any(task.id == MIGRATED_NODE_TASK for task in drawn):
                continue
            weights = sorted(
                task.weight for task in drawn if task.domain == "troubleshooting"
            )
            self.assertEqual(weights, [7, 7, 8, 8])
            return
        self.fail("no draw without the migrated-node question")
