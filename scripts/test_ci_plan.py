"""Exercise the CI planning helper against real Git histories and a fake status API."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

# Copied into a project, the helper sits beside this test.
HELPER = Path(__file__).resolve().with_name("ci-plan.py")
if not HELPER.is_file():
    HELPER = Path(__file__).resolve().parents[1] / "scripts/ci-plan.py"
VALIDATED = "CI / validated (pull_request)"
PUSHED = "CI / validated (push)"
GATE = "CI / pr-gate (pull_request)"
FULL_RUN = {"code": True, "validated": False, "validate": True, "image": True}
DOCS_ONLY = {"code": False, "validated": False, "validate": False, "image": True}
DOCS = ["--non-shipping", "/*.md", "--non-shipping", "docs/**"]


class StatusApi(http.server.BaseHTTPRequestHandler):
    statuses: dict = {}
    mode = None
    requests: list = []

    def do_GET(self):  # noqa: N802 - http.server API
        type(self).requests.append((self.path, self.headers.get("Authorization")))
        mode = type(self).mode if self.path != "/elsewhere" else None
        if mode == "error":
            self.send_response(500)
            self.end_headers()
            return
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            return
        if self.path == "/elsewhere":
            body = json.dumps({"statuses": [{"context": VALIDATED, "status": "success"}]}).encode()
        elif mode in ("list", "null"):
            body = b"[]" if mode == "list" else b"null"
        else:
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            size = min(int(query.get("limit", ["30"])[0]), 50)
            start = (int(query.get("page", ["1"])[0]) - 1) * size
            found = type(self).statuses.get(url.path.split("/commits/", 1)[1].split("/", 1)[0], [])
            body = json.dumps({"statuses": found[start:start + size] or None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class CiPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StatusApi)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        StatusApi.statuses, StatusApi.mode, StatusApi.requests = {}, None, []
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "ci@example.test")
        self.git("config", "user.name", "CI")
        self.base = self.commit({"README.md": "readme\n", "src/app.py": "print(1)\n", "docs/guide.md": "guide\n"})

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files, message="change"):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def branch(self, name, start, files):
        self.git("checkout", "-q", "-b", name, start)
        sha = self.commit(files)
        self.git("checkout", "-q", "main")
        return sha

    def merge(self, head):
        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request", head)
        return self.git("rev-parse", "HEAD")

    def merge_code(self, name, value, state="success"):
        head = self.branch(name, "main", {"src/app.py": f"print({value})\n"})
        if state:
            self.checked(head, state)
        return self.merge(head)

    def plan(self, env, args=DOCS):
        output = Path(self.tmp.name) / "output"
        output.write_text("")
        base_env = {
            "PATH": os.environ["PATH"], "HOME": self.tmp.name, "FORGEJO_OUTPUT": str(output),
            "FORGEJO_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
            "FORGEJO_REPOSITORY": "owner/app", "FORGEJO_READ_TOKEN": "read-token",
        }
        result = subprocess.run([sys.executable, str(HELPER), *args], cwd=self.repo, env={**base_env, **env},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("read-token", result.stdout + result.stderr)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return {key: value == "true" for key, value in values.items()}

    def pull_request(self, base, head):
        return self.plan({"FORGEJO_EVENT_NAME": "pull_request", "FORGEJO_REF": "refs/pull/7/head",
                          "FORGEJO_SHA": "f" * 40, "PR_BASE_SHA": base, "PR_HEAD_SHA": head})

    def main_push(self, before, sha, **env):
        return self.plan({"FORGEJO_EVENT_NAME": "push", "FORGEJO_REF": "refs/heads/main",
                          "FORGEJO_SHA": sha, "PUSH_BEFORE_SHA": before, **env})

    def checked(self, sha, state="success", context=VALIDATED, key="status", creator=None):
        StatusApi.statuses.setdefault(sha, []).append({"context": context, key: state, "creator": creator})

    def skipped(self, sha):
        """What a docs-only PR head reports: a green gate and a skipped proof."""
        self.checked(sha, context=GATE)
        self.checked(sha, "skipped")

    # --- Pull requests -------------------------------------------------------------

    def test_first_parent_proof_is_not_evidence_for_the_merged_tree(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        before = self.commit({"src/other.py": "x\n"})
        self.checked(before)
        merged = self.merge(head)
        self.assertTrue(self.main_push(before, merged)["validate"])

    def test_docs_only_pull_request_skips_source_checks(self):
        head = self.branch("docs", self.base, {"README.md": "better\n", "docs/new/page.md": "x\n"})
        self.assertEqual(self.pull_request(self.base, head),
                         {"code": False, "validated": False, "validate": False, "image": False})

    def test_code_change_in_pull_request_runs_everything(self):
        head = self.branch("code", self.base, {"README.md": "better\n", "src/app.py": "print(2)\n"})
        self.assertEqual(self.pull_request(self.base, head),
                         {"code": True, "validated": False, "validate": True, "image": True})

    def test_pull_request_diff_starts_from_the_merge_base(self):
        head = self.branch("docs", self.base, {"docs/guide.md": "more\n"})
        advanced = self.commit({"src/app.py": "print(3)\n"})  # main moved on with code
        self.assertFalse(self.pull_request(advanced, head)["code"])

    def test_unknown_pull_request_base_runs_everything(self):
        head = self.branch("docs", self.base, {"README.md": "better\n"})
        for base in ("", "0" * 40, "e" * 40):
            with self.subTest(base=base):
                self.assertEqual(self.pull_request(base, head),
                                 {"code": True, "validated": False, "validate": True, "image": True})

    def test_without_patterns_every_change_is_code(self):
        head = self.branch("docs", self.base, {"README.md": "better\n"})
        result = self.plan({"FORGEJO_EVENT_NAME": "pull_request", "PR_BASE_SHA": self.base, "PR_HEAD_SHA": head},
                           args=[])
        self.assertTrue(result["code"])

    def test_patterns_anchor_and_span_directories_as_documented(self):
        cases = [
            (["/*.md"], {"CHANGELOG.md": "x\n"}, False),
            (["/*.md"], {"src/notes.md": "x\n"}, True),       # anchored to the root
            (["*.md"], {"src/notes.md": "x\n"}, False),       # a bare name matches at any depth
            (["docs/**"], {"docs/a/b/c.txt": "x\n"}, False),
            (["docs/*"], {"docs/a/b.txt": "x\n"}, True),      # * stays in one directory
            (["docs/**"], {"src/docs/x.md": "x\n"}, True),    # a path pattern is anchored
            (["/*.md"], {"README.mdx": "x\n"}, True),
        ]
        for number, (patterns, files, code) in enumerate(cases):
            with self.subTest(patterns=patterns, files=files):
                head = self.branch(f"case-{number}", self.base, files)
                args = [arg for pattern in patterns for arg in ("--non-shipping", pattern)]
                result = self.plan({"FORGEJO_EVENT_NAME": "pull_request", "PR_BASE_SHA": self.base,
                                    "PR_HEAD_SHA": head}, args=args)
                self.assertEqual(result["code"], code)

    # --- Default-branch pushes -----------------------------------------------------

    def test_merge_of_an_up_to_date_validated_head_skips_source_checks(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        self.checked(head)
        merged = self.merge(head)
        self.assertEqual(self.main_push(self.base, merged), {"code": True, "validated": True, "validate": False, "image": True})
        path, auth = StatusApi.requests[0]
        self.assertEqual(path, f"/api/v1/repos/owner/app/commits/{head}/status?limit=50&page=1")
        self.assertEqual(auth, "token read-token")

    def test_fast_forward_of_a_validated_head_skips_source_checks(self):
        head = self.commit({"src/app.py": "print(2)\n"})
        self.checked(head, key="state")  # accept either field name
        self.checked(head, "pending", PUSHED)  # this push's own job
        self.assertEqual(self.main_push(self.base, head), {"code": True, "validated": True, "validate": False, "image": True})

    def test_merge_of_a_head_behind_main_runs_everything(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        self.checked(head)
        before = self.commit({"src/other.py": "x\n"})  # main moved on, so the merged tree is new
        merged = self.merge(head)
        self.assertEqual(self.main_push(before, merged), {"code": True, "validated": False, "validate": True, "image": True})

    def test_proof_that_failed_was_skipped_is_missing_or_is_another_check_runs_everything(self):
        cases = ([("failure", VALIDATED)], [("pending", VALIDATED)], [("skipped", VALIDATED), ("success", GATE)],
                 [("success", "CI / quality (pull_request)")], [("success", VALIDATED), ("failure", PUSHED)], [])
        for number, statuses in enumerate(cases):
            with self.subTest(statuses=statuses):
                before = self.git("rev-parse", "main")
                head = self.branch(f"code-{number}", before, {"src/app.py": f"print({number + 2})\n"})
                for state, context in statuses:
                    self.checked(head, state, context)
                merged = self.merge(head)
                self.assertTrue(self.main_push(before, merged)["validate"])

    def test_status_api_failure_odd_response_redirect_or_missing_token_runs_everything(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        self.checked(head)
        merged = self.merge(head)
        for mode in ("error", "list", "null", "redirect"):
            with self.subTest(mode=mode):
                StatusApi.mode = mode
                self.assertTrue(self.main_push(self.base, merged)["validate"])
        StatusApi.mode = None
        self.assertTrue(self.main_push(self.base, merged, FORGEJO_READ_TOKEN="")["validate"])
        # The redirect target never saw the token.
        self.assertNotIn(("/elsewhere", "token read-token"), StatusApi.requests)

    def test_missing_server_url_proves_nothing(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        self.checked(head)
        merged = self.merge(head)
        self.assertEqual(self.main_push(self.base, merged, FORGEJO_URL=""), FULL_RUN)
        self.assertEqual(StatusApi.requests, [])

    def test_docs_only_main_push_needs_no_checks_but_still_publishes_its_image(self):
        # Publishing every main commit keeps `latest` on the branch head when a docs-only
        # commit lands while an earlier code commit is still publishing.
        before = self.merge_code("code", 2)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        self.assertEqual(self.main_push(before, merged), DOCS_ONLY)
        # A second docs-only merge looks past the first one to the same validated code.
        again = self.merge(self.branch("docs-2", merged, {"README.md": "more\n"}))
        self.assertEqual(self.main_push(merged, again), DOCS_ONLY)

    def test_docs_only_main_push_onto_unvalidated_code_runs_everything(self):
        for number, state in enumerate(("failure", "pending", None)):
            with self.subTest(state=state):
                before = self.merge_code(f"code-{number}", number + 2, state)
                head = self.branch(f"docs-{number}", before, {"docs/guide.md": f"{number}\n"})
                self.skipped(head)
                merged = self.merge(head)
                self.assertEqual(self.main_push(before, merged), FULL_RUN)
                # Another docs-only merge must not launder it either.
                head = self.branch(f"docs-{number}-again", merged, {"README.md": f"{number}\n"})
                self.skipped(head)
                again = self.merge(head)
                self.assertEqual(self.main_push(merged, again), FULL_RUN)

    def test_docs_only_main_push_runs_everything_when_the_status_cannot_be_read(self):
        before = self.merge_code("code", 2)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        StatusApi.mode = "error"
        self.assertEqual(self.main_push(before, merged), FULL_RUN)

    def test_docs_only_history_without_a_validated_code_commit_runs_everything(self):
        merged = self.merge(self.branch("docs", self.base, {"docs/guide.md": "more\n"}))
        self.assertEqual(self.main_push(self.base, merged), FULL_RUN)

    def test_docs_only_push_onto_failed_code_above_proven_code_runs_everything(self):
        self.merge_code("good", 2)
        for number, state in enumerate((None, "failure")):
            with self.subTest(state=state):
                before = self.merge_code(f"bad-{number}", number + 3, state)
                merged = self.merge(self.branch(f"docs-{number}", before, {"docs/guide.md": f"{number}\n"}))
                self.assertEqual(self.main_push(before, merged), FULL_RUN)

    def test_failure_on_main_outweighs_a_pull_request_that_passed(self):
        before = self.merge_code("code", 2)
        self.checked(before, "failure", PUSHED)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        self.assertEqual(self.main_push(before, merged), FULL_RUN)
        # The same when the failure is on a docs-only commit above proven code.
        StatusApi.statuses.pop(before)
        self.checked(merged, "failure", PUSHED)
        again = self.merge(self.branch("docs-2", merged, {"README.md": "more\n"}))
        self.assertEqual(self.main_push(merged, again), FULL_RUN)

    def test_failure_on_a_later_page_of_statuses_is_seen(self):
        before = self.merge_code("code", 2)
        self.checked(before)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        for number in range(60):
            self.checked(before, context=f"Other / job {number} (push)")
        self.assertEqual(self.main_push(before, merged), DOCS_ONLY)
        self.checked(before, "failure", PUSHED)
        self.assertEqual(self.main_push(before, merged), FULL_RUN)

    def test_ignored_submodule_and_oddly_named_files_count_as_code(self):
        head = self.branch("odd", self.base, {" README.md": "x\n"})
        result = self.plan({"FORGEJO_EVENT_NAME": "pull_request", "PR_BASE_SHA": self.base, "PR_HEAD_SHA": head},
                           args=["--non-shipping", "/README.md"])
        self.assertEqual(result, FULL_RUN)
        self.commit({".gitmodules": '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n'})
        for sha in ("a" * 40, "b" * 40):
            before = self.git("rev-parse", "HEAD")
            self.git("update-index", "--add", "--cacheinfo", f"160000,{sha},lib")
            self.git("commit", "-q", "-m", "pin")
        (self.repo / "README.md").write_text("more\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "docs")
        self.assertEqual(self.pull_request(before, self.git("rev-parse", "HEAD")), FULL_RUN)

    def test_validated_code_after_unvalidated_code_clears_later_docs_only_pushes(self):
        self.merge_code("bad", 2, "failure")
        before = self.merge_code("fix", 3)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        self.assertEqual(self.main_push(before, merged), DOCS_ONLY)

    def test_docs_only_pull_request_does_not_validate_a_code_push(self):
        bad = self.merge_code("bad", 2, "failure")
        head = self.branch("docs", bad, {"docs/guide.md": "more\n"})
        self.skipped(head)
        merged = self.merge(head)
        # One push that carries both: its diff is code, but the green gate skipped the checks.
        self.assertEqual(self.main_push(self.base, merged), FULL_RUN)

    def test_docs_only_pull_request_that_reverts_a_stacked_fix_runs_everything(self):
        broken = self.merge_code("bad", 2, "failure")
        fix = self.branch("fix", broken, {"src/app.py": "print(3)\n"})
        self.checked(fix)
        docs = self.branch("docs", fix, {"src/app.py": "print(2)\n", "docs/guide.md": "more\n"})
        self.assertFalse(self.pull_request(broken, docs)["validate"])  # planned while main was broken
        self.skipped(docs)
        fixed = self.merge(fix)
        merged = self.merge(docs)
        self.assertEqual(self.main_push(fixed, merged), FULL_RUN)

    def test_force_push_back_to_unvalidated_code_runs_everything(self):
        broken = self.merge_code("bad", 2, "failure")
        fixed = self.merge_code("fix", 3)
        self.assertEqual(self.main_push(fixed, broken), FULL_RUN)

    def test_own_push_run_proves_the_code_for_a_later_docs_only_push(self):
        before = self.merge_code("code", 2, None)
        merged = self.merge(self.branch("docs", before, {"docs/guide.md": "more\n"}))
        self.checked(before, "pending", PUSHED)
        self.assertEqual(self.main_push(before, merged), FULL_RUN)
        StatusApi.statuses = {}
        self.checked(before, context=PUSHED)
        self.assertEqual(self.main_push(before, merged), DOCS_ONLY)

    def test_status_posted_through_the_api_is_not_proof(self):
        head = self.branch("code", self.base, {"src/app.py": "print(2)\n"})
        self.checked(head, creator={"login": "someone"})
        self.assertEqual(self.main_push(self.base, self.merge(head)), FULL_RUN)

    def test_duplicate_statuses_must_all_be_successful(self):
        for number, states in enumerate((("success", "failure"), ("failure", "success"))):
            with self.subTest(states=states):
                before = self.git("rev-parse", "main")
                head = self.branch(f"code-{number}", before, {"src/app.py": f"print({number + 2})\n"})
                for state in states:
                    self.checked(head, state)
                self.assertEqual(self.main_push(before, self.merge(head)), FULL_RUN)

    def test_rename_from_a_shipping_to_a_non_shipping_path_is_code(self):
        before = self.merge_code("code", 2)
        self.git("checkout", "-q", "-b", "rename", before)
        self.git("mv", "src/app.py", "docs/app.py")
        self.git("commit", "-q", "-m", "move")
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.pull_request(before, head), FULL_RUN)
        self.assertEqual(self.main_push(before, self.merge(head)), FULL_RUN)

    def test_push_with_unknown_before_runs_everything_even_when_its_tree_is_proven(self):
        head = self.commit({"src/app.py": "print(2)\n"})
        self.checked(head)
        for before in ("", "0" * 40, "e" * 40):
            with self.subTest(before=before):
                self.assertEqual(self.main_push(before, head), {"code": True, "validated": False, "validate": True, "image": True})

    def test_other_events_and_branches_get_the_full_run(self):
        head = self.commit({"README.md": "x\n"})
        for event, ref in (("push", "refs/heads/feature"), ("workflow_dispatch", "refs/heads/main"),
                           ("schedule", "refs/heads/main")):
            with self.subTest(event=event, ref=ref):
                result = self.plan({"FORGEJO_EVENT_NAME": event, "FORGEJO_REF": ref, "FORGEJO_SHA": head,
                                    "PUSH_BEFORE_SHA": self.base})
                self.assertEqual(result, {"code": True, "validated": False, "validate": True, "image": True})

    def test_custom_default_branch_and_proof_context(self):
        self.git("branch", "-m", "trunk")
        head = self.commit({"src/app.py": "print(2)\n"})
        self.checked(head, context="Checks / proof (pull_request)")
        result = self.plan({"FORGEJO_EVENT_NAME": "push", "FORGEJO_REF": "refs/heads/trunk", "FORGEJO_SHA": head,
                            "PUSH_BEFORE_SHA": self.base, "DEFAULT_BRANCH": "trunk",
                            "VALIDATED_CONTEXT": "Checks / proof"})
        self.assertEqual(result, {"code": True, "validated": True, "validate": False, "image": True})


if __name__ == "__main__":
    unittest.main()
