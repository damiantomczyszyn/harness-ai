"""Testy jednostkowe v4.0.0: architektura modułowa, zunifikowana konfiguracja warstwowa i CLI config."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import web_agent_harness as h
from harness.config import (
    CONFIG_SCHEMA,
    global_config_store,
    parse_setting_value,
    project_config_store,
    resolve_effective_settings,
    save_dual_preset,
    set_profile_field,
    validate_all_configs,
)
from harness.dual import load_dual_presets
from harness.wizard import run_config_wizard


class TestV400LayeredConfiguration(unittest.TestCase):
    def test_parse_setting_value_coerces_and_validates(self) -> None:
        self.assertTrue(parse_setting_value("auto_verify", "tak"))
        self.assertFalse(parse_setting_value("allow_fuzzy_edit", "off"))
        self.assertEqual(parse_setting_value("max_rounds", "5"), 5)
        self.assertEqual(parse_setting_value("min_turn_delay_seconds", "1,5"), 1.5)
        self.assertEqual(parse_setting_value("context_files", "a.py, b.py"), ["a.py", "b.py"])
        self.assertEqual(parse_setting_value("cdp", "http://127.0.0.1:9222"), "http://127.0.0.1:9222")

        with self.assertRaises(ValueError):
            parse_setting_value("unknown_key_xyz", "1")
        with self.assertRaises(ValueError):
            parse_setting_value("cmd_policy", "superadmin")
        with self.assertRaises(ValueError):
            parse_setting_value("max_payload_chars", "500")
        with self.assertRaises(ValueError):
            parse_setting_value("judge_cdp", "http://TWOJ_IP:PORT")

    def test_six_layer_precedence_and_provenance(self) -> None:
        resolved = resolve_effective_settings(
            profile_data={"max_payload_chars": 12000, "prompt_style": "compact"},
            profile_name="qwen",
            global_cfg={"profile": "deepseek", "min_turn_delay_seconds": 1.2, "cmd_policy": "strict"},
            project_cfg={"cmd_policy": "default", "auto_verify": True},
            preset_cfg={"dev_profile": "qwen", "judge_profile": "gemini", "max_rounds": 4},
            preset_name="qwen-gemini",
            cli_values={"max_rounds": 2},
        )
        self.assertEqual(resolved.values["max_payload_chars"], 12000)
        self.assertEqual(resolved.origins["max_payload_chars"], "profile:qwen")
        self.assertEqual(resolved.values["min_turn_delay_seconds"], 1.2)
        self.assertEqual(resolved.origins["min_turn_delay_seconds"], "global:config.json")
        self.assertEqual(resolved.values["cmd_policy"], "default")
        self.assertEqual(resolved.origins["cmd_policy"], "project:.harness.json")
        self.assertTrue(resolved.values["auto_verify"])
        self.assertEqual(resolved.origins["auto_verify"], "project:.harness.json")
        self.assertEqual(resolved.values["judge_profile"], "gemini")
        self.assertEqual(resolved.origins["judge_profile"], "preset:qwen-gemini")
        self.assertEqual(resolved.values["max_rounds"], 2)
        self.assertEqual(resolved.origins["max_rounds"], "cli")

    def test_cli_config_set_get_show_unset_reset_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            ws = Path(td) / "proj"
            ws.mkdir()

            # 1. Globalne ustawienie
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main(["--state-dir", str(state), "--config-set", "min_turn_delay_seconds=2.5", "--config-set", "cmd_policy=strict"])
            self.assertEqual(rc, 0)
            self.assertTrue((state / "config.json").is_file())

            # 2. Projektowe nadpisanie
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--config-set", "cmd_policy=default", "--config-set", "auto_verify=true"])
            self.assertEqual(rc, 0)
            self.assertTrue((ws / ".harness.json").is_file())

            # 3. --config-get i --config-show pokazują właściwe źródła
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--config-get", "cmd_policy"])
            self.assertEqual(rc, 0)
            self.assertIn("'default'", buf.getvalue())
            self.assertIn("project:.harness.json", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--config-show"])
            self.assertEqual(rc, 0)
            out_show = buf.getvalue()
            self.assertIn("global:config.json", out_show)
            self.assertIn("project:.harness.json", out_show)

            # 4. --validate-config zwraca OK (exit 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--validate-config"])
            self.assertEqual(rc, 0)
            self.assertIn("WYNIK: OK", buf.getvalue())

            # 5. --config-unset i --config-reset
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--config-unset", "auto_verify"])
            self.assertEqual(rc, 0)
            self.assertNotIn("auto_verify", project_config_store(ws).load())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main(["--state-dir", str(state), "--config-scope", "user", "--config-reset"])
            self.assertEqual(rc, 0)
            self.assertFalse((state / "config.json").exists())

    def test_profile_set_and_preset_save_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof_file = Path(td) / "profiles.json"
            preset_file = Path(td) / "dual_presets.json"
            prof_file.write_text(json.dumps({"qwen": {"url": "", "assistant_msg_selector": ".msg"}}), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main(["--profiles-file", str(prof_file), "--profile-set", "qwen", "url=http://127.0.0.1:8080"])
            self.assertEqual(rc, 0)
            self.assertTrue(prof_file.with_suffix(".json.bak").is_file())
            saved_p = json.loads(prof_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_p["qwen"]["url"], "http://127.0.0.1:8080")

            # Błędny placeholder URL zablokowany przed zapisem
            err = io.StringIO()
            with redirect_stderr(err):
                rc_bad = h.main(["--profiles-file", str(prof_file), "--profile-set", "qwen", "url=http://TWOJ_IP:PORT"])
            self.assertEqual(rc_bad, 2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_pr = h.main([
                    "--dual-presets-file", str(preset_file),
                    "--preset-save", "moj-qwen",
                    "--profile", "qwen", "--judge-profile", "deepseek",
                    "--prompt-style", "compact", "--max-rounds", "4",
                ])
            self.assertEqual(rc_pr, 0)
            loaded = load_dual_presets(preset_file)
            self.assertIn("moj-qwen", loaded)
            self.assertEqual(loaded["moj-qwen"]["dev_profile"], "qwen")
            self.assertEqual(loaded["moj-qwen"]["judge_profile"], "deepseek")
            self.assertEqual(loaded["moj-qwen"]["max_rounds"], 4)

    def test_global_config_is_applied_in_show_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            ws = Path(td) / "ws"
            ws.mkdir()
            global_config_store(state).set_value("cmd_policy", "strict")
            global_config_store(state).set_value("max_payload_chars", 14000)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = h.main([str(ws), "--state-dir", str(state), "--show-config"])
            self.assertEqual(rc, 0)
            eff = json.loads(buf.getvalue())
            self.assertEqual(eff["sandbox"]["cmd_policy"], "strict")
            self.assertEqual(eff["chat"]["max_payload_chars"], 14000)

    def test_wizard_can_save_global_config_when_no_workspace_or_choice_g(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            ws = Path(td) / "proj"
            ws.mkdir()
            # 1) Brak workspace -> zapis globalny ('y')
            ans1 = iter(["2", "1", "1", "2", "y"])
            plan1 = run_config_wizard(
                profiles=h.DEFAULT_PROFILES,
                presets=load_dual_presets(),
                workspace=None,
                input_func=lambda _p: next(ans1),
                echo=lambda *_: None,
                state_dir=state,
            )
            self.assertEqual(plan1["cmd_policy"], "strict")
            self.assertTrue((state / "config.json").is_file())
            self.assertEqual(global_config_store(state).load()["cmd_policy"], "strict")

            # 2) Z istniejącym workspace -> wybór 'g' zapisuje globalnie zamiast .harness.json
            ans2 = iter(["1", "1", "2", "1", "2", "g"])
            plan2 = run_config_wizard(
                profiles=h.DEFAULT_PROFILES,
                presets=load_dual_presets(),
                workspace=ws,
                input_func=lambda _p: next(ans2),
                echo=lambda *_: None,
                state_dir=state,
            )
            self.assertFalse((ws / ".harness.json").exists())
            self.assertEqual(global_config_store(state).load()["max_rounds"], 2)
            self.assertEqual(plan2["saved_config"], str(state / "config.json"))

    def test_modular_facade_is_concise_and_docs_exist(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        facade_lines = (repo / "web_agent_harness.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(facade_lines), 260, "web_agent_harness.py powinno pozostać lekką fasadą")
        self.assertTrue(h.__version__.startswith("4."))
        for doc_rel in (
            "README.md",
            "CHANGELOG.md",
            "docs/ARCHITECTURE.md",
            "docs/CONFIGURATION.md",
            "docs/OPERATIONS.md",
            "docs/VERSIONS.md",
        ):
            p = repo / doc_rel
            self.assertTrue(p.is_file(), f"Brak dokumentacji: {doc_rel}")
            self.assertGreater(len(p.read_text(encoding="utf-8")), 500)

        # Weryfikacja, że docs/VERSIONS.md wymienia wszystkie kluczowe serie wersji
        versions_txt = (repo / "docs/VERSIONS.md").read_text(encoding="utf-8")
        for tag in ("v0.2.0", "v1.0.0", "v2.0.0", "v3.0.0", "v3.3.0", "v4.0.0", "git checkout", "git worktree"):
            self.assertIn(tag, versions_txt)


if __name__ == "__main__":
    unittest.main()
