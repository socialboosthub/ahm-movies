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


if __name__ == "__main__":
    unittest.main()
