import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "worker" / "movie_api.py"
tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
function = next(
    node for node in ast.walk(tree)
    if isinstance(node, ast.FunctionDef) and node.name == "assign_balanced_parts"
)
namespace = {}
module = ast.Module(body=[function], type_ignores=[])
exec(compile(ast.fix_missing_locations(module), str(SOURCE), "exec"), namespace)
assign_balanced_parts = namespace["assign_balanced_parts"]


class BalancedEpisodeTests(unittest.TestCase):
    def test_three_parts_are_nonempty_and_chronological(self):
        items = [
            {"narration": " ".join(["word"] * count), "source_start": index * 10}
            for index, count in enumerate([8, 3, 12, 5, 7, 2, 9, 4, 6])
        ]

        assign_balanced_parts(items)

        parts = [item["part"] for item in items]
        self.assertEqual(parts, sorted(parts))
        self.assertEqual(set(parts), {1, 2, 3})
        self.assertGreater(parts.count(1), 0)
        self.assertGreater(parts.count(2), 0)
        self.assertGreater(parts.count(3), 0)

    def test_story_writer_cliffhanger_part_boundaries_are_preserved(self):
        items = [
            {"part": 1, "narration": " ".join(["word"] * 90)},
            {"part": 1, "narration": " ".join(["word"] * 90)},
            {"part": 2, "narration": " ".join(["word"] * 20)},
            {"part": 2, "narration": " ".join(["word"] * 20)},
            {"part": 3, "narration": " ".join(["word"] * 80)},
            {"part": 3, "narration": " ".join(["word"] * 80)},
        ]

        assign_balanced_parts(items)

        self.assertEqual([item["part"] for item in items], [1, 1, 2, 2, 3, 3])

    def test_extremely_uneven_scenes_keep_story_order(self):
        items = [
            {"narration": " ".join(["word"] * count)}
            for count in [100, 1, 1, 1, 1, 100]
        ]

        assign_balanced_parts(items)

        parts = [item["part"] for item in items]
        self.assertEqual(parts, [1, 2, 2, 2, 2, 3])
        self.assertEqual(set(parts), {1, 2, 3})

    def test_exactly_three_scenes_get_one_per_part(self):
        items = [{"narration": "one"}, {"narration": "two"}, {"narration": "three"}]

        assign_balanced_parts(items)

        self.assertEqual([item["part"] for item in items], [1, 2, 3])


    def test_narrative_order_is_not_sorted_by_source_timestamp(self):
        items = [
            {"narration": "hook", "source_start": 900},
            {"narration": "beginning", "source_start": 30},
            {"narration": "middle", "source_start": 240},
        ]
        original_order = [item["narration"] for item in items]

        assign_balanced_parts(items)

        self.assertEqual([item["narration"] for item in items], original_order)
        self.assertEqual([item["source_start"] for item in items], [900, 30, 240])

    def test_recap_planner_keeps_story_order_and_footage_director_can_reuse_evidence(self):
        source_text = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source_text)
        planner = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "plan_recap"
        )
        director = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "align_scenes_to_visual_timeline"
        )
        planner_source = ast.get_source_segment(source_text, planner)
        director_source = ast.get_source_segment(source_text, director)

        self.assertIn("NARRATIVE ORDER IS IMPORTANT", planner_source)
        self.assertIn("You are the STORY WRITER", planner_source)
        self.assertIn("Name only central or recurring characters", planner_source)
        self.assertIn("young viewer", planner_source)
        self.assertIn("everyday words", planner_source)
        self.assertNotIn('valid.sort(key=lambda x:x["source_start"])', planner_source)
        schema_source = planner_source.split("recap_schema=", 1)[1].split(" def collect_valid", 1)[0]
        self.assertIn('"story_anchor"', schema_source)
        self.assertNotIn('"source_start"', schema_source)
        self.assertIn("Do not reorder scenes", director_source)
        self.assertIn("Reuse a visual entry only when", director_source)
        self.assertIn('scene["source_start"]=start', director_source)
        self.assertNotIn("used=set();previous=-1.0", director_source)
        verifier = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "visually_match_scene"
        )
        verifier_source = ast.get_source_segment(source_text, verifier)
        self.assertIn("offsets=[-12,0,12]", verifier_source)
        self.assertIn('scene["timeline_source_start"]=start', director_source)
        self.assertIn('fallback=float(scene.get("timeline_source_start",story_anchor))', verifier_source)
        self.assertNotIn('fallback=float(scene.get("planned_source_start",base))', verifier_source)
        self.assertIn("QUALITY COMPLETENESS PASS", planner_source)
        self.assertIn("len(valid)<15", planner_source)
        self.assertIn("expanded_total>total_words+60", planner_source)
        self.assertIn("visual_timeline=visual_timeline[:360]", source_text)
        self.assertIn("visual_diagnostics=visual_counts", source_text)
        self.assertIn("Style: Default,DejaVu Sans,36", source_text)
        self.assertIn("185,1", source_text)
        self.assertIn("while i<len(words) and len(group)<4:", source_text)
        self.assertIn("Visual quality gate failed", source_text)
        self.assertIn("supported_scenes<minimum_supported", source_text)
        self.assertIn("seen_times=set()", verifier_source)


if __name__ == "__main__":
    unittest.main()
