"""The release image's dist directory (.github/scripts/image_dist.sh).

`ghcr.io/vividynamics/nare:<release>` keeps the release wheel and a
hash-locked `requirements.txt` at `/opt/nare-dist/`, so a caller building its
own image on another Python installs nare from a `COPY --from` of a
digest-pinned image and the package index alone, with no fetch from
github.com. These tests keep the export, the Dockerfile and the release job
honest offline; the release job installs the real files before it pushes.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "image_dist.sh"
DOCKERFILE = ROOT / "Dockerfile"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
VERSION = "2026.11.9"
WHEEL = f"nare-{VERSION}-py3-none-any.whl"


def _requirements(tmp_path: Path) -> str:
    out = tmp_path / "requirements.txt"
    subprocess.run([str(SCRIPT), "requirements", str(out)], check=True)
    return out.read_text(encoding="utf-8")


def _pinned(text: str) -> dict[str, str]:
    """Each requirement's name, mapped to its whole entry (continuations joined)."""
    joined = re.sub(r"\\\n", " ", text)
    entries: dict[str, str] = {}
    for line in joined.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name = re.split(r"[=<>;\s\[]", line, maxsplit=1)[0].lower()
        entries[name] = line
    return entries


def _image_job() -> str:
    release = RELEASE.read_text(encoding="utf-8")
    return release[release.index("\n  image:") :]


def _step(job: str, name: str) -> str:
    start = job.index(f"name: {name}")
    end = job.find("\n      - name:", start + 1)
    return job[start : end if end != -1 else None]


# The export


def test_the_requirements_are_the_base_runtime_dependencies(
    tmp_path: Path,
) -> None:
    pinned = _pinned(_requirements(tmp_path))
    for wanted in ("anthropic", "mcp", "pillow"):
        assert wanted in pinned, wanted
    # Not the project itself (it is the wheel), no dev group, no extras.
    for unwanted in ("nare", "pytest", "ruff", "mypy", "textual", "boto3"):
        assert unwanted not in pinned, unwanted


def test_every_requirement_is_pinned_with_a_hash_from_the_index(
    tmp_path: Path,
) -> None:
    text = _requirements(tmp_path)
    assert "://" not in text
    pinned = _pinned(text)
    assert pinned
    for name, entry in pinned.items():
        assert "==" in entry, name
        assert "--hash=sha256:" in entry, name


# The check refuses a directory a caller could not install from, before it
# installs anything


def _dist(tmp_path: Path, files: dict[str, str]) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, body in files.items():
        (dist / name).write_text(body, encoding="utf-8")
    return dist


def _check(dist: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), "check", str(dist), VERSION],
        capture_output=True,
        text=True,
    )


def test_the_check_refuses_a_directory_without_the_release_wheel(
    tmp_path: Path,
) -> None:
    dist = _dist(tmp_path, {"requirements.txt": "x==1 --hash=sha256:00\n"})
    result = _check(dist)
    assert result.returncode != 0
    assert WHEEL in result.stderr


def test_the_check_refuses_a_requirement_fetched_from_a_url(
    tmp_path: Path,
) -> None:
    dist = _dist(
        tmp_path,
        {
            WHEEL: "not a wheel",
            "requirements.txt": "x @ git+https://github.com/example/x\n",
        },
    )
    result = _check(dist)
    assert result.returncode != 0
    assert "URL" in result.stderr


# The image and the release job


def test_the_image_keeps_the_wheel_and_the_requirements_at_opt_nare_dist() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(
        r"^COPY \$\{WHEEL\} \$\{REQUIREMENTS\} /opt/nare-dist/$",
        dockerfile,
        re.MULTILINE,
    )
    assert "/opt/nare-dist/requirements.txt" in dockerfile
    # The wheel the image installs is the one it keeps.
    assert "rm " not in dockerfile


def test_the_release_job_exports_the_requirements_from_the_tag() -> None:
    job = _image_job()
    export = _step(job, "Export the runtime requirements")
    assert job.index("name: Checkout the released tag") < job.index(
        "name: Export the runtime requirements"
    )
    assert ".github/scripts/image_dist.sh requirements" in export
    push = _step(job, "Build and push the image")
    assert '--build-arg "REQUIREMENTS=' in push


def test_the_release_job_installs_from_the_files_before_it_pushes() -> None:
    job = _image_job()
    check = _step(job, "Install from the image's dist files")
    assert ".github/scripts/image_dist.sh check" in check
    assert "3.12" in check and "3.14" in check
    assert job.index("name: Install from the image's dist files") < job.index(
        "name: Build and push the image"
    )


def test_the_release_job_reads_the_files_back_from_the_published_image() -> None:
    job = _image_job()
    readback = _step(job, "Check the published image carries its dist files")
    assert job.index("name: Build and push the image") < job.index(
        "name: Check the published image carries its dist files"
    )
    assert "docker cp" in readback
    assert ":/opt/nare-dist/" in readback
    assert ".github/scripts/image_dist.sh check" in readback
