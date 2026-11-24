"""Tests for app/launcher.py: the startup window's logic, without a window.

The LLM server is never really started here. `popen` is a fake that records
what it was asked to run and hands back a process that is alive or dead on
demand; the heartbeat is a file written by hand.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import launcher
from launcher import (
    LauncherApi,
    LlmServer,
    heartbeat_is_fresh,
    load_choice,
    save_choice,
    server_command,
)


def stamp(seconds_ago=0):
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeProcess:
    _next_pid = 4000

    def __init__(self, alive=True, exit_code=1):
        FakeProcess._next_pid += 1
        self.pid = FakeProcess._next_pid
        self.alive = alive
        self.exit_code = exit_code
        self.terminated = False

    def poll(self):
        return None if self.alive else self.exit_code

    def terminate(self):
        self.terminated = True
        self.alive = False

    def wait(self, timeout=None):
        return self.exit_code

    def kill(self):
        self.alive = False


class FakePopen:
    def __init__(self, alive=True, raises=None):
        self.calls = []
        self.alive = alive
        self.raises = raises
        self.process = None

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.raises:
            raise self.raises
        self.process = FakeProcess(alive=self.alive)
        return self.process


class LauncherTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.status_path = os.path.join(self.tmpdir, "server.status.json")
        self.script = os.path.join(self.tmpdir, "server", "main.py")
        os.makedirs(os.path.dirname(self.script))
        with open(self.script, "w") as f:
            f.write("")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def write_heartbeat(self, seconds_ago=0, status="online", pid=1, age_mtime=None):
        with open(self.status_path, "w", encoding="utf-8") as f:
            json.dump({"status": status, "pid": pid, "updated_at": stamp(seconds_ago)}, f)
        if age_mtime is not None:
            old = time.time() - age_mtime
            os.utime(self.status_path, (old, old))

    def make_server(self, popen=None, command=None, children=()):
        self.ran = []

        def run(args, **kwargs):
            self.ran.append(args)

            class Done:
                stdout = "\n".join(f"{c} {p}" for c, p in children)

            return Done()

        return LlmServer(
            self.status_path,
            command or [sys.executable, self.script],
            popen=popen or FakePopen(),
            sleep=lambda seconds: None,
            run=run,
        )


class TestHeartbeat(LauncherTestCase):
    def test_no_file_is_not_running(self):
        self.assertFalse(heartbeat_is_fresh(self.status_path))

    def test_a_fresh_stamp_is_running(self):
        self.write_heartbeat(seconds_ago=1)
        self.assertTrue(heartbeat_is_fresh(self.status_path))

    def test_an_old_stamp_on_an_old_file_is_not_running(self):
        self.write_heartbeat(seconds_ago=120, age_mtime=120)
        self.assertFalse(heartbeat_is_fresh(self.status_path))

    def test_a_recently_written_file_counts_whatever_its_stamp_says(self):
        # The server's clock can disagree with this one; the mtime cannot.
        self.write_heartbeat(seconds_ago=3600)
        self.assertTrue(heartbeat_is_fresh(self.status_path))

    def test_a_server_saying_it_is_stopping_is_not_running(self):
        self.write_heartbeat(status="stopping")
        self.assertFalse(heartbeat_is_fresh(self.status_path))

    def test_the_threshold_is_the_one_the_chat_window_uses(self):
        import api

        self.assertEqual(launcher.HEARTBEAT_GOOD_WITHIN, api.HEARTBEAT_GOOD_WITHIN)


class TestServerCommand(unittest.TestCase):
    app_dir = os.path.join("C:\\", "bobi", "app")

    def test_from_source_runs_the_repos_server_script(self):
        self.assertEqual(
            server_command({}, self.app_dir, frozen=False),
            [sys.executable, os.path.join("C:\\", "bobi", "server", "main.py")],
        )

    def test_packaged_runs_the_server_exe_from_its_own_folder(self):
        self.assertEqual(
            server_command({}, self.app_dir, frozen=True, exists=lambda path: True),
            [os.path.join("C:\\", "bobi", "server", "BOBI-SERVER.exe")],
        )

    def test_a_packaged_app_with_no_server_beside_it_has_none_to_start(self):
        # An app-only install: the server is on another computer.
        self.assertIsNone(server_command({}, self.app_dir, frozen=True, exists=lambda path: False))

    def test_an_explicit_path_is_kept_even_if_missing(self):
        # Someone configured it: a missing one is an error they should see.
        config = {"llm_server": {"path": "../srv/BOBI-SERVER.exe"}}
        self.assertIsNotNone(server_command(config, self.app_dir, frozen=True,
                                            exists=lambda path: False))

    def test_an_explicit_path_is_resolved_against_the_app_folder(self):
        config = {"llm_server": {"path": "../srv/BOBI-SERVER.exe"}}
        self.assertEqual(
            server_command(config, self.app_dir, frozen=True),
            [os.path.join("C:\\", "bobi", "srv", "BOBI-SERVER.exe")],
        )

    def test_a_script_from_a_packaged_app_needs_python_from_path(self):
        # A frozen BOBI.exe is not an interpreter.
        config = {"llm_server": {"path": "../server/main.py"}}
        command = server_command(config, self.app_dir, frozen=True)
        self.assertEqual(command[0], "python")


class TestLlmServer(LauncherTestCase):
    def test_a_running_server_is_left_alone(self):
        self.write_heartbeat()
        popen = FakePopen()
        result = self.make_server(popen).ensure_running()
        self.assertEqual(result, {"ok": True, "started": False})
        self.assertEqual(popen.calls, [])

    def test_a_silent_server_is_started_from_its_own_folder(self):
        popen = FakePopen()
        server = self.make_server(popen)
        result = server.ensure_running()

        self.assertEqual(result, {"ok": True, "started": True})
        command, kwargs = popen.calls[0]
        self.assertEqual(command, [sys.executable, self.script])
        # server/main.py finds config.json beside itself, but the queue paths
        # inside it are relative -- the working folder has to be its own.
        self.assertEqual(kwargs["cwd"], os.path.dirname(self.script))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(server.status(), "starting")

    def test_a_stale_heartbeat_does_not_count(self):
        self.write_heartbeat(seconds_ago=600, age_mtime=600)
        popen = FakePopen()
        self.make_server(popen).ensure_running()
        self.assertEqual(len(popen.calls), 1)

    def test_it_is_not_started_twice(self):
        popen = FakePopen()
        server = self.make_server(popen)
        server.ensure_running()
        server.ensure_running()
        self.assertEqual(len(popen.calls), 1)

    def test_a_missing_server_is_an_error_not_an_attempt(self):
        popen = FakePopen()
        result = self.make_server(popen, command=["C:\\nowhere\\BOBI-SERVER.exe"]).ensure_running()
        self.assertFalse(result["ok"])
        self.assertIn("not found", result["error"])
        self.assertEqual(popen.calls, [])

    def test_a_launch_failure_is_reported(self):
        result = self.make_server(FakePopen(raises=OSError("access denied"))).ensure_running()
        self.assertFalse(result["ok"])
        self.assertIn("access denied", result["error"])

    def test_a_server_that_dies_at_once_is_reported(self):
        server = self.make_server(FakePopen(alive=False))
        result = server.ensure_running()
        self.assertFalse(result["ok"])
        self.assertIn("server.log", result["error"])
        self.assertEqual(server.status(), "stopped")

    def test_status_reads_the_heartbeat(self):
        server = self.make_server()
        self.assertEqual(server.status(), "stopped")
        self.write_heartbeat()
        self.assertEqual(server.status(), "running")

    def test_stop_ends_a_server_we_started_and_clears_its_heartbeat(self):
        popen = FakePopen()
        server = self.make_server(popen)
        server.ensure_running()
        self.write_heartbeat(pid=popen.process.pid)

        self.assertTrue(server.stop())
        self.assertTrue(popen.process.terminated)
        # Otherwise the chat window would call it online for 15 more seconds.
        self.assertFalse(os.path.exists(self.status_path))

    def test_stop_leaves_another_servers_heartbeat(self):
        popen = FakePopen()
        server = self.make_server(popen)
        server.ensure_running()
        self.write_heartbeat(pid=popen.process.pid + 1)

        server.stop()
        self.assertTrue(os.path.exists(self.status_path))

    def test_stop_never_touches_a_server_someone_else_started(self):
        self.write_heartbeat()
        server = self.make_server()
        server.ensure_running()
        self.assertFalse(server.stop())
        self.assertTrue(os.path.exists(self.status_path))

    @unittest.skipUnless(sys.platform == "win32", "process trees are stopped with taskkill on Windows")
    def test_stop_ends_the_whole_tree_and_clears_the_childs_heartbeat(self):
        # Found by packaging: BOBI-SERVER.exe (--onefile) is a bootloader whose
        # CHILD is the real server. Ending only the bootloader left the child
        # running -- and the heartbeat carries the child's pid, not ours.
        popen = FakePopen()
        server = self.make_server(popen)
        server.ensure_running()
        child = popen.process.pid + 1000
        server._run = self._fake_run(children=[(child, popen.process.pid), (child + 1, child)])
        self.write_heartbeat(pid=child)

        self.assertTrue(server.stop())
        self.assertIn(["taskkill", "/F", "/T", "/PID", str(popen.process.pid)], self.ran)
        self.assertFalse(os.path.exists(self.status_path))

    def test_a_stranger_in_the_heartbeat_is_left_alone(self):
        popen = FakePopen()
        server = self.make_server(popen)
        server.ensure_running()
        self.write_heartbeat(pid=999999)
        server.stop()
        self.assertTrue(os.path.exists(self.status_path))

    def _fake_run(self, children):
        def run(args, **kwargs):
            self.ran.append(args)

            class Done:
                stdout = "\n".join(f"{c} {p}" for c, p in children)

            return Done()

        return run


class TestChoice(LauncherTestCase):
    def test_the_first_run_is_the_local_window_alone(self):
        # Never the network by default.
        path = os.path.join(self.tmpdir, "launcher.json")
        self.assertEqual(load_choice(path), {"web": False, "local": True})

    def test_a_choice_is_remembered(self):
        path = os.path.join(self.tmpdir, "launcher.json")
        save_choice(path, web=True, local=False)
        self.assertEqual(load_choice(path), {"web": True, "local": False})

    def test_a_non_boolean_never_turns_the_web_on(self):
        path = os.path.join(self.tmpdir, "launcher.json")
        with open(path, "w") as f:
            json.dump({"web": "false", "local": True}, f)
        self.assertFalse(load_choice(path)["web"])

    def test_a_corrupt_file_falls_back_to_the_default(self):
        path = os.path.join(self.tmpdir, "launcher.json")
        with open(path, "w") as f:
            f.write("{not json")
        self.assertEqual(load_choice(path), {"web": False, "local": True})


class FakeServer:
    def __init__(self, result=None, command=("BOBI-SERVER.exe",)):
        self.result = result or {"ok": True, "started": True}
        self.command = list(command) if command else None
        self.ensured = 0
        self.stopped = 0

    def status(self):
        return "running"

    def ensure_running(self):
        self.ensured += 1
        return self.result

    def stop(self):
        self.stopped += 1
        return True


class TestLauncherApi(LauncherTestCase):
    def make_api(self, server=None, web_error=None, config=None):
        self.events = []
        self.server = server or FakeServer()
        self.web_stops = 0

        def start_web():
            if web_error:
                raise web_error
            self.events.append("web")

            def stop():
                self.web_stops += 1

            return {"host": "127.0.0.1", "port": 9999, "stop": stop}

        self.opened = []
        self.choice_path = os.path.join(self.tmpdir, "launcher.json")
        return LauncherApi(
            config or {"web": {"host": "127.0.0.1", "port": 8765}},
            self.server,
            self.choice_path,
            start_web=start_web,
            open_local=lambda: self.events.append("local"),
            close_launcher=lambda: self.events.append("close"),
            open_url=self.opened.append,
        )

    def test_nothing_ticked_starts_nothing(self):
        api = self.make_api()
        result = api.start(False, False)
        self.assertFalse(result["ok"])
        self.assertEqual(self.events, [])
        self.assertEqual(self.server.ensured, 0)

    def test_local_opens_the_chat_then_closes_the_launcher(self):
        api = self.make_api()
        result = api.start(web=False, local=True)
        self.assertTrue(result["ok"])
        # Chat window first: closing the last window would end the app.
        self.assertEqual(self.events, ["local", "close"])
        self.assertEqual(self.server.ensured, 1)

    def test_web_alone_keeps_the_launcher_open(self):
        api = self.make_api()
        result = api.start(web=True, local=False)
        self.assertTrue(result["ok"])
        self.assertEqual(self.events, ["web"])
        self.assertTrue(result["web"]["running"])
        self.assertEqual(result["web"]["url"], "http://127.0.0.1:9999/")

    def test_both_run_together(self):
        api = self.make_api()
        api.start(web=True, local=True)
        self.assertEqual(self.events, ["web", "local", "close"])

    def test_the_choice_is_saved(self):
        api = self.make_api()
        api.start(web=True, local=False)
        self.assertEqual(load_choice(self.choice_path), {"web": True, "local": False})
        self.assertEqual(api.get_state()["choice"], {"web": True, "local": False})

    def test_a_port_in_use_is_reported_not_fatal(self):
        api = self.make_api(web_error=OSError("address already in use"))
        result = api.start(web=True, local=True)
        self.assertFalse(result["ok"])
        self.assertIn("8765", result["error"])
        # Nothing half-started behind the error.
        self.assertEqual(self.events, [])

    def test_an_llm_server_failure_stops_the_start(self):
        api = self.make_api(server=FakeServer({"ok": False, "error": "not found"}))
        result = api.start(web=False, local=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["server_error"])
        self.assertEqual(self.events, [])

    def test_the_user_may_start_without_the_llm_server(self):
        api = self.make_api(server=FakeServer({"ok": False, "error": "not found"}))
        result = api.start(web=False, local=True, skip_server=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.events, ["local", "close"])

    def test_auto_start_off_never_launches_a_server(self):
        api = self.make_api(config={"llm_server": {"auto_start": False}})
        api.start(web=False, local=True)
        self.assertEqual(self.server.ensured, 0)

    def test_an_app_only_install_waits_for_a_server_elsewhere(self):
        # Installed without the LLM server: it runs on another computer, so
        # there is nothing to start and no error to show.
        api = self.make_api(server=FakeServer(command=None))
        state = api.get_state()
        self.assertEqual((state["server_here"], state["auto_start"]), (False, False))
        result = api.start(web=False, local=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.server.ensured, 0)
        self.assertEqual(self.events, ["local", "close"])

    def test_a_second_start_does_not_serve_twice(self):
        api = self.make_api()
        api.start(web=True, local=False)
        api.start(web=True, local=False)
        self.assertEqual(self.events, ["web"])

    def test_open_browser_uses_the_running_servers_address(self):
        api = self.make_api()
        self.assertFalse(api.open_browser())
        api.start(web=True, local=False)
        api.open_browser()
        self.assertEqual(self.opened, ["http://127.0.0.1:9999/"])

    def test_stop_web_returns_to_the_choice(self):
        api = self.make_api()
        api.start(web=True, local=False)
        state = api.stop_web()
        self.assertEqual(self.web_stops, 1)
        self.assertFalse(state["web"]["running"])

    def test_shutdown_stops_the_web_and_the_llm_server(self):
        api = self.make_api()
        api.start(web=True, local=False)
        api.shutdown()
        self.assertEqual(self.web_stops, 1)
        self.assertEqual(self.server.stopped, 1)

    def test_a_wildcard_host_opens_on_this_machine(self):
        api = self.make_api(config={"web": {"host": "0.0.0.0", "port": 8765}})
        web = api.get_state()["web"]
        self.assertEqual(web["url"], "http://127.0.0.1:8765/")

    def test_nothing_but_methods_is_exposed_to_the_page(self):
        # pywebview hands a js_api object's public attributes to JavaScript.
        api = self.make_api()
        public = [n for n in vars(api) if not n.startswith("_")]
        self.assertEqual(public, [])


if __name__ == "__main__":
    unittest.main()
