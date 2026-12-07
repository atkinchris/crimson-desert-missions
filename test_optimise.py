import io
import itertools
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import yaml

from optimise import (
    ROOT,
    SCALE,
    Catalogue,
    Mission,
    Optimiser,
    Scenario,
    analyse,
    load_catalogue,
    load_scenario,
    print_table,
)


def scenario(comrades=4, experts=None, starting=None, minimum_net=None):
    return Scenario(
        comrades,
        experts or {},
        starting,
        minimum_net or {},
        {"equal": {"funds": 1, "provisions": 1}},
    )


def small_catalogue():
    return Catalogue(
        ("funds", "provisions"),
        20,
        {1: 10, 2: 40, 5: 100},
        (
            Mission("A", 2, 3, (0, 1), "funds", 10),
            Mission("B", 2, 3, (2, 0), "provisions", 7),
            Mission("C", 2, 2, (0, 0), "funds", 4),
        ),
    )


def exhaustive_frontier(optimiser):
    points = set()
    roster = optimiser.scenario
    for selection in itertools.product(
        *[[None, *(optimiser.options[j] for j in group)] for group in optimiser.groups]
    ):
        options = [option for option in selection if option is not None]
        if sum(option.comrades for option in options) > roster.comrades:
            continue
        if any(
            sum(option.expert == expert for option in options) > count
            for expert, count in roster.experts.items()
        ):
            continue
        resources = optimiser.catalogue.resources
        costs = {
            r: sum(option.mission.costs[i] for option in options) for i, r in enumerate(resources)
        }
        if roster.starting_resources is not None and any(
            costs[r] > amount for r, amount in roster.starting_resources.items()
        ):
            continue
        net = optimiser.net(options)
        if any(
            net[resources.index(r)] < amount * SCALE for r, amount in roster.minimum_net.items()
        ):
            continue
        points.add(net)
    return {
        point
        for point in points
        if not any(other != point and all(a >= b for a, b in zip(other, point)) for other in points)
    }


class DataTests(unittest.TestCase):
    def test_yaml_preserves_every_source_mission(self):
        catalogue = load_catalogue(ROOT / "missions.yaml")
        aliases = {
            "c": "comrades",
            "f": "funds",
            "p": "provisions",
            "t": "timber",
            "s": "stone",
            "w": "weapons",
        }

        def amount(raw):
            return int(Decimal(raw.removesuffix("k")) * (1000 if raw.endswith("k") else 1))

        source = {}
        for line in (ROOT / "missions.md").read_text().splitlines():
            if not re.search(r" - \d", line):
                continue
            match = re.fullmatch(
                r"(.+) - (\d+)(?:-(\d+))?\s*(?:comrades|c)\s*\+ (.+) -> ([\d.]+k?) (\w+)",
                line,
            )
            assert match is not None, line
            name, minimum, maximum, costs, reward, resource = match.groups()
            parsed_costs = {}
            for cost in costs.split(" + "):
                raw, unit = cost.split()
                parsed_costs[aliases.get(unit, unit)] = amount(raw)
            source[name] = (
                int(minimum),
                int(maximum or minimum),
                tuple(parsed_costs.get(r, 0) for r in catalogue.resources),
                aliases.get(resource, resource),
                amount(reward),
            )
        self.assertEqual(
            source,
            {
                mission.name: (
                    mission.minimum,
                    mission.maximum,
                    mission.costs,
                    mission.resource,
                    mission.amount,
                )
                for mission in catalogue.missions
            },
        )

    def test_invalid_staffing_rewards_and_duplicate_names_are_rejected(self):
        original = yaml.safe_load((ROOT / "missions.yaml").read_text())
        first = original["missions"][0]
        cases = [
            ("comrades", 0),
            ("comrades", True),
            ("comrades", "10-8"),
            ("comrades", "8..10"),
            ("comrades", {"min": 8, "max": 10}),
            ("reward", {}),
            ("reward", {"funds": 10000, "provisions": 450}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missions.yaml"
            for key, value in cases:
                with self.subTest(key=key, value=value):
                    path.write_text(
                        yaml.safe_dump(
                            {
                                **original,
                                "missions": [{**first, key: value}],
                            }
                        )
                    )
                    with self.assertRaises(ValueError):
                        load_catalogue(path)
            path.write_text(yaml.safe_dump({**original, "missions": [first, first]}))
            with self.assertRaisesRegex(ValueError, "Mission names must be unique"):
                load_catalogue(path)

    def test_invalid_rosters_and_weights_are_rejected(self):
        catalogue = load_catalogue(ROOT / "missions.yaml")
        original = yaml.safe_load((ROOT / "scenario.yaml").read_text())
        cases = [
            ("comrades", 15),
            ("comrades", True),
            ("experts", {"funds": {3: 1}}),
            ("profiles", {"bad": {"funds": 1}}),
            ("profiles", {"bad": dict.fromkeys(catalogue.resources, 0)}),
            ("profiles", {"bad": {**dict.fromkeys(catalogue.resources, 1), "funds": -1}}),
            ("profiles", {"bad": {**dict.fromkeys(catalogue.resources, 1), "funds": True}}),
            ("starting_resources", {"fundz": 100}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenario.yaml"
            for key, value in cases:
                with self.subTest(key=key, value=value):
                    path.write_text(yaml.safe_dump({**original, key: value}))
                    with self.assertRaises(ValueError):
                        load_scenario(path, catalogue)


class OptimiserTests(unittest.TestCase):
    def test_zero_weights_preserve_priority_then_remove_dominated_ties(self):
        catalogue = replace(
            small_catalogue(),
            missions=(
                Mission("Funds", 2, 2, (0, 0), "funds", 1000),
                Mission("Costlier provisions", 2, 2, (10, 0), "provisions", 5),
                Mission("Cheaper provisions", 2, 2, (1, 0), "provisions", 5),
            ),
        )
        optimiser = Optimiser(catalogue, scenario(2))
        solution = optimiser.solve({"funds": 0, "provisions": 1})
        assert solution is not None
        self.assertEqual(optimiser.net(solution), (-100, 500))
        self.assertEqual([option.mission.name for option in solution], ["Cheaper provisions"])

    def test_zero_weight_missions_remain_available(self):
        catalogue = replace(
            small_catalogue(),
            missions=(
                Mission("Funds", 2, 2, (0, 0), "funds", 10),
                Mission("Provisions", 2, 2, (1, 0), "provisions", 5),
            ),
        )
        optimiser = Optimiser(catalogue, scenario(4))
        solution = optimiser.solve({"funds": 0, "provisions": 1})
        assert solution is not None
        self.assertEqual(optimiser.net(solution), (900, 500))
        self.assertEqual({option.mission.name for option in solution}, {"Funds", "Provisions"})

    def test_additive_bonuses_match_nominal_rosebay_examples(self):
        catalogue = load_catalogue(ROOT / "missions.yaml")
        rosebay = next(m for m in catalogue.missions if m.name == "Redtree Forest (Rosebay)")
        catalogue = replace(catalogue, missions=(rosebay,))
        expected = {
            None: (7200, 8640, 10080),
            1: (7920, 9360, 10800),
            2: (10080, 11520, 12960),
        }
        for tier, rewards in expected.items():
            for comrades, reward in zip((8, 9, 10), rewards):
                with self.subTest(tier=tier, comrades=comrades):
                    experts = {} if tier is None else {("provisions", tier): 1}
                    optimiser = Optimiser(catalogue, scenario(comrades, experts))
                    weights = dict.fromkeys(catalogue.resources, 1)
                    weights["provisions"] = 2
                    solution = optimiser.solve(weights)
                    assert solution is not None
                    self.assertEqual(len(solution), 1)
                    self.assertEqual(solution[0].reward, reward * SCALE)
                    self.assertEqual(solution[0].mission.costs, rosebay.costs)

    def test_experts_use_headcount_and_cannot_be_reused_or_change_speciality(self):
        catalogue = replace(
            small_catalogue(),
            missions=(
                Mission("A", 2, 2, (0, 0), "funds", 10),
                Mission("B", 2, 2, (0, 0), "funds", 8),
            ),
        )
        roster = scenario(4, {("funds", 2): 1, ("provisions", 2): 1})
        optimiser = Optimiser(catalogue, roster)
        solution = optimiser.solve({"funds": 1, "provisions": 1})
        assert solution is not None
        self.assertEqual(sum(option.comrades for option in solution), 4)
        self.assertEqual(optimiser.net(solution), (2200, 0))
        self.assertEqual(sum(option.expert is not None for option in solution), 1)
        # Both specialists can contribute headcount, but only the best expert gives a bonus.
        single = replace(catalogue, missions=catalogue.missions[:1])
        roster = scenario(2, {("funds", 1): 1, ("funds", 2): 1})
        solution = Optimiser(single, roster).solve({"funds": 1, "provisions": 1})
        assert solution is not None
        self.assertEqual(solution[0].reward, 1400)

    def test_frontier_matches_exhaustive_search_with_and_without_constraints(self):
        catalogue = small_catalogue()
        rosters = [
            scenario(6, {("funds", 2): 1, ("provisions", 1): 1}),
            scenario(6, {("funds", 2): 1}, {"funds": 2, "provisions": 1}),
            scenario(6, minimum_net={"funds": 0, "provisions": 0}),
            scenario(0),
        ]
        for roster in rosters:
            with self.subTest(roster=roster):
                optimiser = Optimiser(catalogue, roster)
                expected = exhaustive_frontier(optimiser)
                solutions, complete = optimiser.frontier(100)
                actual = [optimiser.net(solution) for solution in solutions]
                self.assertTrue(complete)
                self.assertEqual(set(actual), expected)
                self.assertEqual(len(actual), len(set(actual)))

    def test_frontier_finds_unsupported_points_and_marks_limits(self):
        catalogue = replace(
            small_catalogue(),
            missions=(
                Mission("A", 2, 2, (0, 1), "funds", 10),
                Mission("B", 2, 2, (1, 0), "provisions", 10),
                Mission("C", 2, 2, (0, 0), "funds", 4),
            ),
        )
        optimiser = Optimiser(catalogue, scenario(2))
        solutions, complete = optimiser.frontier(10)
        self.assertTrue(complete)
        self.assertEqual(
            {optimiser.net(solution) for solution in solutions},
            {(1000, -100), (-100, 1000), (400, 0)},
        )
        report = analyse(optimiser, None, True, 1)
        self.assertFalse(report["enumeration_complete"])
        self.assertEqual(len(report["solutions"]), 1)

    def test_simultaneous_costs_cannot_be_paid_with_dispatch_rewards(self):
        catalogue = replace(
            small_catalogue(),
            missions=(
                Mission("Funds", 2, 2, (0, 1), "funds", 10),
                Mission("Provisions", 2, 2, (1, 0), "provisions", 10),
            ),
        )
        optimiser = Optimiser(catalogue, scenario(4, starting={"funds": 0, "provisions": 0}))
        self.assertEqual(optimiser.solve({"funds": 1, "provisions": 1}), [])
        infeasible = Optimiser(
            catalogue,
            scenario(
                4,
                starting={"funds": 0, "provisions": 0},
                minimum_net={"funds": 1},
            ),
        )
        with self.assertRaisesRegex(ValueError, "No feasible dispatch"):
            analyse(infeasible, None, False, 10)

    def test_output_separates_costs_rewards_and_net(self):
        catalogue = replace(small_catalogue(), missions=(Mission("A", 2, 2, (0, 1), "funds", 10),))
        optimiser = Optimiser(catalogue, scenario(2))
        report = analyse(optimiser, ["equal"], False, 1)
        solution = report["solutions"][0]
        self.assertEqual(solution["upfront_costs"], {"funds": 0, "provisions": 1})
        self.assertEqual(solution["gross_rewards"], {"funds": 10, "provisions": 0})
        self.assertEqual(solution["net"], {"funds": 10, "provisions": -1})
        self.assertEqual(solution["allocations"][0]["comrades"], 2)


class OutputTests(unittest.TestCase):
    def test_terminal_table_aligns_columns_and_wraps_names_to_fit(self):
        resources = ("funds", "provisions", "timber", "stone", "weapons")
        report = {
            "reward_precision": "Nominal formula amounts.",
            "mode": "profiles",
            "solutions": [
                {
                    "profile": name,
                    "weights": dict.fromkeys(resources, 1),
                    "comrades_used": 20,
                    "net": dict(zip(resources, values)),
                    "upfront_costs": {},
                    "allocations": [],
                }
                for name, values in [
                    ("funds-provisions-timber-stone", (22740, 3110, 0, 0, 0)),
                    ("[provisions]", (-14200, 25560, 12.5, 0, 0)),
                ]
            ],
        }
        for width in (80, 140):
            with self.subTest(width=width):
                output = io.StringIO()
                with redirect_stdout(output), patch.dict("os.environ", {"COLUMNS": str(width)}):
                    print_table(report, resources)
                lines = output.getvalue().splitlines()
                table_lines = [line for line in lines if line.startswith(("+", "|"))]
                self.assertTrue(table_lines)
                self.assertTrue(all(len(line) <= width for line in table_lines))
                self.assertTrue(all(line.isascii() for line in table_lines))
                rows = [line for line in table_lines if line.startswith("| ")]
                separators = [[i for i, char in enumerate(line) if char == "|"] for line in rows]
                self.assertEqual(len(separators[0]), len(resources) + 3)
                self.assertTrue(all(positions == separators[0] for positions in separators))
                rendered = "\n".join(table_lines)
                for value in ("22,740", "-14,200", "25,560", "12.5", "[provisions]"):
                    self.assertIn(value, rendered)
                self.assertNotIn("---:", rendered)
                self.assertNotIn("\x1b", output.getvalue())
                if width == 140:
                    self.assertIn("funds-provisions-timber-stone", rendered)


if __name__ == "__main__":
    unittest.main()
