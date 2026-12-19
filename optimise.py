import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml
from rich import box
from rich.console import Console
from rich.table import Table
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csc_matrix

SCALE = 100
ROOT = Path(__file__).resolve().parent


def mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def integer(value: object, label: str, minimum: int | None = 0) -> int:
    if type(value) is not int or (minimum is not None and value < minimum):
        suffix = "" if minimum is None else f" >= {minimum}"
        raise ValueError(f"{label} must be an integer{suffix}")
    return value


def text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def resource_amounts(
    value: object, resources: tuple[str, ...], label: str, minimum: int | None = 0
) -> dict[str, int]:
    amounts = mapping(value, label)
    if set(amounts) - set(resources):
        raise ValueError(f"{label} contains unknown resources")
    return {resource: integer(amount, label, minimum) for resource, amount in amounts.items()}


def read_yaml(path: Path) -> dict:
    with path.open() as stream:
        data = mapping(yaml.safe_load(stream), str(path))
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError(f"{path}: expected schema_version: 1")
    return data


@dataclass(frozen=True)
class Mission:
    name: str
    minimum: int
    maximum: int
    costs: tuple[int, ...]
    resource: str
    amount: int


@dataclass(frozen=True)
class Catalogue:
    resources: tuple[str, ...]
    extra_bonus: int
    expert_bonuses: dict[int, int]
    missions: tuple[Mission, ...]


@dataclass(frozen=True)
class Scenario:
    comrades: int
    experts: dict[tuple[str, int], int]
    starting_resources: dict[str, int] | None
    minimum_net: dict[str, int]
    profiles: dict[str, dict[str, int]]


def load_catalogue(path: Path) -> Catalogue:
    data = read_yaml(path)
    if not isinstance(data["resources"], list) or not data["resources"]:
        raise ValueError("resources must be a non-empty list")
    resources = tuple(text(item, "resource") for item in data["resources"])
    if len(set(resources)) != len(resources):
        raise ValueError("resources must be unique")
    rules = mapping(data["rules"], "rules")
    supported = {
        "bonus_combination": "additive",
        "experts_count_as_comrades": True,
        "expert_speciality": "reward_resource",
        "max_bonus_experts_per_mission": 1,
        "costs_change_with_bonuses": False,
        "copies_per_mission": 1,
        "location_variants_can_run_together": True,
    }
    for key, expected in supported.items():
        if type(rules[key]) is not type(expected) or rules[key] != expected:
            raise ValueError(f"Unsupported rule: {key}={rules[key]!r}")
    bonuses = {
        integer(tier, "expert tier", 1): integer(bonus, "expert bonus")
        for tier, bonus in mapping(rules["expert_bonus_percent_by_tier"], "expert bonuses").items()
    }
    if not isinstance(data["missions"], list) or not data["missions"]:
        raise ValueError("missions must be a non-empty list")
    missions = []
    names = []
    for entry in data["missions"]:
        entry = mapping(entry, "mission")
        comrades = entry["comrades"]
        if isinstance(comrades, str):
            staffing = re.fullmatch(r"([1-9]\d*)-([1-9]\d*)", comrades)
            if staffing is None:
                raise ValueError("Mission comrades must be a positive integer or a range like 8-10")
            minimum = int(staffing[1])
            maximum = integer(int(staffing[2]), "maximum comrades", minimum)
        else:
            minimum = maximum = integer(comrades, "mission comrades", 1)
        costs = resource_amounts(entry["costs"], resources, "mission costs")
        reward = resource_amounts(entry["reward"], resources, "mission reward", 1)
        if len(reward) != 1:
            raise ValueError("Mission reward must contain exactly one resource")
        resource, amount = next(iter(reward.items()))
        if type(entry["available"]) is not bool:
            raise ValueError("Mission available must be true or false")
        if not entry["available"]:
            names.append(text(entry["name"], "mission name"))
            continue
        missions.append(
            Mission(
                text(entry["name"], "mission name"),
                minimum,
                maximum,
                tuple(costs.get(r, 0) for r in resources),
                resource,
                amount,
            )
        )
        names.append(missions[-1].name)
    if len(set(names)) != len(names):
        raise ValueError("Mission names must be unique")
    if not missions:
        raise ValueError("At least one mission must be available")
    return Catalogue(
        resources,
        integer(rules["extra_comrade_bonus_percent"], "extra comrade bonus"),
        bonuses,
        tuple(missions),
    )


def load_scenario(path: Path, catalogue: Catalogue) -> Scenario:
    data = read_yaml(path)
    comrades = integer(data["comrades"], "comrades")
    experts = {}
    for resource, tiers in mapping(data["experts"], "experts").items():
        if resource not in catalogue.resources:
            raise ValueError(f"Unknown expert speciality: {resource}")
        for tier, count in mapping(tiers, f"{resource} experts").items():
            tier = integer(tier, "expert tier", 1)
            if tier not in catalogue.expert_bonuses:
                raise ValueError(f"No bonus defined for expert tier {tier}")
            experts[resource, tier] = integer(count, "expert count")
    if sum(experts.values()) > comrades:
        raise ValueError("Experts are included in comrades; expert counts exceed the total")
    starting = data["starting_resources"]
    if starting is not None:
        starting = resource_amounts(starting, catalogue.resources, "starting resources")
    minimum_net = resource_amounts(
        data["minimum_net"], catalogue.resources, "minimum net", minimum=None
    )
    profiles = {}
    for name, weights in mapping(data["profiles"], "profiles").items():
        name = text(name, "profile name")
        weights = resource_amounts(weights, catalogue.resources, f"profile {name}")
        if set(weights) != set(catalogue.resources) or not any(weights.values()):
            raise ValueError(
                f"Profile {name} needs a weight for every resource and at least one positive weight"
            )
        profiles[name] = weights
    if not profiles:
        raise ValueError("At least one profile is required")
    return Scenario(comrades, experts, starting, minimum_net, profiles)


@dataclass(frozen=True)
class Option:
    mission: Mission
    comrades: int
    expert: tuple[str, int] | None
    reward: int
    net: tuple[int, ...]


class Optimiser:
    def __init__(self, catalogue: Catalogue, scenario: Scenario, time_limit: int = 60):
        self.catalogue = catalogue
        self.scenario = scenario
        self.time_limit = time_limit
        self.options = []
        self.groups = []
        for mission in catalogue.missions:
            group = []
            experts = [None] + [
                expert
                for expert, count in scenario.experts.items()
                if expert[0] == mission.resource and count > 0
            ]
            for comrades in range(mission.minimum, mission.maximum + 1):
                for expert in experts:
                    percent = 100 + (comrades - mission.minimum) * catalogue.extra_bonus
                    if expert is not None:
                        percent += catalogue.expert_bonuses[expert[1]]
                    reward = mission.amount * percent
                    net = tuple(
                        (reward if resource == mission.resource else 0) - cost * SCALE
                        for resource, cost in zip(catalogue.resources, mission.costs)
                    )
                    group.append(len(self.options))
                    self.options.append(Option(mission, comrades, expert, reward, net))
            self.groups.append(group)
        self.net_rows = [
            {j: option.net[i] for j, option in enumerate(self.options) if option.net[i]}
            for i in range(len(catalogue.resources))
        ]
        self.lower = [
            sum(min(0, *(self.options[j].net[i] for j in group)) for group in self.groups)
            for i in range(len(catalogue.resources))
        ]
        self.upper = [
            sum(max(0, *(self.options[j].net[i] for j in group)) for group in self.groups)
            for i in range(len(catalogue.resources))
        ]
        self.quantum = [
            math.gcd(*(abs(value) for value in row.values())) or 1 for row in self.net_rows
        ]

    def solve(
        self, weights: dict[str, int], excluded: list[tuple[int, ...]] | None = None
    ) -> list[Option] | None:
        if (
            set(weights) != set(self.catalogue.resources)
            or any(type(weight) is not int or weight < 0 for weight in weights.values())
            or not any(weights.values())
        ):
            raise ValueError(
                "Weights must be non-negative integers with at least one positive weight"
            )
        solution = self._solve(weights, excluded)
        if solution is None or all(weights.values()):
            return solution
        score = sum(
            weights[r] * value for r, value in zip(self.catalogue.resources, self.net(solution))
        )
        # Preserve the primary optimum exactly, then remove dominated ties.
        refined = self._solve(
            dict.fromkeys(self.catalogue.resources, 1), excluded, (weights, score)
        )
        if refined is None:
            raise RuntimeError("No feasible tie-break dispatch for a proved primary optimum")
        return refined

    def _solve(
        self,
        weights: dict[str, int],
        excluded: list[tuple[int, ...]] | None,
        primary: tuple[dict[str, int], int] | None = None,
    ) -> list[Option] | None:
        # All quantities are integer hundredths; display rounding never affects optimisation.
        rows: list[tuple[dict[int, int], float, float]] = [
            ({j: 1 for j in group}, 0, 1) for group in self.groups
        ]
        rows.append(
            (
                {j: option.comrades for j, option in enumerate(self.options)},
                0,
                self.scenario.comrades,
            )
        )
        for expert, count in self.scenario.experts.items():
            rows.append(
                (
                    {j: 1 for j, option in enumerate(self.options) if option.expert == expert},
                    0,
                    count,
                )
            )
        for i, resource in enumerate(self.catalogue.resources):
            if self.scenario.starting_resources is not None:
                if resource in self.scenario.starting_resources:
                    rows.append(
                        (
                            {
                                j: option.mission.costs[i] * SCALE
                                for j, option in enumerate(self.options)
                                if option.mission.costs[i]
                            },
                            0,
                            self.scenario.starting_resources[resource] * SCALE,
                        )
                    )
            if resource in self.scenario.minimum_net:
                rows.append(
                    (self.net_rows[i], self.scenario.minimum_net[resource] * SCALE, math.inf)
                )
        if primary is not None:
            primary_weights, score = primary
            rows.append(
                (
                    {
                        j: sum(
                            primary_weights[r] * value
                            for r, value in zip(self.catalogue.resources, option.net)
                        )
                        for j, option in enumerate(self.options)
                    },
                    score,
                    score,
                )
            )
        variable_count = len(self.options)
        for point in excluded or []:
            improve = {}
            for i, value in enumerate(point):
                threshold = value + self.quantum[i]
                if threshold > self.upper[i]:
                    continue
                # Exclude everything weakly dominated by this point: improve at least one axis.
                big_m = threshold - self.lower[i]
                coefficients = dict(self.net_rows[i])
                coefficients[variable_count] = -big_m
                rows.append((coefficients, self.lower[i], math.inf))
                improve[variable_count] = 1
                variable_count += 1
            if not improve:
                return None
            rows.append((improve, 1, math.inf))
        row_indices, column_indices, values = [], [], []
        for i, (coefficients, _, _) in enumerate(rows):
            for j, value in coefficients.items():
                row_indices.append(i)
                column_indices.append(j)
                values.append(value)
        matrix = csc_matrix(
            (values, (row_indices, column_indices)), shape=(len(rows), variable_count), dtype=float
        )
        objective = [
            -sum(weights[r] * value for r, value in zip(self.catalogue.resources, option.net))
            / SCALE
            for option in self.options
        ] + [0.0] * (variable_count - len(self.options))
        result = milp(
            np.array(objective),
            integrality=np.ones(variable_count),
            bounds=Bounds(0, 1),
            constraints=LinearConstraint(
                matrix, [row[1] for row in rows], [row[2] for row in rows]
            ),
            options={"mip_rel_gap": 0.0, "time_limit": self.time_limit},
        )
        if result.status == 2:
            return None
        if not result.success:
            raise RuntimeError(f"Optimality not established: {result.message}")
        rounded = np.rint(result.x).astype(int)
        if np.max(np.abs(result.x - rounded)) > 1e-5 or any(
            value not in (0, 1) for value in rounded
        ):
            raise RuntimeError("Solver returned a non-binary allocation")
        for coefficients, lower, upper in rows:
            total = sum(value * int(rounded[j]) for j, value in coefficients.items())
            if not lower <= total <= upper:
                raise RuntimeError("Solver allocation failed exact constraint verification")
        return [option for j, option in enumerate(self.options) if rounded[j]]

    def net(self, options: list[Option]) -> tuple[int, ...]:
        return tuple(
            sum(option.net[i] for option in options) for i in range(len(self.catalogue.resources))
        )

    def frontier(self, limit: int) -> tuple[list[list[Option]], bool]:
        integer(limit, "frontier limit", 1)
        points = []
        solutions = []
        weights = dict.fromkeys(self.catalogue.resources, 1)
        # Positive scalarisation plus dominance exclusions also finds unsupported Pareto points.
        for _ in range(limit):
            solution = self.solve(weights, points)
            if solution is None:
                return solutions, True
            solutions.append(solution)
            points.append(self.net(solution))
        return solutions, False

    def describe(self, options: list[Option]) -> dict:
        costs = {
            r: sum(option.mission.costs[i] for option in options)
            for i, r in enumerate(self.catalogue.resources)
        }
        rewards = {
            r: number(sum(option.reward for option in options if option.mission.resource == r))
            for r in self.catalogue.resources
        }
        return {
            "comrades_used": sum(option.comrades for option in options),
            "upfront_costs": costs,
            "gross_rewards": rewards,
            "net": {
                r: number(value) for r, value in zip(self.catalogue.resources, self.net(options))
            },
            "allocations": [
                {
                    "name": option.mission.name,
                    "comrades": option.comrades,
                    "extra_comrades": option.comrades - option.mission.minimum,
                    "expert": None
                    if option.expert is None
                    else {
                        "resource": option.expert[0],
                        "tier": option.expert[1],
                    },
                    "reward": {option.mission.resource: number(option.reward)},
                }
                for option in options
            ],
        }


def number(hundredths: int) -> int | float:
    return hundredths // SCALE if hundredths % SCALE == 0 else hundredths / SCALE


def analyse(optimiser: Optimiser, profiles: list[str] | None, frontier: bool, limit: int) -> dict:
    scenario = optimiser.scenario
    report = {
        "schema_version": 1,
        "reward_precision": "Nominal formula amounts; actual in-game rounding is unverified.",
        "scenario": {
            "comrades": scenario.comrades,
            "experts": {
                r: {
                    tier: count
                    for (resource, tier), count in scenario.experts.items()
                    if resource == r
                }
                for r in optimiser.catalogue.resources
            },
            "starting_resources": scenario.starting_resources,
            "minimum_net": scenario.minimum_net,
        },
        "mode": "frontier" if frontier else "profiles",
        "solutions": [],
    }
    if frontier:
        solutions, complete = optimiser.frontier(limit)
        report["enumeration_complete"] = complete
        report["limit"] = limit
        report["solutions"] = [optimiser.describe(solution) for solution in solutions]
    else:
        for name in profiles or list(scenario.profiles):
            if name not in scenario.profiles:
                raise ValueError(f"Unknown profile: {name}")
            weights = scenario.profiles[name]
            solution = optimiser.solve(weights)
            if solution is None:
                raise ValueError("No feasible dispatch under the scenario constraints")
            report["solutions"].append(
                {
                    "profile": name,
                    "weights": weights,
                    **optimiser.describe(solution),
                }
            )
        report["enumeration_complete"] = False
    if not report["solutions"]:
        raise ValueError("No feasible dispatch under the scenario constraints")
    return report


def print_table(report: dict, resources: tuple[str, ...]) -> None:
    print(report["reward_precision"])
    print("Net gains include all costs; negative values consume existing stock.")
    if report["mode"] == "profiles":
        print("Representative supported Pareto optima, not the complete frontier.")
        if any(0 in solution["weights"].values() for solution in report["solutions"]):
            print("Zero-weight resources only break ties; the primary optimum is preserved.")
    else:
        status = "complete" if report["enumeration_complete"] else "not established (limit reached)"
        print(f"Frontier enumeration: {status}.")
    print()
    table = Table(title="Net resource gains", box=box.ASCII)
    table.add_column("Combination", overflow="fold")
    table.add_column("Comrades", justify="right", no_wrap=True)
    for resource in resources:
        table.add_column(resource.capitalize(), justify="right", no_wrap=True)
    for i, solution in enumerate(report["solutions"], 1):
        table.add_row(
            solution.get("profile", str(i)),
            str(solution["comrades_used"]),
            *(f"{solution['net'][r]:,}" for r in resources),
        )
    Console(markup=False, highlight=False, color_system=None).print(table)
    for i, solution in enumerate(report["solutions"], 1):
        print(f"\n{solution.get('profile', str(i))}:")
        print(
            "  Upfront: "
            + ", ".join(
                f"{amount:,} {r}" for r, amount in solution["upfront_costs"].items() if amount
            )
        )
        for allocation in solution["allocations"]:
            expert = allocation["expert"]
            bonus = "" if expert is None else f", tier {expert['tier']} {expert['resource']} expert"
            print(f"  {allocation['name']}: {allocation['comrades']} comrades{bonus}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Optimise simultaneous mission dispatches.")
    parser.add_argument("--missions", type=Path, default=ROOT / "missions.yaml")
    parser.add_argument("--scenario", type=Path, default=ROOT / "scenario.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--profile", action="append", help="Profile name; repeat to select several")
    mode.add_argument(
        "--frontier", action="store_true", help="Enumerate distinct Pareto net vectors"
    )
    parser.add_argument(
        "--limit", type=int, default=20, help="Maximum frontier points (default: 20)"
    )
    parser.add_argument(
        "--time-limit", type=int, default=60, help="Seconds per solver call (default: 60)"
    )
    parser.add_argument("--format", choices=["table", "json"], default="table")
    args = parser.parse_args()
    try:
        integer(args.limit, "frontier limit", 1)
        integer(args.time_limit, "time limit", 1)
        catalogue = load_catalogue(args.missions)
        scenario = load_scenario(args.scenario, catalogue)
        report = analyse(
            Optimiser(catalogue, scenario, args.time_limit), args.profile, args.frontier, args.limit
        )
    except (OSError, KeyError, ValueError, yaml.YAMLError, RuntimeError) as error:
        parser.exit(2, f"error: {error}\n")
    if args.format == "json":
        json.dump(report, sys.stdout, indent=2)
        print()
    else:
        print_table(report, catalogue.resources)


if __name__ == "__main__":
    main()
