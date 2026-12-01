"""Where projects_roots and bm_projects come from: pm env, plugin option env, Claude settings, defaults."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from test_hook import HookBase
from test_hookcore import Base
from test_pm import dump, v3_state

from pmflow import journal, paths, sessions

OPTION_ROOTS = "CLAUDE_PLUGIN_OPTION_PROJECTS_ROOTS"
OPTION_BM = "CLAUDE_PLUGIN_OPTION_BM_PROJECTS"


class ConfigBase(Base):
    def setUp(self):
        super().setUp()
        for key in ("PM_PROJECTS_ROOTS", "PM_BM_PROJECTS"):
            os.environ.pop(key, None)
        self.settings = self.tmp / ".claude" / "settings.json"
        self.defaults = [self.tmp / "projects", self.tmp / "projects-work"]

    def write(self, text, path=None):
        path = path or self.settings
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def save(self, path=None, plugin="pm-flow@some-market", **options):
        self.write(json.dumps({"env": {"TOKEN": "s3cret"}, "pluginConfigs": {plugin: {"options": options}}}), path)

    def mapped(self, label):
        project = self.tmp / "state-only"
        project.mkdir(exist_ok=True)
        dump(project / ".pm-state.json", {**v3_state("state-only"), "bm_project": label})
        return journal.bm_project_for(project)


class TestProjectsRoots(ConfigBase):
    def test_precedence(self):
        self.assertEqual(self.defaults, paths.projects_roots())
        self.save(projects_roots="/saved")
        self.assertEqual([Path("/saved")], paths.projects_roots())
        os.environ[OPTION_ROOTS] = "/option"
        self.assertEqual([Path("/option")], paths.projects_roots())
        os.environ["PM_PROJECTS_ROOTS"] = f"/env{os.pathsep}/env2"
        self.assertEqual([Path("/env"), Path("/env2")], paths.projects_roots())

    def test_comma_string_and_array_forms(self):
        entries = [" ~/a ", "/b c", "", "  ", "relative", "./x", "~no-such-user-here/y", "/n\x00l", "~"]
        expected = [self.tmp / "a", Path("/b c"), self.tmp]
        for value in (",".join(entries), entries):
            self.save(projects_roots=value)
            self.assertEqual(expected, paths.projects_roots(), value)
        os.environ[OPTION_ROOTS] = ",".join(e for e in entries if "\0" not in e)  # env cannot hold NUL
        self.save(projects_roots="/saved")
        self.assertEqual(expected, paths.projects_roots())

    def test_an_array_entry_is_not_split(self):
        self.save(projects_roots=["/a,b"])
        self.assertEqual([Path("/a,b")], paths.projects_roots())

    def test_a_source_without_usable_entries_falls_through(self):
        self.save(projects_roots="/saved")
        for empty in ("", " , ", "relative,also/relative"):
            os.environ[OPTION_ROOTS] = empty
            self.assertEqual([Path("/saved")], paths.projects_roots(), empty)
        for empty in ("", [], ["relative"]):
            self.save(projects_roots=empty)
            self.assertEqual(self.defaults, paths.projects_roots(), empty)
        os.environ["PM_PROJECTS_ROOTS"] = ""
        self.save(projects_roots="/saved")
        self.assertEqual([Path("/saved")], paths.projects_roots())

    def test_a_value_without_an_absolute_path_is_reported(self):
        self.save(projects_roots="relative-s3cret")
        [warning] = paths.config_warnings()
        self.assertIn("projects_roots", warning)
        self.assertNotIn("s3cret", warning)
        os.environ[OPTION_ROOTS] = "other-s3cret"
        both = paths.config_warnings()
        self.assertEqual(2, len(both))
        self.assertIn(OPTION_ROOTS, both[0])
        self.assertNotIn("s3cret", "".join(both))
        text = self.pm("resolve").stdout
        self.assertEqual([f"warning: {w}" for w in both],
                         [line for line in text.splitlines() if line.startswith("warning: ")])
        self.assertEqual(both, json.loads(self.pm("resolve", "--json").stdout)["warnings"])

    def test_no_report_for_empty_unused_or_overridden_values(self):
        for value in ("", [], "/saved", ["relative", "/saved"]):
            self.save(projects_roots=value)
            self.assertEqual([], paths.config_warnings(), value)
        self.save(projects_roots="relative")
        os.environ[OPTION_ROOTS] = "/option"
        self.assertEqual([], paths.config_warnings())
        os.environ[OPTION_ROOTS] = "relative"
        os.environ["PM_PROJECTS_ROOTS"] = "/env"
        self.assertEqual([], paths.config_warnings())

    def test_claude_config_dir(self):
        self.save(projects_roots="/in-home")
        other = self.tmp / "config"
        self.save(other / "settings.json", projects_roots="/in-config-dir")
        os.environ["CLAUDE_CONFIG_DIR"] = str(other)
        self.assertEqual([Path("/in-config-dir")], paths.projects_roots())
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "empty")
        self.assertEqual(self.defaults, paths.projects_roots())
        os.environ["CLAUDE_CONFIG_DIR"] = ""
        self.assertEqual([Path("/in-home")], paths.projects_roots())

    def test_only_this_plugins_entry_is_used(self):
        self.write(json.dumps({"pluginConfigs": {
            "pm-flow-extra@m": {"options": {"projects_roots": "/other"}},
            "pm-flow@m": {"options": {"projects_roots": "/mine"}},
        }}))
        self.assertEqual([Path("/mine")], paths.projects_roots())
        self.assertEqual([], paths.config_warnings())


class TestBmProjects(ConfigBase):
    def test_precedence(self):
        self.assertEqual("main", self.mapped("personal"))
        self.save(bm_projects="personal=saved")
        self.assertEqual("saved", self.mapped("personal"))
        self.assertIsNone(self.mapped("work"))
        os.environ[OPTION_BM] = "personal=option"
        self.assertEqual("option", self.mapped("personal"))
        os.environ["PM_BM_PROJECTS"] = "personal=env"
        self.assertEqual("env", self.mapped("personal"))

    def test_an_empty_pm_variable_still_maps_nothing(self):
        self.save(bm_projects="personal=saved")
        os.environ["PM_BM_PROJECTS"] = ""
        self.assertIsNone(self.mapped("personal"))

    def test_array_form(self):
        self.save(bm_projects=["personal=a", " work = b "])
        self.assertEqual(("a", "b"), (self.mapped("personal"), self.mapped("work")))

    def test_an_empty_source_falls_through(self):
        os.environ[OPTION_BM] = "  "
        self.save(bm_projects="personal=saved")
        self.assertEqual("saved", self.mapped("personal"))
        for empty in ("", [], ["", " "]):
            self.save(bm_projects=empty)
            self.assertEqual("main", self.mapped("personal"), empty)


class TestSettingsFile(ConfigBase):
    def assertIgnored(self, why):
        self.assertEqual(self.defaults, paths.projects_roots())
        self.assertEqual("main", self.mapped("personal"))
        [warning] = paths.config_warnings()
        self.assertIn(str(self.settings), warning)
        self.assertIn(why, warning)
        self.assertNotIn("s3cret", warning)

    def test_missing_or_unrelated_settings_are_silent(self):
        self.assertEqual([], paths.config_warnings())
        for settings in ({}, {"pluginConfigs": {}}, {"pluginConfigs": {"other@m": 5}},
                         {"pluginConfigs": {"pm-flow@m": {}}}, {"pluginConfigs": {"pm-flow@m": {"options": {}}}}):
            self.write(json.dumps(settings))
            self.assertEqual(([], self.defaults), (paths.config_warnings(), paths.projects_roots()), settings)
        (self.tmp / "file").write_text("x")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "file")
        self.assertEqual([], paths.config_warnings())

    def test_two_marketplace_entries_ignore_the_file(self):
        options = {"options": {"projects_roots": "/a", "bm_projects": "personal=a"}}
        self.write(json.dumps({"pluginConfigs": {"pm-flow@one": options, "pm-flow@two": options}}))
        self.assertIgnored("more than one pm-flow@<marketplace>")

    def test_unreadable_or_invalid_files(self):
        for content in ('{"env": "s3cret",', b"\xff\xfe s3cret", "[" * 100_000):
            self.write(content)
            self.assertIgnored("unreadable or not valid JSON")
        self.settings.unlink()
        self.settings.mkdir()
        self.assertIgnored("unreadable or not valid JSON")

    def test_wrong_shapes(self):
        def entry(value):
            return {"pluginConfigs": {"pm-flow@m": value}}

        for settings in (
            ["s3cret"], "s3cret", None,
            {"pluginConfigs": ["s3cret"]}, {"pluginConfigs": None},
            entry("s3cret"), entry({"options": ["s3cret"]}),
            entry({"options": {"projects_roots": 5}}),
            entry({"options": {"projects_roots": ["/a", 5]}}),
            entry({"options": {"projects_roots": "/a", "bm_projects": {"personal": "s3cret"}}}),
        ):
            self.write(json.dumps(settings))
            self.assertIgnored("unexpected shape")

    def test_the_file_is_not_read_when_the_environment_provides_the_value(self):
        for roots, bm in (("PM_PROJECTS_ROOTS", "PM_BM_PROJECTS"), (OPTION_ROOTS, OPTION_BM)):
            with mock.patch.dict(os.environ, {roots: "/a", bm: "personal=a"}), \
                    mock.patch.object(paths, "_saved_options", side_effect=AssertionError("settings read")):
                self.assertEqual([Path("/a")], paths.projects_roots())
                self.assertEqual("a", self.mapped("personal"))

    def test_a_broken_file_is_reported_even_when_env_provides_the_options(self):
        self.write("{")
        os.environ.update(PM_PROJECTS_ROOTS=str(self.root), PM_BM_PROJECTS="personal=a")
        self.assertEqual(1, len(paths.config_warnings()))

    def test_pm_resolve_shows_the_warning(self):
        def pm(*args):
            p = self.pm(*args)
            self.assertEqual("", p.stderr)
            return p.stdout

        self.assertNotIn("warning", pm("resolve"))
        self.assertEqual([], json.loads(pm("resolve", "--json"))["warnings"])
        self.write('{"env": "s3cret",')
        text = pm("resolve")
        [line] = [line for line in text.splitlines() if line.startswith("warning: ")]
        self.assertIn(str(self.settings), line)
        data = json.loads(pm("resolve", "--json"))
        self.assertEqual([line.removeprefix("warning: ")], data["warnings"])
        self.assertNotIn("s3cret", text + json.dumps(data))
        self.assertNotIn("settings", pm("digest"))


class TestConfiguredRootEndToEnd(HookBase, ConfigBase):
    def test_hook_and_cli_find_the_same_project(self):
        root = self.tmp / "configured"
        project = self.project("alpha", parent=root)
        out = json.loads(self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(project)},
                                   extra_env={OPTION_ROOTS: str(root)}))
        self.assertIn("pm-flow: alpha", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(str(project), sessions.get_claim("s1")["candidate"])
        self.save(projects_roots=str(root))
        p = self.pm("resolve", project, "--json")
        self.assertEqual(str(project), json.loads(p.stdout)["project_dir"])

    def test_a_broken_settings_file_never_breaks_a_hook(self):
        self.write("{")
        project = self.project("beta")  # under a default root, so the hook has to read the file
        out = self.start("s1", project)
        self.assertIn("pm-flow: beta", out)
        self.assertNotIn("settings", out)
        self.assertFalse((self.data / "errors.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
