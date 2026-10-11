#!/usr/bin/env python3
"""以隔離倉庫和模擬 Play 驗證發佈狀態及不可重複操作的邊界。"""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("play_release.py")
SPEC = importlib.util.spec_from_file_location("isolated_play_release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def remote_release(code, state="IN_REVIEW"):
    return {"releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_" + state,
            "activeArtifacts": [{"versionCode": str(code)}]}


class FakePlayApi:
    """記錄 HTTP 意圖，且可模擬伺服器已接受但客戶端逾時。"""

    def __init__(self, candidate):
        self.candidate = candidate
        self.calls = []
        self.production = [remote_release(candidate["versionCode"] - 1, "PUBLISHED")]
        self.bundles = []
        self.track = {"track": "production", "releases": [{"status": "completed"}]}
        self.expired_edit = False
        self.creation_timeout = False
        self.upload_timeout = False
        self.commit_timeout = False
        self.commit_error = None
        self.commit_visible = True
        self.upload_response = None
        self.validation_error = None

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def releases(self):
        self.calls.append(("GET", "tracks/production/releases", {}))
        return copy.deepcopy(self.production)

    def call(self, method, suffix, **kwargs):
        self.calls.append((method, suffix, copy.deepcopy(kwargs)))
        if method == "POST" and suffix == "edits":
            if self.creation_timeout:
                self.creation_timeout = False
                raise release.ReleaseError("模擬 edit 建立回應不明")
            return {"id": "edit-1"}
        if suffix == "edits/edit-1":
            if self.expired_edit:
                raise release.ApiError(404, "NOT_FOUND", [])
            return {"id": "edit-1"}
        if suffix == "edits/edit-1/bundles":
            if method == "GET":
                return {"bundles": copy.deepcopy(self.bundles)}
            if method == "POST":
                bundle = {"versionCode": self.candidate["versionCode"],
                          "sha256": release.sha256(kwargs["upload"])}
                self.bundles.append(bundle)
                if self.upload_timeout:
                    self.upload_timeout = False
                    raise release.ReleaseError("模擬上傳已接收但回應逾時")
                return copy.deepcopy(self.upload_response or bundle)
        if suffix == "edits/edit-1/tracks/production":
            if method == "GET":
                return copy.deepcopy(self.track)
            if method == "PUT":
                self.track = copy.deepcopy(kwargs["payload"])
                return copy.deepcopy(self.track)
        if suffix == "edits/edit-1:validate":
            if self.validation_error:
                raise self.validation_error
            return {}
        if suffix == "edits/edit-1:commit":
            if self.commit_error:
                raise self.commit_error
            if self.commit_visible and kwargs.get("params", {}).get("changesNotSentForReview") != "true":
                self.production = [remote_release(self.candidate["versionCode"])]
            if self.commit_timeout:
                self.commit_timeout = False
                raise release.ReleaseError("模擬 commit 已接收但回應不明")
            return {}
        raise AssertionError(f"模擬 API 未處理的呼叫：{method} {suffix}")


class IsolatedReleaseTest(unittest.TestCase):
    """所有 Git 寫入及候選產物僅存在於 TemporaryDirectory。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="busiscoming-play-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.gradle = self.root / "app/build.gradle.kts"
        self.gradle.parent.mkdir()
        self.gradle.write_text('android { defaultConfig {\n'
                               f' applicationId = "{release.PACKAGE}"\n'
                               ' versionCode = 42\n versionName = "1.2.3"\n} }\n')
        (self.root / ".gitignore").write_text("app/build/\nlocal.properties\n")
        (self.root / "gradlew").write_text("隔離測試不執行此檔案\n")
        self.git("init", "-q")
        self.git("config", "user.name", "隔離測試")
        self.git("config", "user.email", "isolated@example.invalid")
        self.git("add", ".")
        self.git("commit", "-qm", "test: initial isolated source")
        self.commit = self.git("rev-parse", "HEAD")
        self.cfg = {"state_dir": self.directory / "state",
                    "runtime_dir": self.directory / "runtime",
                    "signing_properties": self.directory / "synthetic-signing.properties"}
        self.cfg["state_dir"].mkdir()
        self.cfg["signing_properties"].write_text("僅為測試的合成設定\n")
        self.cfg["signing_properties"].chmod(0o600)
        self.notes = {locale: "測試更新🚍" for locale in release.LOCALES}
        self.notes_path = self.directory / "notes.json"
        self.notes_path.write_text(json.dumps(self.notes, ensure_ascii=False))
        self.candidate = {"id": "42-1.2.3-test", **release.read_version(self.root),
                          "track": "production", "sourceCommit": self.commit,
                          "sourceDigest": release.source_digest(self.root, self.cfg),
                          "baselineCommit": self.commit, "notes": self.notes,
                          "stage": "prepared", "uploadCertificateSha256": "a" * 64}
        self.bundle = release.candidate_file(self.cfg, self.candidate["id"]).parent / "app.aab"
        self.bundle.parent.mkdir(parents=True)
        self.bundle.write_bytes(b"synthetic-aab-content")
        self.candidate["aabSha256"] = release.sha256(self.bundle)
        release.save_candidate(self.cfg, self.candidate)
        self.api = FakePlayApi(self.candidate)
        self.signing = self.enterContext(patch.object(release, "signing_probe", return_value="a" * 64))
        # 即使測試意外走到實際網絡入口，也須立即失敗。
        self.enterContext(patch.object(release, "PlayApi", side_effect=AssertionError("禁止真實 Play")))
        self.enterContext(patch.object(release.urllib.request, "urlopen", side_effect=AssertionError("禁止網絡")))

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.root), *args],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def submit(self):
        return release.submit(self.root, self.cfg, self.candidate, self.api)

    def reload(self):
        self.candidate = release.load_candidate(self.cfg, self.candidate["id"])
        return self.candidate

    def assert_no_writes(self):
        self.assertEqual(self.api.writes, [], "停止分支不應寫入 Play")

    def write_calls(self, suffix):
        return [call for call in self.api.writes if call[1] == suffix]

    def verified_upload(self):
        """模擬先前已核對 API upload 回應並持久化的證據。"""
        self.candidate["uploadedBundle"] = {"versionCode": self.candidate["versionCode"],
                                            "sha256": self.candidate["aabSha256"]}
        release.save_candidate(self.cfg, self.candidate)

    def configured_for_console(self):
        self.candidate.update(editId="edit-1", stage="configured")
        self.verified_upload()
        self.api.bundles = [copy.deepcopy(self.candidate["uploadedBundle"])]
        self.api.track = {"track": "production", "releases": [{
            "name": self.candidate["versionName"], "versionCodes": ["42"],
            "status": "completed", "releaseNotes": release.validate_notes(self.notes)}]}

    def mock_build(self):
        def build(root, cfg):
            path = root / "app/build/outputs/bundle/release/app-release.aab"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"mocked-validated-build")
            return {**release.read_version(root), "aabSha256": release.sha256(path),
                    "uploadCertificateSha256": "a" * 64}
        return patch.object(release, "build", side_effect=build)

    def prepare(self, confirmed=True):
        # 移除 setUp 的同版本記錄，讓此測試驗證建立新候選。
        release.candidate_file(self.cfg, self.candidate["id"]).unlink()
        return release.create_candidate(self.root, self.cfg, self.notes_path, self.commit, confirmed)

    def test_success_submits_completed_production_with_review_guard(self):
        result = self.submit()
        self.assertEqual(result["stage"], "submitted")
        self.assertEqual(result["remoteLifecycle"], "IN_REVIEW")
        self.assertEqual(self.reload()["uploadedBundle"], {
            "versionCode": 42, "sha256": self.candidate["aabSha256"]})
        payload = self.write_calls("edits/edit-1/tracks/production")[0][2]["payload"]
        self.assertEqual(payload["track"], "production")
        self.assertEqual(len(payload["releases"]), 1)
        configured = payload["releases"][0]
        self.assertEqual(configured["versionCodes"], ["42"])
        self.assertEqual(configured["status"], "completed")
        self.assertNotIn("userFraction", configured)
        self.assertEqual(configured["releaseNotes"], release.validate_notes(self.notes))
        params = self.write_calls("edits/edit-1:commit")[0][2]["params"]
        self.assertEqual(params, {"changesInReviewBehavior": "ERROR_IF_IN_REVIEW",
                                  "changesNotSentForReview": "false"})
        self.assertEqual(self.git("tag", "--list"), "")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_other_review_stops_before_any_write(self):
        self.api.production.append(remote_release(41, "IN_REVIEW"))
        with self.assertRaisesRegex(release.ReleaseError, "Another production release"):
            self.submit()
        self.assert_no_writes()
        self.signing.assert_not_called()

    def test_pending_or_rejected_production_stops_before_any_write(self):
        for state in ("DRAFT", "REJECTED", "READY_TO_PUBLISH"):
            with self.subTest(state=state):
                self.api.calls.clear()
                self.api.production = [remote_release(41, state)]
                with self.assertRaisesRegex(release.ReleaseError, "pending or rejected"):
                    self.submit()
                self.assert_no_writes()

    def test_unknown_commit_recovers_remote_review_without_upload_or_commit(self):
        self.api.commit_timeout = True
        with self.assertRaisesRegex(release.ReleaseError, "commit"):
            self.submit()
        self.assertEqual(self.reload()["stage"], "commit_unknown")
        self.assertEqual(self.candidate["uploadedBundle"], {
            "versionCode": 42, "sha256": self.candidate["aabSha256"]})
        self.api.calls.clear()
        result = self.submit()
        self.assertEqual(result["stage"], "submitted")
        self.assert_no_writes()
        self.assertEqual(self.git("tag", "--list"), "")

    def test_unknown_upload_recovers_same_hash_without_reupload(self):
        self.api.upload_timeout = True
        with self.assertRaisesRegex(release.ReleaseError, "逾時"):
            self.submit()
        self.assertEqual(self.reload()["stage"], "upload_unknown")
        self.assertEqual(self.api.bundles[0]["sha256"], self.candidate["aabSha256"])
        self.api.calls.clear()
        self.assertEqual(self.submit()["stage"], "submitted")
        self.assertEqual(self.write_calls("edits/edit-1/bundles"), [])
        self.assertEqual(self.write_calls("edits"), [])
        self.assertEqual(len(self.write_calls("edits/edit-1:commit")), 1)

    def test_same_version_code_with_different_hash_is_rejected(self):
        self.candidate.update(editId="edit-1", stage="upload_unknown")
        self.api.bundles = [{"versionCode": 42, "sha256": "b" * 64}]
        with self.assertRaisesRegex(release.ReleaseError, "different AAB"):
            self.submit()
        self.assert_no_writes()

    def test_existing_bundle_hash_is_case_insensitive(self):
        self.candidate.update(editId="edit-1", stage="upload_unknown")
        self.api.bundles = [{"versionCode": 42, "sha256": self.candidate["aabSha256"].upper()}]
        self.assertEqual(self.submit()["stage"], "submitted")
        self.assertEqual(self.write_calls("edits/edit-1/bundles"), [])

    def test_review_race_definite_commit_rejection_keeps_configured_and_guard(self):
        self.api.commit_error = release.ApiError(409, "FAILED_PRECONDITION", ["changesInReview"])
        with self.assertRaises(release.ApiError):
            self.submit()
        self.assertEqual(self.reload()["stage"], "configured")
        self.assertEqual(self.write_calls("edits/edit-1:commit")[0][2]["params"]["changesInReviewBehavior"],
                         "ERROR_IF_IN_REVIEW")
        self.assertEqual(self.git("tag", "--list"), "")

    def test_successful_commit_without_visible_review_cannot_tag(self):
        self.api.commit_visible = False
        self.assertEqual(self.submit()["stage"], "committed_pending_status")
        with self.assertRaisesRegex(release.ReleaseError, "do not tag"):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("tag", "--list"), "")

    def test_finalize_requires_remote_review_or_publication(self):
        self.verified_upload()
        for state in (None, "DRAFT", "REJECTED", "READY_TO_PUBLISH"):
            with self.subTest(state=state):
                self.api.production = [] if state is None else [remote_release(42, state)]
                with self.assertRaisesRegex(release.ReleaseError, "do not tag"):
                    release.finalize(self.root, self.cfg, self.candidate, self.api)
                self.assertEqual(self.git("tag", "--list"), "")

    def test_finalize_creates_annotated_tag_at_confirmed_source(self):
        self.verified_upload()
        self.api.production = [remote_release(42)]
        result = release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(result["stage"], "finalized")
        self.assertEqual(result["tag"], "v1.2.3")
        self.assertEqual(self.git("cat-file", "-t", "refs/tags/v1.2.3"), "tag")
        self.assertEqual(self.git("rev-parse", "v1.2.3^{commit}"), self.commit)
        message = self.git("cat-file", "-p", "refs/tags/v1.2.3")
        self.assertIn(self.candidate["aabSha256"], message)
        self.assertIn("versionCode: 42", message)
        self.assert_no_writes()

    def test_finalize_existing_same_tag_is_idempotent(self):
        self.verified_upload()
        self.git("tag", "-a", "v1.2.3", "-m", "Google Play production submission 1.2.3\n"
                 f"versionCode: 42\nAAB SHA-256: {self.candidate['aabSha256']}")
        original = self.git("rev-parse", "refs/tags/v1.2.3")
        self.api.production = [remote_release(42, "PUBLISHED")]
        release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1.2.3"), original)
        self.assertEqual(self.candidate["stage"], "finalized")

    def test_finalize_does_not_overwrite_tag_pointing_elsewhere(self):
        self.verified_upload()
        (self.root / "unrelated.txt").write_text("另一個提交\n")
        self.git("add", "unrelated.txt")
        self.git("commit", "-qm", "test: unrelated source")
        self.git("tag", "-a", "v1.2.3", "-m", "test: conflicting tag")
        original = self.git("rev-parse", "refs/tags/v1.2.3")
        self.api.production = [remote_release(42)]
        with self.assertRaisesRegex(release.ReleaseError, "do not overwrite"):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1.2.3"), original)
        self.assertNotEqual(self.candidate["stage"], "finalized")

    def test_notes_accept_500_unicode_characters_and_three_locales(self):
        notes = {locale: "🚍" * 500 for locale in release.LOCALES}
        result = release.validate_notes(notes)
        self.assertEqual([item["language"] for item in result], list(release.LOCALES))
        self.assertTrue(all(len(item["text"]) == 500 for item in result))

    def test_notes_reject_extra_missing_empty_and_overlong_locale(self):
        invalid = [None, {"zh-HK": "文字"}, {**self.notes, "fr-FR": "texte"},
                   {**self.notes, "en-US": " "}, {**self.notes, "en-US": 42},
                   {**self.notes, "zh-HK": "🚍" * 501}]
        for notes in invalid:
            with self.subTest(notes=notes):
                with self.assertRaises(release.ReleaseError):
                    release.validate_notes(notes)

    def test_changed_source_stops_before_remote_write(self):
        self.gradle.write_text(self.gradle.read_text() + "// 已變更\n")
        with self.assertRaisesRegex(release.ReleaseError, "Sources changed"):
            self.submit()
        self.assert_no_writes()
        self.signing.assert_not_called()

    def test_changed_head_stops_even_if_build_inputs_are_identical(self):
        (self.root / "readme.md").write_text("非構建文件\n")
        self.git("add", "readme.md")
        self.git("commit", "-qm", "test: new head")
        self.assertEqual(release.source_digest(self.root, self.cfg), self.candidate["sourceDigest"])
        with self.assertRaisesRegex(release.ReleaseError, "Sources changed"):
            self.submit()
        self.assert_no_writes()

    def test_changed_signing_configuration_stops_before_remote_write(self):
        self.cfg["signing_properties"].write_text("已變更的合成設定\n")
        with self.assertRaisesRegex(release.ReleaseError, "Sources changed"):
            self.submit()
        self.assert_no_writes()

    def test_changed_saved_aab_stops_before_remote_reads(self):
        self.bundle.write_bytes(b"tampered")
        with self.assertRaisesRegex(release.ReleaseError, "AAB changed"):
            self.submit()
        self.assertEqual(self.api.calls, [])

    def test_prepare_rejects_uncommitted_tracked_app(self):
        self.gradle.write_text(self.gradle.read_text() + "// 未提交\n")
        with self.mock_build() as build:
            with self.assertRaisesRegex(release.ReleaseError, "Commit the confirmed App"):
                self.prepare()
            build.assert_not_called()

    def test_prepare_rejects_untracked_app_source(self):
        (self.root / "app/new.kt").write_text("// 未追蹤來源\n")
        with self.mock_build() as build:
            with self.assertRaisesRegex(release.ReleaseError, "Commit the confirmed App"):
                self.prepare()
            build.assert_not_called()

    def test_prepare_requires_explicit_confirmation(self):
        with self.mock_build() as build:
            with self.assertRaisesRegex(release.ReleaseError, "must be confirmed"):
                self.prepare(confirmed=False)
            build.assert_not_called()

    def test_prepare_saves_hash_snapshot_without_git_mutations(self):
        original_index = (self.root / ".git/index").read_bytes()
        with self.mock_build() as build:
            candidate = self.prepare()
        build.assert_called_once()
        directory = release.candidate_file(self.cfg, candidate["id"]).parent
        self.assertEqual(release.sha256(directory / "app.aab"), candidate["aabSha256"])
        self.assertGreater((directory / "source.tar").stat().st_size, 0)
        self.assertEqual(candidate["sourceCommit"], self.commit)
        self.assertEqual(candidate["stage"], "prepared")
        self.assertEqual((directory / "release.json").stat().st_mode & 0o077, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.commit)
        self.assertEqual((self.root / ".git/index").read_bytes(), original_index)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("tag", "--list"), "")

    def test_prepare_rejects_duplicate_version_before_build(self):
        with self.mock_build() as build:
            with self.assertRaisesRegex(release.ReleaseError, "already has a candidate"):
                release.create_candidate(self.root, self.cfg, self.notes_path, self.commit, True)
            build.assert_not_called()

    def test_build_stops_when_source_changes_during_mocked_gradle(self):
        def gradle(*args, **kwargs):
            self.gradle.write_text(self.gradle.read_text() + "// 構建期間改動\n")
            return SimpleNamespace(returncode=0)
        with patch.object(release, "source_digest", wraps=release.source_digest) as digest:
            # source_digest 仍使用真實 Git；只替換 Gradle 的 subprocess 呼叫。
            original_run = subprocess.run
            def commands(argv, *args, **kwargs):
                if Path(argv[0]).name == "gradlew":
                    return gradle(argv, *args, **kwargs)
                return original_run(argv, *args, **kwargs)
            with patch.object(release.subprocess, "run", side_effect=commands), \
                    patch.object(release, "validate_bundle") as validate:
                with self.assertRaisesRegex(release.ReleaseError, "changed during build"):
                    release.build(self.root, self.cfg)
            self.assertEqual(digest.call_count, 2)
            validate.assert_not_called()

    def test_creation_timeout_cannot_create_second_edit(self):
        self.api.creation_timeout = True
        with self.assertRaises(release.ReleaseError):
            self.submit()
        self.assertEqual(self.reload()["stage"], "edit_unknown")
        self.api.calls.clear()
        with self.assertRaisesRegex(release.ReleaseError, "Edit creation outcome unknown"):
            self.submit()
        self.assert_no_writes()

    def test_unknown_commit_expired_edit_cannot_create_replacement(self):
        self.candidate.update(editId="edit-1", stage="commit_unknown")
        self.api.expired_edit = True
        with self.assertRaisesRegex(release.ReleaseError, "do not create a new edit"):
            self.submit()
        self.assert_no_writes()

    def test_expired_edit_before_commit_can_be_replaced(self):
        self.candidate.update(editId="edit-1", stage="upload_unknown")
        self.api.expired_edit = True
        self.assertEqual(self.submit()["stage"], "submitted")
        self.assertEqual(len(self.write_calls("edits")), 1)

    def test_higher_production_code_stops_before_any_write(self):
        self.api.production = [remote_release(43, "PUBLISHED")]
        with self.assertRaisesRegex(release.ReleaseError, "not greater"):
            self.submit()
        self.assert_no_writes()

    def test_higher_edit_bundle_code_stops_without_upload_or_track_write(self):
        self.candidate.update(editId="edit-1", stage="editing")
        self.api.bundles = [{"versionCode": 43, "sha256": "c" * 64}]
        with self.assertRaisesRegex(release.ReleaseError, "overtaken or used"):
            self.submit()
        self.assert_no_writes()

    def test_upload_response_mismatch_stops_before_track_write(self):
        self.api.upload_response = {"versionCode": 42, "sha256": "d" * 64}
        with self.assertRaisesRegex(release.ReleaseError, "identity/hash mismatch"):
            self.submit()
        self.assertEqual(self.reload()["stage"], "upload_unknown")
        self.assertEqual(self.write_calls("edits/edit-1/tracks/production"), [])
        self.assertEqual(self.write_calls("edits/edit-1:commit"), [])

    def test_staged_track_is_preserved_without_track_write_or_commit(self):
        for status in ("draft", "halted", "inProgress"):
            with self.subTest(status=status):
                self.api.calls.clear()
                self.api.track = {"releases": [{"status": status, "userFraction": 0.1}]}
                with self.assertRaisesRegex(release.ReleaseError, "staged rollout"):
                    self.submit()
                self.assertEqual(self.write_calls("edits/edit-1/tracks/production"), [])
                self.assertEqual(self.write_calls("edits/edit-1:commit"), [])

    def test_validation_error_never_commits_or_tags(self):
        self.api.validation_error = release.ApiError(400, "INVALID_ARGUMENT", ["invalidRelease"])
        with self.assertRaises(release.ApiError):
            self.submit()
        self.assertEqual(self.reload()["stage"], "configured")
        self.assertEqual(self.write_calls("edits/edit-1:commit"), [])
        self.assertEqual(self.git("tag", "--list"), "")

    def test_multiple_remote_matches_stop_before_any_write(self):
        self.api.production = [remote_release(42), remote_release(42, "PUBLISHED")]
        with self.assertRaisesRegex(release.ReleaseError, "Multiple production releases"):
            self.submit()
        self.assert_no_writes()

    def test_invalid_candidate_id_cannot_escape_state_directory(self):
        for identifier in ("../outside", "/tmp/outside", "", "a/b"):
            with self.subTest(identifier=identifier):
                with self.assertRaisesRegex(release.ReleaseError, "Invalid candidate ID"):
                    release.candidate_file(self.cfg, identifier)

    def test_unknown_commit_with_available_edit_and_no_remote_release_stops(self):
        for stage in ("commit_unknown", "committed_pending_status"):
            with self.subTest(stage=stage):
                self.candidate.update(editId="edit-1", stage=stage)
                self.verified_upload()
                self.api.calls.clear()
                self.api.production = [remote_release(41, "PUBLISHED")]
                self.api.bundles = [copy.deepcopy(self.candidate["uploadedBundle"])]
                with self.assertRaises(release.ReleaseError):
                    self.submit()
                self.assert_no_writes()
                self.assertEqual(self.candidate["stage"], stage)

    def test_remote_same_code_requires_matching_persisted_upload_evidence(self):
        for evidence in (None, {"versionCode": 41, "sha256": self.candidate["aabSha256"]},
                         {"versionCode": 42, "sha256": "0" * 64}):
            for operation in ("submit", "finalize", "save_for_console"):
                with self.subTest(evidence=evidence, operation=operation):
                    self.candidate["stage"] = "prepared"
                    self.candidate.pop("uploadedBundle", None)
                    if evidence is not None:
                        self.candidate["uploadedBundle"] = copy.deepcopy(evidence)
                    release.save_candidate(self.cfg, self.candidate)
                    self.api.calls.clear()
                    self.api.production = [remote_release(42)]
                    with self.assertRaises(release.ReleaseError):
                        if operation == "submit":
                            self.submit()
                        elif operation == "finalize":
                            release.finalize(self.root, self.cfg, self.candidate, self.api)
                        else:
                            release.save_for_console(self.cfg, self.candidate, self.api, True)
                    self.assert_no_writes()
                    self.assertNotIn(self.candidate["stage"], ("submitted", "finalized"))
                    self.assertEqual(self.git("tag", "--list"), "")

    def test_finalize_rejects_lightweight_tag_without_replacing_it(self):
        self.verified_upload()
        self.git("tag", "v1.2.3", self.commit)
        original = self.git("rev-parse", "refs/tags/v1.2.3")
        self.api.production = [remote_release(42)]
        with self.assertRaises(release.ReleaseError):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1.2.3"), original)
        self.assertNotEqual(self.candidate["stage"], "finalized")

    def test_finalize_rejects_annotated_tag_with_wrong_hash_without_replacement(self):
        self.verified_upload()
        self.git("tag", "-a", "v1.2.3", self.commit, "-m",
                 f"versionCode: 42\nAAB SHA-256: {'0' * 64}")
        original = self.git("rev-parse", "refs/tags/v1.2.3")
        self.api.production = [remote_release(42)]
        with self.assertRaises(release.ReleaseError):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1.2.3"), original)
        self.assertNotEqual(self.candidate["stage"], "finalized")

    def test_finalize_rejects_annotated_tag_with_wrong_version_code(self):
        self.verified_upload()
        self.git("tag", "-a", "v1.2.3", self.commit, "-m",
                 f"versionCode: 41\nAAB SHA-256: {self.candidate['aabSha256']}")
        original = self.git("rev-parse", "refs/tags/v1.2.3")
        self.api.production = [remote_release(42)]
        with self.assertRaises(release.ReleaseError):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1.2.3"), original)

    def test_finalize_rejects_tampered_saved_bundle_despite_upload_evidence(self):
        self.verified_upload()
        self.api.production = [remote_release(42)]
        self.bundle.write_bytes(b"tampered-after-upload")
        with self.assertRaisesRegex(release.ReleaseError, "AAB changed"):
            release.finalize(self.root, self.cfg, self.candidate, self.api)
        self.assertEqual(self.git("tag", "--list"), "")
        self.assertEqual(self.api.calls, [])

    def test_console_save_requires_explicit_flag_before_remote_requests(self):
        self.configured_for_console()
        with self.assertRaisesRegex(release.ReleaseError, "explicitly requires"):
            release.save_for_console(self.cfg, self.candidate, self.api, False)
        self.assertEqual(self.api.calls, [])

    def test_console_save_true_commit_keeps_submission_required_without_tag(self):
        self.configured_for_console()
        result = release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assertEqual(result["stage"], "console_submission_required")
        params = self.write_calls("edits/edit-1:commit")[0][2]["params"]
        self.assertEqual(params, {"changesInReviewBehavior": "ERROR_IF_IN_REVIEW",
                                  "changesNotSentForReview": "true"})
        self.assertEqual(self.write_calls("edits/edit-1/bundles"), [])
        self.assertEqual(self.write_calls("edits/edit-1/tracks/production"), [])
        self.assertEqual([release.lifecycle(item) for item in self.api.production], ["PUBLISHED"])
        self.assertEqual(self.git("tag", "--list"), "")
        with self.assertRaisesRegex(release.ReleaseError, "do not tag"):
            release.finalize(self.root, self.cfg, self.candidate, self.api)

    def test_console_save_rejects_different_remote_bundle_hash(self):
        self.configured_for_console()
        self.api.bundles[0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(release.ReleaseError, "bundle does not match"):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assert_no_writes()

    def test_console_save_requires_identical_notes_and_completed_full_track(self):
        for mutation in ("notes", "staged", "fraction", "other_code", "extra_release"):
            with self.subTest(mutation=mutation):
                self.configured_for_console()
                self.api.calls.clear()
                item = self.api.track["releases"][0]
                if mutation == "notes":
                    item["releaseNotes"][0]["text"] = "未確認文案"
                elif mutation == "staged":
                    item["status"] = "inProgress"
                elif mutation == "fraction":
                    item["userFraction"] = 0.1
                elif mutation == "other_code":
                    item["versionCodes"] = ["43"]
                else:
                    self.api.track["releases"].append({"status": "completed", "versionCodes": ["41"]})
                with self.assertRaisesRegex(release.ReleaseError, "release differs"):
                    release.save_for_console(self.cfg, self.candidate, self.api, True)
                self.assert_no_writes()

    def test_console_save_preserves_existing_other_review_without_writes(self):
        self.configured_for_console()
        review = remote_release(41, "IN_REVIEW")
        self.api.production.append(review)
        original = copy.deepcopy(self.api.production)
        with self.assertRaisesRegex(release.ReleaseError, "existing review"):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assert_no_writes()
        self.assertEqual(self.api.production, original)

    def test_console_commit_timeout_blocks_retry_until_remote_lifecycle(self):
        self.configured_for_console()
        self.api.commit_timeout = True
        with self.assertRaisesRegex(release.ReleaseError, "回應不明"):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assertEqual(self.reload()["stage"], "commit_unknown")
        self.assertEqual([release.lifecycle(item) for item in self.api.production], ["PUBLISHED"])
        self.api.calls.clear()
        with self.assertRaises(release.ReleaseError):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assert_no_writes()
        self.assertEqual(self.reload()["stage"], "commit_unknown")

    def test_console_definite_client_error_keeps_configured_candidate(self):
        self.configured_for_console()
        self.api.commit_error = release.ApiError(403, "PERMISSION_DENIED", [])
        with self.assertRaises(release.ApiError):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assertEqual(self.reload()["stage"], "configured")
        self.assertEqual(self.git("tag", "--list"), "")
        self.assertEqual(len(self.write_calls("edits/edit-1:commit")), 1)

    def test_console_server_error_keeps_unknown_and_blocks_retry(self):
        self.configured_for_console()
        self.api.commit_error = release.ApiError(503, "UNAVAILABLE", [])
        with self.assertRaises(release.ApiError):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assertEqual(self.reload()["stage"], "commit_unknown")
        self.api.calls.clear()
        self.api.commit_error = None
        with self.assertRaises(release.ReleaseError):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assert_no_writes()
        self.assertEqual(self.reload()["stage"], "commit_unknown")

    def test_console_successful_save_without_review_cannot_repeat_commit(self):
        self.configured_for_console()
        release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assertEqual(self.reload()["stage"], "console_submission_required")
        self.api.calls.clear()
        with self.assertRaises(release.ReleaseError):
            release.save_for_console(self.cfg, self.candidate, self.api, True)
        self.assert_no_writes()
        self.assertEqual(self.reload()["stage"], "console_submission_required")

    def test_server_error_commit_retains_unknown_state_and_blocks_recommit(self):
        self.api.commit_error = release.ApiError(503, "UNAVAILABLE", [])
        with self.assertRaises(release.ApiError):
            self.submit()
        self.assertEqual(self.reload()["stage"], "commit_unknown")
        self.api.calls.clear()
        self.api.commit_error = None
        with self.assertRaises(release.ReleaseError):
            self.submit()
        self.assert_no_writes()

    def test_inspect_records_lifecycle_without_attributing_unverified_candidate(self):
        self.api.production = [remote_release(42)]
        result = release.inspect(self.cfg, self.api)
        self.assertEqual(result["candidates"][0]["remoteLifecycle"], "IN_REVIEW")
        self.assertEqual(result["candidates"][0]["stage"], "prepared")
        self.assertEqual(self.reload()["stage"], "prepared")
        self.assert_no_writes()

    def test_inspect_keeps_finalized_candidate_finalized(self):
        self.verified_upload()
        self.api.production = [remote_release(42)]
        release.finalize(self.root, self.cfg, self.candidate, self.api)
        result = release.inspect(self.cfg, self.api)
        self.assertEqual(result["candidates"][0]["stage"], "finalized")
        self.assertEqual(self.reload()["stage"], "finalized")


if __name__ == "__main__":
    unittest.main(verbosity=2)
