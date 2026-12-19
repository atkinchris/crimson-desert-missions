import tempfile
import unittest
from pathlib import Path

import yaml

from extract_missions import (
    ROOT,
    Dispatch,
    Drop,
    FormatError,
    decrypt,
    hashlittle,
    mission_names,
    missions_yaml,
    update_catalogue,
)


def dispatch(location, category="Farming", reward=None, extra=None):
    drops = [Drop(extra, extra, None, 5, 5, 1.0)] if extra else []
    return Dispatch(
        location,
        "Node",
        "Provisions",
        category,
        "provisions",
        "2-4",
        {"funds": 900},
        reward or {"provisions": 900},
        drops,
    )


class FormatTests(unittest.TestCase):
    def test_hash_and_decryption_match_crimson_rs_known_answers(self):
        self.assertEqual(hashlittle(b""), 0xDEBA1DCD)
        self.assertEqual(
            decrypt(b"crimson-rs chacha20 kat", bytes([2, 14, 97]), "icon.dds").hex(),
            "40e0cd2b1b83f372256ec77d6d5e91447c7265bb402ba9",
        )


class OutputTests(unittest.TestCase):
    def test_missions_are_ordered_by_reward_resource_then_name(self):
        output = missions_yaml(
            [
                dispatch("beighen", reward={"timber": 1}),
                dispatch("Capra"),
                dispatch("Azerian", reward={"funds": 1}),
                dispatch("arboria"),
            ],
            ["funds", "provisions", "timber"],
            set(),
        )
        self.assertEqual(
            [m["name"] for m in yaml.safe_load(output)["missions"]],
            ["Azerian (Farming)", "arboria (Farming)", "Capra (Farming)", "beighen (Farming)"],
        )

    def test_variants_are_named_by_their_extra_item_then_their_reward(self):
        names = mission_names(
            [
                dispatch("Farm"),
                dispatch("Farm", extra="Milk"),
                dispatch("Ranch", reward={"provisions": 1000}),
                dispatch("Ranch", reward={"provisions": 1200}),
                dispatch("Dock", category="Fishing"),
            ]
        )
        self.assertEqual(
            names,
            [
                "Farm (Farming)",
                "Farm (Farming), Milk",
                "Ranch (Farming), 1000 provisions",
                "Ranch (Farming), 1200 provisions",
                "Dock (Fishing)",
            ],
        )

    def test_update_replaces_only_the_missions_section(self):
        original = (ROOT / "missions.yaml").read_text()
        header = original[: original.index("missions:")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missions.yaml"
            path.write_text(original)
            update_catalogue(path, [dispatch("Bounty's Net", reward={"provisions": 480})])
            updated = path.read_text()
            self.assertTrue(updated.startswith(header))
            self.assertEqual(
                yaml.safe_load(updated)["missions"],
                [
                    {
                        "name": "Bounty's Net (Farming)",
                        "available": False,
                        "comrades": "2-4",
                        "costs": {"funds": 900},
                        "reward": {"provisions": 480},
                    }
                ],
            )

            path.write_text(updated.replace("available: false", "available: true"))
            missing = update_catalogue(path, [dispatch("Bounty's Net"), dispatch("Farm")])
            self.assertEqual(missing, [])
            self.assertEqual(
                [(m["name"], m["available"]) for m in yaml.safe_load(path.read_text())["missions"]],
                [("Bounty's Net (Farming)", True), ("Farm (Farming)", False)],
            )
            self.assertEqual(update_catalogue(path, [dispatch("Farm")]), ["Bounty's Net (Farming)"])

            path.write_text(original + "extra: 1\n")
            with self.assertRaisesRegex(FormatError, "must be the last"):
                update_catalogue(path, [dispatch("Farm")])


@unittest.skipUnless((ROOT / "game_data" / "0008").is_dir(), "game data not present")
class GameDataTests(unittest.TestCase):
    def test_extraction_matches_spot_checks_from_the_game(self):
        from extract_missions import Archive, extract_dispatches, read_english_text

        text = read_english_text(Archive(ROOT / "game_data" / "0020"))
        dispatches = extract_dispatches(Archive(ROOT / "game_data" / "0008"), text)
        azerian = next(d for d in dispatches if d.location == "Azerian Manor")
        self.assertEqual(
            (azerian.comrades, azerian.costs, azerian.reward),
            ("5-7", {"provisions": 240}, {"funds": 5500}),
        )


if __name__ == "__main__":
    unittest.main()
