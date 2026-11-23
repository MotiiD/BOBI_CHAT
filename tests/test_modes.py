"""Tests for the `web_mode` split in app/main.py.

main.py is the one file that decides whether this process becomes a desktop
window or a server, and it was previously untested because importing it pulls
in pywebview and opening a window is not something a test suite may do. Both
problems are solved the same way: a stand-in `webview` module, so "did it try
to open a window?" becomes an assertion instead of a window.
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP_DIR)


class FakeWebview(types.ModuleType):
    """Enough of pywebview to answer "was a window opened, and with what?"."""

    def __init__(self):
        super().__init__("webview")
        self.windows = []
        self.started = False

    def create_window(self, title, **kwargs):
        self.windows.append({"title": title, **kwargs})

    def start(self, **kwargs):
        self.started = True


# Installed before the import below, so main.py binds to this rather than to
# the real pywebview. Assigned outright rather than with setdefault(): if the
# genuine module were already loaded, app mode would open an actual window
# during the test run.
fake_webview = FakeWebview()
sys.modules["webview"] = fake_webview


def _load_app_main():
    """Import app/main.py under a name of its own.

    `import main` would claim the name "main" in sys.modules -- which
    server/main.py also answers to. Whichever test ran first would win, and
    test_server.py would silently get the app's module instead of the
    server's. Loading it by path avoids the collision entirely.
    """
    path = os.path.join(APP_DIR, "main.py")
    spec = importlib.util.spec_from_file_location("bobi_app_main", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["bobi_app_main"] = module
    spec.loader.exec_module(module)
    return module


main = _load_app_main()


class ModeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "queue", "requests")
        self.responses_dir = os.path.join(self.tmpdir, "queue", "responses")
        os.makedirs(self.requests_dir)
        os.makedirs(self.responses_dir)

        # load_config() reads config.json from beside the executable; point
        # that at the temp folder rather than at the developer's real config.
        self.real_exe_dir = main._exe_dir
        main._exe_dir = lambda: self.tmpdir

        fake_webview.windows.clear()
        fake_webview.started = False

    def tearDown(self):
        main._exe_dir = self.real_exe_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def write_config(self, **overrides):
        config = {
            "requests_dir": "./queue/requests",
            "responses_dir": "./queue/responses",
            "history_dir": "./history",
            "client_id": "client-AAA",
            "request_timeout_seconds": 180,
            "web": {"host": "127.0.0.1", "port": 0},
        }
        config.update(overrides)
        with open(os.path.join(self.tmpdir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(config, f)
        return config


class TestModeParsing(ModeTestCase):
    def test_the_window_is_the_default(self):
        # An absent key must never mean "serve the network".
        self.write_config()
        self.assertIs(main.load_config()["web_mode"], False)

    def test_web_mode_true_is_read(self):
        self.write_config(web_mode=True)
        self.assertIs(main.load_config()["web_mode"], True)

    def test_a_non_boolean_is_fatal(self):
        # The dangerous one: the string "false" is truthy in Python, so a pair
        # of quotes would quietly start serving the LAN.
        for value in ("false", "true", 1, None, "yes"):
            self.write_config(web_mode=value)
            with self.assertRaises(SystemExit, msg=repr(value)):
                main.load_config()

    def test_the_old_mode_key_is_fatal_rather_than_ignored(self):
        # "mode": "web" in an un-migrated config would otherwise read as
        # "web_mode absent, so False" and start the wrong half in silence.
        self.write_config(mode="web")
        with self.assertRaises(SystemExit):
            main.load_config()


class TestAppMode(ModeTestCase):
    def test_app_mode_opens_a_window(self):
        self.write_config(web_mode=False)
        main.main()
        self.assertEqual(len(fake_webview.windows), 1)
        self.assertTrue(fake_webview.started)

    def test_the_window_is_wired_to_the_bridge_and_the_bundled_page(self):
        self.write_config(web_mode=False)
        main.main()
        window = fake_webview.windows[0]
        self.assertTrue(window["url"].endswith(os.path.join("web", "index.html")))
        self.assertEqual(window["js_api"].client_id, "client-AAA")
        # Without this flag the window renders but no text in it can ever be
        # selected or copied.
        self.assertTrue(window["text_select"])

    def test_the_window_has_code_mode_and_web_mode_does_not(self):
        self.write_config(web_mode=False)
        main.main()
        self.assertEqual(
            fake_webview.windows[0]["js_api"].get_features(), {"code_mode": True}
        )
        registry = main._registry(main.load_config())
        profile = registry.create("Someone")["id"]
        self.assertEqual(registry.api_for(profile).get_features(), {"code_mode": False})

    def test_app_mode_starts_no_server(self):
        # The whole point of the split: a desktop window must not quietly be
        # serving the network as well.
        self.write_config(web_mode=False)
        created = []
        real_create = main.remote_server.create
        main.remote_server.create = lambda *a, **kw: created.append(a)
        try:
            main.main()
        finally:
            main.remote_server.create = real_create
        self.assertEqual(created, [])


class TestTheTwoHistoriesCoexist(ModeTestCase):
    """Profiles belong to web mode; app mode reads the history folder itself.

    Both live under the same `history/` tree, so this pins that neither can
    see the other: `profiles.json` and the per-profile subfolders must be
    invisible to the window, and the window's own transcripts must not show up
    inside anybody's profile.
    """

    def setUp(self):
        super().setUp()
        self.history = os.path.join(self.tmpdir, "history")
        os.makedirs(self.history, exist_ok=True)

    def app_api(self):
        self.write_config(web_mode=False)
        main.main()
        return fake_webview.windows[0]["js_api"]

    def test_the_window_loads_its_own_transcripts_from_the_history_folder(self):
        api = self.app_api()
        api.new_session()
        api.send_prompt("a question asked at the desk")

        # A second launch from the same folder: the chat is still there.
        fake_webview.windows.clear()
        self.assertEqual(
            [s["title"] for s in self.app_api().get_sessions()],
            ["a question asked at the desk"],
        )

    def test_a_profile_registry_in_the_same_folder_is_invisible_to_the_window(self):
        import profiles as profiles_module

        registry = profiles_module.Profiles(
            self.history,
            make_api=profiles_module.api_factory(
                self.requests_dir, self.responses_dir, self.history, 180, None
            ),
        )
        profile = registry.create("Someone Else")["id"]
        registry.api_for(profile).send_prompt("a question asked from a phone")

        # profiles.json sits in the history root beside the window's own
        # session files, and is not one of them.
        self.assertTrue(os.path.isfile(os.path.join(self.history, "profiles.json")))
        self.assertEqual(self.app_api().get_sessions(), [])

    def test_the_windows_chats_do_not_appear_inside_a_profile(self):
        import profiles as profiles_module

        api = self.app_api()
        api.send_prompt("desk chat")

        registry = profiles_module.Profiles(
            self.history,
            make_api=profiles_module.api_factory(
                self.requests_dir, self.responses_dir, self.history, 180, None
            ),
        )
        profile = registry.create("Someone Else")["id"]
        self.assertEqual(registry.api_for(profile).get_sessions(), [])


class TestWebMode(ModeTestCase):
    def run_web(self):
        """Run web mode up to the point it would start serving."""
        served = {}

        def fake_serve(server, log):
            served["host"], served["port"] = server.server_address[:2]
            server.server_close()

        real_serve = main.remote_server.serve_forever
        main.remote_server.serve_forever = fake_serve
        try:
            main.main()
        finally:
            main.remote_server.serve_forever = real_serve
        return served

    def test_web_mode_serves_and_opens_no_window(self):
        self.write_config(web_mode=True)
        served = self.run_web()
        self.assertEqual(served["host"], "127.0.0.1")
        self.assertGreater(served["port"], 0)
        self.assertEqual(fake_webview.windows, [])
        self.assertFalse(fake_webview.started)

    def test_web_mode_binds_the_configured_host(self):
        self.write_config(web_mode=True, web={"host": "127.0.0.1", "port": 0})
        self.assertEqual(self.run_web()["host"], "127.0.0.1")

    def test_web_mode_builds_a_profile_registry_over_the_history_folder(self):
        self.write_config(web_mode=True)
        self.run_web()
        # Created lazily, but the folder the registry owns must exist by now.
        self.assertTrue(os.path.isdir(os.path.join(self.tmpdir, "history")))


class TestLauncher(ModeTestCase):
    """`"launcher": true` asks first; see app/launcher.py for the logic."""

    def run_launcher(self, **overrides):
        # auto_start off: no test may start a real LLM server.
        overrides.setdefault("llm_server", {"auto_start": False})
        self.write_config(launcher=True, **overrides)
        main.main()
        return fake_webview.windows[0]["js_api"]

    def test_the_launcher_window_opens_first(self):
        api = self.run_launcher()
        self.assertEqual(len(fake_webview.windows), 1)
        self.assertTrue(fake_webview.windows[0]["url"].endswith("launcher.html"))
        self.assertIsInstance(api, main.launcher.LauncherApi)
        self.assertTrue(fake_webview.started)

    def test_the_launcher_page_ships_with_the_app(self):
        web_dir = os.path.join(APP_DIR, "web")
        for name in ("launcher.html", "launcher.js", "launcher.css"):
            self.assertTrue(os.path.isfile(os.path.join(web_dir, name)), name)

    def test_web_mode_is_not_read_when_the_launcher_is_on(self):
        # Ticking the box is the only way the launcher serves the network.
        created = []
        real_create = main.remote_server.create
        main.remote_server.create = lambda *a, **kw: created.append(a)
        try:
            self.run_launcher(web_mode=True)
        finally:
            main.remote_server.create = real_create
        self.assertEqual(created, [])

    def test_a_non_boolean_launcher_is_fatal(self):
        self.write_config(launcher="true")
        with self.assertRaises(SystemExit):
            main.load_config()

    def test_absent_means_off(self):
        self.write_config()
        self.assertIs(main.load_config()["launcher"], False)

    def test_local_opens_the_chat_window(self):
        api = self.run_launcher()
        self.assertTrue(api.start(False, True)["ok"])
        self.assertEqual(len(fake_webview.windows), 2)
        chat = fake_webview.windows[1]
        self.assertTrue(chat["url"].endswith(os.path.join("web", "index.html")))
        self.assertEqual(chat["js_api"].client_id, "client-AAA")

    def test_web_serves_from_a_background_thread(self):
        api = self.run_launcher()
        try:
            result = api.start(True, False)
            self.assertTrue(result["ok"], result)
            self.assertGreater(result["web"]["port"], 0)
            self.assertEqual(len(fake_webview.windows), 1)

            import urllib.request

            with urllib.request.urlopen(result["web"]["url"], timeout=5) as reply:
                self.assertEqual(reply.status, 200)
        finally:
            api.shutdown()

    def test_the_choice_is_saved_beside_config_json(self):
        api = self.run_launcher()
        api.start(False, True)
        self.assertTrue(os.path.isfile(os.path.join(self.tmpdir, "launcher.json")))


if __name__ == "__main__":
    unittest.main()
