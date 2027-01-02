"""scripts/push-data-commit.sh: a refresh must survive dev moving under it."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "push-data-commit.sh"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if GIT_BASH.exists() else shutil.which("bash")

pytestmark = pytest.mark.skipif(not BASH, reason="needs bash")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def write(repo, files):
    for name, data in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    git(repo, "add", "-A")


def clone(origin, dest):
    git(origin.parent, "clone", "-q", "-b", "dev", str(origin), str(dest))
    for k, v in {"user.name": "t", "user.email": "t@example.test",
                 "core.autocrlf": "false"}.items():
        git(dest, "config", k, v)
    return dest


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "dev", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "dev", str(seed))
    for k, v in {"user.name": "t", "user.email": "t@example.test",
                 "core.autocrlf": "false"}.items():
        git(seed, "config", k, v)
    write(seed, {"public/data/a.png": b"\x00old", "public/data/b.png": b"\x00old",
                 "public/data/manifest.json": b"old",
                 "public/data/pnw/p.png": b"\x00old", "app.js": b"old"})
    git(seed, "commit", "-qm", "seed")
    git(seed, "push", "-q", str(origin), "dev")
    return clone(origin, tmp_path / "refresh"), clone(origin, tmp_path / "other"), origin


def run(repo, *paths):
    return subprocess.run([BASH, SCRIPT.as_posix(), *paths], cwd=repo,
                          capture_output=True, text=True)


OWNED = ("public/data/", ":(exclude)public/data/pnw")


def test_binary_collision_keeps_our_set_whole_and_their_other_work(repos):
    refresh, other, origin = repos
    write(refresh, {"public/data/a.png": b"\x00ours", "public/data/manifest.json": b"ours"})
    git(refresh, "commit", "-qm", "data: refresh ca-beta")
    # dev moves: same binary, a PNG we did not touch, another region, and code.
    write(other, {"public/data/a.png": b"\x00theirs", "public/data/b.png": b"\x00theirs",
                  "public/data/manifest.json": b"theirs",
                  "public/data/pnw/p.png": b"\x00theirs", "app.js": b"theirs"})
    git(other, "commit", "-qm", "sync")
    git(other, "push", "-q", "origin", "dev")

    r = run(refresh, *OWNED)
    assert r.returncode == 0, r.stdout + r.stderr

    def tip(p):
        return subprocess.run(["git", "show", f"dev:{p}"], cwd=origin, check=True,
                              capture_output=True).stdout
    assert tip("public/data/a.png") == b"\x00ours"
    assert tip("public/data/manifest.json") == b"ours"
    assert tip("public/data/b.png") == b"\x00old"  # matches our manifest, not theirs
    assert tip("public/data/pnw/p.png") == b"\x00theirs"
    assert tip("app.js") == b"theirs"
    assert git(origin, "log", "-1", "--format=%s", "dev") == "data: refresh ca-beta"


def test_plain_push_and_unreachable_remote(repos, tmp_path):
    refresh, _, origin = repos
    write(refresh, {"public/data/a.png": b"\x00ours"})
    git(refresh, "commit", "-qm", "data")
    assert run(refresh, *OWNED).returncode == 0
    assert git(origin, "rev-parse", "dev") == git(refresh, "rev-parse", "HEAD")
    git(refresh, "remote", "set-url", "origin", str(tmp_path / "gone"))
    write(refresh, {"public/data/a.png": b"\x00more"})
    git(refresh, "commit", "-qm", "data")
    assert run(refresh, *OWNED).returncode != 0


def test_dev_refreshes_use_the_script():
    for region in ("ca-beta", "pnw", "tropical"):
        text = (ROOT / f".github/workflows/refresh-{region}-data.yml").read_text(encoding="utf-8")
        assert "scripts/push-data-commit.sh" in text
        assert "pull --rebase" not in text


def test_code_merge_refreshes_baja_on_main():
    """The Baja workflow's `branch` input defaults to dev, so a dispatch that
    omits it refreshes dev and leaves production on the old data."""
    text = (ROOT / ".github/workflows/refresh-on-code-merge.yml").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if "gh workflow run refresh-baja-data.yml" in ln)
    assert "-f branch=main" in line
