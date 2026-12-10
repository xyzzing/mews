"""FR-M1 contract-drift tripwire: windroos.mcp-certificate/v1 pair.

Exercises windroos (producer of windroos.mcp-certificate/v1 records)
against minder (consumer validator and frontier-savings summarizer).
The mews imports no bird directly; every check runs in a read-only
git-archive snapshot via python3 -I. Set MEWS_WINDROOS_REF /
MEWS_MINDER_REF to validate feature branches before merging to main.
"""
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SIBLINGS_ROOT = os.environ.get(
    "MEWS_SIBLINGS", os.path.join(os.path.expanduser("~"), "projects")
)

SAMPLE_CERT = {
    "run_id": "run-mews-01",
    "task_id": "mews-tripwire-mcp",
    "verdict": "PASS",
    "patch_digest": "a" * 64,
    "result_digest": "b" * 64,
    "attempts": 1,
    "local_usage": {
        "inputTokens": 1000,
        "outputTokens": 200,
        "totalTokens": 1200,
    },
    "certificate_tokens_est": 200,
    "advisory_risks": [],
    "suppressions_added": [],
    "out_of_scope": [],
}

DRIFT_MUTATIONS = {
    "missing_patch_digest": lambda d: d.pop("patch_digest"),
    "renamed_run_id": lambda d: d.update(id=d.pop("run_id")),
    "bumped_version": lambda d: d.update(schema="windroos.mcp-certificate/v2"),
    "zero_cert_tokens": lambda d: d.update(certificate_tokens_est=0),
    "invalid_verdict": lambda d: d.update(verdict="MAYBE"),
}


def _snapshot_ref(tmp_path_factory, name: str, ref_env: str):
    repo = os.path.join(SIBLINGS_ROOT, name)
    if not os.path.isdir(os.path.join(repo, ".git")):
        pytest.skip(f"sibling repo '{name}' not found under {SIBLINGS_ROOT}")
    ref = os.environ.get(ref_env, "main")
    probe = subprocess.run(
        ("git", "-C", repo, "rev-parse", "--verify", ref),
        capture_output=True, text=True, check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"{name} ref {ref!r} not found")
    commit = probe.stdout.strip()[:8]
    dest = tmp_path_factory.mktemp(f"snap-{name}-{commit}-")
    archive = dest / "snap.tar"
    subprocess.run(
        ("git", "-C", repo, "archive", "--format=tar", "--output", str(archive), ref),
        capture_output=True, text=True, check=True,
    )
    with tarfile.open(archive, "r:") as tar:
        tar.extractall(dest, filter="data")
    archive.unlink()
    return {"path": str(dest), "commit": commit, "ref": ref}


@pytest.fixture(scope="session")
def mcp_windroos(tmp_path_factory):
    snap = _snapshot_ref(tmp_path_factory, "windroos", "MEWS_WINDROOS_REF")
    target = Path(snap["path"]) / "windroos" / "mcp" / "telemetry.py"
    if not target.is_file():
        pytest.skip(
            f"windroos/mcp/telemetry.py not yet landed on {snap['ref']}; "
            "set MEWS_WINDROOS_REF to test pre-merge"
        )
    return snap


@pytest.fixture(scope="session")
def mcp_minder(tmp_path_factory):
    snap = _snapshot_ref(tmp_path_factory, "minder", "MEWS_MINDER_REF")
    target = Path(snap["path"]) / "minder_op" / "mcp_savings.py"
    if not target.is_file():
        pytest.skip(
            f"minder_op/mcp_savings.py not yet landed on {snap['ref']}; "
            "set MEWS_MINDER_REF to test pre-merge"
        )
    return snap


def _run_python(sibling: dict, code: str, *args: str) -> str:
    res = subprocess.run(
        ("python3", "-I", "-c", code, *args),
        cwd=sibling["path"], capture_output=True, text=True, check=True,
    )
    return res.stdout


def test_mcp_certificate_producer_passes_minder_consumer(
    mcp_windroos, mcp_minder, tmp_path
):
    cert_path = tmp_path / "cert.json"
    cert_path.write_text(json.dumps(SAMPLE_CERT), encoding="utf-8")
    state_dir = tmp_path / "state"

    producer_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, '.')\n"
        "from windroos.mcp.telemetry import (\n"
        "    build_certificate_record, emit_certificate_telemetry)\n"
        "cert = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "rec = build_certificate_record(cert)\n"
        "emit_certificate_telemetry(\n"
        "    cert, Path(sys.argv[2]), sink_url='http://127.0.0.1:1', enabled=True)\n"
        "print(json.dumps(rec))\n"
    )
    rec_raw = _run_python(
        mcp_windroos, producer_code, str(cert_path), str(state_dir)
    ).strip()
    rec_path = tmp_path / "record.json"
    rec_path.write_text(rec_raw, encoding="utf-8")
    events_path = state_dir / "minder-buffer" / "events.jsonl"

    consumer_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, '.')\n"
        "from minder_op.mcp_savings import (\n"
        "    summarize_file, validate_certificate_record)\n"
        "rec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "errs = validate_certificate_record(rec)\n"
        "summary = summarize_file(Path(sys.argv[2]))\n"
        "print(json.dumps({'errors': errs, 'summary': summary}))\n"
    )
    out = json.loads(
        _run_python(mcp_minder, consumer_code, str(rec_path), str(events_path))
    )
    assert out["errors"] == [], (
        f"contract drift between windroos ({mcp_windroos['commit']}) and "
        f"minder ({mcp_minder['commit']}): {out['errors']}"
    )
    summary = out["summary"]
    assert summary["runs"] == 1
    assert summary["invalid_records"] == 0
    assert summary["frontier_savings_ratio"] == 6.0


@pytest.mark.parametrize("mutation", sorted(DRIFT_MUTATIONS))
def test_mcp_certificate_drift_rejected_by_both_birds(
    mutation, mcp_windroos, mcp_minder, tmp_path
):
    cert_path = tmp_path / "cert.json"
    cert_path.write_text(json.dumps(SAMPLE_CERT), encoding="utf-8")
    producer_code = (
        "import json, sys\n"
        "sys.path.insert(0, '.')\n"
        "from windroos.mcp.telemetry import build_certificate_record\n"
        "cert = json.loads(open(sys.argv[1], encoding='utf-8').read())\n"
        "print(json.dumps(build_certificate_record(cert)))\n"
    )
    doc = json.loads(_run_python(mcp_windroos, producer_code, str(cert_path)))
    DRIFT_MUTATIONS[mutation](doc)
    drifted = tmp_path / "drifted.json"
    drifted.write_text(json.dumps(doc), encoding="utf-8")

    w_errs = json.loads(_run_python(
        mcp_windroos,
        "import json, sys; sys.path.insert(0, '.'); "
        "from windroos.mcp.telemetry import validate_certificate_record; "
        "print(json.dumps(validate_certificate_record("
        "json.load(open(sys.argv[1], encoding='utf-8')))))",
        str(drifted),
    ))
    m_errs = json.loads(_run_python(
        mcp_minder,
        "import json, sys; sys.path.insert(0, '.'); "
        "from minder_op.mcp_savings import validate_certificate_record; "
        "print(json.dumps(validate_certificate_record("
        "json.load(open(sys.argv[1], encoding='utf-8')))))",
        str(drifted),
    ))
    assert w_errs, f"windroos accepted drifted doc ({mutation})"
    assert m_errs, f"minder accepted drifted doc ({mutation})"
