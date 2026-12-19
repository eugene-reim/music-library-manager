import unittest

from catalog_core import classify_version


class EnglishVersionClassifierTests(unittest.TestCase):
    def assert_version(self, title, version_type, base_title, flags=None):
        result = classify_version(title)
        self.assertEqual(result["version_type"], version_type, title)
        self.assertEqual(result["base_title"], base_title, title)
        if flags is not None:
            self.assertEqual(sorted(result["flags"]), sorted(flags), (title, result))

    def test_normal_titles_are_not_classified_as_versions(self):
        for title in (
            "Live Fast",
            "Live Without a System",
            "Cover Me",
            "Under Cover",
            "Acoustic Hearts",
            "Extended Family",
            "Instrumental Love",
            "The Remaster",
        ):
            self.assertEqual(classify_version(title)["version_type"], "original", title)
            self.assertEqual(classify_version(title)["flags"], [], title)

    def test_parenthetical_normal_words_are_not_classified_or_stripped(self):
        for title in ("Song (Alive)", "Song (Discovery)", "Song (Recover)", "Song (Каверзный случай)"):
            result = classify_version(title)
            self.assertEqual(result["version_type"], "original", title)
            self.assertEqual(result["flags"], [], title)
            self.assertEqual(result["base_title"], title, title)

    def test_bracketed_and_dashed_ambiguous_markers_are_versions(self):
        self.assert_version("Song (Acoustic)", "acoustic", "Song", ["acoustic"])
        self.assert_version("Song - Acoustic", "acoustic", "Song", ["acoustic"])
        self.assert_version("Song (Live at Wembley)", "live", "Song", ["live"])
        self.assert_version("Song - Live", "live", "Song", ["live"])
        self.assert_version("Song (Instrumental)", "instrumental", "Song", ["instrumental"])
        self.assert_version("Song (Extended Mix)", "extended", "Song", ["extended"])
        self.assert_version("Song (Remastered)", "remaster", "Song", ["remaster"])
        self.assert_version("Song - Remastered 2011", "remaster", "Song", ["remaster"])
        self.assert_version("Song (Cover)", "cover", "Song", ["cover"])

    def test_version_word_context_is_classified_and_stripped(self):
        for title, expected_type, expected_flag in (
            ("Song Acoustic Version", "acoustic", "acoustic"),
            ("Song Live Version", "live", "live"),
            ("Song Extended Version", "extended", "extended"),
            ("Song Cover Version", "cover", "cover"),
        ):
            result = classify_version(title)
            self.assertEqual(result["version_type"], expected_type, title)
            self.assertEqual(result["flags"], [expected_flag], title)
            self.assertEqual(result["base_title"], "Song", title)

    def test_trailing_markers_and_unicode_dashes_are_stripped(self):
        cases = (
            ("Song Remastered 2011", "remaster", "Song", ["remaster"]),
            ("Song Slowed", "slowed", "Song", ["slowed"]),
            ("Song \u2013 Live", "live", "Song", ["live"]),
            ("Song \u2014 Live", "live", "Song", ["live"]),
        )
        for title, expected_type, expected_base, expected_flags in cases:
            self.assert_version(title, expected_type, expected_base, expected_flags)

    def test_unambiguous_english_markers_are_classified(self):
        self.assert_version("Vertigo (AK Remix)", "remix", "Vertigo", ["remix"])
        self.assert_version("EMPTY FUNK (Slowed)", "slowed", "EMPTY FUNK", ["slowed"])
        self.assert_version("REVENGE - Super Slowed", "slowed", "REVENGE", ["slowed"])
        self.assert_version("Song (Slowed + Reverb)", "slowed", "Song", ["slowed"])
        self.assert_version("Song (Sped Up)", "sped_up", "Song", ["sped_up"])
        self.assert_version("Song (Nightcore)", "sped_up", "Song", ["sped_up"])
        self.assert_version("A Million on My Soul (Radio Edit)", "radio_edit", "A Million on My Soul", ["radio_edit"])
        self.assert_version("Song (Bass Boosted)", "bass_boosted", "Song", ["bass_boosted"])
        self.assert_version("Song (8D Audio)", "8d", "Song", ["8d"])
        self.assert_version("Oceans (Shalom Margaret Cover) - Lofi Remix", "remix", "Oceans", ["remix", "cover"])


class RussianVersionClassifierTests(unittest.TestCase):
    def assert_version(self, title, version_type, base_title, flags=None):
        result = classify_version(title)
        self.assertEqual(result["version_type"], version_type, title)
        self.assertEqual(result["base_title"], base_title, title)
        if flags is not None:
            self.assertEqual(sorted(result["flags"]), sorted(flags), (title, result))

    def test_normal_russian_titles_are_not_classified_as_versions(self):
        for title in (
            "Концерт для скрипки",
            "Акустический дождь",
            "Живой город",
            "Расширенный горизонт",
            "Каверзный случай",
            "Ремастер любви",
        ):
            self.assertEqual(classify_version(title)["version_type"], "original", title)
            self.assertEqual(classify_version(title)["flags"], [], title)

    def test_real_russian_markers_are_classified_and_base_title_is_stripped(self):
        self.assert_version("Апрель (акустика)", "acoustic", "Апрель", ["acoustic"])
        self.assert_version("Песня (Ремикс)", "remix", "Песня", ["remix"])
        self.assert_version("Песня - Радио версия", "radio_edit", "Песня", ["radio_edit"])
        self.assert_version("Песня (Живое исполнение)", "live", "Песня", ["live"])
        self.assert_version("Песня - Концертная запись", "live", "Песня", ["live"])
        self.assert_version("Песня (Инструментал)", "instrumental", "Песня", ["instrumental"])
        self.assert_version("Песня (Минусовка)", "instrumental", "Песня", ["instrumental"])
        self.assert_version("Песня (Замедленная)", "slowed", "Песня", ["slowed"])
        self.assert_version("Песня (Ускоренная)", "sped_up", "Песня", ["sped_up"])
        self.assert_version("Песня (Ремастер 2020)", "remaster", "Песня", ["remaster"])
        self.assert_version("Песня (Расширенная версия)", "extended", "Песня", ["extended"])
        self.assert_version("Песня Расширенная версия", "extended", "Песня", ["extended"])
        self.assert_version("Песня (Кавер-версия)", "cover", "Песня", ["cover"])
        self.assert_version("Песня (Акустика, slowed)", "slowed", "Песня", ["acoustic", "slowed"])


if __name__ == "__main__":
    unittest.main()
