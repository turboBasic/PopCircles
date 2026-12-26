import hashlib
import io
import json
from pathlib import Path
from urllib.request import Request

import pytest

from repo_tools.release import registry, trust, wheel as wheel_module

VERSION = "0.4.0"
COMMIT = "a" * 40
RUN_ID = 501
TESTPYPI_RUN_ID = 502
UPLOAD_CASES: list[tuple[tuple[str, ...], set[str]]] = [
    ((), set(trust.TRIPLES)),
    (trust.TRIPLES, set()),
    ((trust.TRIPLES[0],), {trust.TRIPLES[1]}),
]


def release_assets(directory: Path) -> dict[str, str]:
    directory.mkdir()
    targets: list[trust.CandidateTarget] = []
    wheel_digests: dict[str, str] = {}
    for target in trust.TRIPLES:
        wheel = trust.wheel_name(VERSION, target)
        wheel_bytes = f"wheel {target}".encode()
        wheel_digest = hashlib.sha256(wheel_bytes).hexdigest()
        wheel_digests[wheel] = wheel_digest
        archive = trust.candidate_name(target)
        archive_bytes = f"archive {target}".encode()
        archive_digest = hashlib.sha256(archive_bytes).hexdigest()
        targets.append(
            trust.CandidateTarget(
                target=target,
                wheel=wheel,
                wheel_sha256=wheel_digest,
                archive=archive,
                archive_sha256=archive_digest,
                worker_sha256="b" * 64,
            )
        )
    manifest = trust.CandidateManifest(
        schema_version=1,
        run_id=RUN_ID,
        commit=COMMIT,
        version=VERSION,
        targets=targets,
    )
    for name in trust.promoted_payload_names(VERSION):
        target = next((item for item in targets if item.wheel == name), None)
        if target is not None:
            content = f"wheel {target.target}".encode()
        else:
            target = next((item for item in targets if item.archive == name), None)
            content = f"archive {target.target}".encode() if target else f"payload {name}".encode()
        (directory / name).write_bytes(content)
    (directory / trust.BUNDLE).write_text("{}\n", encoding="utf-8")
    (directory / trust.MANIFEST).write_text(manifest.model_dump_json() + "\n", encoding="utf-8")
    return wheel_digests


def evidence(directory: Path, wheel_digests: dict[str, str], *, failed: str | None = None) -> None:
    directory.mkdir()
    for target in trust.TRIPLES:
        wheel = trust.wheel_name(VERSION, target)
        item = registry.SmokeEvidence(
            schema_version=1,
            testpypi_run_id=TESTPYPI_RUN_ID,
            release_run_id=RUN_ID,
            commit=COMMIT,
            version=VERSION,
            target=target,
            wheel=wheel,
            wheel_sha256=wheel_digests[wheel],
            downloaded_sha256=wheel_digests[wheel],
            smoke_passed=target != failed,
        )
        (directory / f"{target}.json").write_text(item.model_dump_json() + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("existing_targets", "expected_missing"),
    UPLOAD_CASES,
    ids=("empty-registry", "already-complete", "partial-retry"),
)
def test_upload_selection_is_digest_checked_and_retry_safe(
    tmp_path: Path, existing_targets: tuple[str, ...], expected_missing: set[str]
) -> None:
    source = tmp_path / "release-assets"
    wheel_digests = release_assets(source)
    existing = {
        trust.wheel_name(VERSION, target): wheel_digests[trust.wheel_name(VERSION, target)]
        for target in existing_targets
    }
    upload = tmp_path / "upload"

    missing = registry.prepare_upload("testpypi", source, upload, existing)

    missing_targets = {
        target for target in trust.TRIPLES if trust.wheel_name(VERSION, target) in missing
    }
    assert missing_targets == expected_missing
    assert {path.name for path in upload.iterdir()} == set(missing)
    assert all(
        hashlib.sha256((upload / name).read_bytes()).hexdigest() == wheel_digests[name]
        for name in missing
    )


def test_registry_filename_collision_with_different_digest_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "release-assets"
    release_assets(source)
    name = trust.wheel_name(VERSION, trust.TRIPLES[0])

    with pytest.raises(registry.RegistryError, match="filename collision with different bytes"):
        registry.prepare_upload("testpypi", source, tmp_path / "upload", {name: "0" * 64})


def test_pypi_selector_requires_both_exact_successful_testpypi_smokes(tmp_path: Path) -> None:
    source = tmp_path / "release-assets"
    wheel_digests = release_assets(source)
    proof = tmp_path / "evidence"
    evidence(proof, wheel_digests, failed=trust.TRIPLES[1])

    with pytest.raises(registry.RegistryError, match="does not prove the exact tested wheel"):
        registry.prepare_upload(
            "pypi",
            source,
            tmp_path / "upload",
            {},
            testpypi_proof=registry.TestPyPIProof(proof, TESTPYPI_RUN_ID),
        )


def test_pypi_selector_accepts_the_exact_wheels_after_both_testpypi_smokes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "release-assets"
    wheel_digests = release_assets(source)
    proof = tmp_path / "evidence"
    evidence(proof, wheel_digests)

    missing = registry.prepare_upload(
        "pypi",
        source,
        tmp_path / "upload",
        {},
        testpypi_proof=registry.TestPyPIProof(proof, TESTPYPI_RUN_ID),
    )

    assert set(missing) == set(wheel_digests)


def test_testpypi_download_rehashes_then_smokes_the_exact_wheel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "release-assets"
    wheel_digests = release_assets(source)
    target = trust.TRIPLES[0]
    name = trust.wheel_name(VERSION, target)
    wheel_bytes = (source / name).read_bytes()
    downloaded: list[tuple[str, int]] = []
    smoked: list[tuple[Path, str]] = []

    def fake_urlopen(request: Request, timeout: int) -> io.BytesIO:
        downloaded.append((request.full_url, timeout))
        return io.BytesIO(wheel_bytes)

    def fake_smoke(wheel: Path, smoke_target: str) -> dict[str, object]:
        smoked.append((wheel, smoke_target))
        return {"document": "distance"}

    def fake_registry_files(_index: str, _version: str) -> dict[str, registry.RegistryFile]:
        return {
            name: registry.RegistryFile(
                filename=name,
                digests={"sha256": wheel_digests[name]},
                url=f"https://test-files.pythonhosted.org/packages/{name}",
            )
        }

    monkeypatch.setattr(registry, "urlopen", fake_urlopen)
    monkeypatch.setattr(registry, "registry_files", fake_registry_files)
    monkeypatch.setattr(wheel_module, "smoke_install", fake_smoke)
    evidence_path = tmp_path / "evidence" / f"{target}.json"

    result = registry.download_and_smoke_testpypi(source, target, evidence_path, TESTPYPI_RUN_ID)

    assert downloaded == [(f"https://test-files.pythonhosted.org/packages/{name}", 60)]
    assert smoked == [(evidence_path.parent / name, target)]
    assert result.downloaded_sha256 == wheel_digests[name]
    assert json.loads(evidence_path.read_text(encoding="utf-8"))["smoke_passed"] is True


def test_pypi_selector_requires_testpypi_evidence(tmp_path: Path) -> None:
    source = tmp_path / "release-assets"
    release_assets(source)

    with pytest.raises(registry.RegistryError, match="requires successful TestPyPI"):
        registry.prepare_upload("pypi", source, tmp_path / "upload", {})


def test_registry_workflow_limits_oidc_to_digest_selected_publisher() -> None:
    workflow = (
        Path(__file__).resolve().parents[2] / ".github/workflows/python-registry.yml"
    ).read_text(encoding="utf-8")

    assert "workflow_dispatch:" in workflow
    assert "environment: ${{ inputs.registry }}" in workflow
    assert "id-token: write" in workflow
    assert workflow.count("id-token: write") == 1
    assert "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086" in workflow
    assert "verify-testpypi" in workflow
    assert 'startswith("testpypi-smoke (")' in workflow
    assert "skip-existing" not in workflow
