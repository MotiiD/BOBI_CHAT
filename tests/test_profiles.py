"""Tests for app/profiles.py -- the per-person histories behind web mode.

The registry is tested directly here; test_remote_server.py covers it as
reached over HTTP.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import profiles as profiles_module
from profiles import INDEX_NAME, Profiles


class ProfilesTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.history = os.path.join(self.tmpdir, "history")
        self.built = []

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def make(self):
        """A registry whose Apis are stand-ins, so these tests stay about the
        registry rather than about the queue."""
        def fake_api(profile_id):
            self.built.append(profile_id)
            return f"api-for-{profile_id}"

        return Profiles(self.history, make_api=fake_api)


class TestCreateAndList(ProfilesTestCase):
    def test_starts_empty(self):
        self.assertEqual(self.make().list(), [])

    def test_created_profile_is_listed(self):
        registry = self.make()
        created = registry.create("Matvey")
        listed = registry.list()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["name"], "Matvey")
        self.assertEqual(listed[0]["id"], created["id"])

    def test_ids_are_unique_even_for_the_same_name(self):
        registry = self.make()
        first = registry.create("Sam")
        second = registry.create("Sam")
        self.assertNotEqual(first["id"], second["id"])

    def test_blank_name_is_refused(self):
        registry = self.make()
        self.assertIsNone(registry.create("   "))
        self.assertIsNone(registry.create(""))
        self.assertEqual(registry.list(), [])

    def test_long_name_is_truncated_not_rejected(self):
        registry = self.make()
        created = registry.create("x" * 200)
        self.assertEqual(len(created["name"]), profiles_module.MAX_NAME)

    def test_name_is_stripped(self):
        self.assertEqual(self.make().create("  Dana  ")["name"], "Dana")


class TestPersistence(ProfilesTestCase):
    def test_profiles_survive_a_restart(self):
        first = self.make()
        created = first.create("Matvey")

        reopened = self.make()
        self.assertEqual([p["id"] for p in reopened.list()], [created["id"]])

    def test_index_is_written_where_the_folders_are(self):
        registry = self.make()
        registry.create("Matvey")
        with open(os.path.join(self.history, INDEX_NAME), encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["profiles"][0]["name"], "Matvey")

    def test_a_corrupt_index_does_not_take_the_server_down(self):
        # Better an empty picker the user can create a profile in than a
        # server that refuses to start.
        os.makedirs(self.history, exist_ok=True)
        with open(os.path.join(self.history, INDEX_NAME), "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        self.assertEqual(self.make().list(), [])

    def test_entries_without_an_id_are_dropped(self):
        os.makedirs(self.history, exist_ok=True)
        with open(os.path.join(self.history, INDEX_NAME), "w", encoding="utf-8") as f:
            json.dump({"profiles": [{"name": "no id"}, "not even a dict"]}, f)
        self.assertEqual(self.make().list(), [])


class TestApiPerProfile(ProfilesTestCase):
    def test_unknown_profile_has_no_api(self):
        self.assertIsNone(self.make().api_for("nope"))

    def test_api_is_built_once_and_reused(self):
        registry = self.make()
        profile = registry.create("Matvey")["id"]

        first = registry.api_for(profile)
        second = registry.api_for(profile)
        self.assertIs(first, second)
        self.assertEqual(self.built, [profile])

    def test_each_profile_gets_its_own_api(self):
        registry = self.make()
        a = registry.create("A")["id"]
        b = registry.create("B")["id"]
        self.assertNotEqual(registry.api_for(a), registry.api_for(b))
        self.assertEqual(sorted(self.built), sorted([a, b]))


class TestRealApiWiring(ProfilesTestCase):
    """The factory app/main.py actually passes in."""

    def setUp(self):
        super().setUp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        os.makedirs(self.requests_dir)
        os.makedirs(self.responses_dir)
        self.registry = Profiles(
            self.history,
            make_api=profiles_module.api_factory(
                self.requests_dir, self.responses_dir, self.history, 180, None
            ),
        )

    def test_client_id_is_the_profile_id(self):
        # The queue routes on client_id, so this is what keeps two profiles'
        # replies from landing in each other's transcripts.
        profile = self.registry.create("Matvey")["id"]
        self.assertEqual(self.registry.api_for(profile).client_id, profile)

    def test_history_folder_is_per_profile(self):
        profile = self.registry.create("Matvey")["id"]
        api = self.registry.api_for(profile)
        self.assertEqual(api.history_dir, os.path.join(self.history, profile))

    def test_session_count_reflects_real_transcripts(self):
        profile = self.registry.create("Matvey")["id"]
        api = self.registry.api_for(profile)
        api.new_session()
        api.new_session()
        self.assertEqual(self.registry.list()[0]["session_count"], 2)

    def test_a_profile_with_no_chats_counts_zero(self):
        self.registry.create("Fresh")
        self.assertEqual(self.registry.list()[0]["session_count"], 0)


if __name__ == "__main__":
    unittest.main()
