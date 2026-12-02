"""Windows 任务计划程序适配（默认不注册，必须显式授权）。

设计要点
--------
- 调度器**只**调用 ``python -m research.cli shadow-run-once --live``，不碰生产 refresh。
- 真实网络开关仍由环境变量 ``DSL_SHADOW_LIVE_CAPTURE=1`` 控制；该变量写进生成在
  ``var/research-shadow/`` 下的包装脚本，而不是散落在系统环境里，便于审计与卸载。
- 安装 / 卸载 / 查询都通过 ``schtasks`` 完成，不写注册表、不建服务。
- 所有操作在未传入 ``authorize=True`` 时只返回计划，绝不执行。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHADOW_DIR = REPO_ROOT / "var" / "research-shadow"
TASK_NAME = "DailySportsLottery-ShadowOps"
WRAPPER_NAME = "run-shadow-once.bat"

STATUS_NOT_INSTALLED = "NOT_INSTALLED"
STATUS_INSTALLED = "INSTALLED"
STATUS_UNKNOWN = "UNKNOWN"


def python_executable() -> str:
    """优先使用项目虚拟环境里的解释器，保证依赖与人工执行一致。"""
    candidate = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    if candidate.exists():
        return str(candidate)
    return sys.executable


def build_plan(*, interval_minutes: int = 15, task_name: str = TASK_NAME) -> dict:
    """生成安装计划（不执行任何命令）。"""
    python = python_executable()
    wrapper = SHADOW_DIR / WRAPPER_NAME
    command = f'"{python}" -m research.cli shadow-run-once --live --authorize-live-capture'
    return {
        "platform": "windows-task-scheduler",
        "task_name": task_name,
        "interval_minutes": interval_minutes,
        "python_executable": python,
        "working_directory": str(REPO_ROOT),
        "wrapper_path": str(wrapper),
        "wrapper_contents": (
            "@echo off\r\n"
            f'cd /d "{REPO_ROOT}"\r\n'
            "set DSL_SHADOW_LIVE_CAPTURE=1\r\n"
            f"{command}\r\n"
        ),
        "task_command": str(wrapper),
        "create_argv": [
            "schtasks", "/Create", "/TN", task_name, "/TR", str(wrapper),
            "/SC", "MINUTE", "/MO", str(interval_minutes), "/F",
        ],
        "delete_argv": ["schtasks", "/Delete", "/TN", task_name, "/F"],
        "query_argv": ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST"],
        "stop_argv": ["schtasks", "/End", "/TN", task_name],
        "uninstall_steps": [
            f"schtasks /Delete /TN {task_name} /F",
            f"删除包装脚本 {wrapper}",
            "在 ops.sqlite3 的 scheduler_state 里记录 installed=false",
        ],
        "authorization_required": True,
        "network_flag": "DSL_SHADOW_LIVE_CAPTURE=1（仅在该包装脚本内生效）",
        "note": ("任务只运行影子运营周期；不会调用 scraper.refresh() 或任何生产结算入口。"
                 "停用生产任务与影子任务互不影响。"),
    }


def _run(argv: list[str]) -> dict:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                                   check=False)
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"SUBPROCESS_ERROR:{type(exc).__name__}", "argv": argv}
    return {"ok": completed.returncode == 0, "returncode": completed.returncode,
            "stdout": (completed.stdout or "").strip(),
            "stderr": (completed.stderr or "").strip(), "argv": argv}


def query(*, task_name: str = TASK_NAME) -> dict:
    if shutil.which("schtasks") is None:
        return {"status": STATUS_UNKNOWN, "reason": "SCHTASKS_NOT_AVAILABLE"}
    result = _run(["schtasks", "/Query", "/TN", task_name, "/FO", "LIST"])
    if result["ok"]:
        return {"status": STATUS_INSTALLED, "detail": result["stdout"]}
    return {"status": STATUS_NOT_INSTALLED, "detail": result.get("stderr") or result.get("reason")}


def install(*, plan: dict, authorize: bool) -> dict:
    """注册计划任务。``authorize`` 为 False 时只返回计划，不写文件、不执行命令。"""
    if not authorize:
        return {"status": "NOT_AUTHORIZED", "plan": plan,
                "reason": "缺少显式授权：请传入 --authorize-scheduler-install"}
    if shutil.which("schtasks") is None:
        return {"status": "BLOCKED", "reason": "SCHTASKS_NOT_AVAILABLE", "plan": plan}
    wrapper = Path(plan["wrapper_path"])
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(plan["wrapper_contents"], encoding="utf-8")
    created = _run(plan["create_argv"])
    verification = query(task_name=plan["task_name"])
    return {
        "status": "INSTALLED" if created["ok"] else "FAILED",
        "create": created,
        "verification": verification,
        "wrapper_path": str(wrapper),
        "plan": plan,
    }


def uninstall(*, plan: dict, authorize: bool) -> dict:
    if not authorize:
        return {"status": "NOT_AUTHORIZED", "plan": plan,
                "reason": "缺少显式授权：请传入 --authorize-scheduler-install"}
    if shutil.which("schtasks") is None:
        return {"status": "BLOCKED", "reason": "SCHTASKS_NOT_AVAILABLE", "plan": plan}
    deleted = _run(plan["delete_argv"])
    wrapper = Path(plan["wrapper_path"])
    removed = False
    if wrapper.exists():
        wrapper.unlink()
        removed = True
    return {"status": "UNINSTALLED" if deleted["ok"] else "FAILED",
            "delete": deleted, "wrapper_removed": removed,
            "verification": query(task_name=plan["task_name"])}


def systemd_units(*, plan: dict | None = None) -> dict:
    """Linux 部署适配（仅生成文本，不安装）。"""
    plan = plan or build_plan()
    service = (
        "[Unit]\n"
        "Description=Daily-Sports-Lottery shadow operations cycle\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={plan['working_directory']}\n"
        f"Environment=DSL_SHADOW_LIVE_CAPTURE=1\n"
        f"ExecStart={plan['python_executable']} -m research.cli shadow-run-once "
        "--live --authorize-live-capture\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Run shadow operations every 15 minutes\n\n"
        "[Timer]\n"
        f"OnCalendar=*:0/{plan['interval_minutes']}\n"
        "Persistent=false\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return {
        "service": service,
        "timer": timer,
        "install_steps": [
            "写入 /etc/systemd/system/dsl-shadow-ops.service 与 .timer",
            "systemctl daemon-reload",
            "systemctl enable --now dsl-shadow-ops.timer",
        ],
        "note": "本项目实际部署环境为 Windows；systemd 适配仅作可选参考，未在本机验证。",
    }
