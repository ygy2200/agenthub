# -*- coding: utf-8 -*-
"""R1152 / B044 剩余盲区：钩子副本「刷失败」不能被当成「未挂载」。

修之前会怎样失败：
`core.refresh_installed_hooks` 用 `except OSError: continue` 吞掉写入失败，
只返回 (refreshed, unchanged)。Windows 上目标 .mjs 被进程占用时（node 仍持有句柄），
`deploy` 打印「刷新 0 个，未变 3 个，未挂载的不新建」——读的人会以为「本来就没挂」，
而真相是**已挂载但刷不动，线上继续跑旧副本**。B044 的整个动因就是这种静默空转。

三条契约：
1. 失败单列第三返回值，带文件名与原因（不许只加计数）；
2. 未挂载 = 源有、目标无 → 不进失败清单（否则会把「没启用」误报成故障）；
3. deploy 输出必须点名失败文件与后果，并给可执行的下一步。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import cli  # noqa: E402
import core  # noqa: E402
import ops  # noqa: E402


def _stage(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "hooks"
    src.mkdir()
    dst.mkdir()
    for name in core.HOOK_SCRIPT_FILES:
        (src / name).write_text("NEW", encoding="utf-8")
    return src, dst


def test_refresh_reports_failed_copy_with_name_and_reason(tmp_path, monkeypatch):
    src, dst = _stage(tmp_path)
    (dst / "brain_inject.mjs").write_text("OLD", encoding="utf-8")
    (dst / "brain_recall.mjs").write_text("OLD", encoding="utf-8")

    def boom(s, d):
        if Path(d).name == "brain_inject.mjs":
            raise PermissionError(13, "Permission denied")
        Path(d).write_bytes(Path(s).read_bytes())

    monkeypatch.setattr(core, "_write_hook_copy", boom, raising=False)
    refreshed, unchanged, failed = core.refresh_installed_hooks(str(src), str(dst))
    assert refreshed == ["brain_recall.mjs"]
    assert [f["name"] for f in failed] == ["brain_inject.mjs"]
    assert "Permission" in failed[0]["error"] or "13" in failed[0]["error"]
    # 失败的那份保持原样，不许写半截
    assert (dst / "brain_inject.mjs").read_text(encoding="utf-8") == "OLD"


def test_refresh_unmounted_is_not_a_failure(tmp_path):
    """源有、目标无 = 用户没启用这条钩子，跳过是设计，不是故障。"""
    src, dst = _stage(tmp_path)
    (dst / "brain_recall.mjs").write_text("NEW", encoding="utf-8")
    refreshed, unchanged, failed = core.refresh_installed_hooks(str(src), str(dst))
    assert failed == []
    assert refreshed == []
    assert "brain_recall.mjs" in unchanged


def test_deploy_names_hook_copy_failure(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(core, "deploy_server", lambda: ("py", str(tmp_path / "srv")))
    monkeypatch.setattr(core, "refresh_installed_hooks",
                        lambda *a, **k: ([], ["brain_recall.mjs"],
                                         [{"name": "brain_inject.mjs",
                                           "error": "PermissionError: winerror 32"}]))
    monkeypatch.setattr(ops, "run_check",
                        lambda *a, **k: {"ok": True, "summary": "15/15 与部署一致", "detail": []})
    rc = cli.main(["deploy", "--root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "失败 1 个" in out, out
    assert "brain_inject.mjs" in out, out
    assert "PermissionError" in out, out
    assert "旧副本" in out, out          # 必须说清后果：线上仍在跑旧文件
    assert "重跑 deploy" in out, out     # 必须给可执行的下一步
