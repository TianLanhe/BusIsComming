#!/usr/bin/env python3
"""BusIsComing 的本機候選包與 Play edit 流程；認證及位置只從私密設定讀取。"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
import urllib.request
import uuid
import venv
import xml.etree.ElementTree as ET

PACKAGE = "com.golink.busiscoming"
API_ROOT = "https://androidpublisher.googleapis.com/androidpublisher/v3"
UPLOAD_ROOT = "https://androidpublisher.googleapis.com/upload/androidpublisher/v3"
LOCALES = ("zh-HK", "zh-CN", "en-US")
ACCEPTED = {"IN_REVIEW", "PUBLISHED"}
BUNDLETOOL_URL = "https://github.com/google/bundletool/releases/download/1.18.3/bundletool-all-1.18.3.jar"
BUNDLETOOL_SHA256 = "a099cfa1543f55593bc2ed16a70a7c67fe54b1747bb7301f37fdfd6d91028e29"
SCRIPT_DIR = Path(__file__).resolve().parent


class ReleaseError(Exception):
    pass


class ApiError(ReleaseError):
    def __init__(self, code, status, reasons, message=""):
        self.code = code
        self.status = status
        self.reasons = reasons
        safe_message = re.sub(r"[\w.+-]+@[\w.-]+", "<redacted>", message)
        safe_message = re.sub(r"/(?:Users|home)/[^\s\"']+", "<redacted>", safe_message)
        super().__init__(f"Play HTTP {code}: {status}; reasons={','.join(reasons)}; {safe_message[:600]}")


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def run(argv, cwd=None, env=None):
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=120)
    require(result.returncode == 0, f"Local command failed: {Path(argv[0]).name} (exit {result.returncode})")
    return result.stdout


def git(root, *args):
    return run(["git", "-C", str(root), *args]).decode().strip()


def sha256(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def private_file(path):
    require(path.is_file() and not path.is_symlink(), "Private configuration must be a regular file")
    require(path.stat().st_mode & 0o077 == 0, "Private configuration permissions must be 0600")


def private_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_config(root, override=None):
    pointer = override or os.environ.get("BUSISCOMING_PLAY_CONFIG")
    if not pointer:
        result = subprocess.run(["git", "-C", str(root), "config", "--local", "--get", "busiscoming.playConfig"], capture_output=True, text=True)
        pointer = result.stdout.strip()
    require(bool(pointer), "Set BUSISCOMING_PLAY_CONFIG or git local busiscoming.playConfig")
    path = Path(pointer).expanduser()
    if not path.is_absolute():
        path = root / path
    private_file(path)
    cfg = json.loads(path.read_text())
    for key in ("credentials", "signing_properties", "state_dir", "runtime_dir"):
        require(isinstance(cfg.get(key), str) and bool(cfg[key]), f"Missing local configuration field: {key}")
        value = Path(cfg[key]).expanduser()
        cfg[key] = value if value.is_absolute() else path.parent / value
        cfg[key] = cfg[key].resolve()
    for key in ("credentials", "signing_properties"):
        private_file(cfg[key])
    for target in (path, cfg["credentials"], cfg["signing_properties"], cfg["state_dir"], cfg["runtime_dir"]):
        # 不允許把本機秘密或候選產物放入可提交位置。
        try:
            relative = target.resolve().relative_to(root)
        except ValueError:
            continue
        tracked = git(root, "ls-files", "--", str(relative))
        ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--", str(relative)], capture_output=True).returncode == 0
        require(not tracked and ignored, "Local configuration and output locations must be ignored by Git")
    require(cfg.get("managed_publishing_disabled") is True, "Confirm managed publishing is disabled before releasing")
    return cfg


def runtime_python(cfg):
    return cfg["runtime_dir"] / "venv" / "bin" / "python"


def setup(cfg):
    runtime = cfg["runtime_dir"]
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    interpreter = runtime_python(cfg)
    if not interpreter.exists():
        venv.create(runtime / "venv", with_pip=True)
    with open(runtime / "setup.log", "w") as log:
        os.chmod(runtime / "setup.log", 0o600)
        result = subprocess.run([str(interpreter), "-m", "pip", "install", "-r", str(SCRIPT_DIR / "requirements.txt")], stdout=log, stderr=subprocess.STDOUT, timeout=300)
    require(result.returncode == 0, "Runtime dependency installation failed; inspect private setup log")
    jar = runtime / "bundletool.jar"
    if not jar.exists() or sha256(jar) != BUNDLETOOL_SHA256:
        temporary = runtime / "bundletool.download"
        with urllib.request.urlopen(BUNDLETOOL_URL, timeout=60) as response, open(temporary, "wb") as stream:
            os.chmod(temporary, 0o600)
            shutil.copyfileobj(response, stream)
        require(sha256(temporary) == BUNDLETOOL_SHA256, "Bundletool checksum mismatch")
        os.replace(temporary, jar)
    private_json(runtime / "dependencies.json", {"installedAt": now(), "bundletoolSha256": BUNDLETOOL_SHA256,
                 "pipFreeze": run([str(interpreter), "-m", "pip", "freeze"]).decode().splitlines()})
    return {"runtimeReady": True, "bundletoolVersion": "1.18.3"}


def signing_probe(cfg, bundle=None):
    command = ["java", str(SCRIPT_DIR / "SigningProbe.java"), str(cfg["signing_properties"])]
    if bundle:
        command.append(str(bundle))
    fingerprint = run(command).decode().strip()
    require(bool(re.fullmatch(r"[0-9a-f]{64}", fingerprint)), "Signing probe did not return a certificate hash")
    expected = cfg.get("upload_certificate_sha256")
    if expected:
        require(fingerprint == expected.replace(":", "").lower(), "Upload certificate changed")
    return fingerprint


def read_version(root):
    text = (root / "app/build.gradle.kts").read_text()
    values = {}
    for key, pattern in (("versionCode", r'\bversionCode\s*=\s*(\d+)'),
                         ("versionName", r'\bversionName\s*=\s*"([^"]+)"'),
                         ("packageName", r'\bapplicationId\s*=\s*"([^"]+)"')):
        matches = re.findall(pattern, text)
        require(len(matches) == 1, f"Ambiguous Gradle field: {key}")
        values[key] = int(matches[0]) if key == "versionCode" else matches[0]
    require(values["packageName"] == PACKAGE, "Unexpected application ID")
    require(bool(re.fullmatch(r"\d+\.\d+\.\d+", values["versionName"])), "Unsupported versionName format")
    return values


def is_build_input(name):
    return name.startswith(("app/", "gradle/", "buildSrc/", "build-logic/")) or name in {
        "build.gradle.kts", "settings.gradle.kts", "gradle.properties", "gradlew", "gradlew.bat"}


def source_digest(root, cfg):
    tracked = run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]).decode().split("\0")
    h = hashlib.sha256()
    for name in sorted(set(filter(is_build_input, tracked))):
        path = root / name
        require(not path.is_symlink(), "Build input symlinks require explicit review")
        h.update(name.encode() + b"\0")
        h.update(path.read_bytes() if path.exists() else b"<deleted>")
        h.update(b"\0")
    # 秘密值不保存到快照；以雜湊核對構建期間的本機設定穩定性。
    for path in (root / "local.properties", cfg["signing_properties"]):
        h.update(path.read_bytes() if path.exists() else b"<absent>")
        h.update(b"\0")
    return h.hexdigest()


def require_committed_sources(root):
    dirty = run(["git", "-C", str(root), "diff", "HEAD", "--name-only", "-z"]).decode().split("\0")
    new = run(["git", "-C", str(root), "ls-files", "--others", "--exclude-standard", "-z"]).decode().split("\0")
    require(not any(is_build_input(name) for name in dirty + new), "Commit the confirmed App/build changes before creating a release candidate")


def validate_notes(notes):
    require(isinstance(notes, dict) and set(notes) == set(LOCALES), "Notes require exactly zh-HK, zh-CN and en-US")
    require(all(isinstance(value, str) and value.strip() and len(value) <= 500 for value in notes.values()), "Each locale must contain 1-500 Unicode characters")
    return [{"language": locale, "text": notes[locale]} for locale in LOCALES]


def validate_bundle(root, cfg, bundle):
    require(bundle.is_file(), "AAB is unavailable")
    jar = cfg["runtime_dir"] / "bundletool.jar"
    require(jar.is_file() and sha256(jar) == BUNDLETOOL_SHA256, "Run setup to obtain the verified bundletool runtime")
    run(["java", "-jar", str(jar), "validate", f"--bundle={bundle}"])
    xml = run(["java", "-jar", str(jar), "dump", "manifest", f"--bundle={bundle}", "--module=base"])
    manifest = ET.fromstring(xml)
    ns = "{http://schemas.android.com/apk/res/android}"
    actual = {"packageName": manifest.attrib.get("package"), "versionCode": int(manifest.attrib[ns + "versionCode"]),
              "versionName": manifest.attrib.get(ns + "versionName")}
    require(actual == read_version(root), "AAB identity/version does not match current Gradle")
    app = manifest.find("application")
    require(app is not None and app.attrib.get(ns + "debuggable", "false") == "false", "Debuggable bundles cannot be released")
    return {**actual, "aabSha256": sha256(bundle), "uploadCertificateSha256": signing_probe(cfg, bundle)}


def build(root, cfg):
    before = source_digest(root, cfg)
    env = dict(os.environ, BUSISCOMING_SIGNING_PROPERTIES=str(cfg["signing_properties"]))
    log_path = cfg["state_dir"] / "build.log"
    with open(log_path, "w") as log:
        os.chmod(log_path, 0o600)
        result = subprocess.run([str(root / "gradlew"), "build", ":app:bundleRelease", "--console=plain"], cwd=root,
                                env=env, stdout=log, stderr=subprocess.STDOUT)
    require(result.returncode == 0, "Gradle build failed; inspect the private build log")
    require(before == source_digest(root, cfg), "Sources or local build configuration changed during build")
    return validate_bundle(root, cfg, root / "app/build/outputs/bundle/release/app-release.aab")


def candidate_file(cfg, identifier):
    require(bool(re.fullmatch(r"[0-9A-Za-z.-]+", identifier)), "Invalid candidate ID")
    return cfg["state_dir"] / "candidates" / identifier / "release.json"


def load_candidate(cfg, identifier):
    path = candidate_file(cfg, identifier)
    require(path.is_file(), "Candidate not found")
    data = json.loads(path.read_text())
    require(data["packageName"] == PACKAGE and data["track"] == "production", "Invalid candidate target")
    return data


def save_candidate(cfg, candidate):
    candidate["updatedAt"] = now()
    private_json(candidate_file(cfg, candidate["id"]), candidate)


def create_candidate(root, cfg, notes_path, baseline, confirmed):
    require(confirmed, "Version, release notes and commit scope must be confirmed first")
    require_committed_sources(root)
    version = read_version(root)
    for record in (cfg["state_dir"] / "candidates").glob("*/release.json"):
        existing = json.loads(record.read_text())
        require(existing["versionCode"] != version["versionCode"], "This version already has a candidate; resume it instead of rebuilding")
    notes = json.loads(notes_path.read_text())
    validate_notes(notes)
    commit = git(root, "rev-parse", "HEAD")
    baseline_commit = git(root, "rev-parse", "--verify", baseline + "^{commit}")
    bundle_info = build(root, cfg)
    require(commit == git(root, "rev-parse", "HEAD"), "HEAD changed during build")
    identifier = f"{version['versionCode']}-{version['versionName']}-{uuid.uuid4().hex[:8]}"
    directory = candidate_file(cfg, identifier).parent
    directory.mkdir(parents=True, mode=0o700)
    shutil.copyfile(root / "app/build/outputs/bundle/release/app-release.aab", directory / "app.aab")
    os.chmod(directory / "app.aab", 0o600)
    require(sha256(directory / "app.aab") == bundle_info["aabSha256"], "AAB changed while saving candidate")
    with open(directory / "source.tar", "wb") as stream:
        os.chmod(directory / "source.tar", 0o600)
        result = subprocess.run(["git", "-C", str(root), "archive", commit], stdout=stream, stderr=subprocess.PIPE)
    require(result.returncode == 0, "Could not save committed source snapshot")
    candidate = {"id": identifier, **bundle_info, "track": "production", "sourceCommit": commit,
                 "sourceDigest": source_digest(root, cfg), "baselineCommit": baseline_commit,
                 "notes": notes, "stage": "prepared", "createdAt": now()}
    save_candidate(cfg, candidate)
    return candidate


class PlayApi:
    def __init__(self, cfg):
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        credentials = service_account.Credentials.from_service_account_file(str(cfg["credentials"]), scopes=["https://www.googleapis.com/auth/androidpublisher"])
        self.session = AuthorizedSession(credentials, max_refresh_attempts=0)

    def call(self, method, suffix, *, payload=None, upload=None, params=None):
        root = UPLOAD_ROOT if upload else API_ROOT
        url = f"{root}/applications/{PACKAGE}/{suffix}"
        try:
            if upload:
                with open(upload, "rb") as stream:
                    response = self.session.request(method, url, params=params, data=stream,
                            headers={"Content-Type": "application/octet-stream"}, timeout=(30, 300))
            else:
                response = self.session.request(method, url, params=params, json=payload, timeout=(30, 90))
        except Exception as error:
            raise ReleaseError(f"Play request outcome unknown: {type(error).__name__}; inspect remote state before retrying") from None
        try:
            data = response.json()
        except ValueError:
            raise ReleaseError(f"Play response unavailable: HTTP {response.status_code}; inspect remote state") from None
        if not response.ok:
            error = data.get("error", {})
            reasons = [str(item["reason"]) for item in error.get("errors", []) + error.get("details", []) if item.get("reason")]
            raise ApiError(response.status_code, error.get("status", "API_ERROR"), reasons, error.get("message", ""))
        return data

    def releases(self):
        return self.call("GET", "tracks/production/releases").get("releases", [])


def lifecycle(release):
    return release.get("releaseLifecycleState", "").removeprefix("RELEASE_LIFECYCLE_STATE_")


def match_release(releases, code):
    matches = [release for release in releases if any(int(a["versionCode"]) == code for a in release.get("activeArtifacts", []))]
    require(len(matches) <= 1, "Multiple production releases reference the candidate; inspect Console")
    return matches[0] if matches else None


def upload_proven(candidate):
    return candidate.get("uploadedBundle") == {"versionCode": candidate["versionCode"], "sha256": candidate["aabSha256"]}


def record_remote(cfg, candidate, release):
    candidate["remoteLifecycle"] = lifecycle(release)
    candidate["remoteCheckedAt"] = now()
    if lifecycle(release) in ACCEPTED and upload_proven(candidate) and candidate["stage"] != "finalized":
        candidate["stage"] = "submitted"
    save_candidate(cfg, candidate)


def submit(root, cfg, candidate, api):
    bundle = candidate_file(cfg, candidate["id"]).parent / "app.aab"
    require(sha256(bundle) == candidate["aabSha256"], "Saved candidate AAB changed")
    validate_notes(candidate["notes"])
    releases = api.releases()
    own = match_release(releases, candidate["versionCode"])
    if own:
        record_remote(cfg, candidate, own)
        if lifecycle(own) in ACCEPTED:
            require(upload_proven(candidate), "Remote version code matches but candidate upload hash evidence is missing; do not attribute it or tag it")
        return candidate
    require(not any(lifecycle(r) == "IN_REVIEW" for r in releases), "Another production release is in review; preserve it")
    require(not any(lifecycle(r) not in {"PUBLISHED"} for r in releases), "Production has pending or rejected changes; inspect Console before submitting")
    codes = [int(a["versionCode"]) for r in releases for a in r.get("activeArtifacts", [])]
    require(not codes or candidate["versionCode"] > max(codes), "Candidate code is not greater than active production codes")
    require(candidate["sourceCommit"] == git(root, "rev-parse", "HEAD") and candidate["sourceDigest"] == source_digest(root, cfg), "Sources changed since candidate confirmation; review before submitting")
    signing_probe(cfg, bundle)
    edit = candidate.get("editId")
    if edit:
        try:
            api.call("GET", f"edits/{edit}")
        except ApiError as error:
            if error.code != 404:
                raise
            require(candidate["stage"] not in {"commit_unknown", "committed_pending_status"}, "Commit outcome remains unknown and the edit is unavailable; do not create a new edit")
            edit = None
    if not edit:
        require(candidate["stage"] not in {"commit_unknown", "committed_pending_status"}, "Commit outcome is not established and its edit ID is unavailable; do not create a new edit")
        require(candidate["stage"] != "edit_unknown", "Edit creation outcome unknown; inspect existing edit before proceeding")
        candidate["stage"] = "edit_unknown"
        save_candidate(cfg, candidate)
        try:
            edit = api.call("POST", "edits", payload={})["id"]
        except ApiError as error:
            if 400 <= error.code < 500:
                candidate["stage"] = "prepared"
                save_candidate(cfg, candidate)
            raise
        candidate.update(editId=edit, stage="editing")
        save_candidate(cfg, candidate)
    require(candidate["stage"] not in {"commit_unknown", "committed_pending_status"}, "Commit outcome is not yet established; query lifecycle or Console without repeating writes")
    bundles = api.call("GET", f"edits/{edit}/bundles").get("bundles", [])
    own_bundle = next((b for b in bundles if int(b["versionCode"]) == candidate["versionCode"]), None)
    if own_bundle:
        require(own_bundle.get("sha256", "").lower() == candidate["aabSha256"], "Version code already belongs to a different AAB")
    else:
        require(not bundles or candidate["versionCode"] > max(int(b["versionCode"]) for b in bundles), "Version code has been overtaken or used; do not invent a replacement code")
        candidate["stage"] = "upload_unknown"
        save_candidate(cfg, candidate)
        own_bundle = api.call("POST", f"edits/{edit}/bundles", upload=bundle, params={"uploadType": "media"})
        require(int(own_bundle["versionCode"]) == candidate["versionCode"] and own_bundle.get("sha256", "").lower() == candidate["aabSha256"], "Uploaded bundle identity/hash mismatch")
    candidate["uploadedBundle"] = {"versionCode": candidate["versionCode"], "sha256": candidate["aabSha256"]}
    candidate["stage"] = "uploaded"
    save_candidate(cfg, candidate)
    track = api.call("GET", f"edits/{edit}/tracks/production")
    require(all(r.get("status") == "completed" for r in track.get("releases", [])), "Production has a draft, halted or staged rollout; preserve it")
    release = {"name": candidate["versionName"], "versionCodes": [str(candidate["versionCode"])],
               "status": "completed", "releaseNotes": validate_notes(candidate["notes"])}
    api.call("PUT", f"edits/{edit}/tracks/production", payload={"track": "production", "releases": [release]})
    candidate["stage"] = "configured"
    save_candidate(cfg, candidate)
    api.call("POST", f"edits/{edit}:validate")
    candidate["stage"] = "commit_unknown"
    save_candidate(cfg, candidate)
    try:
        api.call("POST", f"edits/{edit}:commit", params={"changesInReviewBehavior": "ERROR_IF_IN_REVIEW", "changesNotSentForReview": "false"})
    except ApiError as error:
        if 400 <= error.code < 500:
            candidate["stage"] = "configured"
            save_candidate(cfg, candidate)
        raise
    candidate["stage"] = "committed_pending_status"
    save_candidate(cfg, candidate)
    own = match_release(api.releases(), candidate["versionCode"])
    if own:
        record_remote(cfg, candidate, own)
    return candidate


def finalize(root, cfg, candidate, api):
    require(upload_proven(candidate), "Verified candidate upload hash evidence is required before tagging")
    bundle = candidate_file(cfg, candidate["id"]).parent / "app.aab"
    require(sha256(bundle) == candidate["aabSha256"], "Saved candidate AAB changed")
    own = match_release(api.releases(), candidate["versionCode"])
    require(own is not None and lifecycle(own) in ACCEPTED, "Target version is not confirmed in review or published; do not tag it yet")
    record_remote(cfg, candidate, own)
    tag = "v" + candidate["versionName"]
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], capture_output=True, text=True)
    if result.returncode == 0:
        require(result.stdout.strip() == candidate["sourceCommit"], "Version tag already points to another commit; do not overwrite it")
        require(git(root, "cat-file", "-t", f"refs/tags/{tag}") == "tag", "Existing version tag is not annotated; do not overwrite it")
        annotation = git(root, "for-each-ref", "--format=%(contents)", f"refs/tags/{tag}")
        require(f"versionCode: {candidate['versionCode']}" in annotation.splitlines() and
                f"AAB SHA-256: {candidate['aabSha256']}" in annotation.splitlines(), "Existing tag metadata does not match candidate; do not overwrite it")
    else:
        message = f"Google Play production submission {candidate['versionName']}\nversionCode: {candidate['versionCode']}\nAAB SHA-256: {candidate['aabSha256']}"
        git(root, "tag", "-a", tag, candidate["sourceCommit"], "-m", message)
    candidate.update(stage="finalized", tag=tag)
    save_candidate(cfg, candidate)
    return candidate


def save_for_console(cfg, candidate, api, console_required):
    require(console_required, "Use only when the API explicitly requires Console submission")
    releases = api.releases()
    own = match_release(releases, candidate["versionCode"])
    if own:
        record_remote(cfg, candidate, own)
        if lifecycle(own) in ACCEPTED:
            require(upload_proven(candidate), "Remote version code matches but candidate upload hash evidence is missing; do not attribute it or tag it")
        return candidate
    require(not any(lifecycle(r) == "IN_REVIEW" for r in releases), "Preserve existing review")
    require(candidate["stage"] not in {"commit_unknown", "committed_pending_status", "console_submission_required"}, "Console save outcome is not yet established; query lifecycle or Console without repeating writes")
    edit = candidate.get("editId")
    require(bool(edit), "No recoverable edit for Console fallback")
    bundles = api.call("GET", f"edits/{edit}/bundles").get("bundles", [])
    require(any(int(b["versionCode"]) == candidate["versionCode"] and b.get("sha256", "").lower() == candidate["aabSha256"] for b in bundles), "Console fallback bundle does not match candidate")
    track = api.call("GET", f"edits/{edit}/tracks/production")
    expected = {"name": candidate["versionName"], "versionCodes": [str(candidate["versionCode"])],
                "status": "completed", "releaseNotes": validate_notes(candidate["notes"])}
    require(track.get("releases") == [expected], "Console fallback release differs from confirmed candidate")
    candidate["uploadedBundle"] = {"versionCode": candidate["versionCode"], "sha256": candidate["aabSha256"]}
    api.call("POST", f"edits/{edit}:validate")
    candidate["stage"] = "commit_unknown"
    save_candidate(cfg, candidate)
    try:
        api.call("POST", f"edits/{edit}:commit", params={"changesInReviewBehavior": "ERROR_IF_IN_REVIEW", "changesNotSentForReview": "true"})
    except ApiError as error:
        if 400 <= error.code < 500:
            candidate["stage"] = "configured"
            save_candidate(cfg, candidate)
        raise
    candidate["stage"] = "console_submission_required"
    save_candidate(cfg, candidate)
    return candidate


def inspect(cfg, api):
    releases = api.releases()
    records = []
    for path in (cfg["state_dir"] / "candidates").glob("*/release.json"):
        c = json.loads(path.read_text())
        own = match_release(releases, c["versionCode"])
        if own:
            record_remote(cfg, c, own)
        records.append({key: c.get(key) for key in ("id", "versionName", "versionCode", "stage", "remoteLifecycle", "sourceCommit", "tag")})
    return {"production": releases, "candidates": records, "checkedAt": now(), "initialBaseline": cfg.get("initial_baseline")}


@contextlib.contextmanager
def lock(cfg):
    directory = cfg["state_dir"]
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(directory / ".lock", "a") as stream:
        os.chmod(directory / ".lock", 0o600)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError("Another release operation is running") from None
        yield


def summary(candidate):
    return {key: candidate.get(key) for key in ("id", "versionName", "versionCode", "stage", "sourceCommit", "baselineCommit", "aabSha256", "uploadCertificateSha256", "remoteLifecycle", "tag")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup", "doctor", "inspect", "build-check", "prepare", "submit", "save-for-console", "finalize"))
    parser.add_argument("--config")
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--baseline")
    parser.add_argument("--candidate")
    parser.add_argument("--confirmed", action="store_true", help="Only after the user has confirmed the version/notes/commit scope")
    parser.add_argument("--console-required", action="store_true", help="Only when the API explicitly requires Console submission")
    args = parser.parse_args()
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
    cfg = load_config(root, args.config)
    interpreter = runtime_python(cfg)
    if args.command != "setup" and interpreter.exists() and Path(sys.executable).absolute() != interpreter.absolute():
        os.execv(str(interpreter), [str(interpreter), str(Path(__file__).resolve()), *sys.argv[1:]])
    with lock(cfg):
        if args.command == "setup":
            result = setup(cfg)
        elif args.command == "doctor":
            credential = json.loads(cfg["credentials"].read_text())
            require(credential.get("type") == "service_account" and all(credential.get(key) for key in ("private_key", "client_email", "token_uri")), "Invalid service account credential shape")
            result = {"signingReady": True, "uploadCertificateSha256": signing_probe(cfg), "version": read_version(root),
                      "production": PlayApi(cfg).releases(), "managedPublishingDisabled": True}
        elif args.command == "inspect":
            result = inspect(cfg, PlayApi(cfg))
        elif args.command == "build-check":
            result = build(root, cfg)
        elif args.command == "prepare":
            require(args.notes is not None and bool(args.baseline), "prepare requires --notes and --baseline")
            result = summary(create_candidate(root, cfg, args.notes, args.baseline, args.confirmed))
        else:
            require(bool(args.candidate), "A candidate ID is required")
            candidate = load_candidate(cfg, args.candidate)
            api = PlayApi(cfg)
            if args.command == "submit":
                result = summary(submit(root, cfg, candidate, api))
            elif args.command == "save-for-console":
                result = summary(save_for_console(cfg, candidate, api, args.console_required))
            else:
                result = summary(finalize(root, cfg, candidate, api))
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        # 不輸出認證例外、秘密設定值或含本機路徑的 traceback。
        print(str(error) if isinstance(error, ReleaseError) else f"Local failure: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(f"Operation failed: {type(error).__name__}; private credentials were not printed", file=sys.stderr)
        sys.exit(1)
