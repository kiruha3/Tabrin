from dataclasses import dataclass, replace
import unittest

from .sky_field_choice import FieldChoice


@dataclass(frozen=True)
class Item:
    label: str
    public: str
    runtime: tuple
    role: str = "textbox"
    state: str = "empty"
    review: bool = False
    fingerprint: bytes = b""
    rect: tuple = (10, 20, 90, 50)


def field(name, identity):
    return Item(name, name, (42, identity))


class FieldChoiceTests(unittest.TestCase):
    def setUp(self):
        self.first = field("Поле Альфа", 1)
        self.second = field("Поле Бета", 2)
        self.entries = [self.first, self.second]

    def test_choices_expose_only_public_names_in_requested_order(self):
        choice = FieldChoice.from_ids(self.entries, [2, 1])
        self.assertEqual(choice.choices, [
            {"name": "Поле Бета", "current": False},
            {"name": "Поле Альфа", "current": False},
        ])
        self.assertEqual(choice.resolve(self.entries, "#1"), (2, self.second))

    def test_duplicate_names_require_ordinal_and_follow_fresh_order_and_rect(self):
        other = field(self.first.label, 2)
        choice = FieldChoice.from_ids([self.first, other], [1, 2])
        moved = replace(other, rect=(50, 80, 120, 112))
        inserted = replace(field("Кнопка", 3), role="button")
        fresh = [moved, inserted, self.first]

        with self.assertRaises(RuntimeError):
            choice.resolve(fresh, self.first.public)
        index, item = choice.resolve(fresh, " #2 ")
        self.assertEqual(index, 1)
        self.assertIs(item, moved)
        self.assertEqual(item.rect, (50, 80, 120, 112))
        self.assertEqual(choice.resolve(fresh, "#1"), (3, self.first))

    def test_name_is_exact_after_casefold_and_edge_whitespace(self):
        choice = FieldChoice.from_ids([self.first, self.second], [1, 2])
        index, item = choice.resolve([self.second, self.first], "  пОлЕ бЕтА  ")
        self.assertEqual(index, 1)
        self.assertIs(item, self.second)
        for answer in ("Поле", "Бета", "Поле  Бета"):
            with self.subTest(answer=answer), self.assertRaises(RuntimeError):
                choice.resolve(self.entries, answer)

    def test_name_matching_checks_uniqueness_after_normalization(self):
        other = field("  ПОЛЕ АЛЬФА  ", 2)
        entries = [self.first, other]
        choice = FieldChoice.from_ids(entries, [1, 2])
        with self.assertRaises(RuntimeError):
            choice.resolve(entries, "поле альфа")
        self.assertEqual(choice.resolve(entries, "#2"), (2, other))

    def test_replacing_any_candidate_with_same_name_but_new_runtime_is_rejected(self):
        choice = FieldChoice.from_ids(self.entries, [1, 2])
        for index, (old, answer) in enumerate(((self.first, "#2"), (self.second, "#1"))):
            fresh = self.entries.copy()
            fresh[index] = field(old.label, 99)
            with self.subTest(index=index), self.assertRaises(RuntimeError):
                choice.resolve(fresh, answer)
        with self.assertRaises(RuntimeError):
            choice.resolve([self.second], "#2")

    def test_any_candidate_change_in_label_or_eligibility_is_rejected(self):
        choice = FieldChoice.from_ids(self.entries, [1, 2])
        changes = (
            dict(label="Поле Гамма", public="Поле Гамма"),
            dict(label=self.second.label.upper(), public=self.second.public.upper()),
            dict(public="Другая подпись"),
            dict(role="button"),
            dict(state="occupied"),
            dict(state="draft"),
            dict(review=True),
            dict(fingerprint=b"value"),
        )
        for change in changes:
            fresh = [self.first, replace(self.second, **change)]
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                choice.resolve(fresh, "#1")

    def test_selected_runtime_must_be_unique_across_the_observation(self):
        duplicate = replace(self.second, label="Кнопка", public="Кнопка", role="button")
        with self.assertRaises(RuntimeError):
            FieldChoice.from_ids([*self.entries, duplicate], [1, 2])
        choice = FieldChoice.from_ids(self.entries, [1, 2])
        with self.assertRaises(RuntimeError):
            choice.resolve([*self.entries, duplicate], "#1")

    def test_from_ids_rejects_non_editable_hidden_and_invalid_candidates(self):
        changes = (
            dict(runtime=()),
            dict(runtime=(True,)),
            dict(runtime=([],)),
            dict(label="", public=""),
            dict(label=" ", public=" "),
            dict(label="Hidden caption", public="Visible caption"),
            dict(role="button"),
            dict(state="search"),
            dict(state="occupied"),
            dict(review=True),
            dict(fingerprint=b"value"),
        )
        for change in changes:
            entries = [self.first, replace(self.second, **change)]
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                FieldChoice.from_ids(entries, [1, 2])

    def test_ids_are_strict_unique_and_in_bounds(self):
        invalid = (None, "12", [1], [1, 1], [0, 2], [-1, 2], [1, 3], [True, 2], [1, 2.0], [1, "2"])
        for ids in invalid:
            with self.subTest(ids=ids), self.assertRaises(RuntimeError):
                FieldChoice.from_ids(self.entries, ids)

    def test_candidate_count_limit(self):
        entries = [field(f"Поле {number}", number) for number in range(1, 10)]
        self.assertEqual(len(FieldChoice.from_ids(entries, range(1, 9)).choices), 8)
        with self.assertRaises(RuntimeError):
            FieldChoice.from_ids(entries, range(1, 10))

    def test_error_does_not_repeat_answers_or_hidden_captions(self):
        choice = FieldChoice.from_ids(self.entries, [1, 2])
        answer = "SYNTHETIC_ANSWER"
        for invalid in ("", " ", "#0", "#3", "#02", "#２", 2, None, answer):
            with self.subTest(answer=invalid), self.assertRaises(RuntimeError) as caught:
                choice.resolve(self.entries, invalid)
            self.assertNotIn(answer, str(caught.exception))

        hidden = "SYNTHETIC_HIDDEN"
        with self.assertRaises(RuntimeError) as caught:
            FieldChoice.from_ids([self.first, replace(self.second, label=hidden)], [1, 2])
        self.assertNotIn(hidden, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
