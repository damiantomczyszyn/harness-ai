"""Testy web_agent_harness.py — unittest, Playwright zamockowany (bez realnej przeglądarki)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import web_agent_harness as h  # noqa: E402

IS_WIN = os.name == "nt"


def quiet(*_args, **_kwargs) -> None:
    pass


def make_sandbox(root: Path, **kwargs) -> h.WorkspaceSandbox:
    kwargs.setdefault("echo", quiet)
    kwargs.setdefault("input_func", lambda _prompt="": "y")
    return h.WorkspaceSandbox(Path(root), **kwargs)


def make_dir_link(link: Path, target: Path) -> str:
    """Symlink katalogu; na Windows bez uprawnień — junction (też omija naiwny sandbox)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError):
        pass
    if IS_WIN:
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
            return "junction"
        except OSError:
            pass
    raise unittest.SkipTest("Brak uprawnień do tworzenia dowiązań (symlink/junction) w tym środowisku")


class TempProjectCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("TOP-SECRET-VALUE", encoding="utf-8")
        self.sb = make_sandbox(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()


# ==============================================================================
# 1. safe_path
# ==============================================================================


class TestSafePath(TempProjectCase):
    def test_relative_paths_inside_root(self):
        self.assertEqual(self.sb.safe_path("src/app.py"), self.root / "src" / "app.py")
        self.assertEqual(self.sb.safe_path(""), self.root)
        self.assertEqual(self.sb.safe_path("."), self.root)
        self.assertEqual(self.sb.safe_path("src/../app.py"), self.root / "app.py")

    def test_path_traversal_blocked(self):
        for p in ["..", "../outside/secret.txt", "..\\outside\\secret.txt", "src/../../outside",
                  "a/b/../../../outside/secret.txt", "./../project/../outside"]:
            with self.subTest(p=p):
                with self.assertRaises(PermissionError):
                    self.sb.safe_path(p)

    def test_absolute_paths_blocked(self):
        cases = [str(self.outside / "secret.txt"), str(self.root / "inside.txt"), "/etc/passwd"]
        if IS_WIN:
            cases += ["C:\\Windows\\win.ini", "\\\\server\\share\\x.txt", "\\Windows\\win.ini", "D:relative.txt"]
        for p in cases:
            with self.subTest(p=p):
                with self.assertRaises(PermissionError):
                    self.sb.safe_path(p)

    def test_nul_byte_blocked(self):
        with self.assertRaises(PermissionError):
            self.sb.safe_path("a\x00b.txt")

    def test_escaping_directory_link_blocked(self):
        make_dir_link(self.root / "evil", self.outside)
        with self.assertRaises(PermissionError):
            self.sb.safe_path("evil/secret.txt")
        res = self.sb.dispatch("read_file", {"path": "evil/secret.txt"})
        self.assertFalse(res["ok"])
        self.assertIn("PermissionError", res["error"])
        self.assertNotIn("TOP-SECRET", json.dumps(self.sb.list_files(".", 5)))
        self.assertEqual(self.sb.search_text("TOP-SECRET")["matches"], [])

    def test_simulated_link_escape_blocked(self):
        """Zawsze działający wariant: resolve() dowiązania wskazuje poza root (bez uprawnień do symlinków)."""
        link = self.root / "evil"
        link.mkdir()
        (link / "secret.txt").write_text("TOP-SECRET-VALUE", encoding="utf-8")
        real_resolve = Path.resolve

        def fake_resolve(path_self, strict=False):
            p = real_resolve(path_self, strict)
            if p == link or link in p.parents:
                return self.outside / p.relative_to(link)
            return p

        with mock.patch.object(Path, "resolve", fake_resolve):
            with self.assertRaises(PermissionError):
                self.sb.safe_path("evil/secret.txt")
            self.assertFalse(self.sb.dispatch("read_file", {"path": "evil/secret.txt"})["ok"])
            self.assertFalse(self.sb.dispatch("write_file", {"path": "evil/x.txt", "content": "x"})["ok"])
            self.assertFalse(any("evil" in f for f in self.sb.list_files(".", 5)["files"]))
            self.assertEqual(self.sb.search_text("TOP-SECRET")["matches"], [])
            self.assertEqual(self.sb.safe_path("ok.txt"), self.root / "ok.txt")

    def test_internal_directory_link_allowed(self):
        (self.root / "real").mkdir()
        (self.root / "real" / "a.txt").write_text("x", encoding="utf-8")
        make_dir_link(self.root / "alias", self.root / "real")
        self.assertEqual(self.sb.safe_path("alias/a.txt"), (self.root / "real" / "a.txt").resolve())

    def test_escaping_file_symlink_blocked(self):
        try:
            os.symlink(self.outside / "secret.txt", self.root / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("Brak uprawnień do symlinków plików")
        with self.assertRaises(PermissionError):
            self.sb.safe_path("link.txt")
        res = self.sb.dispatch("write_file", {"path": "link.txt", "content": "pwned"})
        self.assertFalse(res["ok"])
        self.assertEqual((self.outside / "secret.txt").read_text(encoding="utf-8"), "TOP-SECRET-VALUE")


# ==============================================================================
# 2. validate_command i run_command
# ==============================================================================


class TestValidateCommand(TempProjectCase):
    BLOCKED = [
        # ..
        "python ..\\outside\\x.py", "python ../x.py", "type ..\\secret.txt", "dir ..", "git -C .. status",
        "gcc -I../include main.c",
        # ścieżki absolutne / UNC / ~
        "type C:\\Windows\\win.ini", "python C:/Windows/x.py", "type \\\\server\\share\\f.txt",
        "cat /etc/passwd", "ls /", "type ~/x.txt", "type ~\\.ssh\\id_rsa",
        # zmienne środowiskowe
        "type %USERPROFILE%\\x.txt", "dir %APPDATA%", "echo %HOMEDRIVE%%HOMEPATH%", "echo $HOME", "echo ${HOME}",
        # operatory łańcuchowania / przekierowań
        "python a.py & del x", "python a.py && echo ok", "dir | findstr x", "python a.py || echo fail",
        "python a.py; ls", "python a.py > out.txt", "python a.py 2>&1", "python a.py < in.txt",
        "echo `whoami`", "echo $(whoami)", "python a.py\npython b.py", "python a.py\rdel x",
        # zawieszające terminal
        "python manage.py runserver", "python manage.py runserver 0.0.0.0:8000", "npm run watch",
        "npx jest --watch", "tsc --watchAll", "python -m http.server", "flask run", "npm start",
        "uvicorn app:app --reload",
        # cd
        "cd src", "cd..", "cd\\", "CD tests", "chdir src", "pushd src",
        # inne powłoki / eskalacja
        "powershell -c Get-ChildItem", "pwsh -EncodedCommand AAAA", "cmd /c dir", "bash -c ls",
        "sh script.sh", "wsl ls", "start notepad", "mklink /J link target",
        # puste
        "", "   ",
    ]
    ALLOWED = [
        "python -m unittest discover -s tests -v",
        "python -m pytest -q tests/test_calc.py::TestCalc::test_add",
        "python -m pytest -p no:cacheprovider -q",
        "python manage.py test tasks",
        ".venv\\Scripts\\python.exe -m pytest -q",
        "python -m py_compile calc.py",
        'python -c "print(1)"',
        'python -m pytest -k "add or sub"',
        "npm test",
        "go test ./...",
        "git status",
        "git diff --stat",
        "python -m pip --version",
        "pip download https://example.com/pkg.whl",
    ]

    def test_blocked_commands(self):
        for cmd in self.BLOCKED:
            with self.subTest(cmd=cmd):
                with self.assertRaises(PermissionError):
                    self.sb.validate_command(cmd)

    def test_allowed_commands(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.sb.validate_command(cmd), cmd.strip())

    def test_absolute_outside_root_blocked_inside_allowed(self):
        with self.assertRaises(PermissionError):
            self.sb.validate_command(f"type {self.outside / 'secret.txt'}")
        inside = self.root / "script.py"
        self.assertTrue(self.sb.validate_command(f"python {inside}"))

    @unittest.skipUnless(IS_WIN, "przełączniki cmd.exe tylko na Windows")
    def test_windows_switches_allowed(self):
        for cmd in ["dir /b", "dir /s /b", "findstr /s /i /n def *.py"]:
            with self.subTest(cmd=cmd):
                self.sb.validate_command(cmd)
        for cmd in ["dir /etc", "type /Windows/win.ini", "type D:file.txt", "c^d src", "type !USERPROFILE!\\x"]:
            with self.subTest(cmd=cmd):
                with self.assertRaises(PermissionError):
                    self.sb.validate_command(cmd)

    def test_allow_shell_ops_flag(self):
        sb = make_sandbox(self.root, allow_shell_ops=True)
        self.assertTrue(sb.validate_command("python a.py && python b.py"))
        self.assertTrue(sb.validate_command("python a.py > out.txt"))
        for cmd in ["cd src && python a.py", "type ..\\x | more", "python a.py > C:\\x.txt",
                    "python a.py && powershell -c dir", "type %APPDATA%\\x > y.txt", "python a.py & runserver"]:
            with self.subTest(cmd=cmd):
                with self.assertRaises(PermissionError):
                    sb.validate_command(cmd)

    def test_auto_cmd_still_validates(self):
        sb = make_sandbox(self.root, auto_approve_cmd=True)
        with mock.patch.object(h.subprocess, "Popen") as popen:
            res = sb.run_command("python ..\\outside\\x.py")
            popen.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertTrue(res["rejected"])
        self.assertIn("..", res["error"])

    def test_always_answer_still_validates(self):
        answers = iter(["a"])
        sb = make_sandbox(self.root, input_func=lambda _p="": next(answers), python=sys.executable)
        (self.root / "ok.py").write_text("print('ok')\n", encoding="utf-8")
        self.assertEqual(sb.run_command("python ok.py")["exit_code"], 0)
        self.assertTrue(sb.auto_approve_cmd)
        with mock.patch.object(h.subprocess, "Popen") as popen:
            res = sb.run_command("python ok.py & del ok.py")
            popen.assert_not_called()
        self.assertTrue(res["rejected"])

    def test_user_declines_command(self):
        sb = make_sandbox(self.root, input_func=lambda _p="": "n")
        with mock.patch.object(h.subprocess, "Popen") as popen:
            res = sb.run_command("python -m pytest")
            popen.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertIn("odrzucił", res["error"])

    def test_run_command_captures_exit_code_stdout_stderr(self):
        sb = make_sandbox(self.root, auto_approve_cmd=True, python=sys.executable)
        (self.root / "boom.py").write_text(
            "import sys\nprint('to-stdout')\nsys.stderr.write('Traceback: ValueError boom\\n')\nsys.exit(3)\n",
            encoding="utf-8",
        )
        res = sb.run_command("python boom.py", timeout=60)
        self.assertEqual(res["exit_code"], 3)
        self.assertFalse(res["ok"])
        self.assertIn("to-stdout", res["stdout"])
        self.assertIn("ValueError boom", res["stderr"])

    def test_run_command_timeout_kills_process(self):
        sb = make_sandbox(self.root, auto_approve_cmd=True, python=sys.executable)
        (self.root / "slow.py").write_text("import time\nprint('start', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
        t0 = time.monotonic()
        res = sb.run_command("python slow.py", timeout=1)
        self.assertLess(time.monotonic() - t0, 15)
        self.assertFalse(res["ok"])
        self.assertIn("Timeout", res["error"])


class TestSubprocessEnv(TempProjectCase):
    def test_harness_venv_removed_project_venv_first(self):
        harness = str(self.base / "harness" / ".venv")
        hscripts = os.path.join(harness, "Scripts" if IS_WIN else "bin")
        venv = self.root / ".venv"
        pdir = venv / ("Scripts" if IS_WIN else "bin")
        pdir.mkdir(parents=True)
        py = pdir / ("python.exe" if IS_WIN else "python")
        py.write_text("", encoding="utf-8")
        (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
        base_env = {"PATH": os.pathsep.join([hscripts, "/usr/bin"]), "VIRTUAL_ENV": harness, "PYTHONPATH": "x",
                    "PYTHONHOME": "y"}

        env = h.build_subprocess_env(py, base_env=base_env, harness_prefix=harness)
        entries = env["PATH"].split(os.pathsep)
        self.assertEqual(entries[0], str(pdir))
        self.assertNotIn(hscripts, entries)
        self.assertEqual(env["VIRTUAL_ENV"], str(venv))
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)

        self.assertEqual(h.detect_project_python(self.root), py)
        sb = make_sandbox(self.root)
        self.assertEqual(sb.python_source, "workspace")
        self.assertIn(".venv", "\n".join(sb.describe_environment()))

    def test_no_project_venv(self):
        env = h.build_subprocess_env(None, base_env={"PATH": "a", "VIRTUAL_ENV": "v"}, harness_prefix=None)
        self.assertNotIn("VIRTUAL_ENV", env)
        self.assertEqual(self.sb.python_source, "system")

    def test_invalid_python_option(self):
        with self.assertRaises(ValueError):
            make_sandbox(self.root, python=str(self.base / "nope" / "python.exe"))


# ==============================================================================
# 3. extract_action
# ==============================================================================


class TestExtractAction(unittest.TestCase):
    CODE = 'def main():\n    return 1\n\n\nif __name__ == "__main__":\n    main()\n'

    def _action_json(self, content: str) -> str:
        return json.dumps({"tool": "write_file", "args": {"path": "app.py", "content": content}})

    def test_pre_block_has_priority_and_preserves_code(self):
        good = self._action_json(self.CODE)
        # inner_text() zwinął wcięcia i markdown zjadł podkreślenia w __name__
        mangled = self._action_json("def main():\n return 1\nif name == \"main\":\n main()")
        action = h.extract_action(f"Oto akcja:\n{mangled}\nKoniec.", [good])
        self.assertEqual(action["args"]["content"], self.CODE)
        self.assertIn("    return 1", action["args"]["content"])
        self.assertIn('if __name__ == "__main__":', action["args"]["content"])

    def test_pre_block_with_language_label_and_whitespace(self):
        block = "json\n  \n" + json.dumps({"tool": "read_file", "args": {"path": "a.py"}}, indent=4) + "\n\n"
        self.assertEqual(h.extract_action("", [block]), {"tool": "read_file", "args": {"path": "a.py"}})

    def test_text_around_json_in_raw_text(self):
        raw = 'Jasne! Najpierw sprawdzę pliki: {"tool": "list_files", "args": {"path": "."}} Daj znać.'
        self.assertEqual(h.extract_action(raw, []), {"tool": "list_files", "args": {"path": "."}})

    def test_invalid_json_returns_none(self):
        for raw in ['{tool: "list_files"}', "{'tool': 'list_files', 'args': {}}",
                    '{"tool": "read_file", "args": {"path": "a.py"}', "Nie wiem co zrobić.", ""]:
            with self.subTest(raw=raw):
                self.assertIsNone(h.extract_action(raw, [raw]))

    def test_json_without_tool_is_ignored(self):
        raw = '{"foo": 1} i potem {"tool": "done", "args": {"summary": "ok"}}'
        self.assertEqual(h.extract_action(raw, [])["tool"], "done")
        self.assertIsNone(h.extract_action('{"foo": {"bar": 2}}', []))

    def test_literal_newlines_inside_strings_tolerated(self):
        block = '{"tool": "write_file", "args": {"path": "a.py", "content": "line1\n    line2"}}'
        self.assertEqual(h.extract_action("", [block])["args"]["content"], "line1\n    line2")

    def test_multiple_actions_first_wins(self):
        blocks = ['{"tool": "read_file", "args": {"path": "a.py"}}', '{"tool": "done", "args": {}}']
        self.assertEqual(len(h.extract_actions("", blocks)), 2)
        self.assertEqual(h.extract_action("", blocks)["tool"], "read_file")

    def test_invalid_pre_falls_back_to_raw_text(self):
        raw = 'tekst {"tool": "list_files", "args": {}}'
        self.assertEqual(h.extract_action(raw, ["def x(): pass"])["tool"], "list_files")

    def test_normalize_action(self):
        self.assertEqual(h.normalize_action({"tool": "read_file", "path": "a.py"}),
                         ("read_file", {"path": "a.py"}, None))
        self.assertIsNotNone(h.normalize_action({"tool": "read_file", "args": "a.py"})[2])
        self.assertIsNotNone(h.normalize_action({"tool": "  "})[2])


# ==============================================================================
# 4. truncate_output
# ==============================================================================


class TestTruncateOutput(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(h.truncate_output("abc", 100), "abc")
        self.assertEqual(h.truncate_output(None, 100), "")

    def test_keeps_head_and_stack_trace_tail(self):
        text = ("=== test session starts ===\n" + ("noise line\n" * 5000)
                + "Traceback (most recent call last):\n  File \"app.py\", line 3\nValueError: boom\nFAILED (errors=1)")
        out = h.truncate_output(text, 2000)
        self.assertTrue(out.startswith("=== test session starts ==="))
        self.assertTrue(out.endswith("FAILED (errors=1)"))
        self.assertIn("ValueError: boom", out)
        self.assertIn("UCIĘTO", out)
        self.assertLess(len(out), 2100)

    def test_sandbox_limit_applies_to_read_file(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "big.txt").write_text("\n".join(f"line {i}" for i in range(5000)), encoding="utf-8")
            sb = make_sandbox(Path(d), max_output_chars=1000)
            res = sb.read_file("big.txt", 1, 5000)
            self.assertLess(len(res["content"]), 1100)
            self.assertIn("line 4999", res["content"])


# ==============================================================================
# 5. narzędzia plikowe
# ==============================================================================


class TestFileTools(TempProjectCase):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "src" / "pkg").mkdir(parents=True)
        (self.root / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.root / "src" / "pkg" / "deep.py").write_text("VALUE = 42\n", encoding="utf-8")
        (self.root / "README.md").write_text("# Demo\nadd() docs\n", encoding="utf-8")
        (self.root / "__pycache__").mkdir()
        (self.root / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
        (self.root / ".venv").mkdir()
        (self.root / ".venv" / "ignored.py").write_text("add = 1\n", encoding="utf-8")

    def test_list_files(self):
        res = self.sb.list_files(".")
        self.assertTrue(res["ok"])
        files = res["files"]
        self.assertIn("src/app.py", files)
        self.assertIn("src/pkg/deep.py", files)
        self.assertIn("README.md", files)
        self.assertFalse(any("__pycache__" in f or ".venv" in f for f in files))
        shallow = self.sb.list_files(".", max_depth=1)["files"]
        self.assertIn("src/", shallow)
        self.assertNotIn("src/app.py", shallow)
        self.assertFalse(self.sb.list_files("README.md")["ok"])

    def test_search_text(self):
        res = self.sb.search_text(r"def \w+\(")
        self.assertEqual(res["matches"], ["src/app.py:1: def add(a, b):"])
        self.assertTrue(self.sb.search_text("add(")["ok"])  # niepoprawny regex -> dosłowny tekst
        self.assertEqual(len(self.sb.search_text("add", file_glob="*.md")["matches"]), 1)
        self.assertEqual(self.sb.search_text("VALUE", path="src/pkg/deep.py")["matches"], ["src/pkg/deep.py:1: VALUE = 42"])
        self.assertFalse(any(".venv" in m for m in self.sb.search_text("add")["matches"]))

    def test_read_file(self):
        res = self.sb.read_file("src/app.py")
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_lines"], 2)
        self.assertIn("   2 |     return a + b", res["content"])
        self.assertEqual(self.sb.read_file("src/app.py", 2, 2)["content"], "   2 |     return a + b")
        self.assertFalse(self.sb.read_file("missing.py")["ok"])
        self.assertFalse(self.sb.read_file("__pycache__/x.pyc")["ok"])

    def test_replace_in_file(self):
        res = self.sb.replace_in_file("src/app.py", "    return a + b", "    return int(a) + int(b)")
        self.assertTrue(res["ok"])
        self.assertIn("int(a)", (self.root / "src" / "app.py").read_text(encoding="utf-8"))
        miss = self.sb.replace_in_file("src/app.py", "nie ma mnie", "x")
        self.assertFalse(miss["ok"])
        near = self.sb.replace_in_file("src/app.py", "return int(a) + int(b)\n  # inne", "x")
        self.assertFalse(near["ok"])
        self.assertIn("linii: 2", near["error"])
        (self.root / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
        res = self.sb.replace_in_file("dup.py", "x = 1", "x = 2")
        self.assertFalse(res["ok"])
        self.assertIn("2 razy", res["error"])
        self.assertFalse(self.sb.replace_in_file("src/app.py", "", "x")["ok"])

    def test_replace_preserves_crlf(self):
        (self.root / "win.py").write_bytes(b"a = 1\r\nb = 2\r\n")
        self.assertTrue(self.sb.replace_in_file("win.py", "a = 1\nb = 2", "a = 10\nb = 20")["ok"])
        self.assertEqual((self.root / "win.py").read_bytes(), b"a = 10\r\nb = 20\r\n")

    def test_write_file(self):
        res = self.sb.write_file("new/dir/mod.py", 'if __name__ == "__main__":\n    print(1)\n')
        self.assertTrue(res["ok"])
        self.assertEqual((self.root / "new" / "dir" / "mod.py").read_bytes(),
                         b'if __name__ == "__main__":\n    print(1)\n')
        res = self.sb.dispatch("write_file", {"path": "../outside/pwn.txt", "content": "x"})
        self.assertFalse(res["ok"])
        self.assertFalse((self.outside / "pwn.txt").exists())

    def test_approve_writes_rejection(self):
        sb = make_sandbox(self.root, approve_writes=True, input_func=lambda _p="": "n")
        self.assertFalse(sb.write_file("src/app.py", "zmiana")["ok"])
        self.assertFalse(sb.replace_in_file("src/app.py", "return a + b", "return 0")["ok"])
        self.assertIn("return a + b", (self.root / "src" / "app.py").read_text(encoding="utf-8"))

    def test_dispatch_errors(self):
        self.assertFalse(self.sb.dispatch("rm_rf", {})["ok"])
        res = self.sb.dispatch("read_file", {"path": "src/app.py", "bogus": 1})
        self.assertFalse(res["ok"])
        self.assertIn("TypeError", res["error"])


# ==============================================================================
# 6. profile i CLI
# ==============================================================================


class TestProfiles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, data) -> Path:
        p = self.dir / "profiles.json"
        p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return p

    def test_defaults_without_file(self):
        profiles = h.load_profiles(self.dir / "missing.json")
        self.assertEqual(set(profiles), {"deepseek", "gemini", "openwebui", "qwen"})
        profiles["deepseek"]["url"] = "changed"
        self.assertNotEqual(h.DEFAULT_PROFILES["deepseek"]["url"], "changed")

    def test_repository_profiles_file(self):
        data = json.loads(h.DEFAULT_PROFILES_FILE.read_text(encoding="utf-8"))
        self.assertTrue({"deepseek", "gemini", "openwebui", "qwen"} <= set(data))
        profiles = h.load_profiles(h.DEFAULT_PROFILES_FILE)
        cfg = h.config_from_profile("deepseek", profiles)
        self.assertEqual(cfg.validate(), [])
        self.assertEqual(cfg.assistant_msg_selector, ".ds-markdown")
        for pname in ("gemini", "openwebui"):
            pcfg = h.config_from_profile(pname, profiles)
            self.assertEqual(pcfg.validate(), [], f"Profil {pname} powinien być poprawny")

    def test_file_overrides_and_custom_profile(self):
        path = self._write({
            "_comment": "ignorowane",
            "deepseek": {"url": "https://chat.deepseek.com/a/chat/s/abc", "_note": "x"},
            "acme": {"url": "https://ai.acme.local", "assistant_msg_selector": ".bot .md", "response_timeout": "900"},
        })
        profiles = h.load_profiles(path)
        self.assertNotIn("_comment", profiles)
        self.assertEqual(profiles["deepseek"]["url"], "https://chat.deepseek.com/a/chat/s/abc")
        self.assertEqual(profiles["deepseek"]["assistant_msg_selector"], ".ds-markdown")
        self.assertNotIn("_note", profiles["deepseek"])
        acme = h.config_from_profile("acme", profiles)
        self.assertEqual(acme.response_timeout, 900.0)
        self.assertEqual(acme.input_selector, "textarea")  # domyślne z dataclass
        self.assertEqual(acme.validate(), [])

    def test_cli_overrides(self):
        path = self._write({"qwen": {"url": "https://qwen.local/chat", "assistant_msg_selector": ".answer"}})
        args = h.build_arg_parser().parse_args([
            "sandbox", "--profile", "qwen", "--profiles-file", str(path),
            "--msg-sel", ".assistant .markdown", "--input-sel", "div[contenteditable='true']",
            "--send-sel", "button.send", "--stop-sel", "button.stop", "--max-output-chars", "4000",
        ])
        cfg = h.config_from_profile(args.profile, h.load_profiles(args.profiles_file), h.cli_overrides(args))
        self.assertEqual(cfg.name, "qwen")
        self.assertEqual(cfg.url, "https://qwen.local/chat")          # z pliku
        self.assertEqual(cfg.assistant_msg_selector, ".assistant .markdown")  # z CLI
        self.assertEqual(cfg.input_selector, "div[contenteditable='true']")
        self.assertEqual(cfg.send_button_selector, "button.send")
        self.assertEqual(cfg.stop_button_selector, "button.stop")
        self.assertEqual(cfg.max_output_chars, 4000)
        self.assertEqual(cfg.response_timeout, 600.0)                     # z domyślnego profilu qwen
        self.assertEqual(cfg.validate(), [])

        args2 = h.build_arg_parser().parse_args(["sandbox", "--profile", "deepseek", "--url", "https://x.local"])
        cfg2 = h.config_from_profile("deepseek", h.load_profiles(None), h.cli_overrides(args2))
        self.assertEqual(cfg2.url, "https://x.local")
        self.assertEqual(cfg2.assistant_msg_selector, ".ds-markdown")

    def test_errors(self):
        with self.assertRaises(ValueError):
            h.load_profiles(self._write("{not json"))
        with self.assertRaises(ValueError):
            h.load_profiles(self._write({"qwen": "zly typ"}))
        with self.assertRaises(ValueError):
            h.config_from_profile("nieznany", h.load_profiles(None))
        with self.assertRaises(ValueError):
            h.config_from_profile("deepseek", h.load_profiles(None), {"response_timeout": "dużo"})
        warnings: list[str] = []
        h.config_from_profile("deepseek", {"deepseek": {"url": "https://a", "literowka": 1}}, warn=warnings.append)
        self.assertTrue(any("literowka" in w for w in warnings))

    def test_incomplete_qwen_profile_reported(self):
        problems = h.config_from_profile("qwen", h.load_profiles(None)).validate()
        self.assertTrue(any("url" in p for p in problems))
        self.assertTrue(any("assistant_msg_selector" in p for p in problems))

    def test_main_rejects_incomplete_profile(self):
        with tempfile.TemporaryDirectory() as ws, mock.patch.object(h, "WebChatDriver") as drv, \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            code = h.main([ws, "--profile", "qwen", "--profiles-file", str(self.dir / "none.json"),
                           "--state-dir", str(self.dir / "state")])
        self.assertEqual(code, 2)
        drv.assert_not_called()


# ==============================================================================
# 7. transport Playwright (zamockowany)
# ==============================================================================


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def page_with_url(url: str) -> mock.MagicMock:
    p = mock.MagicMock()
    p.url = url
    return p


class TestDriver(unittest.TestCase):
    def make_driver(self, **cfg_kwargs) -> tuple[h.WebChatDriver, FakeClock]:
        cfg_kwargs.setdefault("url", "https://chat.deepseek.com")
        cfg_kwargs.setdefault("assistant_msg_selector", ".ds-markdown")
        cfg = h.WebChatConfig(**cfg_kwargs)
        clock = FakeClock()
        drv = h.WebChatDriver(cfg, sleep=clock.sleep, clock=clock, echo=quiet)
        drv.page = mock.MagicMock()
        return drv, clock

    def test_select_page(self):
        other = page_with_url("https://example.com/")
        thread = page_with_url("https://chat.deepseek.com/a/chat/s/123")
        home = page_with_url("https://chat.deepseek.com/")
        self.assertEqual(h.select_page([other, home, thread], "https://chat.deepseek.com/a/chat/s/123"), (thread, "exact"))
        self.assertEqual(h.select_page([other, thread], "https://chat.deepseek.com"), (thread, "host"))
        self.assertEqual(h.select_page([other], "https://chat.deepseek.com"), (None, None))

    def test_start_connects_over_cdp_and_close_keeps_browser(self):
        target = page_with_url("https://chat.deepseek.com/a/chat/s/1")
        ctx = mock.MagicMock()
        ctx.pages = [page_with_url("https://example.com"), target]
        browser = mock.MagicMock()
        browser.contexts = [ctx]
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser
        factory = mock.MagicMock()
        factory.return_value.start.return_value = pw

        cfg = h.WebChatConfig(url="https://chat.deepseek.com", assistant_msg_selector=".ds-markdown")
        drv = h.WebChatDriver(cfg, cdp_url="http://127.0.0.1:9333", playwright_factory=factory, echo=quiet)
        drv.start(wait_for_user=False)
        pw.chromium.connect_over_cdp.assert_called_once_with("http://127.0.0.1:9333")
        self.assertIs(drv.page, target)
        ctx.new_page.assert_not_called()
        drv.close()
        pw.stop.assert_called_once()
        browser.close.assert_not_called()
        target.close.assert_not_called()

    def test_start_opens_bound_thread_in_new_tab(self):
        ctx = mock.MagicMock()
        ctx.pages = [page_with_url("https://chat.deepseek.com/a/chat/s/other")]
        browser = mock.MagicMock()
        browser.contexts = [ctx]
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.return_value = browser
        factory = mock.MagicMock()
        factory.return_value.start.return_value = pw
        cfg = h.WebChatConfig(url="https://chat.deepseek.com/a/chat/s/mine", assistant_msg_selector="x")
        drv = h.WebChatDriver(cfg, strict_url=True, playwright_factory=factory, echo=quiet)
        drv.start(wait_for_user=False)
        ctx.new_page.return_value.goto.assert_called_once_with(cfg.url, wait_until="domcontentloaded")

    def test_start_cdp_failure_message(self):
        pw = mock.MagicMock()
        pw.chromium.connect_over_cdp.side_effect = ConnectionError("refused")
        factory = mock.MagicMock()
        factory.return_value.start.return_value = pw
        drv = h.WebChatDriver(h.WebChatConfig(url="https://a", assistant_msg_selector="x"),
                              playwright_factory=factory, echo=quiet)
        with self.assertRaises(RuntimeError) as ctx:
            drv.start(wait_for_user=False)
        self.assertIn("remote-debugging-port", str(ctx.exception))
        pw.stop.assert_called_once()

    def test_read_message_uses_text_content_for_pre(self):
        drv, _ = self.make_driver()
        code = '    x = 1\nif __name__ == "__main__":\n    main()'
        pre = mock.MagicMock()
        pre.text_content.return_value = code
        pre.inner_text.side_effect = AssertionError("inner_text() na <pre> jest zabronione")
        target = mock.MagicMock()
        target.inner_text.return_value = "proza"
        target.locator.return_value.all.return_value = [pre]
        text, blocks = drv._read_message(target)
        self.assertEqual(text, "proza")
        self.assertEqual(blocks, [code])
        target.locator.assert_called_with("pre")
        pre.inner_text.assert_not_called()

    def test_fill_textarea_and_contenteditable(self):
        drv, _ = self.make_driver()
        box = mock.MagicMock()
        box.input_value.return_value = "prompt"
        drv._fill_input(box, "prompt", "textarea")
        box.fill.assert_called_once_with("prompt")

        box2 = mock.MagicMock()
        box2.inner_text.return_value = "prompt"
        drv._fill_input(box2, "prompt", "contenteditable")
        kb = drv.page.keyboard
        self.assertEqual([c.args[0] for c in kb.press.call_args_list], ["Control+A", "Backspace"])
        kb.insert_text.assert_called_once_with("prompt")
        box2.fill.assert_not_called()

    def test_detect_input_kind(self):
        drv, _ = self.make_driver()
        box = mock.MagicMock()
        box.evaluate.return_value = "contenteditable"
        self.assertEqual(drv._detect_input_kind(box), "contenteditable")
        drv.cfg.input_type = "textarea"
        self.assertEqual(drv._detect_input_kind(box), "textarea")

    def test_submit_fallback_chain(self):
        drv, _ = self.make_driver(send_button_selector="button.send")
        box = mock.MagicMock()
        state = {"value": "prompt"}
        box.input_value.side_effect = lambda: state["value"]

        def press(key):
            if key == "Control+Enter":
                state["value"] = ""
        box.press.side_effect = press
        self.assertEqual(drv._submit(box, "textarea"), "Control+Enter")

        state["value"] = "prompt"
        box.press.side_effect = None
        drv.page.locator.return_value.last.click.side_effect = lambda: state.update(value="")
        self.assertEqual(drv._submit(box, "textarea"), "przycisk")

        state["value"] = "prompt"
        drv.page.locator.return_value.last.click.side_effect = None
        with self.assertRaises(RuntimeError):
            drv._submit(box, "textarea")

    def test_send_and_receive_marks_dom_before_typing(self):
        drv, _ = self.make_driver(input_type="textarea")
        events: list[str] = []
        msg_loc, box_loc = mock.MagicMock(), mock.MagicMock()
        msg_loc.evaluate_all.side_effect = lambda js: events.append("mark:" + js)
        box = box_loc.last
        state = {"value": ""}
        box.fill.side_effect = lambda text: (events.append("fill"), state.update(value=text))
        box.input_value.side_effect = lambda: state["value"]
        box.press.side_effect = lambda key: (events.append(key), state.update(value=""))
        drv.page.locator.side_effect = lambda sel: {".ds-markdown": msg_loc, "textarea": box_loc}[sel]
        with mock.patch.object(drv, "_wait_for_reply", return_value=("odp", ["{}"])):
            self.assertEqual(drv.send_and_receive("hej"), ("odp", ["{}"]))
        self.assertTrue(events[0].startswith("mark:") and h.SEEN_ATTR in events[0])
        self.assertEqual(events[1:], ["fill", "Enter"])

    def test_wait_for_reply_stability(self):
        drv, clock = self.make_driver(stability_seconds=2.0, response_timeout=60)
        snapshots = iter([("", []), ("Pisz", []), ("Piszę...", ["{"])] + [("Gotowe", ['{"tool": "done"}'])] * 100)
        newest = iter([False, False, True] + [True] * 200)
        with mock.patch.object(drv, "_newest_is_unseen", side_effect=lambda: next(newest)), \
                mock.patch.object(drv, "_unseen_locator"), \
                mock.patch.object(drv, "_read_message", side_effect=lambda _t: next(snapshots)):
            text, blocks = drv._wait_for_reply()
        self.assertEqual(text, "Gotowe")
        self.assertEqual(blocks, ['{"tool": "done"}'])

    def test_wait_for_reply_respects_stop_button(self):
        drv, clock = self.make_driver(stop_button_selector="button.stop", stability_seconds=1.0, response_timeout=120)
        with mock.patch.object(drv, "_newest_is_unseen", return_value=True), \
                mock.patch.object(drv, "_unseen_locator"), \
                mock.patch.object(drv, "_read_message", return_value=("myślę...", [])), \
                mock.patch.object(drv, "_is_generating", side_effect=lambda: clock.t < 30):
            text, _ = drv._wait_for_reply()
        self.assertEqual(text, "myślę...")
        self.assertGreaterEqual(clock.t, 30)   # nie zakończył przy stabilnym tekście, póki widać Stop

    def test_wait_for_reply_timeout_without_new_message(self):
        drv, _ = self.make_driver(response_timeout=5)
        with mock.patch.object(drv, "_newest_is_unseen", return_value=False), \
                mock.patch.object(drv, "_unseen_locator"):
            with self.assertRaises(TimeoutError):
                drv._wait_for_reply()

    def test_module_import_does_not_need_playwright(self):
        self.assertNotIn("playwright", h.__dict__)

    def test_append_not_seen_handles_comma_selectors(self):
        self.assertEqual(
            h.append_not_seen(".ds-markdown"),
            ".ds-markdown:not([data-harness-seen='1'])",
        )
        self.assertEqual(
            h.append_not_seen(".a .md, .b .md"),
            ".a .md:not([data-harness-seen='1']), .b .md:not([data-harness-seen='1'])",
        )
        self.assertEqual(
            h.append_not_seen("div:is(.a, .b), span[data-x='1,2']"),
            "div:is(.a, .b):not([data-harness-seen='1']), span[data-x='1,2']:not([data-harness-seen='1'])",
        )
        drv, _ = self.make_driver(assistant_msg_selector=".a, .b")
        drv._unseen_locator()
        drv.page.locator.assert_called_with(
            ".a:not([data-harness-seen='1']), .b:not([data-harness-seen='1'])"
        )

    def test_is_generating_checks_all_matches(self):
        drv, _ = self.make_driver(stop_button_selector="button.stop")
        hidden = mock.MagicMock()
        hidden.is_visible.return_value = False
        visible = mock.MagicMock()
        visible.is_visible.return_value = True
        drv.page.locator.return_value.all.return_value = [hidden, visible]
        self.assertTrue(drv._is_generating())

    def test_find_input_box_prefers_visible(self):
        drv, _ = self.make_driver()
        vis = mock.MagicMock()
        vis.is_visible.return_value = True
        hid = mock.MagicMock()
        hid.is_visible.return_value = False
        drv.page.locator.return_value.all.return_value = [vis, hid]
        self.assertIs(drv._find_input_box(), vis)

    def test_click_send_button_picks_visible_enabled(self):
        drv, _ = self.make_driver(send_button_selector="button.send")
        good = mock.MagicMock()
        good.is_visible.return_value = True
        good.is_enabled.return_value = True
        disabled = mock.MagicMock()
        disabled.is_visible.return_value = True
        disabled.is_enabled.return_value = False
        drv.page.locator.return_value.all.return_value = [good, disabled]
        drv._click_send_button()
        good.click.assert_called_once_with(timeout=5000)
        disabled.click.assert_not_called()

        drv.page.locator.return_value.all.return_value = [disabled]
        with self.assertRaises(RuntimeError):
            drv._click_send_button()

    def test_wait_cleared_stops_when_generating_starts(self):
        drv, _ = self.make_driver(stop_button_selector="button.stop")
        box = mock.MagicMock()
        box.input_value.return_value = "jeszcze nie wyczyszczone"
        with mock.patch.object(drv, "_is_generating", return_value=True):
            self.assertTrue(drv._wait_cleared(box, "textarea"))

    def test_read_message_codemirror_preserves_lines_via_text_content(self):
        drv, _ = self.make_driver(code_block_selector="pre, .cm-content")
        l1, l2 = mock.MagicMock(), mock.MagicMock()
        l1.text_content.return_value = '{"tool": "write_file",'
        l2.text_content.return_value = '    "args": {"path": "a.py"}}'
        l1.inner_text.side_effect = AssertionError("inner_text() zabronione")
        cm = mock.MagicMock()
        cm.locator.return_value.all.return_value = [l1, l2]
        cm.inner_text.side_effect = AssertionError("inner_text() zabronione")
        target = mock.MagicMock()
        target.inner_text.return_value = "odp"
        target.locator.return_value.all.return_value = [cm]
        _text, blocks = drv._read_message(target)
        self.assertEqual(blocks, ['{"tool": "write_file",\n    "args": {"path": "a.py"}}'])

    def test_wait_for_reply_survives_temporary_zero_unseen(self):
        drv, _ = self.make_driver(stability_seconds=1.0, response_timeout=30)
        unseen = mock.MagicMock()
        counts = iter([0, 1, 1, 1, 1, 1, 1, 1, 1])
        unseen.count.side_effect = lambda: next(counts, 1)
        with mock.patch.object(drv, "_newest_is_unseen", return_value=True), \
                mock.patch.object(drv, "_unseen_locator", return_value=unseen), \
                mock.patch.object(drv, "_read_message", return_value=("Gotowe", ['{"tool": "done"}'])):
            text, blocks = drv._wait_for_reply()
        self.assertEqual(text, "Gotowe")
        self.assertEqual(blocks, ['{"tool": "done"}'])

    def test_inspect_dom_and_probe(self):
        drv, _ = self.make_driver(send_button_selector="button.send", stop_button_selector="button.stop")
        drv.page.url = "https://chat.deepseek.com/a/chat/s/42"
        drv.page.title.return_value = "DeepSeek"
        vis_box = mock.MagicMock()
        vis_box.is_visible.return_value = True
        vis_box.is_enabled.return_value = True
        vis_box.evaluate.return_value = "textarea"
        msg_el = mock.MagicMock()
        msg_el.is_visible.return_value = True
        msg_el.is_enabled.return_value = True
        msg_el.locator.return_value.count.return_value = 1

        def loc_for(sel):
            loc = mock.MagicMock()
            if sel == "textarea":
                loc.all.return_value = [vis_box]
            elif sel == ".ds-markdown":
                loc.all.return_value = [msg_el]
            else:
                loc.all.return_value = []
            return loc

        drv.page.locator.side_effect = loc_for
        report = drv.inspect_dom()
        self.assertTrue(report["ok"])
        self.assertEqual(report["input"]["visible"], 1)
        self.assertEqual(report["messages"]["with_code_blocks"], 1)
        formatted = h.format_dom_check(drv.cfg, report)
        self.assertIn("OK — gotowe", formatted)

        drv.page.evaluate.side_effect = [
            {"input_selector": "textarea"},
            {"main": {"inputs": [{}], "messageGroups": [], "codeBlocks": {"count": 1}, "shadowHosts": []},
             "iframes": [], "suggested": {"input_selector": "textarea", "assistant_msg_selector": ".bot"}},
        ]
        probe = drv.run_probe()
        self.assertEqual(probe["suggested"]["assistant_msg_selector"], ".bot")
        summary = h.format_probe_summary("qwen", "https://qwen.local/chat", probe)
        self.assertIn('"qwen"', summary)
        self.assertIn('".bot"', summary)


# ==============================================================================
# 8. protokół, read_task i pętla agenta
# ==============================================================================


def feeder(lines: list[str]):
    it = iter(lines)

    def _input(_prompt: str = "") -> str:
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    return _input, it


class TestReadTask(unittest.TestCase):
    def test_multiline_until_end(self):
        inp, rest = feeder(["Napraw testy:", "    - calc.div", "", "y", "END", "następne"])
        self.assertEqual(h.read_task(input_func=inp, echo=quiet), "Napraw testy:\n    - calc.div\n\ny")
        self.assertEqual(next(rest), "następne")  # linie po END nie zostały zjedzone

    def test_exit_eof_and_empty(self):
        self.assertIsNone(h.read_task(input_func=feeder(["exit"])[0], echo=quiet))
        self.assertIsNone(h.read_task(input_func=feeder([])[0], echo=quiet))
        self.assertEqual(h.read_task(input_func=feeder(["END"])[0], echo=quiet), "")
        self.assertEqual(h.read_task(input_func=feeder(["tylko jedna"])[0], echo=quiet), "tylko jedna")


class FakeDriver:
    def __init__(self, replies) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def send_and_receive(self, prompt: str):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def act(tool: str, **args) -> tuple[str, list[str]]:
    return "", [json.dumps({"tool": tool, "args": args})]


class TestAgentLoop(TempProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.logger = h.RunLogger(self.base / "logs" / "run.log")

    def test_system_prompt_protocol(self):
        prompt = h.build_system_prompt(self.sb)
        self.assertNotIn("<<<", prompt)
        self.assertNotIn("END_ACTION", prompt)
        self.assertIn("```json", prompt)
        self.assertIn("done", prompt)
        self.assertIn("cmd.exe" if IS_WIN else "/bin/sh", prompt)
        self.assertNotIn(str(self.root), prompt)  # bez ujawniania ścieżki absolutnej
        source = (REPO / "web_agent_harness.py").read_text(encoding="utf-8")
        self.assertNotIn("<<<ACTION", source)
        self.assertNotIn("END_ACTION", source)

    def test_loop_with_protocol_error_and_verification_nudge(self):
        driver = FakeDriver([
            act("list_files", path="."),
            ("Zrobię to tak, że...", []),                         # brak JSON-a
            act("write_file", path="calc.py", content="def add(a, b):\n    return a + b\n"),
            act("done", summary="przedwcześnie"),                 # bez testów -> ponaglenie
            act("done", summary="Gotowe"),
        ])
        status = h.run_agent_task(driver, self.sb, "Dodaj calc.py", True, 10, self.logger,
                                  input_func=feeder([])[0], echo=quiet)
        self.assertEqual(status, "done")
        self.assertTrue(driver.prompts[0].startswith("Jesteś autonomicznym agentem"))
        self.assertIn("ZADANIE UŻYTKOWNIKA:\nDodaj calc.py", driver.prompts[0])
        self.assertIn("WYNIK NARZĘDZIA `list_files`", driver.prompts[1])
        self.assertIn("BŁĄD PROTOKOŁU", driver.prompts[2])
        self.assertIn("uruchom", driver.prompts[4])
        self.assertTrue((self.root / "calc.py").is_file())
        for p in driver.prompts:
            self.assertNotIn("<<<", p)
        self.assertIn("Gotowe", self.logger.path.read_text(encoding="utf-8"))

    def test_ctrl_c_pause_injects_hint(self):
        driver = FakeDriver([KeyboardInterrupt(), act("done", summary="ok")])
        inp, _ = feeder(["Użyj unittest zamiast pytest", "END"])
        status = h.run_agent_task(driver, self.sb, "zadanie", False, 5, self.logger, input_func=inp, echo=quiet)
        self.assertEqual(status, "done")
        self.assertIn("NOWE ZADANIE UŻYTKOWNIKA", driver.prompts[0])
        self.assertIn("PODPOWIEDŹ OD UŻYTKOWNIKA", driver.prompts[1])
        self.assertIn("Użyj unittest zamiast pytest", driver.prompts[1])

    def test_ctrl_c_empty_hint_aborts(self):
        driver = FakeDriver([KeyboardInterrupt()])
        status = h.run_agent_task(driver, self.sb, "zadanie", False, 5, self.logger,
                                  input_func=feeder(["END"])[0], echo=quiet)
        self.assertEqual(status, "aborted")

    def test_rejected_command_reported_to_model(self):
        sb = make_sandbox(self.root, auto_approve_cmd=True)
        driver = FakeDriver([act("run_command", command="cd .. & dir"), act("done", summary="ok")])
        h.run_agent_task(driver, sb, "t", False, 5, self.logger, input_func=feeder([])[0], echo=quiet)
        self.assertIn("odrzucona przez sandbox", driver.prompts[1])

    def test_step_limit(self):
        driver = FakeDriver([act("list_files")] * 3)
        status = h.run_agent_task(driver, self.sb, "t", False, 2, self.logger,
                                  input_func=feeder(["n"])[0], echo=quiet)
        self.assertEqual(status, "limit")

    def test_thread_store_roundtrip(self):
        store = h.ThreadStore(self.base / "state" / "threads.json")
        self.assertIsNone(store.get("qwen", self.root))
        store.set("qwen", self.root, "https://qwen.local/c/123")
        self.assertEqual(store.get("qwen", self.root), "https://qwen.local/c/123")
        self.assertIsNone(store.get("deepseek", self.root))

    def test_format_tool_result_fence(self):
        out = h.format_tool_result("read_file", {"ok": True, "content": "```python\nx\n```"})
        self.assertIn("````json", out)
        out = h.format_tool_result("run_command", {"ok": False, "exit_code": 1, "stdout": "", "stderr": "E"})
        self.assertIn("błędem", out)

    def test_cli_check_probe_and_oneshot_task(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            probe_out = tdp / "probe.json"
            fake_drv = mock.MagicMock()
            fake_drv.current_url.return_value = "https://qwen.local/chat"
            fake_drv.inspect_dom.return_value = {
                "cdp_url": h.DEFAULT_CDP_URL, "page_url": "https://chat.deepseek.com", "page_title": "DS",
                "open_tabs": ["https://chat.deepseek.com"], "frame_ok": True,
                "input": {"selector": "textarea", "count": 1, "visible": 1, "detected_type": "textarea", "configured_type": "textarea"},
                "messages": {"selector": ".ds-markdown", "count": 1, "visible": 1, "with_code_blocks": 0},
                "send_button": {"selector": "", "count": 0, "visible": 0, "enabled": 0},
                "stop_button": {"selector": "", "count": 0, "visible": 0, "enabled": 0},
                "code_blocks": {"selector": "pre", "count": 0},
                "ok": True, "warnings": [], "errors": [],
            }
            fake_drv.run_probe.return_value = {
                "main": {"inputs": [], "messageGroups": [], "codeBlocks": {"count": 0}, "shadowHosts": []},
                "iframes": [], "suggested": {"input_selector": "#chat-input", "assistant_msg_selector": ".bot"},
            }
            with mock.patch.object(h, "WebChatDriver", return_value=fake_drv), mock.patch("sys.stdout"):
                self.assertEqual(h.main(["--profile", "deepseek", "--check"]), 0)
                # --probe działa nawet dla niekompletnego profilu qwen (brak url/msg_sel)
                self.assertEqual(h.main(["--profile", "qwen", "--probe", "--probe-out", str(probe_out)]), 0)
            self.assertTrue(probe_out.is_file())
            self.assertEqual(json.loads(probe_out.read_text(encoding="utf-8"))["suggested"]["input_selector"], "#chat-input")

            # Tryb jednorazowy --task
            fake_drv.send_and_receive.side_effect = [act("done", summary="gotowe")]
            with mock.patch.object(h, "WebChatDriver", return_value=fake_drv), mock.patch("sys.stdout"):
                code = h.main([
                    str(self.root), "--profile", "deepseek", "--no-wait", "--no-bind",
                    "--state-dir", str(tdp / "state"), "--task", "Powiedz cześć",
                ])
            self.assertEqual(code, 0)

    def test_first_turn_stays_true_after_initial_transport_error(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            prompts: list[str] = []
            calls = [TimeoutError("pierwszy timeout"), act("done", summary="ok")]

            class FlakyDriver:
                def __init__(self, *_a, **_kw):
                    pass

                def start(self, **_kw):
                    pass

                def close(self):
                    pass

                def current_url(self):
                    return "https://chat.deepseek.com/a/chat/s/1"

                def send_and_receive(self, prompt: str):
                    prompts.append(prompt)
                    nxt = calls.pop(0)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

            tasks = iter(["zadanie 1", "END", "zadanie 2", "END", "exit"])
            with mock.patch.object(h, "WebChatDriver", FlakyDriver), \
                    mock.patch("builtins.input", side_effect=lambda _p="": next(tasks)), \
                    mock.patch("sys.stdout"):
                code = h.main([
                    str(self.root), "--profile", "deepseek", "--no-wait", "--no-bind",
                    "--state-dir", str(tdp / "state"),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(len(prompts), 2)
            # Ponieważ tura 1 nie dostała odpowiedzi, tura 2 nadal musi wysłać pełny SYSTEM_PROMPT
            self.assertIn("ŚRODOWISKO (wykryte automatycznie)", prompts[1])


# ==============================================================================
# 9. smoke_live.py (E2E z zamockowanym driverem)
# ==============================================================================


class TestSmokeLive(unittest.TestCase):
    @staticmethod
    def _resolve_source_sandbox(td: str) -> Path:
        local_sb = REPO / "sandbox"
        if (local_sb / "calc.py").is_file():
            return local_sb
        # Czysty klon CI bez lokalnego, nieśledzonego katalogu sandbox/
        fallback = Path(td) / "fixture_sandbox"
        fallback.mkdir(parents=True, exist_ok=True)
        (fallback / "calc.py").write_text("def power(a, b):\n    return a ** b\n", encoding="utf-8")
        (fallback / "test_calc.py").write_text(
            "import unittest\nfrom calc import power\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_power(self):\n"
            "        self.assertEqual(power(2, 3), 8)\n",
            encoding="utf-8",
        )
        return fallback

    def test_bugfix_passes_without_modifying_original_sandbox(self):
        import smoke_live

        replies = [
            act("run_command", command="python -m unittest discover -v"),
            act("read_file", path="calc.py"),
            act("replace_in_file", path="calc.py",
                old_str="def power(a, b):\n    return a * b",
                new_str="def power(a, b):\n    return a ** b"),
            act("run_command", command="python -m unittest discover -v"),
            act("done", summary="Naprawiono power()"),
        ]

        class MockDriver(FakeDriver):
            def __init__(self, *_a, **_kw):
                super().__init__(replies)

            def start(self, **_kw):
                pass

            def close(self):
                pass

        cfg = h.config_from_profile("deepseek", h.load_profiles(None))
        with tempfile.TemporaryDirectory() as td:
            src_sb = self._resolve_source_sandbox(td)
            orig_calc = (src_sb / "calc.py").read_text(encoding="utf-8")
            log_file = Path(td) / "smoke.log"
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="bugfix",
                source_sandbox=src_sb,
                wait_for_user=False,
                log_file=log_file,
                driver_factory=MockDriver,
                echo=quiet,
            )
            self.assertTrue(outcome.ok, outcome.failures)
            self.assertEqual(outcome.status, "done")
            self.assertTrue(log_file.is_file())
            # Oryginalny katalog źródłowy pozostał nienaruszony
            self.assertEqual((src_sb / "calc.py").read_text(encoding="utf-8"), orig_calc)

    def test_bugfix_fails_when_agent_does_not_fix_bug(self):
        import smoke_live

        class LazyDriver(FakeDriver):
            def __init__(self, *_a, **_kw):
                super().__init__([act("done", summary="nic nie zrobiłem")])

            def start(self, **_kw):
                pass

            def close(self):
                pass

        cfg = h.config_from_profile("deepseek", h.load_profiles(None))
        with tempfile.TemporaryDirectory() as td:
            src_sb = self._resolve_source_sandbox(td)
            outcome = smoke_live.run_smoke(
                cfg=cfg,
                scenario="bugfix",
                source_sandbox=src_sb,
                wait_for_user=False,
                log_file=Path(td) / "smoke.log",
                driver_factory=LazyDriver,
                echo=quiet,
            )
            self.assertFalse(outcome.ok)
            self.assertTrue(any("unittest" in f for f in outcome.failures))

    def test_readonly_and_check_scenarios(self):
        import smoke_live

        class ReadOnlyDriver(FakeDriver):
            def __init__(self, *_a, **_kw):
                super().__init__([
                    act("list_files", path="."),
                    act("run_command", command="python -m unittest discover -v"),
                    act("done", summary="Wszystko OK"),
                ])

            def start(self, **_kw):
                pass

            def close(self):
                pass

            def inspect_dom(self):
                return {
                    "cdp_url": h.DEFAULT_CDP_URL, "page_url": "https://gemini.google.com/app", "page_title": "Gemini",
                    "open_tabs": [], "frame_ok": True,
                    "input": {"selector": "div", "count": 1, "visible": 1, "detected_type": "contenteditable", "configured_type": "contenteditable"},
                    "messages": {"selector": ".md", "count": 0, "visible": 0, "with_code_blocks": 0},
                    "send_button": {"selector": "", "count": 0, "visible": 0, "enabled": 0},
                    "stop_button": {"selector": "", "count": 0, "visible": 0, "enabled": 0},
                    "code_blocks": {"selector": "pre", "count": 0},
                    "ok": True, "warnings": [], "errors": [],
                }

        cfg = h.config_from_profile("gemini", h.load_profiles(None))
        with tempfile.TemporaryDirectory() as td:
            src_sb = self._resolve_source_sandbox(td)
            res_ro = smoke_live.run_smoke(
                cfg=cfg, scenario="readonly", source_sandbox=src_sb,
                wait_for_user=False, log_file=Path(td) / "ro.log", driver_factory=ReadOnlyDriver, echo=quiet,
            )
            self.assertTrue(res_ro.ok, res_ro.failures)

            res_chk = smoke_live.run_smoke(
                cfg=cfg, scenario="check", source_sandbox=src_sb,
                wait_for_user=False, log_file=Path(td) / "chk.log", driver_factory=ReadOnlyDriver, echo=quiet,
            )
            self.assertTrue(res_chk.ok, res_chk.failures)


if __name__ == "__main__":
    unittest.main()
