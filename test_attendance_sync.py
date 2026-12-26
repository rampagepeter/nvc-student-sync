import base64
import unittest

from attendance.sync import IdentityResolver, _decode_text, _normalize_name


class AttendanceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.entities = [
            {
                "key": "student:u1",
                "kind": "student",
                "user_id": "u1",
                "name": "郭佳佳",
                "aliases": ["佳佳旁听", "佳佳"],
                "open_ids": ["known-student"],
            },
            {
                "key": "excluded:sabrina",
                "kind": "excluded",
                "name": "Sabrina",
                "aliases": ["Sabrina"],
                "open_ids": [],
            },
            {
                "key": "excluded:sabrina-li",
                "kind": "excluded",
                "name": "Sabrina Li",
                "aliases": ["Sabrina Li"],
                "open_ids": [],
            },
        ]

    def test_decodes_base64_display_name(self):
        encoded = base64.b64encode("静湖-lesley".encode("utf-8")).decode("ascii")
        self.assertEqual(_decode_text(encoded), "静湖-lesley")

    def test_keeps_plain_display_name(self):
        self.assertEqual(_decode_text("John Kinyon"), "John Kinyon")

    def test_normalizes_mixed_name(self):
        self.assertEqual(_normalize_name("佳佳 Jia-Jia（旁听）"), "佳佳jiajia旁听")

    def test_known_open_id_wins(self):
        resolver = IdentityResolver(self.entities, {})
        match = resolver.resolve({"open_id": "known-student", "user_name": "完全不同的昵称"})
        self.assertEqual(match.entity.user_id, "u1")
        self.assertEqual(match.source, "open_id")

    def test_unique_student_alias_matches(self):
        resolver = IdentityResolver(self.entities, {})
        match = resolver.resolve({"open_id": "new-student", "user_name": "佳佳 Jia Jia 旁听"})
        self.assertEqual(match.entity.user_id, "u1")
        self.assertEqual(resolver.learned_mapping()["new-student"], "student:u1")

    def test_ambiguous_excluded_names_are_still_safe_to_exclude(self):
        resolver = IdentityResolver(self.entities, {})
        match = resolver.resolve({"open_id": "new-staff", "user_name": "Sabrina Li"})
        self.assertEqual(match.entity.kind, "excluded")

    def test_unknown_member_is_not_guessed(self):
        resolver = IdentityResolver(self.entities, {})
        match = resolver.resolve({"open_id": "new-person", "user_name": "完全陌生的人"})
        self.assertIsNone(match.entity)


if __name__ == "__main__":
    unittest.main()
