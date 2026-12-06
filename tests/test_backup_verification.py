import hashlib
import json
import zipfile

import pytest

from incident_desk import maintenance


@pytest.fixture
def private_archive(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / "profile.json").write_text('{"value":"private-synthetic-content"}')
    archive = tmp_path / "private" / "backup.zip"
    manifest = maintenance.write_backup(state, archive)
    return state, archive, manifest


def test_verify_backup_streams_members_without_reading_or_extracting_live_state(
    private_archive, monkeypatch
):
    state, archive, manifest = private_archive
    before = (state / "profile.json").read_bytes()
    archive_digest = hashlib.sha256(archive.read_bytes()).digest()

    def unexpected(*args, **kwargs):
        pytest.fail("Offline verification must not access live state or extract files")

    monkeypatch.setattr(maintenance, "stopped_state", unexpected)
    monkeypatch.setattr(maintenance, "_open_restore_member", unexpected)
    result = maintenance.verify_backup(archive)
    assert result == {
        "status": "verified",
        "format_version": maintenance.FORMAT_VERSION,
        "backup_application_version": maintenance.application_version(),
        "current_application_version": maintenance.application_version(),
        "same_version_restore_compatible": True,
        "file_count": 1,
        "payload_bytes": manifest["files"]["profile.json"]["size"],
    }
    assert (state / "profile.json").read_bytes() == before
    assert hashlib.sha256(archive.read_bytes()).digest() == archive_digest


def test_verify_backup_reports_version_mismatch_without_weakening_restore(
    private_archive, monkeypatch
):
    state, archive, _ = private_archive
    archived_version = maintenance.application_version()
    monkeypatch.setattr(maintenance, "application_version", lambda: "999.0.0")
    result = maintenance.verify_backup(archive)
    assert result["backup_application_version"] == archived_version
    assert result["current_application_version"] == "999.0.0"
    assert result["same_version_restore_compatible"] is False
    with pytest.raises(ValueError, match="Backup application version differs"):
        maintenance.restore_state(state, archive, replace=True)
    assert (state / "profile.json").exists()


@pytest.mark.parametrize("altered_member", ["manifest.json", "state/profile.json"])
def test_verify_backup_rejects_changed_member_with_valid_zip_crc(private_archive, altered_member):
    _state, archive, _manifest = private_archive
    with zipfile.ZipFile(archive) as original:
        members = {name: original.read(name) for name in original.namelist()}
    data = members[altered_member]
    members[altered_member] = data.replace(b"a", b"b", 1)
    assert members[altered_member] != data
    damaged = archive.with_name("changed.zip")
    with zipfile.ZipFile(damaged, "w") as writer:
        for name, content in members.items():
            writer.writestr(name, content)
    with pytest.raises(ValueError, match="digest verification failed"):
        maintenance.verify_backup(damaged)


def test_verify_backup_rejects_truncated_and_oversized_containers(private_archive, monkeypatch):
    _state, archive, _manifest = private_archive
    truncated = archive.with_name("truncated.zip")
    truncated.write_bytes(archive.read_bytes()[:20])
    with pytest.raises(ValueError, match="Unreadable backup archive"):
        maintenance.verify_backup(truncated)
    monkeypatch.setattr(maintenance, "MAX_BACKUP_CONTAINER_BYTES", 1)
    with pytest.raises(ValueError, match="container size limit"):
        maintenance.verify_backup(archive)


def test_verify_backup_does_not_follow_symlinks(private_archive):
    _state, archive, _manifest = private_archive
    alias = archive.with_name("alias.zip")
    alias.symlink_to(archive)
    with pytest.raises(OSError):
        maintenance.verify_backup(alias)


def test_verify_backup_rejects_invalid_member_metadata(private_archive):
    _state, archive, manifest = private_archive
    manifest["files"]["profile.json"] = None
    manifest_bytes = json.dumps(manifest).encode()
    malformed = archive.with_name("malformed.zip")
    with zipfile.ZipFile(malformed, "w") as writer:
        writer.writestr("state/profile.json", b"{}")
        writer.writestr("manifest.json", manifest_bytes)
        writer.writestr("manifest.sha256", hashlib.sha256(manifest_bytes).hexdigest())
    with pytest.raises(ValueError, match="Invalid backup file metadata"):
        maintenance.verify_backup(malformed)
