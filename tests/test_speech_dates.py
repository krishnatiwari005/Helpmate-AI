from __future__ import annotations

import unittest

from src.voice_agent.groq import format_dates_for_speech


class SpeechDateFormattingTests(unittest.TestCase):
    def test_iso_dates_are_spoken_naturally(self) -> None:
        examples = {
            "2027-01-01": "January first, twenty twenty-seven",
            "2027-01-13": "January thirteenth, twenty twenty-seven",
            "2027-02-05": "February fifth, twenty twenty-seven",
            "2027-12-25": "December twenty-fifth, twenty twenty-seven",
            "2028-03-21": "March twenty-first, twenty twenty-eight",
        }
        for value, spoken in examples.items():
            with self.subTest(value=value):
                self.assertEqual(format_dates_for_speech(value), spoken)

    def test_slash_dates_and_leap_day(self) -> None:
        self.assertEqual(
            format_dates_for_speech("Reminder: 02/29/2028."),
            "Reminder: February twenty-ninth, twenty twenty-eight.",
        )
        self.assertEqual(
            format_dates_for_speech("2028/03/21"),
            "March twenty-first, twenty twenty-eight",
        )

    def test_invalid_dates_and_non_dates_are_unchanged(self) -> None:
        text = "2027-02-29, 555-123-4567, task 20270101, ID 42"
        self.assertEqual(format_dates_for_speech(text), text)

    def test_timestamps_and_already_spoken_dates_are_unchanged(self) -> None:
        text = "2027-01-01T12:30:00Z; January first, twenty twenty-seven"
        self.assertEqual(format_dates_for_speech(text), text)

    def test_early_years_use_cardinal_numbers(self) -> None:
        self.assertEqual(
            format_dates_for_speech("2005-03-02"),
            "March second, two thousand five",
        )


if __name__ == "__main__":
    unittest.main()
