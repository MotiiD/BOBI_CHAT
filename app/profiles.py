"""Named profiles for web mode: one separate chat history per person.

The desktop window has exactly one user -- whoever is sitting at the machine --
so it keeps the single `client_id` from config.json and never comes near this
module. A web server on the LAN does not: two people opening the same URL must
not land in each other's conversations.

Each profile gets its own `Api`, which is the whole isolation mechanism:

  * its own history folder (`history/<profile_id>/`), so transcripts never mix
  * its own `client_id` -- the profile's id -- so the QUEUE routes replies
    correctly for free. The server echoes `client_id` back on every response,
    and `Api.poll_response()` ignores (without deleting) anything addressed to
    someone else. That contract already existed for multiple app installs;
    profiles are just more of the same clients.

The queue folders stay shared. Two profiles talking at once are two clients
talking at once, which the server has always handled.
"""

import json
import os
import uuid
from datetime import datetime, timezone

from api import Api

# The registry itself, beside the per-profile folders it describes.
INDEX_NAME = "profiles.json"

MAX_NAME = 40


def normalise(name):
    """The stored form of a name: trimmed, and capped at MAX_NAME."""
    return (name or "").strip()[:MAX_NAME]


class Profiles:
    def __init__(self, history_root, make_api=None, log=None):
        self.history_root = history_root
        self._log = log or (lambda message: None)
        # Injectable so tests can watch what gets built without a real Api.
        self._make_api = make_api or self._build_api
        self._index_path = os.path.join(history_root, INDEX_NAME)
        self._apis = {}
        os.makedirs(history_root, exist_ok=True)
        self._profiles = self._read_index()

    # -- The index --

    def _read_index(self):
        try:
            with open(self._index_path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return []
        profiles = data.get("profiles") if isinstance(data, dict) else None
        return [p for p in (profiles or []) if isinstance(p, dict) and p.get("id")]

    def _write_index(self):
        tmp = self._index_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"profiles": self._profiles}, handle, indent=2)
            os.replace(tmp, self._index_path)
        except OSError as exc:
            self._log(f"Could not write the profile list: {exc}")

    # -- Public surface --

    def list(self):
        """Every profile, newest last, with a cheap transcript count.

        The count is what makes the picker readable when someone forgot which
        name they used: "Matvey, 14 chats" is recognisable, a bare name is not.
        """
        listed = []
        for profile in self._profiles:
            listed.append(
                {
                    "id": profile["id"],
                    "name": profile.get("name", "Unnamed"),
                    "created_at": profile.get("created_at", ""),
                    "session_count": self._count_sessions(profile["id"]),
                }
            )
        return listed

    def create(self, name):
        name = normalise(name)
        if not name:
            return None

        profile = {
            "id": str(uuid.uuid4()),
            "name": name,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self._profiles.append(profile)
        self._write_index()
        os.makedirs(self._history_dir(profile["id"]), exist_ok=True)
        return {**profile, "session_count": 0}

    def exists(self, profile_id):
        return any(p["id"] == profile_id for p in self._profiles)

    def api_for(self, profile_id):
        """The Api this profile talks through, or None if it is not a profile.

        Built once and kept: an Api holds the loaded transcripts and the set of
        requests it is waiting on, so rebuilding it per HTTP call would drop
        every in-flight request on the floor.
        """
        if not self.exists(profile_id):
            return None
        if profile_id not in self._apis:
            self._apis[profile_id] = self._make_api(profile_id)
        return self._apis[profile_id]

    # -- Internals --

    def _history_dir(self, profile_id):
        return os.path.join(self.history_root, profile_id)

    def _count_sessions(self, profile_id):
        try:
            return sum(
                1
                for name in os.listdir(self._history_dir(profile_id))
                if name.endswith(".json")
            )
        except OSError:
            return 0

    def _build_api(self, profile_id):
        raise NotImplementedError(
            "Profiles needs a make_api callable; app/main.py supplies one"
        )


def api_factory(requests_dir, responses_dir, history_root, request_timeout, log):
    """Build the `make_api` callable Profiles hands each new profile.

    The profile's id doubles as its client_id -- see this module's docstring.
    """

    def make_api(profile_id):
        return Api(
            requests_dir,
            responses_dir,
            profile_id,
            os.path.join(history_root, profile_id),
            request_timeout=request_timeout,
            log=log,
        )

    return make_api
