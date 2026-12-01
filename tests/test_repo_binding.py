"""A session in a linked source repository, or any worktree of it, belongs to the linking project."""
import json
import os
import shlex
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from test_hook import HookBase
from test_hookcore import Base
from test_pm import PM, dump

from pmflow import digest, events, gitutil, legacy, resolve, sessions


class RepoBase(Base):
    def link(self, name, status="active", ticket=None, parent=None, **links):
        d = self.project(name, status=status, ticket=ticket, parent=parent)
        data = self.read(d)
        data["links"].update(links)
        dump(d / ".pm-state.json", data)
        return d

    def worktree(self, repo, name="wt", branch="feature"):
        d = self.tmp / name
        self.git(repo, "worktree", "add", "-q", str(d), "-b", branch)
        return d

    def processes(self, cwd, reason):
        """The git commands (after the options every call carries) of one resolution."""
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(reason, resolve.resolve(str(cwd)).reason)
        return [call.args[0][call.args[0].index("-C") + 2:] for call in run.call_args_list]

    def failing(self, word, error=None):
        """git calls with `word` among their arguments time out (or fail as `error` says)."""
        real = subprocess.run

        def run(argv, *args, **kwargs):
            if word not in argv:
                return real(argv, *args, **kwargs)
            if isinstance(error, int):
                return subprocess.CompletedProcess(argv, error, "", "fatal")
            raise error or subprocess.TimeoutExpired(argv, 1)

        return mock.patch.object(subprocess, "run", run)


class TestGitHelpers(RepoBase):
    def test_common_dir_is_shared_by_a_repo_its_subdirectories_and_worktrees(self):
        repo = self.repo("repo")
        (repo / "a" / "b").mkdir(parents=True)
        wt = self.worktree(repo)
        (self.tmp / "alias").symlink_to(repo)
        for d in (repo, repo / "a" / "b", wt, self.tmp / "alias"):
            self.assertEqual(str(repo / ".git"), gitutil.common_dir(str(d)), d)

    def test_common_dir_outside_a_repo(self):
        (self.tmp / "file").write_text("x")
        for d in (self.tmp, self.tmp / "nope", self.tmp / "file", ""):
            self.assertIsNone(gitutil.common_dir(str(d)), d)

    def test_remote_key_ignores_transport_details(self):
        for url in (
            "https://Example.COM/Org/Team/Repo",
            "https://example.com/org/team/Repo.git",
            "https://example.com/org/team/Repo.git/",
            "http://user:secret@example.com:8080/org/team/Repo?x=1#frag",
            "ssh://git@example.com:22/org/team/Repo.git",
            "git://example.com/org/team/Repo",
            "git+ssh://git@example.com/org/team/Repo",
            "git@example.com:ORG/team/Repo.git",
            "example.com:org/team/Repo/",
            "git@example.com:/org/team/Repo.git?x#y",
        ):
            self.assertEqual("example.com/org/team/Repo", gitutil.remote_key(url), url)

    def test_remote_key_keeps_the_case_of_the_repo_name(self):
        self.assertNotEqual(gitutil.remote_key("https://h.test/o/Repo"), gitutil.remote_key("https://h.test/o/repo"))

    def test_remote_key_needs_a_host(self):
        for url in ("/srv/git/repo.git", "./a:b", "../repo", "~/repo", "file:///srv/repo", "owner/name", "repo",
                    "", "https://example.com", "https://example.com/", "git@example.com:", "ftp://h.test/o/r",
                    "https://h.test:port/o/r", "https://[::1/o/r", "transport::address", None, 5, ["x"]):
            self.assertIsNone(gitutil.remote_key(url), url)

    def test_remote_keys_cover_every_remote_as_stored_and_as_rewritten(self):
        repo = self.repo("repo", origin="alias:org/one.git")
        self.git(repo, "remote", "add", "second", "git@other.test:org/two.git")
        self.git(repo, "config", "url.https://real.test/.insteadOf", "alias:")
        self.assertEqual({"alias/org/one", "real.test/org/one", "other.test/org/two"}, gitutil.remote_keys(str(repo)))

    def test_remote_keys_include_a_push_url_as_stored_and_as_rewritten(self):
        repo = self.repo("repo", origin="https://host.test/org/fetch")
        self.git(repo, "config", "remote.origin.pushurl", "alias:org/push")
        self.git(repo, "config", "url.https://real.test/.insteadOf", "alias:")
        self.assertEqual({"host.test/org/fetch", "alias/org/push", "real.test/org/push"},
                         gitutil.remote_keys(str(repo)))
        a = self.link("a", repository="alias:org/push")
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)

    def test_remote_keys_without_remotes(self):
        self.assertEqual(set(), gitutil.remote_keys(str(self.repo("repo"))))

    def test_public_url_strips_credentials_query_and_fragment(self):
        for url, expected in (
            ("https://user:s3cret@h.test/o/r.git?t=s3cret#s3cret", "https://h.test/o/r.git"),
            ("https://s3cret@h.test:8443/o/r", "https://h.test:8443/o/r"),
            ("http://a@s3cret@h.test/o/r", "http://h.test/o/r"),
            ("ssh://git:s3cret@h.test:22/o/r", "ssh://git@h.test:22/o/r"),
            ("ssh://:s3cret@h.test/o/r", "ssh://h.test/o/r"),
            ("ssh://s3cret@h.test/o/r", "ssh://h.test/o/r"),
            ("git+ssh://s3cret:x@h.test/o/r", "git+ssh://h.test/o/r"),
            ("git://s3cret@h.test/o/r", "git://h.test/o/r"),
            ("https://git@h.test/o/r", "https://h.test/o/r"),
            ("s3cret@h.test:o/r", "h.test:o/r"),
            ("a@s3cret@h.test:o/r?x", "h.test:o/r"),
            ("s3?cr#et@h.test:o/r", "h.test:o/r"),
            ("git+ssh://git@h.test/o/r", "git+ssh://git@h.test/o/r"),
            ("git@h.test:o/r.git", "git@h.test:o/r.git"),
            ("git@h.test:o/r?t=s3cret#x", "git@h.test:o/r"),
            ("h.test:o/r", "h.test:o/r"),
        ):
            self.assertEqual(expected, gitutil.public_url(url), url)

    def test_public_url_refuses_local_and_malformed_urls(self):
        for url in ("/srv/repo", "file:///srv/repo", "owner/name", "",
                    # unencoded separators put a credential where the host or path is expected
                    "https://user:s3/cret@h.test/o/r", "https://s3/cret@h.test/o/r",
                    "https://user:s3#cret@h.test/o/r", "https://user:123/45@h.test/o/r",
                    "https://user:123#@h.test/o/r", "https://user:12/34#@h.test/o/r",
                    "user:s3cret@h.test:o/r", "user:s3/cret@h.test:o/r",
                    "https://h.test/o/r;token=s3cret", "ssh://git@h.test/o;s3cret/r", "git@h.test:o/r;s3cret"):
            self.assertIsNone(gitutil.public_url(url), url)

    def test_checkout_root_is_the_main_checkout(self):
        repo = self.repo("repo")
        (repo / "sub").mkdir()
        wt = self.worktree(repo)
        for d in (repo, repo / "sub", wt):
            self.assertEqual(str(repo), gitutil.checkout_root(str(d)), d)
        for d in (self.tmp, self.tmp / "nope", repo / ".git", ""):
            self.assertIsNone(gitutil.checkout_root(str(d)), d)

    def test_checkout_root_with_a_separate_git_dir_is_the_work_tree(self):
        work = self.tmp / "work"
        work.mkdir()
        self.git(work, "init", "-q", f"--separate-git-dir={self.tmp / 'store'}")
        self.assertEqual(str(work), gitutil.checkout_root(str(work)))
        named = self.tmp / "named"
        named.mkdir()
        (self.tmp / "elsewhere").mkdir()
        self.git(named, "init", "-q", f"--separate-git-dir={self.tmp / 'elsewhere' / '.git'}")
        self.assertEqual(str(named), gitutil.checkout_root(str(named)))

    def test_checkout_root_without_a_main_checkout_survives_the_worktree(self):
        origin = self.repo("origin-repo")
        self.git(origin, "clone", "-q", "--bare", str(origin), str(self.tmp / "bare.git"))
        separate = self.tmp / "separate"
        separate.mkdir()
        self.git(separate, "init", "-q", f"--separate-git-dir={self.tmp / 'store'}")
        self.git(separate, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        for name, repo, common in (("b", self.tmp / "bare.git", self.tmp / "bare.git"),
                                   ("s", separate, self.tmp / "store")):
            first = self.worktree(repo, f"{name}-one", f"{name}-one")
            second = self.worktree(repo, f"{name}-two", f"{name}-two")
            self.assertEqual(str(common), gitutil.checkout_root(str(first)), name)
            p = self.project(name)
            self.pm("update-links", p, "--source", first)
            self.git(repo, "worktree", "remove", str(first))
            self.assertEqual(p, resolve.resolve(str(second)).project_dir, name)

    def test_checkout_root_in_a_submodule_and_its_worktree(self):
        library = self.repo("library")
        repo = self.repo("repo")
        self.git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor/lib")
        module = repo / "vendor" / "lib"
        self.assertEqual(str(module), gitutil.checkout_root(str(module)))
        wt = self.worktree(module, "module-wt")
        self.assertEqual(str(repo / ".git" / "modules" / "vendor" / "lib"), gitutil.checkout_root(str(wt)))
        a = self.link("a", source=gitutil.checkout_root(str(wt)))
        self.assertEqual(a, resolve.resolve(str(module)).project_dir)


class TestReadCommonDir(RepoBase):
    """The reader used for linked sources must agree with git, and miss rather than guess."""

    def assertAsGit(self, *dirs):
        for d in dirs:
            expected = gitutil.common_dir(str(d))
            self.assertIsNotNone(expected, d)
            self.assertEqual(expected, gitutil.read_common_dir(str(d)), d)

    def assertUnread(self, *dirs):
        for d in dirs:
            self.assertIsNone(gitutil.read_common_dir(str(d)), d)

    def test_main_checkout_subdirectory_worktree_and_symlink(self):
        repo = self.repo("repo")
        (repo / "a" / "b").mkdir(parents=True)
        wt = self.worktree(repo)
        (wt / "sub").mkdir()
        (self.tmp / "alias").symlink_to(repo)
        (self.tmp / "deep-alias").symlink_to(repo / "a" / "b")
        self.assertAsGit(repo, repo / "a" / "b", wt, wt / "sub", self.tmp / "alias", self.tmp / "deep-alias",
                         repo / ".git", repo / ".git" / "refs", repo / ".git" / "worktrees" / "wt")

    def test_submodule(self):
        library = self.repo("library")
        repo = self.repo("repo")
        self.git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor/lib")
        self.assertAsGit(repo / "vendor" / "lib", repo / "vendor")
        self.assertNotEqual(gitutil.read_common_dir(str(repo)),
                            gitutil.read_common_dir(str(repo / "vendor" / "lib")))

    def test_separate_git_dir_and_its_worktree(self):
        work = self.tmp / "work"
        work.mkdir()
        self.git(work, "init", "-q", f"--separate-git-dir={self.tmp / 'store'}")
        self.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        self.assertAsGit(work, self.worktree(work))

    def test_bare_repo_and_its_worktree(self):
        outer = self.repo("outer")
        self.git(outer, "clone", "-q", "--bare", str(outer), str(outer / "nested.git"))
        bare = outer / "nested.git"
        wt = self.tmp / "bare-wt"
        self.git(bare, "worktree", "add", "-q", str(wt), "-b", "feature")
        self.assertAsGit(wt)
        for d in (bare, bare / "refs"):
            self.assertEqual(str(bare), gitutil.read_common_dir(str(d)), d)

    def test_missing_paths_removed_worktrees_and_plain_directories(self):
        repo = self.repo("repo")
        removed = self.worktree(repo, "removed", "one")
        self.git(repo, "worktree", "remove", str(removed))
        pruned = self.worktree(repo, "pruned", "two")
        shutil.rmtree(repo / ".git" / "worktrees" / "pruned")
        (repo / "file").write_text("x")
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertUnread(removed, pruned, plain, repo / "gone", repo / "gone" / "..", repo / "file", "")

    def test_junk_git_files_never_lead_to_the_enclosing_repo(self):
        repo = self.repo("repo")
        for i, content in enumerate((b"", b"junk", b"gitdir:", b"gitdir: ", b"gitdir: /no/such/dir\n",
                                     b"gitdir: a\x00b", b"gitdir: " + b"x" * 10_000, b"\xff\xfe\x00")):
            d = repo / f"junk{i}"
            (d / "sub").mkdir(parents=True)
            (d / ".git").write_bytes(content)
            self.assertUnread(d, d / "sub")
        dangling, empty, elsewhere = repo / "dangling", repo / "empty", repo / "elsewhere"
        for d in (dangling, empty / ".git", elsewhere):
            d.mkdir(parents=True)
        (dangling / ".git").symlink_to(self.tmp / "no-such-target")
        (elsewhere / ".git").write_text("gitdir: ..\n")  # an existing directory that is no git directory
        self.assertUnread(dangling, empty, elsewhere)

    def test_junk_commondir_files(self):
        repo = self.repo("repo")
        wt = self.worktree(repo)
        for content in (b"/no/such/dir\n", b"a\x00b", b"x" * 10_000):
            (repo / ".git" / "worktrees" / "wt" / "commondir").write_bytes(content)
            self.assertUnread(wt)

    def test_does_not_search_past_a_filesystem_boundary(self):
        repo = self.repo("repo")
        (repo / "mount").mkdir()
        real = os.stat

        def stat(path, *args, **kwargs):
            result = real(path, *args, **kwargs)
            if str(path) != str(repo):
                return result
            fields = list(result)
            fields[2] += 1  # st_dev
            return os.stat_result(fields)

        with mock.patch.object(os, "stat", stat):
            self.assertUnread(repo / "mount")


class TestResolveByRepo(RepoBase):
    def resolved(self, cwd, project, reason="repository link"):
        res = resolve.resolve(str(cwd))
        self.assertEqual((project, reason, []), (res.project_dir, res.reason, res.ambiguous))

    def unresolved(self, cwd, reason="no project"):
        res = resolve.resolve(str(cwd))
        self.assertEqual((None, reason, []), (res.project_dir, res.reason, res.ambiguous))

    def test_source_matches_the_repo_its_subdirectories_and_worktrees(self):
        repo = self.repo("repo")
        (repo / "sub").mkdir()
        wt = self.worktree(repo)
        a = self.link("a", source=str(repo))
        for d in (repo, repo / "sub", wt):
            self.resolved(d, a)
        self.assertEqual(str(wt), resolve.resolve(str(wt)).repo_root)

    def test_source_anywhere_in_a_repo_links_the_whole_repo(self):
        repo = self.repo("repo")
        (repo / "sub").mkdir()
        wt = self.worktree(repo)
        a = self.link("a", source=str(wt))
        self.resolved(repo, a)
        b = self.link("b", source=str(repo / "sub"))
        self.assertEqual([a, b], resolve.resolve(str(repo)).ambiguous)

    def test_source_expands_the_home_directory(self):
        repo = self.repo("repo")
        self.resolved(repo, self.link("a", source="~/repo"))

    def test_relative_and_missing_sources_match_nothing(self):
        repo = self.repo("repo")
        (repo / "sub").mkdir()
        self.link("relative", source="repo")
        self.link("dot", source=".")
        self.link("missing", source=str(repo / "gone"))
        self.link("dotdot", source=str(repo / "gone" / ".."))
        self.link("empty", source="")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)
        self.unresolved(repo / "sub")

    def test_other_repo_does_not_match(self):
        self.link("a", source=str(self.repo("repo")))
        self.unresolved(self.repo("other"))

    def test_repository_matches_any_remote_across_url_forms(self):
        repo = self.repo("repo", origin="git@host.test:Org/Tool.git")
        self.git(repo, "remote", "add", "upstream", "ssh://git@up.test:2222/team/Tool")
        a = self.link("a", repository="https://HOST.test/org/Tool")
        self.resolved(self.worktree(repo), a)
        self.link("a2", status="completed", repository="https://host.test/org/Tool")
        self.resolved(repo, a)
        b = self.link("b", repository="https://up.test/team/Tool.git")
        self.assertEqual([a, b], resolve.resolve(str(repo)).ambiguous)

    def test_a_linked_fork_that_is_not_origin_matches(self):
        clone = self.repo("clone", origin="https://host.test/upstream-org/tool.git")
        self.git(clone, "remote", "add", "fork", "git@host.test:contributor/tool.git")
        a = self.link("a", repository="https://host.test/contributor/tool")
        wt = self.worktree(clone)
        self.resolved(wt, a)
        self.assertTrue(events.event_matches(events.Event("commit", str(wt)), {}, a))

    def test_nested_projects_take_part_in_the_ancestor_rule_only(self):
        repo = self.repo("repo", branch="sc-100001/x")
        nested = self.link("nested", ticket="100001", parent=self.root / "group", source=str(repo))
        self.unresolved(repo, "no active project for sc-100001")
        self.resolved(nested, nested, "nearest .pm-state.json")

    def test_repository_matches_the_rewritten_remote(self):
        repo = self.repo("repo", origin="alias:org/tool")
        self.git(repo, "config", "url.https://real.test/.insteadOf", "alias:")
        self.resolved(repo, self.link("a", repository="git@real.test:org/tool.git"))

    def test_repository_shorthand_and_local_path_are_not_matched(self):
        repo = self.repo("repo", origin="https://host.test/org/tool")
        self.link("short", repository="org/tool")
        self.link("local", repository=str(repo))
        self.unresolved(repo)

    def test_nearest_state_file_wins(self):
        repo = self.repo("repo")
        self.link("linker", source=str(repo))
        inside = self.project("inside")
        self.git(inside, "init", "-q")
        self.link("linker2", source=str(inside))
        self.resolved(inside, inside, "nearest .pm-state.json")
        done = self.project("done", status="completed")
        self.git(done, "init", "-q")
        self.link("linker3", source=str(done))
        self.unresolved(done, "inactive: done")

    def test_branch_ticket_wins(self):
        repo = self.repo("repo", branch="sc-100001/x")
        self.link("linker", source=str(repo))
        t = self.link("ticketed", ticket="100001")
        self.resolved(repo, t, "branch ticket sc-100001")

    def test_ambiguous_branch_ticket_does_not_fall_through(self):
        repo = self.repo("repo", branch="sc-100001/x")
        self.link("linker", source=str(repo))
        a = self.link("t1", ticket="100001")
        b = self.link("t2", ticket="100001")
        res = resolve.resolve(str(repo))
        self.assertEqual((None, "ambiguous branch ticket sc-100001", [a, b]),
                         (res.project_dir, res.reason, res.ambiguous))

    def test_unknown_branch_ticket_falls_through_to_the_repo_link(self):
        repo = self.repo("repo", branch="sc-100001/x")
        self.link("done", status="archived", ticket="100001")
        self.unresolved(repo, "no active project for sc-100001")
        self.resolved(repo, self.link("linker", source=str(repo)))

    def test_ambiguous_link_after_an_unknown_ticket(self):
        repo = self.repo("repo", branch="sc-100001/x")
        a = self.link("a", source=str(repo))
        b = self.link("b", source=str(repo))
        res = resolve.resolve(str(repo))
        self.assertEqual(("ambiguous repository link", [a, b]), (res.reason, res.ambiguous))

    def test_inactive_and_migrated_projects_are_not_linked(self):
        repo = self.repo("repo")
        for status in ("completed", "complete", "archived"):
            self.link(status, status=status, source=str(repo), repo_default=True)
        (self.link("moved", source=str(repo)) / "MIGRATED_TO.md").write_text("x\n")
        self.unresolved(repo)
        self.resolved(repo, self.link("live", status="blocked", source=str(repo)))

    def test_shared_repo_is_ambiguous_until_one_project_is_the_default(self):
        repo = self.repo("repo", origin="https://host.test/o/r")
        a = self.link("a", source=str(repo))
        b = self.link("b", repository="https://host.test/o/r")
        res = resolve.resolve(str(repo))
        self.assertEqual((None, "ambiguous repository link", [a, b], str(repo)),
                         (res.project_dir, res.reason, res.ambiguous, res.repo_root))
        c = self.link("c", source=str(repo), repo_default=True)
        self.resolved(repo, c, "repository link (repo default)")
        d = self.link("d", source=str(repo), repo_default=True)
        res = resolve.resolve(str(repo))
        self.assertEqual((None, "ambiguous repository link", [a, b, c, d]),
                         (res.project_dir, res.reason, res.ambiguous))

    def test_only_a_json_true_makes_a_default(self):
        repo = self.repo("repo")
        self.link("a", source=str(repo), repo_default="true")
        self.link("b", source=str(repo), repo_default=1)
        self.assertEqual("ambiguous repository link", resolve.resolve(str(repo)).reason)

    def test_single_default_match_keeps_the_plain_reason(self):
        repo = self.repo("repo")
        self.resolved(repo, self.link("a", source=str(repo), repo_default=True))

    def test_junk_link_types_are_tolerated(self):
        repo = self.repo("repo", origin="https://host.test/o/r")
        for i, junk in enumerate((5, True, ["x"], {"a": 1}, None, "/a\x00b", "~nosuchuser/x", "https://[::1/o/r")):
            self.link(f"junk{i}", source=junk, repository=junk, repo_default=junk)
        d = self.project("junklinks")
        data = self.read(d)
        data["links"] = ["x"]
        dump(d / ".pm-state.json", data)
        self.unresolved(repo)
        self.resolved(repo, self.link("good", source=str(repo)))

    def test_not_a_work_tree(self):
        repo = self.repo("repo")
        self.link("a", source=str(repo))
        self.unresolved(repo / ".git")
        self.unresolved(self.tmp)

    def test_index_cached_without_repo_links_is_rebuilt(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo))
        mtime = (a / ".pm-state.json").stat().st_mtime_ns
        self.data.mkdir(mode=0o700, exist_ok=True)
        dump(self.data / "index.json", {"roots": [str(self.root)],
                                        "entries": {str(a): {"mtime": mtime, "status": "active", "tickets": []}}})
        self.resolved(repo, a)
        entry = json.loads((self.data / "index.json").read_text())["entries"][str(a)]
        self.assertEqual((str(repo), None, False),
                         (entry["source"], entry["repository"], entry["repo_default"]))

    def test_git_calls_do_not_grow_with_the_number_of_linked_projects(self):
        repo = self.repo("repo")
        self.link("a", source=str(repo))
        sources = [self.repo(f"other{i}") for i in range(5)]

        one = self.processes(repo, "repository link")
        for i, source in enumerate(sources):
            self.link(f"p{i}", source=str(source))
        self.link("gone", source=str(self.tmp / "gone"), repository="o/r")
        self.assertEqual(one, self.processes(repo, "repository link"))
        self.assertEqual(1, one.count(["rev-parse", "--git-common-dir"]))  # the cwd's
        self.assertEqual([], [args for args in one if args[0] in ("remote", "config")])

    def test_no_repo_links_cost_no_extra_git(self):
        repo = self.repo("repo")
        self.link("a")
        self.assertEqual([["rev-parse", "--show-toplevel"], ["rev-parse", "--abbrev-ref", "HEAD"]],
                         self.processes(repo, "no project"))


class TestEventsByRepo(RepoBase):
    def matches(self, repo_dir, project, claim_root=None, slug=None):
        claim = {"repo_root": str(claim_root) if claim_root else None}
        return events.event_matches(events.Event("commit", str(repo_dir), slug), claim, project)

    def test_sibling_worktree_of_the_claim_repo(self):
        repo = self.repo("repo")
        wt = self.worktree(repo)
        p = self.project("p")
        self.assertTrue(self.matches(wt, p, claim_root=repo))
        self.assertTrue(self.matches(repo, p, claim_root=wt))
        self.assertFalse(self.matches(self.repo("other"), p, claim_root=repo))

    def test_worktree_of_the_linked_source(self):
        repo = self.repo("repo")
        p = self.link("p", source=str(repo))
        self.assertTrue(self.matches(self.worktree(repo), p))
        self.assertFalse(self.matches(self.repo("other"), p))

    def test_remote_of_the_linked_repository_on_any_host(self):
        repo = self.repo("repo", origin="git@host.test:group/sub/tool.git")
        p = self.link("p", repository="https://host.test/group/sub/tool")
        self.assertTrue(self.matches(repo, p))
        self.assertFalse(self.matches(self.repo("other", origin="https://host.test/group/other"), p))

    def test_explicit_repo_slug_still_names_the_repo(self):
        repo = self.repo("repo")
        p = self.link("p", source=str(repo))
        self.assertFalse(self.matches(repo, p, claim_root=repo, slug="o/r"))

    def test_another_projects_ticket_branch_still_does_not_match(self):
        repo = self.repo("repo", branch="sc-100001/x")
        p = self.link("p", source=str(repo))
        self.link("t", ticket="100001")
        self.assertFalse(self.matches(repo, p))


class CliBase(RepoBase):
    def folder(self, name, root=None):
        d = (root or self.root) / name
        d.mkdir(parents=True)
        return d

    def snapshot(self, d):
        return {str(p.relative_to(d)): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}


class TestScaffoldLink(CliBase):
    def scaffolded(self, *args, cwd=None):
        out = self.pm("scaffold", *args, cwd=cwd).stdout
        return [line.strip() for line in out.splitlines() if "link" in line.lower()]

    def test_detects_the_repo_of_the_current_directory(self):
        repo = self.repo("repo", origin="https://user:s3cret@host.test/o/r.git?k=s3cret")
        wt = self.worktree(repo)
        (wt / "sub").mkdir()
        p = self.folder("p")
        lines = self.scaffolded("--only", "p", cwd=wt / "sub")
        self.assertEqual([f"Linked: source {repo}, repository https://host.test/o/r.git"], lines)
        links = self.read(p)["links"]
        self.assertEqual({"repository": "https://host.test/o/r.git", "source": str(repo), "branch": None,
                          "ticket": None, "pr": None}, links)
        self.assertNotIn("s3cret", (p / ".pm-state.json").read_text())

    def test_only_output_difference_is_the_link_line(self):
        repo = self.repo("repo")
        p = self.folder("p")
        plain = self.pm("scaffold", "--only", "p").stdout
        plain_files = self.snapshot(p)
        for f in p.iterdir():
            f.unlink()
        linked = self.pm("scaffold", "--only", "p", cwd=repo).stdout
        extra = [line for line in linked.splitlines() if line not in plain.splitlines()]
        self.assertEqual([f"  Linked: source {repo}"], extra)
        self.assertEqual(len(plain.splitlines()) + 1, len(linked.splitlines()))
        expected = json.loads(plain_files[".pm-state.json"])
        expected["links"]["source"] = str(repo)
        self.assertEqual(expected, self.read(p))
        linked_files = self.snapshot(p)
        del plain_files[".pm-state.json"], linked_files[".pm-state.json"]
        self.assertEqual(plain_files, linked_files)

    def test_repository_comes_from_origin_or_the_only_remote(self):
        for name, remotes, expected in (
            ("origin", {"a": "https://h.test/o/a", "origin": "https://h.test/o/b"}, "https://h.test/o/b"),
            ("only", {"up": "git@h.test:o/c.git"}, "git@h.test:o/c.git"),
            ("several", {"a": "https://h.test/o/a", "b": "https://h.test/o/b"}, None),
            ("local", {"origin": "/srv/git/r.git"}, None),
            ("none", {}, None),
        ):
            repo = self.repo(f"repo-{name}")
            for remote, url in remotes.items():
                self.git(repo, "remote", "add", remote, url)
            p = self.folder(name)
            self.scaffolded("--only", name, cwd=repo)
            self.assertEqual((str(repo), expected),
                             (self.read(p)["links"]["source"], self.read(p)["links"]["repository"]), name)

    def assertNotLinked(self, p):
        self.assertNotIn("source", self.read(p)["links"])
        self.assertIsNone(self.read(p)["links"]["repository"])

    def test_no_detection_outside_a_work_tree(self):
        p = self.folder("p")
        self.assertEqual([], self.scaffolded("--only", "p"))
        self.assertNotLinked(p)

    def test_a_repo_containing_the_project_root_is_never_detected(self):
        self.git(self.tmp, "init", "-q")  # a dotfiles repo at $HOME
        other = self.folder("elsewhere", root=self.tmp)
        p = self.folder("p")
        self.assertEqual([], self.scaffolded("--only", "p", cwd=other))
        self.assertNotLinked(p)

    def test_a_worktree_of_a_repo_containing_the_project_root_is_never_detected(self):
        home = self.repo("home")
        wt = self.worktree(home)
        root = home / "projects"
        p = self.folder("p", root=root)
        with mock.patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(root)}):
            self.assertEqual([], self.scaffolded("--only", "p", cwd=wt))
        self.assertNotLinked(p)

    def test_a_versioned_projects_folder_is_never_detected(self):
        self.git(self.root, "init", "-q")
        p = self.folder("p")
        self.assertEqual([], self.scaffolded("--only", "p", cwd=self.root))
        self.assertEqual([], self.scaffolded("--only", "p", cwd=p))
        self.assertNotLinked(p)

    def test_a_repo_inside_a_project_root_is_never_detected(self):
        p = self.folder("p")
        inner = self.folder("inner")
        self.git(inner, "init", "-q")
        self.assertEqual([], self.scaffolded("--only", "p", cwd=inner))
        self.assertNotLinked(p)

    def test_a_repo_overlapping_any_root_or_scanned_dir_is_never_detected(self):
        second = self.repo("second")
        scanned = self.repo("scanned")
        p = self.folder("p")
        with mock.patch.dict(os.environ, {"PM_PROJECTS_ROOTS": f"{self.root}{os.pathsep}{second / 'work'}"}):
            self.assertEqual([], self.scaffolded("--only", "p", cwd=second))
        self.assertNotLinked(p)
        q = self.folder("q", root=scanned)
        self.assertEqual([], self.scaffolded("--dirs", scanned, "--only", "q", cwd=scanned))
        self.assertNotLinked(q)

    def test_bulk_scaffold_full_and_several_projects_never_detect(self):
        repo = self.repo("repo")
        for command in (["scaffold"], ["full"], ["scaffold", "--only", "p", "q"]):
            p, q = self.root / "p", self.root / "q"
            for d in (p, q):
                d.mkdir(exist_ok=True)
                for f in d.iterdir():
                    f.unlink()
            out = self.pm(*command, cwd=repo).stdout
            self.assertNotIn("Linked", out, command)
            self.assertNotLinked(p)
            self.assertNotLinked(q)

    def test_bulk_scaffold_of_a_single_project_never_detects(self):
        p = self.folder("p")
        self.pm("scaffold", cwd=self.repo("repo"))
        self.assertNotLinked(p)

    def test_existing_state_file_is_not_linked(self):
        p = self.project("p")
        before = (p / ".pm-state.json").read_bytes()
        self.assertEqual([], self.scaffolded("--only", "p", cwd=self.repo("repo")))
        self.assertEqual(before, (p / ".pm-state.json").read_bytes())
        self.assertTrue((p / "README.md").exists())

    def test_source_stores_the_main_checkout(self):
        repo = self.repo("repo", origin="git@host.test:o/r.git")
        wt = self.worktree(repo)
        p = self.folder("p")
        lines = self.scaffolded("--only", "p", "--source", "wt")
        self.assertEqual([f"Linked: source {repo}, repository git@host.test:o/r.git"], lines)
        self.assertEqual(str(repo), self.read(p)["links"]["source"])
        self.assertEqual(p, resolve.resolve(str(wt)).project_dir)

    def test_explicit_source_expands_home_and_overrides_the_current_directory(self):
        repo = self.repo("repo")
        p = self.folder("p")
        self.scaffolded("--only", "p", "--source", "~/repo", cwd=self.repo("other"))
        self.assertEqual(str(repo), self.read(p)["links"]["source"])

    def test_bad_source_creates_nothing(self):
        repo = self.repo("repo")
        p, q = self.folder("p"), self.folder("q")
        moved = self.folder("moved")
        (moved / "MIGRATED_TO.md").write_text("x\n")
        plain = self.folder("plain", root=self.tmp)
        for args in (
            ["--source", repo],
            ["--only", "p", "q", "--source", repo],
            ["--only", "nope", "--source", repo],
            ["--only", "moved", "--source", repo],
            ["--only", "p", "--source", plain],
            ["--only", "p", "--source", self.tmp / "gone"],
            ["--only", "p", "--source", repo / ".git"],
            ["--only", "p", "--source", ""],
        ):
            for extra in ([], ["--dry-run"]):
                res = self.pm("scaffold", *args, *extra, cwd=repo, code=None)
                self.assertNotEqual(0, res.returncode, args)
                self.assertIn("ERROR", res.stderr, args)
                self.assertEqual("", res.stdout, args)
        self.assertEqual(([], []), (list(p.iterdir()), list(q.iterdir())))

    def test_source_with_existing_state_changes_nothing_and_says_how(self):
        repo = self.repo("repo")
        p = self.project("p")
        before = (p / ".pm-state.json").read_bytes()
        for complete in (False, True):  # the second run finds no file missing
            out = self.pm("scaffold", "--only", "p", "--source", repo).stdout
            self.assertIn(f"pm update-links {p} --source {repo}", out, complete)
            self.assertNotIn("Linked", out)
            self.assertEqual(before, (p / ".pm-state.json").read_bytes())
        self.assertTrue((p / "README.md").exists())

    def test_the_printed_update_links_command_works_from_a_bare_repo_worktree(self):
        origin = self.repo("repo")
        bare = self.tmp / "bare.git"
        self.git(origin, "clone", "-q", "--bare", str(origin), str(bare))
        wt = self.worktree(bare)
        p = self.project("p")
        out = self.pm("scaffold", "--only", "p", "--source", "wt").stdout  # relative to the cwd
        [line] = [line for line in out.splitlines() if "Not linked" in line]
        command = shlex.split(line.partition("use: ")[2])
        self.assertEqual(["pm", "update-links", str(p), "--source", str(wt)], command)
        self.pm(*command[1:], cwd=p)
        self.assertEqual(str(bare), self.read(p)["links"]["source"])

    def test_a_broken_template_override_costs_only_the_link(self):
        repo = self.repo("repo")
        template = self.tmp / ".claude" / "templates" / "pm-state-template.json"
        template.parent.mkdir(parents=True)
        for i, content in enumerate(("{", "[]", "null", '{"links": "x"}', '{"links": [1]}')):
            template.write_text(content)
            for how, args, cwd in (("source", ["--source", repo], None), ("detected", [], repo)):
                name = f"{how}{i}"
                p = self.folder(name)
                res = self.pm("scaffold", "--only", name, *args, cwd=cwd)
                [line] = [line.strip() for line in res.stdout.splitlines() if "link" in line.lower()]
                self.assertTrue(line.startswith("Not linked: "), line)
                self.assertEqual("", res.stderr)
                self.assertIn("Created 5 files", res.stdout)
                self.assertEqual(5, len(self.snapshot(p)), content)
                self.assertEqual(content, (p / ".pm-state.json").read_text())

    def test_dry_run_writes_nothing_and_says_what_it_would_link(self):
        repo = self.repo("repo", origin="https://s3cret@host.test/o/r")
        p = self.folder("p")
        for args, cwd in ((["--source", repo], None), ([], repo)):
            lines = self.scaffolded("--only", "p", "--dry-run", *args, cwd=cwd)
            self.assertEqual([f"[DRY-RUN] Would link: source {repo}, repository https://host.test/o/r"], lines)
            self.assertEqual([], list(p.iterdir()))


class TestUpdateLinks(CliBase):
    def test_source_is_stored_as_the_main_checkout_and_cleared(self):
        repo = self.repo("repo")
        wt = self.worktree(repo)
        p = self.project("p")
        out = self.pm("update-links", p, "--source", wt).stdout
        self.assertEqual(f"  Updated links.source: {repo}\n", out)
        self.assertEqual(str(repo), self.read(p)["links"]["source"])
        self.assertIsNone(self.read(p)["links"]["repository"])
        out = self.pm("update-links", p, "--source", "").stdout
        self.assertEqual("  Updated links.source: cleared\n", out)
        self.assertIsNone(self.read(p)["links"]["source"])

    def test_non_repo_source_writes_nothing(self):
        p = self.project("p")
        before = (p / ".pm-state.json").read_bytes()
        for source in (self.tmp, self.tmp / "gone"):
            res = self.pm("update-links", p, "--branch", "b", "--source", source, code=None)
            self.assertNotEqual(0, res.returncode)
            self.assertIn("ERROR", res.stderr)
            self.assertEqual("", res.stdout)
        self.assertEqual(before, (p / ".pm-state.json").read_bytes())

    def test_repo_default_is_a_boolean(self):
        p = self.project("p")
        out = self.pm("update-links", p, "--repo-default").stdout
        self.assertEqual("  Updated links.repo_default: true\n", out)
        self.assertIs(True, self.read(p)["links"]["repo_default"])
        self.pm("update-links", p, "--branch", "b")
        self.assertIs(True, self.read(p)["links"]["repo_default"])
        out = self.pm("update-links", p, "--no-repo-default").stdout
        self.assertEqual("  Updated links.repo_default: false\n", out)
        self.assertIs(False, self.read(p)["links"]["repo_default"])


class TestVisibility(CliBase):
    def test_resolve_and_digest_show_repo_results(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo))
        self.assertIn("reason: repository link\n", self.pm("resolve", repo).stdout)
        b = self.link("b", source=str(repo))
        out = self.pm("resolve", repo).stdout
        self.assertIn("reason: ambiguous repository link\n", out)
        self.assertIn(f"ambiguous: {a}, {b}\n", out)
        self.assertEqual("Ambiguous project: a, b", digest.build("s", resolve.resolve(str(repo)), []))
        data = self.read(b)
        data["links"]["repo_default"] = True
        dump(b / ".pm-state.json", data)
        self.assertIn("reason: repository link (repo default)\n", self.pm("resolve", repo).stdout)


class TestTiebreakHint(CliBase):
    def both(self, cwd):
        """The hint in `pm resolve` text output and the --json field, checked to agree."""
        text = self.pm("resolve", cwd).stdout
        data = json.loads(self.pm("resolve", cwd, "--json").stdout)
        hint = data.get("hint")
        if hint is None:
            self.assertNotIn("hint:", text)
            self.assertNotIn("repo-default", text)
        else:
            self.assertIn(f"hint: {hint}\n", text)
        return hint

    def commands(self, hint):
        return [shlex.split(line) for line in hint.splitlines()[1:]]

    def run_command(self, command):
        self.assertEqual(["pm", "update-links"], command[:2])
        self.pm(*command[1:])

    def test_the_printed_command_settles_a_shared_repo(self):
        repo = self.repo("repo")
        a = self.link("it's a project; $HOME", source=str(repo))
        b = self.link("b", source=str(repo))
        hint = self.both(repo)
        self.assertEqual("run ONE of these lines, for the project to keep as the repo default:",
                         hint.splitlines()[0])
        commands = self.commands(hint)
        self.assertEqual([["pm", "update-links", str(d), "--repo-default"] for d in (b, a)], commands)
        self.run_command(commands[1])
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)
        self.assertIsNone(self.both(repo))

    def test_extra_defaults_are_to_be_removed(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo), repo_default=True)
        b = self.link("b", source=str(repo), repo_default=True)
        self.link("c", source=str(repo))
        hint = self.both(repo)
        self.assertNotIn(" --repo-default", hint)
        self.assertEqual("several are the repo default; run the lines for every project except the one to keep:",
                         hint.splitlines()[0])
        commands = self.commands(hint)
        self.assertEqual([["pm", "update-links", str(d), "--no-repo-default"] for d in (a, b)], commands)
        self.run_command(commands[0])
        self.assertEqual(b, resolve.resolve(str(repo)).project_dir)

    def test_no_hint_for_other_reasons(self):
        repo = self.repo("repo", branch="sc-100001/x")
        self.assertIsNone(self.both(repo))  # no active project for the ticket
        self.link("a", source=str(repo))
        self.assertIsNone(self.both(repo))  # repository link
        self.link("t1", ticket="100001")
        self.link("t2", ticket="100001")
        self.assertIsNone(self.both(repo))  # ambiguous branch ticket
        self.assertIsNone(self.both(self.tmp))


class TestFailedGit(RepoBase):
    """A git call that fails must not turn several candidates into one."""

    def shared(self, **branch):
        repo = self.repo("repo", origin="https://host.test/o/r", **branch)
        a = self.link("a", source=str(repo))
        b = self.link("b", repository="https://host.test/o/r")
        self.assertEqual([a, b], resolve.resolve(str(repo)).ambiguous)
        return repo, a, b

    def assertNothing(self, repo, reason="no project"):
        res = resolve.resolve(str(repo))
        self.assertEqual((None, reason, []), (res.project_dir, res.reason, res.ambiguous))

    def test_a_failed_common_dir_or_remote_listing_matches_nothing(self):
        repo, _, _ = self.shared()
        for word in ("--git-common-dir", "config", "remote"):
            for error in (None, OSError("no git"), 128):
                with self.subTest(word=word, error=error), self.failing(word, error):
                    self.assertNothing(repo)

    def test_no_remotes_is_not_a_failure(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo))
        self.link("b", repository="https://host.test/o/r")
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)

    def test_an_unanswered_branch_lookup_does_not_fall_through(self):
        repo = self.repo("repo", branch="sc-100001/x")
        self.link("linker", source=str(repo))
        self.link("ticketed", ticket="100001")
        for error in (None, OSError("no git")):
            with self.failing("--abbrev-ref", error):
                self.assertNothing(repo, "git did not answer")

    def test_a_repo_without_commits_still_resolves_by_link(self):
        repo = self.tmp / "unborn"
        repo.mkdir()
        self.git(repo, "init", "-q")
        a = self.link("a", source=str(repo))
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)

    def test_a_broken_state_file_keeps_its_cached_links_ticket_and_status(self):
        repo, a, b = self.shared()
        done = self.link("done", status="completed", ticket="100009", source=str(repo))
        resolve.index()
        good = (b / ".pm-state.json").read_text()
        for broken in ("{", "[]", '{"links": ["x"]}'):
            for d in (b, done):
                (d / ".pm-state.json").write_text(broken)
            self.assertEqual([a, b], resolve.resolve(str(repo)).ambiguous, broken)
            self.assertEqual("completed", resolve.index()[str(done)]["status"])
            self.assertEqual(["100009"], resolve.index()[str(done)]["tickets"])
        (b / ".pm-state.json").write_text(good.replace("host.test/o/r", "host.test/o/other"))
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)

    def test_a_broken_state_file_never_seen_before_links_nothing(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo))
        (self.link("b", source=str(repo)) / ".pm-state.json").write_text("{")
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)


class TestHostileLayouts(RepoBase):
    def test_a_committed_bare_layout_is_not_a_repository(self):
        clone = self.repo("clone")
        fake = clone / "fake"
        for d in (fake / "objects", fake / "refs"):
            d.mkdir(parents=True)
        (fake / "HEAD").write_text("ref: refs/heads/main\n")
        (fake / "config").write_text('[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n'
                                     '[remote "origin"]\n\turl = https://host.test/o/r\n')
        a = self.link("a", repository="https://host.test/o/r")
        res = resolve.resolve(str(fake))
        self.assertEqual((None, None), (res.project_dir, res.repo_root))
        self.assertFalse(events.event_matches(events.Event("commit", str(fake)), {}, a))


class TestOneProjectTwoPaths(RepoBase):
    def test_a_symlinked_root_or_project_folder_counts_once(self):
        repo = self.repo("repo", branch="sc-100001/x")
        a = self.link("a", source=str(repo))
        (self.root / "b-alias").symlink_to(a)
        (self.tmp / "root-alias").symlink_to(self.root)
        os.environ["PM_PROJECTS_ROOTS"] = f"{self.root}{os.pathsep}{self.tmp / 'root-alias'}"
        self.assertEqual([str(a)], list(resolve.index()))
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)


class TestOddStateFiles(RepoBase):
    def test_a_non_string_status_counts_as_active(self):
        repo = self.repo("repo")
        a = self.link("a", source=str(repo))
        for status in (["completed"], {"a": 1}, 5, None):
            data = self.read(a)
            data["health"]["status"] = status
            dump(a / ".pm-state.json", data)
            self.assertEqual(a, resolve.resolve(str(repo)).project_dir, status)
            self.assertEqual(a, resolve.resolve(str(a)).project_dir, status)

    def test_the_index_cache_holds_no_credential(self):
        repo = self.repo("repo", origin="https://host.test/o/r")
        url = "https://user:s3cret@host.test/o/r?k=s3cret"
        a = self.link("a", repository=url)
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)
        self.assertNotIn("s3cret", (self.data / "index.json").read_text())
        self.pm("update-links", a, "--repository", url)
        self.assertEqual(url, self.read(a)["links"]["repository"])


class TestHostileCwd(CliBase):
    def test_scaffold_from_a_deleted_directory(self):
        p = self.folder("p")
        gone = self.folder("gone", root=self.tmp)

        def vanish():
            os.chdir(gone)
            os.rmdir(gone)

        res = subprocess.run([str(PM), "scaffold", "--only", "p"], preexec_fn=vanish, env=os.environ,
                             capture_output=True, text=True)
        self.assertEqual((0, ""), (res.returncode, res.stderr))
        self.assertNotIn("source", self.read(p)["links"])

    def test_detection_tolerates_a_failed_second_git_call(self):
        repo = self.repo("repo")
        with mock.patch.object(legacy, "git", lambda cwd, *args: None):
            self.assertIsNone(legacy._detected_link(str(repo), [self.root]))


class TestEnclosingRepo(CliBase):
    """A folder that is no repo itself must not silently link a home or projects-holding repo."""

    def test_a_repo_holding_the_home_directory_is_never_detected(self):
        for name, home in (("equal", "equal"), ("above", "above/user")):
            repo = self.repo(name)
            (self.tmp / home).mkdir(exist_ok=True)
            p = self.folder(name)
            with mock.patch.dict(os.environ, {"HOME": str(self.tmp / home)}):
                self.pm("scaffold", "--only", name, cwd=repo)
            self.assertNotIn("source", self.read(p)["links"], name)

    def refused(self, path, enclosing):
        p, q = self.folder("p"), self.project("q")
        before = self.snapshot(q)
        for args in (["scaffold", "--only", "p"], ["scaffold", "--only", "p", "--dry-run"], ["update-links", q]):
            res = self.pm(*args, "--source", path, code=None)
            self.assertEqual((1, ""), (res.returncode, res.stdout), args)
            self.assertIn("ERROR", res.stderr)
            self.assertIn(f"--source {enclosing}", res.stderr)
        self.assertEqual(([], before), (list(p.iterdir()), self.snapshot(q)))
        return p, q

    def accepted(self, p, q, path, root):
        self.pm("scaffold", "--only", "p", "--source", path)
        self.pm("update-links", q, "--source", path)
        self.assertEqual([str(root)] * 2, [self.read(d)["links"]["source"] for d in (p, q)])

    def test_explicit_source_inside_a_home_repo(self):
        home = self.repo("home")
        (home / "sub").mkdir()
        wt = self.worktree(home)
        (wt / "sub").mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            p, q = self.refused(home / "sub", home)
            for d in (p, q):
                shutil.rmtree(d)
            p, q = self.refused(wt / "sub", home)
            self.accepted(p, q, wt, home)
            self.assertEqual([p, q], resolve.resolve(str(home / "sub")).ambiguous)  # matching is unguarded

    def test_explicit_source_inside_a_repo_holding_a_project_root(self):
        holder = self.repo("holder")
        (holder / "sub").mkdir()
        self.root = holder / "projects"
        self.root.mkdir()
        with mock.patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(self.root)}):
            p, q = self.refused(holder / "sub", holder)
            self.accepted(p, q, holder, holder)

    def test_explicit_source_in_an_ordinary_subfolder(self):
        repo = self.repo("repo")
        (repo / "sub").mkdir()
        self.accepted(self.folder("p"), self.project("q"), repo / "sub", repo)


class TestMigrateKeepsLinks(CliBase):
    def migrated(self, name, links):
        d = self.folder(name)
        dump(d / ".pm-state.json", {"version": "2.0", "project_id": name, "links": links})
        self.pm("migrate")
        return self.read(d)["links"]

    def test_source_and_repo_default_survive(self):
        self.assertEqual({"repository": None, "branch": None, "ticket": None, "pr": None,
                          "source": "~/repo", "repo_default": False},
                         self.migrated("a", {"source": "~/repo", "repo_default": False}))
        self.assertEqual({"repository", "branch", "ticket", "pr"}, set(self.migrated("b", {})))


class TestHookInAWorktree(HookBase, RepoBase):
    def test_start_sets_the_candidate_and_a_commit_opens_the_session(self):
        repo = self.repo("repo")
        wt = self.worktree(repo)
        p = self.link("p", source=str(repo))
        out = json.loads(self.start("s1", wt))
        self.assertIn("pm-flow: p", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(str(p), sessions.get_claim("s1")["candidate"])
        self.assertIsNone(self.read(p)["current_session"])
        self.bash("s1", wt, "git commit -m x")
        self.assertEqual(1, self.read(p)["current_session"]["commits"])
        self.bash("s1", wt, f"git -C {repo} commit -m y")
        self.assertEqual(2, self.read(p)["current_session"]["commits"])
        self.assertFalse((self.data / "errors.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
