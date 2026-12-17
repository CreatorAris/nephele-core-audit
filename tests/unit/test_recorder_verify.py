"""过程档案本地核验单测：合成 work 目录驱动 verify_work_dir，不碰网络。"""

import hashlib
import json
from pathlib import Path

from tools.process_recorder.verify import attest_pending, verify_work_dir

T0 = 1_782_000_000.0


def _write_meta(sdir: Path, sid: str, prev_sha, master: bytes) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "master.mp4").write_bytes(master)
    meta = {
        "version": 2,
        "session_id": sid,
        "work_id": sdir.parent.name,
        "prev_sitting_sha256": prev_sha,
        "created_at": "2026-07-10T14:00:00",
        "started_at_wall": T0,
        "stopped_at_wall": T0 + 600,
        "settings": {"window_title": "CSP"},
        "master": {"file": "master.mp4", "width": 100, "height": 100},
        "frame_count": 10,
        "final_frame_index": None,
        "frame_times_wall": [T0 + i for i in range(10)],
        "frame_times_mono": list(range(10)),
        "master_sha256": hashlib.sha256(master).hexdigest(),
    }
    with open(sdir / "session.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)


def _make_work(tmp_path: Path) -> Path:
    work = tmp_path / "w_test"
    work.mkdir()
    _write_meta(work / "s1", "s1", None, b"master-one")
    prev = hashlib.sha256((work / "s1" / "session.json").read_bytes()).hexdigest()
    _write_meta(work / "s2", "s2", prev, b"master-two")
    with open(work / "work.json", "w", encoding="utf-8") as f:
        json.dump({"work_id": "w_test", "status": "open", "sittings": ["s1", "s2"]}, f)
    return work


def test_verify_intact_chain_no_tsr_is_partial(tmp_path):
    report = verify_work_dir(_make_work(tmp_path))
    assert report["verdict"] == "partial"  # 无时间戳令牌 → 部分可核验
    s1, s2 = report["sittings"]
    assert s1["chain"] == "genesis" and s2["chain"] is True
    assert s1["master_match"] is True and s2["master_match"] is True
    assert s1["tsr_present"] is False and s1["imprint_match"] is None


def test_verify_broken_chain_fails(tmp_path):
    work = _make_work(tmp_path)
    # 篡改第一场的 session.json → 第二场的 prev 引用对不上
    meta_file = work / "s1" / "session.json"
    meta_file.write_bytes(meta_file.read_bytes().replace(b'"frame_count": 10', b'"frame_count": 99'))
    report = verify_work_dir(work)
    assert report["verdict"] == "fail"
    assert report["sittings"][1]["chain"] is False


def test_verify_tampered_master_fails(tmp_path):
    work = _make_work(tmp_path)
    (work / "s2" / "master.mp4").write_bytes(b"replaced-video")
    report = verify_work_dir(work)
    assert report["verdict"] == "fail"
    assert report["sittings"][1]["master_match"] is False


def test_verify_missing_master_is_partial_not_fail(tmp_path):
    work = _make_work(tmp_path)
    (work / "s1" / "master.mp4").unlink()
    report = verify_work_dir(work)
    assert report["verdict"] == "partial"
    assert report["sittings"][0]["master_match"] is None


def test_verify_bad_tsr_bytes_fail(tmp_path):
    # 存在但解析不了的 tsr（伪造/损坏）→ imprint 比对失败
    work = _make_work(tmp_path)
    (work / "s1" / "archive.tsr").write_bytes(b"not a real token")
    report = verify_work_dir(work)
    assert report["sittings"][0]["tsr_present"] is True
    assert report["sittings"][0]["imprint_match"] is False
    assert report["verdict"] == "fail"


def test_export_evidence_zip_layout(tmp_path, monkeypatch):
    # 证据包布局必须与 verify 页的过程档案模式对齐：<work>/<sitting>/<file>
    import zipfile

    from tools.process_recorder import agent_api, archive

    work = _make_work(tmp_path)
    (work / "s1" / "archive.tsr").write_bytes(b"token")
    monkeypatch.setattr(archive, "recordings_root", lambda: tmp_path)

    out = tmp_path / "evidence.zip"
    res = agent_api.export_evidence("w_test", output_path=str(out))
    assert res["success"] and out.exists()
    names = set(zipfile.ZipFile(out).namelist())
    assert "w_test/s1/session.json" in names
    assert "w_test/s1/archive.tsr" in names
    assert "w_test/s1/master.mp4" in names
    assert "w_test/s2/session.json" in names
    assert "w_test/s2/archive.tsr" not in names  # 没有的文件不硬塞
    assert "w_test/work.json" not in names  # 可变清单非证据，不入包


def test_export_evidence_unknown_work(tmp_path, monkeypatch):
    from tools.process_recorder import agent_api, archive

    monkeypatch.setattr(archive, "recordings_root", lambda: tmp_path)
    assert agent_api.export_evidence("w_nope")["success"] is False


def test_attest_pending_only_signs_missing(tmp_path, monkeypatch):
    work = _make_work(tmp_path)
    (work / "s1" / "archive.tsr").write_bytes(b"existing")
    calls = []

    from tools.process_recorder import verify as verify_mod

    monkeypatch.setattr(
        verify_mod.archive,
        "attest_session",
        lambda sdir, force_retry=False: calls.append((Path(sdir).name, force_retry)) or {"ok": True},
    )
    done = attest_pending(work)
    assert done == 1
    assert calls == [("s2", True)]


def test_manual_attest_retries_digicert_after_automatic_failure(tmp_path, monkeypatch):
    from tools.process_recorder import archive
    from tools.rights import tsa_client

    work = _make_work(tmp_path)
    existing = work / "s1" / "archive.tsr"
    existing.write_bytes(b"existing")
    sitting = work / "s2"
    path = sitting / "session.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["settings"]["strict_window"] = True
    path.write_text(json.dumps(meta), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).digest()
    calls = []

    def stamp(client, hash_bytes):
        calls.append((client.url, hash_bytes))
        if len(calls) == 1:
            raise OSError("All providers unavailable")
        return b"replacement"

    monkeypatch.setattr(tsa_client.TSAClient, "_call_with_retry", stamp)
    assert archive.attest_session(sitting) is None
    assert archive.attest_session(sitting) is None
    assert attest_pending(work) == 1
    assert attest_pending(work) == 0
    providers = tsa_client.TSAClient.PROVIDERS
    assert calls == [(providers["digicert"]["url"], digest)] * 2
    assert existing.read_bytes() == b"existing"
    assert (sitting / "archive.tsr").read_bytes() == b"replacement"
    assert archive.load_attestation(sitting)["sha256"] == digest.hex()
