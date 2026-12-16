from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tkkgdownloader.cli import main, parse_episode_spec
from tkkgdownloader.episodes import Episode


class EpisodeRangeTests(unittest.TestCase):
    def test_single_episode(self):
        self.assertEqual(parse_episode_spec("125"), [125])

    def test_ascending_range(self):
        self.assertEqual(parse_episode_spec("1-3"), [1, 2, 3])

    def test_descending_range(self):
        self.assertEqual(parse_episode_spec("3-1"), [3, 2, 1])

    def test_range_is_inclusive_in_both_directions(self):
        self.assertEqual(parse_episode_spec("3-3"), [3])
        self.assertEqual(parse_episode_spec("5-2"), [5, 4, 3, 2])

    def test_invalid_ranges(self):
        for value in ("0", "0-2", "2-0", "1-", "a", "1-2-3", "1-501", "501-1"):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    parse_episode_spec(value)

    def test_range_limit_is_500_episodes(self):
        self.assertEqual(len(parse_episode_spec("1-500")), 500)
        self.assertEqual(len(parse_episode_spec("500-1")), 500)

    def test_spotisaver_processes_ranges_sequentially_in_requested_order(self):
        catalog = {
            number: Episode(number, f"Episode {number}")
            for number in (1, 2, 3)
        }
        settings = {
            "provider": "spotisaver",
            "output_dir": Path("output"),
            "show_browser": False,
            "mute_browser_audio": True,
            "queue_retry_interval_seconds": 25,
            "queue_reload_after_retries": 5,
            "zip_download_retries": 3,
        }

        with (
            patch("tkkgdownloader.cli.load_config", return_value={}),
            patch("tkkgdownloader.cli.resolve_settings", return_value=settings),
            patch("tkkgdownloader.cli.fetch_catalog", return_value=catalog),
            patch("tkkgdownloader.cli.download_episode_spotisaver") as download,
            patch("builtins.print"),
        ):
            download.side_effect = lambda episode, *args, **kwargs: Path(f"{episode.number}.mp3")
            for range_spec, expected_order in (("1-3", [1, 2, 3]), ("3-1", [3, 2, 1])):
                with self.subTest(range_spec=range_spec):
                    download.reset_mock()
                    with patch.object(sys, "argv", ["tkkg", range_spec, "--provider", "spotisaver"]):
                        result = main()
                    self.assertEqual(result, 0)
                    self.assertEqual(
                        [entry.args[0].number for entry in download.call_args_list],
                        expected_order,
                    )


if __name__ == "__main__":
    unittest.main()
