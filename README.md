# Crimson Desert mission optimisation

`missions.yaml` contains the mission catalogue, integer costs and base rewards, staffing ranges, and shared rules. `scenario.yaml` contains the available comrades, expert roster, optional starting resource budgets, optional minimum net gains, and example trade-off preferences. The missions in `missions.yaml` are extracted from the game files; see [Updating missions from game data](#updating-missions-from-game-data). `missions.md` is the original hand transcription, kept for reference; use the YAML for calculations.

Mission names are unique. Extracted names take the form `Location (Category)`; where a location has more than one dispatch of that category, the extra item the variant also rewards is appended, such as `Redtree Forest (Farming), Rosebay`. Staffing is a range such as `8-10` or a fixed integer such as `2`. Costs and rewards map resource names to amounts:

Missions unlock as the game progresses, so each one has an `available` flag. The optimiser only considers missions marked `available: true`; unavailable missions are still validated. Set the flag to `true` when a mission unlocks.

```yaml
- name: Tinkerton Dig Site (Strengthening)
  available: true
  comrades: 8-10
  costs: { provisions: 450 }
  reward: { funds: 10800 }
```

## Running the analysis

Use Python through [uv](https://docs.astral.sh/uv/). Dependencies are recorded in `pyproject.toml` and `uv.lock`.

```bash
uv run optimise.py
uv run optimise.py --profile funds-emphasis --profile provisions-emphasis
uv run optimise.py --profile funds-provisions-timber-stone --profile provisions-timber-stone
uv run optimise.py --format json
uv run optimise.py --scenario another-scenario.yaml
```

The default analysis returns eight representative [Pareto-optimal combinations](#what-pareto-optimal-means). Each maximises an explicitly weighted sum of net resource gains. There is no single best combination without a preference between resources.

Weights are analysis preferences, not in-game exchange rates. `equal-unit-weights` treats one unit of every resource equally. `funds-provisions-timber-stone` gives those four resources equal weight and ignores weapons in the primary objective. `provisions-timber-stone` gives those three resources equal weight and ignores funds and weapons in the primary objective. Missions rewarding ignored resources remain available, and losses in those resources are still reported and constrained by any configured budgets or minimum net gains.

The `*-emphasis` profiles give one resource 100 times the weight of each other resource. These are emphasis profiles, not strict lexicographic priorities. Every resource needs a non-negative integer weight, and at least one weight must be positive. When a profile has zero weights, a second solve fixes its primary score exactly and maximises total net gains across all resources to break ties. This preserves Pareto optimality without sacrificing the chosen objective. Weighted profiles do not necessarily find every Pareto-optimal trade-off.

Each result includes mission staffing and bonus expert assignments, total comrades used, upfront costs, gross rewards, and net gains. Negative net gains consume existing stock. Unlisted bonus experts may still fill ordinary staffing slots: their headcount counts, but their expertise adds no further bonus.

The default output is an ASCII terminal table with right-aligned numbers and profile names that wrap to fit the terminal width. Use `--format json` for machine-readable output.

## Updating missions from game data

`extract_missions.py` reads the dispatch missions directly from the game's archives and rewrites the `missions:` section of `missions.yaml`. Everything above that section, including the rules and their comments, is kept byte for byte. Each mission keeps its `available` flag, matched by name, and missions that are new to the file start unavailable. Run it again after a game update. If a mission you had marked available is no longer in the game data, for example because an update renamed it, the script lists it so you can mark its replacement.

1. Copy the `0008` (game tables) and `0020` (English text) folders from the Crimson Desert install folder into `game_data/`. That folder is ignored by Git.
2. Run the extractor:

```bash
uv run extract_missions.py
uv run extract_missions.py --details game_data/dispatches.json
uv run extract_missions.py --game-dir /path/to/Crimson\ Desert --missions another-catalogue.yaml
```

`--details` also writes every dispatch as JSON, including the ones left out of the catalogue and every item each dispatch drops.

Only dispatches with a guaranteed camp-resource reward are written to the catalogue. Banking dispatches, which pay out gold bars, are omitted because the optimiser has no way to value them. Extra items, such as the milk from a ranch dispatch or the random fish from a fishing dispatch, are also left out of the rewards for the same reason.

The script validates every structure it reads. If a game update changes a file format, it stops with an error naming what changed rather than writing incorrect values. The formats follow [crimson-rs](https://github.com/bbfox0703/crimson-rs), [crimson-desert-unpacker](https://github.com/lazorr410/crimson-desert-unpacker) and [CrimsonDesertTools](https://github.com/MrIkso/CrimsonDesertTools); the docstrings in the script describe each one.

## What Pareto-optimal means

**Pareto-optimal means you cannot gain more of one resource without giving up some of another.** Comparisons use net gains after costs, under the same available comrades, experts, budgets, and minimum net constraints.

If another feasible dispatch produces at least as much of every resource and more of at least one, it **dominates** the original dispatch. The original is not Pareto-optimal because there is a strictly better choice: you can improve a resource without losing anything elsewhere.

Pareto-optimal does **not** mean balanced or best for your preferences. An all-provisions dispatch can be Pareto-optimal if producing timber would reduce provisions. Similarly, giving provisions, timber, and stone equal weights maximises their combined net gain; it does not require producing all three.

The **Pareto frontier** is the set of non-dominated outcomes. It removes strictly worse choices but leaves the genuine trade-offs for you to decide. Profiles express your preferences to select particular points on that frontier; they do not necessarily find every point.

## Changing the scenario

The supplied scenario has 20 comrades, of whom 16 have expertise: four tier-2 funds, two tier-2 provisions, one tier-1 provisions, four tier-2 timber, three tier-2 stone, one tier-1 weapons, and one tier-2 weapons. Experts are part of the total, satisfy minimum staffing, and cannot be assigned to two missions simultaneously. Only expertise matching the mission's reward resource grants a bonus. Bonus expertise is optional, and only one expert bonus applies per mission.

Edit `comrades` and `experts` together when the roster changes. Expert counts must not exceed the total comrades. Use `experts: {}` to model a roster without expert bonuses.

`starting_resources: null` leaves upfront spending unconstrained. To enforce affordability at dispatch, use a mapping:

```yaml
starting_resources:
  funds: 5000
  provisions: 1000
  stone: 200
```

Omitted resources are unconstrained, not zero. Rewards from this dispatch cannot pay its upfront costs, even if the combination has positive net gains.

By default, net losses are allowed and reported. To consider only combinations that preserve all existing resources, set:

```yaml
minimum_net:
  funds: 0
  provisions: 0
  timber: 0
  stone: 0
  weapons: 0
```

Minimum net constraints also accept negative integers to cap acceptable losses. They do not replace upfront budgets.

## Full Pareto frontier

To search beyond the representative profiles:

```bash
uv run optimise.py --frontier --limit 20
uv run optimise.py --frontier --limit 1000 --format json
```

This enumerates distinct Pareto-optimal net resource vectors, not every staffing arrangement producing the same vector. After each optimum, a dominance exclusion requires a subsequent solution to improve at least one resource over each previous point. This can discover unsupported Pareto points that no positive weighted sum would select without exclusions.

Every returned point is Pareto-optimal under the model, even when the search stops early. `enumeration_complete: true` means infeasibility proved there are no remaining vectors. `false` means completeness has not been established, including when the point limit is reached exactly; increase the limit to continue a fresh search. Enumeration may be expensive, and the first points are not a representative sample because the search uses equal unit weights.

The optimiser uses SciPy's HiGHS mixed-integer solver with zero relative optimality gap and verifies the returned allocation against the integer constraints. `--time-limit` sets a per-solve limit in seconds, defaulting to 60; profiles with zero weights use two solves. A timeout or other unproved solve is an error, not a purported optimum.

## Reward assumptions and precision

Bonuses are additive and costs stay fixed:

```text
reward = base_reward * (100 + 20 * extra_comrades + expert_bonus_percent) / 100
net_gain = gross_reward - all_costs_for_that_resource
```

The supplied cumulative expert bonuses are tier 1 at 10%, tier 2 at 40%, and tier 5 at 100%. The tier-5 value follows the original notes; it has not been verified in game. No tier-3 or tier-4 bonus is inferred. Each mission runs at most once per dispatch; different variants at the same location may run together. Duration, repeat dispatches, and replenishment between missions are outside this model.

The Rosebay examples are consistent with additive bonuses and a truncated display. For example, tier 2 with two extra comrades calculates to 12,960 provisions, whilst the game displays 12k. It is not yet known whether the actual payout is rounded or only its display is truncated. The model retains the nominal formula amount, represented internally as integer hundredths; results are conditional on that assumption. It does not treat the displayed 12k as an exact payout.

## YAML editing

The VS Code workspace settings in `.vscode/settings.json` select the Red Hat YAML extension for formatting on save, with two-space indentation, spaces inside mapping braces, a 120-character print width, and preserved prose wrapping. Longer inline mappings may still wrap. These settings apply only to YAML files in this workspace.

## Checks

Ruff and ty are development dependencies installed automatically by `uv run`. Ruff handles linting, import ordering, Python syntax upgrades, and formatting with a 100-character line length. ty checks against Python 3.11, the project's minimum supported version. Both are configured in `pyproject.toml`.

```bash
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run python -m unittest -v
```

Use `uv run ruff check --fix .` and `uv run ruff format .` to apply automatic fixes.
