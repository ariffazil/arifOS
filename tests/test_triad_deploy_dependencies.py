"""Regression for FI-002 triad findings 2026-12-13: stale wheel metadata and a cron job whose script vanished."""
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import derive_build_version as dbv  # noqa: E402
import verify_cron_dependencies as vcd  # noqa: E402

OLD = "1!2026.12.09+dfdf75cf5"


def test_derived_version_is_pep440_and_orders_after_old():
    v = dbv.derive("44b4dc323f5fe3b37b164c9ad04274a0e7b93a33", "2026-12-12")
    assert v == "1!2026.12.12+g44b4dc3"
    assert Version(v) > Version(OLD)
    assert Version(v).epoch == 1


def test_derived_version_encodes_the_sha_that_was_built():
    assert dbv.derive("abcdef1", "2026-01-02").endswith("+gabcdef1")


@pytest.mark.parametrize("bad", ["", "xyz", "44b4dc3; rm", "44b4d"])
def test_derive_rejects_non_sha(bad):
    with pytest.raises(ValueError):
        dbv.derive(bad, "2026-12-12")


def test_apply_rewrites_copy_only_and_returns_old(tmp_path):
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "arifos"\nversion = "{OLD}"\n')
    sj = tmp_path / "static/.well-known/mcp"
    sj.mkdir(parents=True)
    (sj / "server.json").write_text(json.dumps({"version": OLD, "x": 1}))
    assert dbv.apply(tmp_path, "1!2026.12.12+g44b4dc3") == OLD
    assert 'version = "1!2026.12.12+g44b4dc3"' in (tmp_path / "pyproject.toml").read_text()
    assert json.loads((sj / "server.json").read_text())["version"] == "1!2026.12.12+g44b4dc3"


def test_apply_refuses_non_pep440(tmp_path):
    (tmp_path / "pyproject.toml").write_text(f'version = "{OLD}"\n')
    with pytest.raises(Exception):
        dbv.apply(tmp_path, "not a version")
    assert OLD in (tmp_path / "pyproject.toml").read_text()


def test_cron_missing_script_is_detected(tmp_path):
    real = tmp_path / "ok.py"
    real.write_text("print(1)\n")
    cron = (
        f"*/30 * * * * flock -n /tmp/x.lock sh -c 'python3 {real} && python3 /opt/arifos/app/scripts/__missing_observatory__.py' >> /var/log/x.log 2>&1\n"
        "# python3 /nonexistent/commented.py\n"
    )
    paths, missing = vcd.check(cron)
    assert str(real) in paths and "/opt/arifos/app/scripts/__missing_observatory__.py" in missing
    assert "/nonexistent/commented.py" not in paths  # comments ignored


def test_cli_exit_codes(tmp_path):
    good = tmp_path / "good.cron"
    ok = tmp_path / "a.sh"
    ok.write_text("#!/bin/sh\n")
    good.write_text(f"0 * * * * {ok}\n")
    bad = tmp_path / "bad.cron"
    bad.write_text("0 * * * * /definitely/missing/job.sh\n")
    run = lambda f: subprocess.run([sys.executable, str(ROOT / "scripts/verify_cron_dependencies.py"), "--file", str(f)], capture_output=True, text=True)
    assert run(good).returncode == 0
    assert run(bad).returncode == 2
    assert run(tmp_path / "does-not-exist").returncode == 3  # unreadable source is never a pass


def test_quoted_directory_concatenation_is_one_path():
    paths = vcd.referenced_paths('48 23 * * * "/root/.acme.sh"/acme.sh --cron --home "/root/.acme.sh" > /dev/null\n')
    assert "/root/.acme.sh/acme.sh" in paths and "/acme.sh" not in paths


def test_derive_refuses_candidate_below_installed_version():
    with pytest.raises(ValueError, match="below installed"):
        dbv.derive("44b4dc3", "2026-12-08", minimum_version=OLD)
    with pytest.raises(ValueError, match="below installed"):
        dbv.derive("0000000", "2026-12-13", minimum_version="1!2026.12.13+gfffffff")

    assert dbv.derive("44b4dc3", "2026-12-13", minimum_version=OLD) == "1!2026.12.13+g44b4dc3"


def _provisioning_block():
    text = (ROOT / "scripts" / "deploy-release.sh").read_text()
    start = text.index("CRON_SCRIPT_DIR=")
    end = text.index("\ndone\n", start) + len("\ndone\n")
    return text[start:end]


def test_deploy_provisions_cron_payload_before_dependency_gate(tmp_path):
    text = (ROOT / "scripts" / "deploy-release.sh").read_text()
    assert 'CRON_SCRIPT_DIR="${CRON_SCRIPT_DIR:-/opt/arifos/app/scripts}"' in text
    assert 'install -m 0644 "$BUILD_SRC/scripts/$cron_script" "$CRON_SCRIPT_DIR/$cron_script"' in text
    assert "$WORK_DIR" not in _provisioning_block()
    assert text.index("CRON_SCRIPT_DIR=") < text.index("Step 8b")

    source = tmp_path / "src" / "scripts"
    target = tmp_path / "opt" / "scripts"
    source.mkdir(parents=True)
    for name in ("emit_observatory_honest.py", "publish_federation_edges.py"):
        (source / name).write_text("# payload\n")
    block = f'BUILD_SRC={shlex.quote(str(tmp_path / "src"))}\n' + _provisioning_block()
    subprocess.run(
        ["bash", "-u", "-c", block],
        check=True,
        env={"PATH": "/usr/bin:/bin", "CRON_SCRIPT_DIR": str(target)},
    )
    for name in ("emit_observatory_honest.py", "publish_federation_edges.py"):
        assert (target / name).read_text() == "# payload\n"
        assert (target / name).stat().st_mode & 0o777 == 0o644

    (source / "publish_federation_edges.py").unlink()
    negative = subprocess.run(
        ["bash", "-u", "-c", block],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "CRON_SCRIPT_DIR": str(target)},
    )
    assert negative.returncode != 0, negative.stdout + negative.stderr
    assert "missing cron payload" in negative.stderr
