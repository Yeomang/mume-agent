# hts_agent.py — HTS 자동화 전용 API 서버 (v2026.04.01)
# 웹콘솔(mume-console)에서 프록시로 호출하는 경량 에이전트.
# 실행: uvicorn hts_agent:app --host 0.0.0.0 --port 9000

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Dict, List, Optional
import ssl
from urllib.request import Request as UrlRequest, urlopen

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware

import logging

import cert_guard
from config import Config
from job_control import read_job_pids, unregister_job_pid
from secrets_manager import (
    delete_account_password,
    delete_cert_password,
    get_account_password,
    get_cert_password,
    set_account_password,
    set_cert_password,
)
from utils import block_input

# ─────────────────────────────────────
# 기본 설정
# ─────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "log.log"
AGENT_LOG_FILE = BASE_DIR / "log_agent.log"
AGENT_KEY = Config.HTS_AGENT_KEY

# 에이전트 서버 전용 파일 로깅 (uvicorn 프로세스 시작/종료/에러 추적용)
_agent_logger = logging.getLogger("hts_agent")
_agent_logger.setLevel(logging.INFO)
_agent_logger.propagate = False
_agent_file_handler = logging.FileHandler(AGENT_LOG_FILE, encoding="utf-8")
_agent_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
_agent_logger.addHandler(_agent_file_handler)

if platform.system() == "Windows":
    import win32gui
else:
    win32gui = None

HTS_WINDOW_TITLE = Config.HTS_WINDOW_NAME
HTS_PROCESS_NAMES: List[str] = ["imeritz.exe", "imeritzmain.exe"]

JOB_CONFIG: Dict[str, Dict[str, Path]] = {
    "morning": {"script": BASE_DIR / "main_morning.py"},
    "evening": {"script": BASE_DIR / "main_evening.py"},
    "aftermarket": {"script": BASE_DIR / "main_aftermarket.py"},
    "cancel_orders": {"script": BASE_DIR / "main_cancel_orders.py"},
    "refresh_balance": {"script": BASE_DIR / "main_refresh_balance.py"},
    "refresh_daily_return": {"script": BASE_DIR / "main_refresh_daily_return.py"},
}

JOB_LABEL: Dict[str, str] = {
    "morning": "Morning",
    "evening": "Evening",
    "aftermarket": "Aftermarket",
    "cancel_orders": "Cancel Orders",
    "refresh_balance": "Refresh Balance",
    "refresh_daily_return": "Refresh Daily Return",
}

CURRENT_PROC: Dict[str, Optional[subprocess.Popen]] = {
    job: None for job in JOB_CONFIG
}
LAST_STATUS: Dict[str, Dict[str, Optional[str]]] = {
    job: {"status": "never_run", "finished_at": None, "returncode": None}
    for job in JOB_CONFIG
}
PROC_LOCK = threading.Lock()
_alerted_jobs: set = set()  # (job, date_str) 이미 알림 보낸 것

# 실행 중인 작업 때문에 즉시 적용하지 못한 배포 요청. 작업이 끝나는 대로
# _pending_deploy_monitor_loop가 자동으로 적용한다 (최신 요청 1건만 유지).
PENDING_DEPLOY: Optional[Dict[str, str]] = None
PENDING_DEPLOY_LOCK = threading.Lock()

# ─────────────────────────────────────
# FastAPI 앱
# ─────────────────────────────────────
app = FastAPI(title="HTS Agent")
app.add_middleware(GZipMiddleware, minimum_size=500)

# VR 예약주문 에이전트 원격 설치 (/vr/install, /vr/install-status) — VR 웹 콘솔이 요청, 기존 mume 동작과 무관
try:
    from vr_installer import router as _vr_installer_router
    app.include_router(_vr_installer_router)
except Exception as _e:  # 설치 모듈 문제로 mume 에이전트가 멈추지 않게
    logging.getLogger("hts_agent").warning(f"vr_installer 로드 실패: {_e}")


@app.on_event("startup")
def on_startup():
    _agent_logger.info("═══ HTS Agent 서버 시작 (port 9000) ═══")
    threading.Thread(target=_job_log_monitor_loop, daemon=True, name="job-log-monitor").start()
    threading.Thread(target=_pending_deploy_monitor_loop, daemon=True, name="pending-deploy-monitor").start()
    threading.Thread(target=_listen_watchdog_loop, daemon=True, name="listen-watchdog").start()
    try:  # VR 감시 — 서버에 VR 에이전트가 설치돼 있으면 꺼짐/멈춤 시 VR만 다시 켬 (mume 동작과 무관)
        from vr_installer import start_vr_watchdog
        start_vr_watchdog()
    except Exception as _e:
        _agent_logger.warning(f"VR 감시 시작 실패: {_e}")


@app.on_event("shutdown")
def on_shutdown():
    _agent_logger.info("═══ HTS Agent 서버 종료 ═══")


@app.middleware("http")
async def verify_agent_key(request: Request, call_next):
    # /health는 인증 없이 접근 허용 (연결 테스트, 모니터링용)
    if request.url.path != "/health":
        if not AGENT_KEY:
            # [보안] AGENT_KEY 미설정 시 위험 엔드포인트 차단
            # 키가 설정되지 않은 상태에서 /run, /deploy 등이 무인증으로 열리는 것을 방지
            return JSONResponse(status_code=401, content={"detail": "HTS_AGENT_KEY가 설정되지 않았습니다."})
        import hmac
        incoming = request.headers.get("X-Agent-Key") or ""
        # [보안] hmac.compare_digest: 타이밍 공격 방지
        # 일반 != 비교는 문자별 비교 시간 차이로 키 추론이 가능하므로
        # 항상 일정한 시간이 소요되는 상수 시간 비교 함수를 사용
        if not hmac.compare_digest(incoming, AGENT_KEY):
            return JSONResponse(status_code=401, content={"detail": "Invalid agent key"})
    response = await call_next(request)
    # 폴링성 GET 요청은 로깅 제외 (health, monitor, status, logs, processes 등)
    _skip_log = {"/health", "/monitor", "/status", "/logs", "/processes", "/password-status", "/deploy-status", "/cert-status",
                 "/api-key/status", "/api-key/public-key"}
    if request.url.path not in _skip_log:
        _agent_logger.info(f"{request.method} {request.url.path} → {response.status_code}")
    return response


# ─────────────────────────────────────
# 로그 유틸
# ─────────────────────────────────────
LOG_LOCK = threading.Lock()


def write_log(event: str, job: str, detail: str = "") -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{job}] [{event}] {detail}\n"
    with LOG_LOCK:
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass


# ─────────────────────────────────────
# 내부 헬퍼
# ─────────────────────────────────────
def _ensure_valid_job(job: str) -> None:
    if job not in JOB_CONFIG:
        raise HTTPException(status_code=400, detail=f"알 수 없는 작업 유형입니다: {JOB_LABEL.get(job, job)}")


def _update_status_from_proc(job: str) -> None:
    proc = CURRENT_PROC.get(job)
    if proc is None:
        return
    rc = proc.poll()
    if rc is None:
        LAST_STATUS[job]["status"] = "running"
        LAST_STATUS[job]["returncode"] = None
    else:
        LAST_STATUS[job]["status"] = "success" if rc == 0 else "error"
        LAST_STATUS[job]["returncode"] = str(rc)
        LAST_STATUS[job]["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
        write_log("FINISHED", job, f"status={LAST_STATUS[job]['status']}, returncode={rc}")
        CURRENT_PROC[job] = None


def _tasklist_filter(image_name: str) -> List[Dict[str, str]]:
    result = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, encoding="cp949", errors="ignore",
    )
    lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
    processes: List[Dict[str, str]] = []
    for line in lines:
        if line.startswith("INFO:"):
            return []
        try:
            cols = next(csv.reader([line]))
        except Exception:
            cols = line.strip('"').split('","')
        if len(cols) >= 2:
            processes.append({"ImageName": cols[0].strip('"'), "PID": cols[1].strip('"')})
    return processes


def _is_imeritz_window_exists() -> bool:
    if win32gui is None:
        return False
    hwnd = win32gui.FindWindow(None, HTS_WINDOW_TITLE)
    return bool(hwnd and win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))


def _is_pid_alive(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="cp949", errors="ignore",
        )
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        if any(l.startswith("INFO:") for l in lines):
            return False
        for line in lines:
            try:
                cols = next(csv.reader([line]))
            except Exception:
                cols = line.strip('"').split('","')
            if len(cols) >= 2:
                try:
                    if int(cols[1].strip('"')) == pid:
                        return True
                except (ValueError, IndexError):
                    continue
        return False
    except Exception:
        return False


def _get_process_status() -> Dict:
    imeritz_procs = _tasklist_filter("imeritz.exe")
    imeritzmain_procs = _tasklist_filter("imeritzmain.exe")
    py_procs = _tasklist_filter("python.exe")

    actual_python_pids = set()
    for p in py_procs:
        try:
            actual_python_pids.add(int(p["PID"]))
        except (ValueError, TypeError):
            continue

    jobs_status = {}
    for job in JOB_CONFIG:
        pids = read_job_pids(job)
        alive_pids = [pid for pid in pids if _is_pid_alive(pid) and pid in actual_python_pids]
        for dead_pid in [pid for pid in pids if pid not in alive_pids]:
            unregister_job_pid(job, dead_pid)
        jobs_status[job] = {"running": len(alive_pids) > 0, "pids": alive_pids}

    return {
        "imeritz": {
            "window_exists": _is_imeritz_window_exists(),
            "imeritz_count": len(imeritz_procs),
            "imeritz_pids": [p["PID"] for p in imeritz_procs],
            "imeritzmain_count": len(imeritzmain_procs),
            "imeritzmain_pids": [p["PID"] for p in imeritzmain_procs],
        },
        "python": {
            "process_count": len(py_procs),
            "pids": [p["PID"] for p in py_procs],
        },
        "jobs": jobs_status,
    }


# ─────────────────────────────────────
# API 엔드포인트
# ─────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/run")
def run_job(
    job: str,
    user_accounts: str | None = None,
    test_mode: bool = False,
    date_from: str | None = None,
    date_to: str | None = None,
):
    _ensure_valid_job(job)
    write_log("START_REQUEST", job,
              f"user_accounts={user_accounts or '-'}, test_mode={test_mode}, "
              f"date_from={date_from or '-'}, date_to={date_to or '-'}")

    # 비밀번호 검증
    if user_accounts:
        try:
            parsed_users = json.loads(user_accounts)
            missing_passwords = []
            for user_name in parsed_users:
                cert_pw = get_cert_password(user_name)
                account_pw = get_account_password(user_name)
                missing = []
                if not cert_pw:
                    missing.append("공동인증서 비밀번호")
                if not account_pw:
                    missing.append("계좌 비밀번호")
                if missing:
                    missing_passwords.append(f"'{user_name}': {', '.join(missing)}")
            if missing_passwords:
                error_msg = ("비밀번호가 설정되지 않아 실행할 수 없습니다.\n\n"
                             + "\n".join(missing_passwords)
                             + "\n\n[비밀번호 관리]에서 비밀번호를 먼저 설정해주세요.")
                write_log("START_REJECTED", job, f"password not set: {missing_passwords}")
                raise HTTPException(status_code=400, detail=error_msg)
        except json.JSONDecodeError:
            pass

    with PROC_LOCK:
        # 모든 작업의 실행 상태 갱신
        for j in JOB_CONFIG:
            _update_status_from_proc(j)

        # 다른 작업이 실행 중인지 확인 (HTS GUI를 공유하므로 동시 실행 불가)
        running = [j for j in JOB_CONFIG if CURRENT_PROC[j] is not None]
        if running:
            running_labels = ", ".join(JOB_LABEL.get(j, j) for j in running)
            write_log("START_REJECTED", job, f"other job running: {running}")
            raise HTTPException(status_code=409, detail=f"현재 {running_labels} 작업이 실행 중입니다. 완료 후 다시 시도하거나, 먼저 중지해주세요.")

        script_path = JOB_CONFIG[job]["script"]
        if not script_path.exists():
            write_log("ERROR", job, f"script not found: {script_path}")
            raise HTTPException(status_code=500, detail=f"스크립트를 찾을 수 없습니다: {script_path}")

        env = os.environ.copy()
        env["JOB_NAME"] = job
        if user_accounts:
            env["JOB_USER_ACCOUNTS"] = user_accounts
        env["JOB_TEST_MODE"] = "1" if test_mode else "0"
        if date_from:
            env["JOB_DATE_FROM"] = date_from
        if date_to:
            env["JOB_DATE_TO"] = date_to

        CURRENT_PROC[job] = subprocess.Popen(
            [sys.executable, str(script_path)],
            cwd=str(BASE_DIR),
            env=env,
            # 에이전트와 콘솔을 분리하되(작업 오류가 에이전트에 영향 X) 창은 띄우지 않음 — 진행은 콘솔 로그에서 확인
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        LAST_STATUS[job] = {"status": "running", "finished_at": None, "returncode": None}
        pid = CURRENT_PROC[job].pid if CURRENT_PROC[job] else "-"
        write_log("STARTED", job, f"pid={pid}")

    return {"message": f"{JOB_LABEL.get(job, job)} 작업을 시작했습니다."}


@app.post("/stop")
def stop_job(job: str):
    _ensure_valid_job(job)
    write_log("STOP_REQUEST", job, "requested via API")

    with PROC_LOCK:
        # 1) API가 띄운 프로세스 종료
        proc = CURRENT_PROC[job]
        if proc is not None:
            try:
                write_log("STOP_TRY", job, f"pid={proc.pid}")
                proc.terminate()
            except Exception as e:
                write_log("ERROR", job, f"terminate failed: {e}")
            CURRENT_PROC[job] = None

        # 2) job_control PID 종료
        try:
            pids = read_job_pids(job)
        except Exception:
            pids = []
        for pid in pids:
            kill_success = False
            try:
                r = subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    capture_output=True, text=True, check=False,
                )
                if r.returncode == 0:
                    write_log("TASKKILL_JOBPID", job, f"pid={pid} killed")
                    kill_success = True
                else:
                    output_lower = (r.stdout + r.stderr).lower()
                    if "not found" in output_lower or "찾을 수 없습니다" in output_lower:
                        kill_success = True
                    elif not _is_pid_alive(pid):
                        kill_success = True
            except Exception:
                if not _is_pid_alive(pid):
                    kill_success = True
            if kill_success:
                try:
                    unregister_job_pid(job, pid)
                except Exception:
                    pass

        # 3) HTS 프로세스 종료 — taskkill → SYSTEM 폴백
        for name in HTS_PROCESS_NAMES:
            # 프로세스 존재 여부 먼저 확인
            check = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}"],
                capture_output=True, text=True, check=False, timeout=5,
            )
            if name.lower() not in check.stdout.lower():
                continue

            # 일반 taskkill 시도
            r = subprocess.run(
                ["taskkill", "/F", "/IM", name],
                capture_output=True, text=True, check=False,
            )
            if r.returncode == 0:
                write_log("TASKKILL", job, f"{name} killed")
                continue

            # 권한 부족 시 SYSTEM 권한으로 재시도
            output = (r.stdout + r.stderr).strip()
            write_log("TASKKILL_RETRY", job, f"{name} 일반 종료 실패, SYSTEM 권한 시도: {output}")
            try:
                import time
                task_cmd = f'taskkill /F /IM {name}'
                subprocess.run(
                    ["schtasks", "/create", "/tn", "_KillHTS", "/tr", task_cmd,
                     "/sc", "once", "/st", "00:00", "/ru", "SYSTEM", "/f"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                subprocess.run(
                    ["schtasks", "/run", "/tn", "_KillHTS"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                time.sleep(2)
                subprocess.run(
                    ["schtasks", "/delete", "/tn", "_KillHTS", "/f"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                write_log("TASKKILL_SYSTEM", job, f"{name} killed via SYSTEM")
            except Exception as e:
                write_log("TASKKILL_SYSTEM_FAIL", job, f"{name}: {e}")
            # PowerShell 최종 시도
            try:
                subprocess.run(
                    ["powershell", "-Command",
                     f"Get-Process -Name '{name.replace('.exe','')}' -ErrorAction SilentlyContinue | Stop-Process -Force"],
                    capture_output=True, text=True, check=False, timeout=10,
                )
            except Exception:
                pass

        # 4) 입력 잠금 해제
        try:
            block_input(False)
        except Exception as e:
            write_log("ERROR", job, f"block_input(False) failed: {e}")

        LAST_STATUS[job]["status"] = "stopped"
        LAST_STATUS[job]["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
        LAST_STATUS[job]["returncode"] = None
        write_log("STOPPED", job, "HTS closed, input unlocked")

    return {"message": f"{JOB_LABEL.get(job, job)} 작업을 중지했습니다."}


@app.post("/stop-all")
def stop_all_jobs():
    """모든 작업을 중지하고 HTS를 한 번만 종료."""
    write_log("STOP_ALL_REQUEST", "all", "requested via API")

    with PROC_LOCK:
        # 1) 모든 job의 프로세스 종료
        for job in JOB_CONFIG:
            proc = CURRENT_PROC[job]
            if proc is not None:
                try:
                    proc.terminate()
                    write_log("STOP_TRY", job, f"pid={proc.pid}")
                except Exception:
                    pass
                CURRENT_PROC[job] = None

            # job_control PID 종료
            try:
                pids = read_job_pids(job)
            except Exception:
                pids = []
            for pid in pids:
                try:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True, text=True, check=False)
                    unregister_job_pid(job, pid)
                except Exception:
                    pass

            LAST_STATUS[job]["status"] = "stopped"
            LAST_STATUS[job]["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
            LAST_STATUS[job]["returncode"] = None

        # 2) HTS 종료 — 윈도우 핸들 → PID → WMIC 종료 (원래 방식, 대기 없음)
        hts_kill_failed = False
        try:
            import win32gui, win32process as _w32proc
            killed_pids = set()
            def _find_and_kill_hts(hwnd, _):
                try:
                    title = win32gui.GetWindowText(hwnd)
                    if "iMeritz" in title or "imeritz" in title.lower():
                        _, pid = _w32proc.GetWindowThreadProcessId(hwnd)
                        if pid and pid not in killed_pids:
                            killed_pids.add(pid)
                            write_log("WMIC_KILL", "all", f"PID {pid} 종료 시도 (WMIC): {title}")
                            os.system(f'wmic process where ProcessId={pid} delete')
                except Exception:
                    pass
            win32gui.EnumWindows(_find_and_kill_hts, None)
            if killed_pids:
                import time
                time.sleep(2)
        except Exception as e:
            write_log("WMIC_KILL_FAIL", "all", f"윈도우 기반 종료 실패: {e}")

        # 남아있는 프로세스 강제 종료
        for name in HTS_PROCESS_NAMES:
            check = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}"],
                capture_output=True, text=True, check=False, timeout=5,
            )
            if name.lower() not in check.stdout.lower():
                continue

            r = subprocess.run(
                ["taskkill", "/F", "/IM", name],
                capture_output=True, text=True, check=False,
            )
            if r.returncode == 0:
                write_log("TASKKILL", "all", f"{name} killed")
                continue

            # SYSTEM 폴백
            try:
                import time
                task_cmd = f'taskkill /F /IM {name}'
                subprocess.run(["schtasks", "/create", "/tn", "_KillHTS", "/tr", task_cmd,
                               "/sc", "once", "/st", "00:00", "/ru", "SYSTEM", "/f"],
                               capture_output=True, text=True, check=False, timeout=5)
                subprocess.run(["schtasks", "/run", "/tn", "_KillHTS"],
                               capture_output=True, text=True, check=False, timeout=5)
                time.sleep(2)
                subprocess.run(["schtasks", "/delete", "/tn", "_KillHTS", "/f"],
                               capture_output=True, text=True, check=False, timeout=5)
                # 종료 확인
                recheck = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {name}"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                if name.lower() not in recheck.stdout.lower():
                    write_log("TASKKILL_SYSTEM", "all", f"{name} killed via SYSTEM")
                    continue
                # SYSTEM schtasks도 실패 → PowerShell 시도
                write_log("TASKKILL_PS", "all", f"{name} PowerShell로 종료 시도")
                ps = subprocess.run(
                    ["powershell", "-Command",
                     f"Get-Process -Name '{name.replace('.exe','')}' -ErrorAction SilentlyContinue | Stop-Process -Force"],
                    capture_output=True, text=True, check=False, timeout=10,
                )
                time.sleep(1)
                recheck2 = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {name}"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                if name.lower() not in recheck2.stdout.lower():
                    write_log("TASKKILL_PS", "all", f"{name} killed via PowerShell")
                else:
                    hts_kill_failed = True
                    write_log("TASKKILL_ALL_FAIL", "all", f"{name} 모든 방법 실패")
            except Exception as e:
                hts_kill_failed = True
                write_log("TASKKILL_SYSTEM_FAIL", "all", f"{name}: {e}")

        # 3) 입력 잠금 해제
        try:
            block_input(False)
        except Exception:
            pass

        write_log("STOP_ALL_DONE", "all", "모든 작업 중지 완료")

    if hts_kill_failed:
        return {"message": "작업은 중지했으나 HTS 종료에 실패했습니다. hts_agent.bat를 관리자 권한으로 실행하면 해결됩니다."}
    return {"message": "모든 작업을 중지하고 HTS를 종료했습니다."}


@app.get("/status")
def get_status(job: str):
    _ensure_valid_job(job)
    _update_status_from_proc(job)
    return LAST_STATUS[job]


@app.get("/logs")
def get_logs(max_lines: int = 300):
    if not LOG_FILE.exists():
        return {"text": "(로그 파일 없음)"}
    try:
        max_bytes = max(200_000, max_lines * 200)
        with LOG_FILE.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
        try:
            text = data.decode("utf-8", errors="ignore")
        except UnicodeDecodeError:
            text = data.decode("cp949", errors="ignore")
        lines = text.splitlines()
        tail = "\n".join(lines[-max_lines:])
        return {"text": tail or "(로그 없음)"}
    except Exception as e:
        return {"text": f"(로그 읽기 오류: {e})"}


@app.get("/processes")
def processes():
    return _get_process_status()


@app.get("/monitor")
def monitor(job: str, max_lines: int = 300):
    """status + logs + processes를 한 번에 반환 (폴링 최적화)."""
    _ensure_valid_job(job)
    _update_status_from_proc(job)

    # logs
    log_text = "(로그 파일 없음)"
    if LOG_FILE.exists():
        try:
            max_bytes = max(200_000, max_lines * 200)
            with LOG_FILE.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - max_bytes))
                data = f.read()
            try:
                text = data.decode("utf-8", errors="ignore")
            except UnicodeDecodeError:
                text = data.decode("cp949", errors="ignore")
            lines = text.splitlines()
            log_text = "\n".join(lines[-max_lines:]) or "(로그 없음)"
        except Exception as e:
            log_text = f"(로그 읽기 오류: {e})"

    return {
        "status": LAST_STATUS[job],
        "logs": {"text": log_text},
        "processes": _get_process_status(),
    }


# ─────────────────────────────────────
# 비밀번호 관리
# ─────────────────────────────────────

@app.get("/password-status")
def get_password_status(users: str | None = None):
    if not users:
        return {"users": [], "error": "users 파라미터가 필요합니다."}
    user_list = [u.strip() for u in users.split(",") if u.strip()]
    result = []
    for user_name in user_list:
        cert_pw = get_cert_password(user_name)
        account_pw = get_account_password(user_name)
        result.append({
            "name": user_name,
            "cert_set": cert_pw is not None and cert_pw != "",
            "account_set": account_pw is not None and account_pw != "",
            # 저장된 공동인증서 비밀번호가 증권사에서 거부된 적 있음 → 다시 저장하거나 /cert-unlock 전까지 로그인 안 함
            "cert_rejected": cert_guard.is_rejected(user_name, cert_pw),
        })
    return {"users": result}


@app.post("/cert-unlock")
def cert_unlock(payload: dict = Body(...)):
    """공동인증서 비밀번호 거부 기록 해제 — 같은 비밀번호가 실제로 맞을 때 (다른 비밀번호를 저장하면 자동으로 풀림)."""
    user = (payload.get("user") or "").strip()
    if not user:
        raise HTTPException(status_code=400, detail="user는 필수입니다.")
    cert_guard.clear_rejected(user)
    write_log("CERT_UNLOCK", "config", f"user={user}")
    return {"message": f"{user}님의 공동인증서 로그인을 다시 시도할 수 있게 풀었습니다."}


@app.get("/cert-status")
def cert_status():
    """HTS 로그인 때 '인증서 만료공지'로 확인한 사용자별 만료 예정 정보 (콘솔 팝업·배너용)."""
    return {"certs": cert_guard.status_for_display()}


@app.post("/update-passwords")
def update_passwords(payload: dict = Body(...)):
    user = (payload.get("user") or "").strip()
    cert_pw = payload.get("cert_password")
    account_pw = payload.get("account_password")

    if not user:
        raise HTTPException(status_code=400, detail="user는 필수입니다.")

    changes = []
    if isinstance(cert_pw, str) and cert_pw != "":
        set_cert_password(user, cert_pw)
        changes.append("cert")
    if isinstance(account_pw, str) and account_pw != "":
        set_account_password(user, account_pw)
        changes.append("account")

    if not changes:
        raise HTTPException(status_code=400, detail="변경할 비밀번호가 없습니다.")

    write_log("UPDATE_PASSWORD", "config", f"user={user}, changed={','.join(changes)}")
    return {"message": "비밀번호가 저장되었습니다.", "changed": changes}


@app.post("/delete-passwords")
def delete_passwords(payload: dict = Body(...)):
    user = (payload.get("user") or "").strip()
    delete_type = (payload.get("type") or "").strip()

    if not user:
        raise HTTPException(status_code=400, detail="user는 필수입니다.")
    if delete_type not in ("cert", "account", "all"):
        raise HTTPException(status_code=400, detail="type은 'cert', 'account', 'all' 중 하나여야 합니다.")

    deleted = []
    if delete_type in ("cert", "all"):
        if delete_cert_password(user):
            deleted.append("cert")
    if delete_type in ("account", "all"):
        if delete_account_password(user):
            deleted.append("account")

    write_log("DELETE_PASSWORD", "config", f"user={user}, deleted={','.join(deleted) or 'none'}")
    return {"message": "비밀번호가 삭제되었습니다.", "deleted": deleted}


# ─────────────────────────────────────
# Open API 앱키 (콘솔 웹 등록)
# 브라우저가 이 서버의 공개키로 암호화하고 콘솔은 암호문만 전달한다 — 앱키는 이 서버의 자격 증명 관리자에만 남는다.
# ─────────────────────────────────────

def _api_key_target(payload: dict) -> tuple[str, int, str]:
    user = (payload.get("user") or "").strip()
    try:
        account = int(payload.get("account"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="account(계좌순번)가 필요합니다.")
    ciphertext = payload.get("ciphertext") or ""
    if not user:
        raise HTTPException(status_code=400, detail="user는 필수입니다.")
    return user, account, ciphertext


def _api_key_check(user: str, account: int, ciphertext: str) -> tuple[str, str, dict]:
    """암호문을 풀고 조회로 확인 → (앱키, 시크릿, 확인 결과). 실패하면 400."""
    import api_key_crypto
    from meritz_api import MeritzApiError, MeritzClient
    try:
        app_key, app_secret = api_key_crypto.decrypt_credentials(ciphertext, user, account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    client = MeritzClient(app_key, app_secret, read_only=True)
    try:
        holdings = client.holdings()
        usd = next((c["est_deposit"] for c in client.currencies() if c["currency"] == "USD"), None)
    except MeritzApiError as e:
        raise HTTPException(status_code=400, detail=f"메리츠 조회 실패 — 앱키·시크릿을 확인해 주세요: {e.rsp_msg or e}")
    found = [{"symbol": h["symbol"], "qty": int(h["qty"])} for h in holdings if h["qty"] > 0]
    # 콘솔에 기록된 이 계좌 잔고와 같은지 — 다른 계좌의 앱키를 잘못 넣는 것을 막기 위한 참고
    recorded = None
    try:
        from supabase_client import get_supabase_client
        from automation_target_store import get_auth_user_id_for
        sb, uid = get_supabase_client(), get_auth_user_id_for(user)
        if sb and uid:
            rows = (sb.table("account_stock_balance").select("stock_code, holding_qty")
                    .eq("auth_user_id", uid).eq("user_name", user).eq("account_index", account).execute().data or [])
            recorded = sorted((r["stock_code"], int(r.get("holding_qty") or 0)) for r in rows if int(r.get("holding_qty") or 0) > 0)
    except Exception:
        recorded = None
    match = None if recorded is None else recorded == sorted((h["symbol"], h["qty"]) for h in found)
    return app_key, app_secret, {"holdings": found, "usd_deposit": usd, "matches_recorded": match,
                                 "recorded": [{"symbol": s_, "qty": q} for s_, q in (recorded or [])]}


@app.get("/api-key/public-key")
def api_key_public_key():
    try:
        import api_key_crypto
        return api_key_crypto.public_key_info()
    except ImportError:
        raise HTTPException(status_code=503, detail="이 서버에 암호화 패키지(cryptography)가 없습니다 — 에이전트를 업데이트해 주세요.")


@app.get("/api-key/status")
def api_key_status(accounts: str = ""):
    """accounts: '사용자:계좌순번,…' → 계좌별 앱키 등록 여부 (값은 돌려주지 않음)."""
    from secrets_manager import get_api_credentials
    out = []
    for item in [a for a in accounts.split(",") if a.strip()]:
        user, _, acc = item.strip().rpartition(":")
        try:
            out.append({"user": user, "account": int(acc), "registered": get_api_credentials(user, int(acc)) is not None})
        except ValueError:
            continue
    return {"accounts": out}


@app.post("/api-key/verify")
def api_key_verify(payload: dict = Body(...)):
    """앱키를 풀어 조회만 해 보고 결과를 돌려준다 (저장 안 함) — 사람이 계좌가 맞는지 보고 저장하게."""
    user, account, ciphertext = _api_key_target(payload)
    _, _, info = _api_key_check(user, account, ciphertext)
    write_log("API_KEY_VERIFY", "config", f"user={user}, account={account}")
    return info


@app.post("/api-key/save")
def api_key_save(payload: dict = Body(...)):
    """확인한 같은 암호문을 다시 받아 한 번 더 확인한 뒤 저장한다."""
    from secrets_manager import set_api_credentials
    user, account, ciphertext = _api_key_target(payload)
    app_key, app_secret, info = _api_key_check(user, account, ciphertext)
    set_api_credentials(user, account, app_key, app_secret)
    write_log("API_KEY_SAVE", "config", f"user={user}, account={account}")
    return {"message": f"{user} {account}번 계좌 앱키를 저장했습니다. 다음 작업부터 Open API로 처리합니다.", **info}


@app.post("/api-key/delete")
def api_key_delete(payload: dict = Body(...)):
    from secrets_manager import delete_api_credentials
    user, account, _ = _api_key_target(payload)
    ok = delete_api_credentials(user, account)
    write_log("API_KEY_DELETE", "config", f"user={user}, account={account}, deleted={ok}")
    return {"message": "앱키를 삭제했습니다. 다음 작업부터 HTS로 처리합니다." if ok else "저장된 앱키가 없습니다.", "deleted": ok}


# ─────────────────────────────────────
# 배포 (Deploy)
# ─────────────────────────────────────
DEPLOY_INFO_FILE = BASE_DIR / "deploy_info.json"

# 배포 시 덮어쓸 파일 확장자
DEPLOY_EXTENSIONS = {".py", ".bat"}

# 절대 덮어쓰지 않을 파일/디렉터리
DEPLOY_EXCLUDE = {
    ".env", "automation_targets.json", "deploy_info.json",
    "data", "pids", "log.log", ".venv", "__pycache__",
    ".git", ".github", ".claude",
}


def _file_hash(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()
    except FileNotFoundError:
        return None


def _check_running_jobs() -> list[str]:
    running = []
    with PROC_LOCK:
        for job in JOB_CONFIG:
            _update_status_from_proc(job)
            if CURRENT_PROC[job] is not None:
                running.append(job)
    return running


def _apply_pending_deploy_if_idle() -> None:
    """대기 중인 배포 요청이 있고 지금 실행 중인 작업이 없으면 자동으로 적용한다."""
    global PENDING_DEPLOY
    with PENDING_DEPLOY_LOCK:
        pending = PENDING_DEPLOY
        if not pending:
            return
        if _check_running_jobs():
            return  # 아직 실행 중 — 다음 주기에 다시 시도
        PENDING_DEPLOY = None

    write_log("DEPLOY_START", "deploy", f"(대기 후 자동 적용) sha={pending['sha']}, url={pending['release_url']}")
    try:
        result = _execute_deploy(pending["release_url"], pending["github_token"])
        write_log("DEPLOY_SUCCESS", "deploy", json.dumps(result, ensure_ascii=False))
    except Exception as e:
        write_log("DEPLOY_ERROR", "deploy", str(e))


def _pending_deploy_monitor_loop() -> None:
    """대기 중인 배포 요청을 30초마다 확인해, 작업이 모두 끝나면 자동으로 적용한다."""
    import time
    while True:
        try:
            _apply_pending_deploy_if_idle()
        except Exception as e:
            _agent_logger.error(f"대기 배포 모니터 오류: {e}")
        time.sleep(30)


def _listen_watchdog_loop() -> None:
    """포트 9000이 접속을 받는지 30초마다 확인해, 3번 연속 안 되면 프로세스를 끝낸다 (hts_agent.bat가 다시 켬).

    Windows asyncio(Proactor)는 접속 수락 중 네트워크 오류(WinError 64 등)가 한 번 나면 리슨 소켓을 닫아 버린다.
    프로세스는 살아 있어 bat가 재시작하지 않고, 콘솔에는 계속 오프라인으로 보인다.
    """
    import socket
    import time
    time.sleep(60)  # 서버가 리슨을 시작할 때까지 대기
    fails = 0
    while True:
        try:
            with socket.create_connection(("127.0.0.1", 9000), timeout=5):
                pass
            fails = 0
        except OSError as e:
            fails += 1
            _agent_logger.warning(f"포트 9000 접속 확인 실패 {fails}/3: {e}")
            if fails >= 3:
                _agent_logger.error("포트 9000이 접속을 받지 않음 → 에이전트 재시작 (hts_agent.bat 래퍼가 자동 재실행)")
                write_log("LISTEN_RESTART", "agent", "포트 9000 리슨 중단 감지 → 에이전트 재시작")
                os._exit(0)
        time.sleep(30)


def _download_release(release_url: str, github_token: str, dest_path: str) -> None:
    headers = {}
    if github_token:
        # Private repo: GitHub API 경유
        api_url = release_url
        if "api.github.com" not in release_url:
            # 일반 URL -> API URL 변환은 콘솔에서 처리하므로 직접 다운로드 시도
            headers["Authorization"] = f"token {github_token}"
        else:
            headers["Authorization"] = f"token {github_token}"
            headers["Accept"] = "application/octet-stream"
    req = UrlRequest(release_url, headers=headers)
    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ssl_ctx = ssl.create_default_context()
    with urlopen(req, timeout=120, context=ssl_ctx) as resp, open(dest_path, "wb") as f:
        shutil.copyfileobj(resp, f)


def _run_pip_install() -> str:
    venv_pip = BASE_DIR / ".venv" / "Scripts" / "pip.exe"
    pip_cmd = str(venv_pip) if venv_pip.exists() else sys.executable + " -m pip"
    try:
        result = subprocess.run(
            [str(venv_pip) if venv_pip.exists() else sys.executable, "-m", "pip",
             "install", "-r", str(BASE_DIR / "requirements.txt"),
             "--quiet", "--disable-pip-version-check"],
            capture_output=True, text=True, timeout=180,
            cwd=str(BASE_DIR),
        )
        if result.returncode != 0:
            return f"실패: {result.stderr[:500]}"
        return "성공"
    except Exception as e:
        return f"오류: {e}"


def _execute_deploy(release_url: str, github_token: str = "") -> dict:
    tmp_dir = tempfile.mkdtemp(prefix="mume_deploy_")
    zip_path = os.path.join(tmp_dir, "release.zip")
    extract_dir = os.path.join(tmp_dir, "extracted")

    try:
        # 1) zip 다운로드
        _download_release(release_url, github_token, zip_path)

        # 2) 압축 해제
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)

        # 3) 파일 비교 & 덮어쓰기
        updated_files = []
        requirements_changed = False
        agent_changed = False

        for root, dirs, files in os.walk(extract_dir):
            # 제외 디렉터리 스킵
            dirs[:] = [d for d in dirs if d not in DEPLOY_EXCLUDE]

            rel_root = os.path.relpath(root, extract_dir)
            for fname in files:
                rel_path = os.path.join(rel_root, fname) if rel_root != "." else fname

                # 제외 대상 체크
                top_level = rel_path.split(os.sep)[0]
                if top_level in DEPLOY_EXCLUDE:
                    continue

                # 확장자 또는 특정 파일 체크
                ext = Path(fname).suffix
                is_deployable = ext in DEPLOY_EXTENSIONS or fname == "requirements.txt"
                if not is_deployable:
                    continue

                src = os.path.join(root, fname)
                dst = BASE_DIR / rel_path

                # 내용 비교
                src_hash = _file_hash(src)
                dst_hash = _file_hash(str(dst)) if dst.exists() else None

                if src_hash != dst_hash:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    updated_files.append(rel_path)

                    if fname == "requirements.txt":
                        requirements_changed = True
                    if fname in ("hts_agent.py", "vr_installer.py", "cert_guard.py"):  # 에이전트 서버가 import하는 모듈도 재시작해야 반영
                        agent_changed = True

        # 4) requirements.txt 변경 시 pip install
        pip_result = None
        if requirements_changed:
            pip_result = _run_pip_install()

        # 5) 배포 정보 저장 — deployed_at은 실제로 파일이 바뀐 배포 시각 ('이미 최신' 확인은 checked_at만 갱신)
        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        prev = {}
        try:
            prev = json.loads(DEPLOY_INFO_FILE.read_text(encoding="utf-8")) if DEPLOY_INFO_FILE.exists() else {}
        except Exception:
            prev = {}
        if updated_files or not prev.get("deployed_at"):
            deploy_info = {"deployed_at": now_iso, "updated_files": updated_files, "release_url": release_url}
        else:
            deploy_info = {"deployed_at": prev["deployed_at"], "updated_files": prev.get("updated_files", []),
                           "release_url": release_url}
        deploy_info["checked_at"] = now_iso
        try:
            DEPLOY_INFO_FILE.write_text(
                json.dumps(deploy_info, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

        # 6) hts_agent.py 변경 시 재시작 예약
        restart_scheduled = False
        if agent_changed and platform.system() == "Windows":
            restart_scheduled = True
            threading.Thread(target=_delayed_restart, daemon=True).start()

        return {
            "updated_files": updated_files,
            "requirements_changed": requirements_changed,
            "pip_result": pip_result,
            "restart_scheduled": restart_scheduled,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _delayed_restart():
    """응답 전송 후 3초 뒤에 프로세스를 종료. hts_agent.bat 래퍼가 자동 재시작."""
    import time
    time.sleep(3)
    write_log("DEPLOY_RESTART", "deploy", "에이전트 재시작 (hts_agent.bat 래퍼가 자동 재실행)")
    os._exit(0)


_ALLOWED_RELEASE_PATH_PREFIX = "/yeomang/mume-agent/releases/download/"


def _is_allowed_release_url(release_url: str) -> bool:
    """https://github.com/Yeomang/mume-agent/releases/download/... 만 허용 (계정명은 대소문자 무관)."""
    from urllib.parse import urlparse
    try:
        parsed = urlparse(release_url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.hostname != "github.com" or port not in (None, 443):
        return False
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    path = parsed.path
    # 경로 조작(../, 인코딩된 문자, 역슬래시)으로 다른 저장소를 가리키지 못하게
    if ".." in path or "%" in path or "\\" in path or "//" in path:
        return False
    return path.lower().startswith(_ALLOWED_RELEASE_PATH_PREFIX)


@app.post("/deploy")
def deploy(payload: dict = Body(...)):
    release_url: str = payload.get("release_url", "")
    sha: str = payload.get("sha", "")
    github_token: str = payload.get("github_token", "")

    if not release_url:
        raise HTTPException(status_code=400, detail="release_url은 필수입니다.")

    # [보안] 배포 URL 화이트리스트 — mume-agent 저장소의 Release 파일만 다운로드 허용
    # 인증키 탈취 시 임의 URL에서 악성 코드를 배포하는 원격 코드 실행(RCE) 공격 방지.
    # 예전엔 "github.com/yeomang" 앞부분만 봐서 github.com/yeomangx 같은 다른 계정·저장소도 통과했다.
    if not _is_allowed_release_url(release_url):
        raise HTTPException(status_code=403, detail=f"허용되지 않은 배포 URL입니다: {release_url[:200]}")

    # 실행 중인 작업이 있으면 즉시 배포하지 않고, 작업 종료 후 자동 적용되도록 예약한다.
    # (콘솔 쪽에는 기존과 동일하게 409로 응답 — 재시도는 각 에이전트가 알아서 처리)
    running_jobs = _check_running_jobs()
    if running_jobs:
        global PENDING_DEPLOY
        with PENDING_DEPLOY_LOCK:
            PENDING_DEPLOY = {"release_url": release_url, "sha": sha, "github_token": github_token}
        write_log("DEPLOY_PENDING", "deploy", f"실행 중({', '.join(running_jobs)}) — 종료 후 자동 적용 예약. sha={sha}")
        raise HTTPException(
            status_code=409,
            detail=f"실행 중인 작업이 있어 배포할 수 없습니다: {', '.join(running_jobs)} (작업 종료 후 자동 적용 예약됨)"
        )

    write_log("DEPLOY_START", "deploy", f"sha={sha}, url={release_url}")

    try:
        result = _execute_deploy(release_url, github_token)
        write_log("DEPLOY_SUCCESS", "deploy", json.dumps(result, ensure_ascii=False))
        return {"status": "ok", **result}
    except Exception as e:
        write_log("DEPLOY_ERROR", "deploy", str(e))
        raise HTTPException(status_code=500, detail=f"배포 실패: {e}")


@app.post("/configure-autologon")
def configure_autologon(payload: dict = Body(...)):
    """
    Windows 자동 로그인 + 스케줄러 설정.
    서버 재시작 시 지정한 사용자로 자동 로그인되고 에이전트가 자동 실행된다.

    입력: {"username": str (선택, 기본값: 현재 로그온 사용자), "password": str (선택, 비밀번호 없는 계정은 빈 문자열)}
    """
    if platform.system() != "Windows":
        raise HTTPException(status_code=400, detail="Windows 전용 기능입니다.")

    import os as _os
    password = payload.get("password", "").strip()
    username = payload.get("username", "").strip() or _os.environ.get("USERNAME", "Administrator")

    agent_bat = str(BASE_DIR / "hts_agent.bat")
    errors = []

    # 1) 레지스트리 자동 로그인 설정
    winlogon = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
    reg_cmds = [
        ["reg", "add", winlogon, "/v", "AutoAdminLogon",   "/t", "REG_SZ", "/d", "1",      "/f"],
        ["reg", "add", winlogon, "/v", "DefaultUserName",  "/t", "REG_SZ", "/d", username, "/f"],
        ["reg", "add", winlogon, "/v", "DefaultPassword",  "/t", "REG_SZ", "/d", password, "/f"],
        ["reg", "add", winlogon, "/v", "DefaultDomainName","/t", "REG_SZ", "/d", ".",      "/f"],
    ]
    for cmd in reg_cmds:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            errors.append(f"레지스트리 설정 실패: {r.stderr.strip()}")

    # 2) MumeAgent_Startup 스케줄러 재등록 (onlogon + 지정 사용자)
    subprocess.run(
        ["schtasks", "/delete", "/tn", "MumeAgent_Startup", "/f"],
        capture_output=True
    )
    schtasks_cmd = [
        "schtasks", "/create",
        "/tn", "MumeAgent_Startup",
        "/tr", f'"{agent_bat}"',
        "/sc", "onlogon",
        "/ru", username,
        "/rl", "highest",
        "/it",   # 대화형 세션(실제 데스크톱)에서만 실행 — 없으면 백그라운드 서비스 세션에서 실행되어 터미널/HTS GUI가 보이지 않음
        "/f",
    ]
    if password:
        schtasks_cmd.extend(["/rp", password])
    r = subprocess.run(schtasks_cmd, capture_output=True, text=True)
    if r.returncode != 0:
        errors.append(f"스케줄러 등록 실패: {r.stderr.strip()}")

    if errors:
        raise HTTPException(status_code=500, detail="\n".join(errors))

    write_log("AUTOLOGON_SET", "configure", f"자동 로그인 + 스케줄러 설정 완료 (user={username})")
    return {"message": f"자동시작 설정 완료. 다음 재시작부터 [{username}] 계정으로 자동 로그인되고 에이전트가 켜집니다."}


@app.delete("/configure-autologon")
def reset_autologon():
    """Windows 자동 로그인 + MumeAgent_Startup 스케줄러 해제."""
    if platform.system() != "Windows":
        raise HTTPException(status_code=400, detail="Windows 전용 기능입니다.")

    errors = []
    winlogon = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"

    r = subprocess.run(
        ["reg", "add", winlogon, "/v", "AutoAdminLogon", "/t", "REG_SZ", "/d", "0", "/f"],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        errors.append(f"레지스트리 초기화 실패: {r.stderr.strip()}")

    subprocess.run(
        ["reg", "delete", winlogon, "/v", "DefaultPassword", "/f"],
        capture_output=True
    )

    r = subprocess.run(
        ["schtasks", "/delete", "/tn", "MumeAgent_Startup", "/f"],
        capture_output=True, text=True
    )
    if r.returncode != 0 and "does not exist" not in r.stderr.lower() and "존재하지" not in r.stderr:
        errors.append(f"스케줄러 삭제 실패: {r.stderr.strip()}")

    if errors:
        raise HTTPException(status_code=500, detail="\n".join(errors))

    write_log("AUTOLOGON_RESET", "configure", "자동 로그인 + 스케줄러 초기화 완료")
    return {"message": "자동시작 설정이 초기화되었습니다. 서버 재시작 시 에이전트가 자동으로 켜지지 않습니다."}


AGENT_VERSION_FILE = BASE_DIR / "agent_version.py"


def _read_agent_version() -> Optional[Dict[str, str]]:
    """설치된 코드 버전 — 배포 zip에 GitHub Actions가 넣는 agent_version.py (SHA·COMMITTED_AT·MESSAGE).
    import하지 않고 읽는다 (에이전트가 켜진 채 배포로 파일이 바뀌어도 최신 값). 없으면 None (예전 배포·개발 PC)."""
    import ast
    try:
        tree = ast.parse(AGENT_VERSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except Exception:
                pass
    if not values.get("SHA"):
        return None
    return {"sha": values["SHA"], "committed_at": values.get("COMMITTED_AT", ""), "message": values.get("MESSAGE", "")}


@app.get("/deploy-status")
def deploy_status():
    version = _read_agent_version()
    if not DEPLOY_INFO_FILE.exists():
        return {"deployed_at": None, "message": "배포 이력이 없습니다.", "version": version}
    try:
        data = json.loads(DEPLOY_INFO_FILE.read_text(encoding="utf-8"))
        data["db_mode"] = _db_mode()
        data["version"] = version
        return data
    except Exception:
        return {"deployed_at": None, "message": "배포 정보를 읽을 수 없습니다.", "db_mode": _db_mode(), "version": version}


def _db_mode() -> str:
    """DB 접속 방식 — 'token'(에이전트 DB 토큰, RLS 대응) / 'anon'(공개 키) / 'none'.
    아직 접속 전이면 한 번 접속해 본다 (콘솔이 RLS 켜기 전에 전 서버가 token인지 확인용)."""
    try:
        from supabase_client import db_mode, get_supabase_client
        get_supabase_client()
        return db_mode()
    except Exception:
        return "error"


@app.get("/cash-balance")
def get_cash_balance():
    """계좌별 외화예수금 조회 (저장된 CSV 기반)."""
    results = []
    raw_dir = BASE_DIR / "data" / "foreign_deposit_raw"
    if not raw_dir.exists():
        return {"accounts": [], "updated_at": None}

    for f in sorted(raw_dir.glob("foreign_deposit_raw_*.csv")):
        parts = f.stem.replace("foreign_deposit_raw_", "").rsplit("_", 1)
        if len(parts) != 2:
            continue
        user_name, account_index = parts[0], parts[1]
        try:
            mtime = dt.datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")
            # 인코딩 시도: utf-8-sig → cp949
            raw_text = None
            for enc in ("utf-8-sig", "cp949"):
                try:
                    raw_text = f.read_text(encoding=enc, errors="strict")
                    break
                except (UnicodeDecodeError, ValueError):
                    continue
            if raw_text is None:
                raw_text = f.read_text(encoding="cp949", errors="replace")

            # 구분자 감지: 탭 우선, 없으면 콤마
            first_line = raw_text.split("\n", 1)[0]
            delimiter = "\t" if "\t" in first_line else ","

            import io
            reader = csv.DictReader(io.StringIO(raw_text), delimiter=delimiter)
            for row in reader:
                currency = (row.get("통화") or "").strip()
                if not currency:
                    continue

                def parse_num(v):
                    try:
                        return float(str(v).replace(",", "").strip())
                    except Exception:
                        return 0.0

                results.append({
                    "user_name": user_name,
                    "account_index": int(account_index),
                    "currency": currency,
                    "deposit": parse_num(row.get("외화예수금")),
                    "estimated_deposit": parse_num(row.get("외화추정예수금")),
                    "exchange_rate": parse_num(row.get("기준환율")),
                    "krw_value": parse_num(row.get("원화평가금액(\\)")),
                    "withdrawable": parse_num(row.get("출금가능금액")),
                    "updated_at": mtime,
                })
        except Exception as e:
            import logging
            logging.warning(f"외화예수금 CSV 읽기 실패 ({f.name}): {e}")

    return {"accounts": results}


# ─────────────────────────────────────
# 시작 시 자동 업데이트
# ─────────────────────────────────────

def _auto_update_on_startup():
    """에이전트 시작 시 콘솔에서 최신 코드를 다운로드하여 자동 업데이트."""
    console_url = Config.CONSOLE_URL.rstrip("/") if Config.CONSOLE_URL else ""
    if not console_url:
        return

    release_url = f"{console_url}/api/deploy/agent-zip"
    write_log("AUTO_UPDATE", "deploy", f"시작 시 자동 업데이트 확인: {release_url}")

    try:
        result = _execute_deploy(release_url)
        updated = result.get("updated_files", [])
        if updated:
            write_log("AUTO_UPDATE", "deploy", f"업데이트 적용: {', '.join(updated)}")
            # hts_agent.py 변경 시 재시작 (bat 래퍼가 자동 재실행)
            if result.get("restart_scheduled"):
                write_log("AUTO_UPDATE", "deploy", "hts_agent.py 변경 감지 — 재시작 예정")
        else:
            write_log("AUTO_UPDATE", "deploy", "이미 최신 버전입니다.")
    except Exception as e:
        write_log("AUTO_UPDATE_ERROR", "deploy", f"자동 업데이트 실패 (무시하고 진행): {e}")


# job별 예약 시간: (실행 요일 집합(0=월..6=일), 시, 분)
_JOB_MONITOR_SCHEDULE = {
    "morning":     ({1, 2, 3, 4, 5}, 7,  0),   # 화~토 07:00
    "evening":     ({0, 1, 2, 3, 4}, 18, 10),  # 월~금 18:10
    "aftermarket": ({1, 2, 3, 4, 5}, 6,  10),  # 화~토 06:10
}
_CHECK_AFTER_MIN = 30   # 예약 시간 후 몇 분 뒤에 체크 시작
_CHECK_WINDOW_MIN = 60  # 체크 유효 구간 (30~90분 사이)


def _job_ran_today(job: str) -> bool:
    """오늘 날짜로 해당 job의 실행 기록이 log.log에 있는지 확인."""
    today = dt.date.today().strftime("%Y-%m-%d")
    try:
        with open(LOG_FILE, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if today in line and f"[{job}]" in line:
                    return True
    except Exception:
        pass
    return False


def _job_log_monitor_loop() -> None:
    """5분마다 job 예약 시간 +30분 후에 실행 기록을 확인하여 없으면 텔레그램 알림."""
    import time
    time.sleep(60)
    while True:
        try:
            now = dt.datetime.now()
            weekday = now.weekday()
            for job, (days, hour, minute) in _JOB_MONITOR_SCHEDULE.items():
                if weekday not in days:
                    continue
                scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                check_start = scheduled + dt.timedelta(minutes=_CHECK_AFTER_MIN)
                check_end   = check_start + dt.timedelta(minutes=_CHECK_WINDOW_MIN)
                if not (check_start <= now <= check_end):
                    continue
                key = (job, now.date().isoformat())
                if key in _alerted_jobs:
                    continue
                if _job_ran_today(job):
                    continue
                _alerted_jobs.add(key)
                token = Config.TELEGRAM_BOT_TOKEN_ORDER
                chat_id = Config.TELEGRAM_CHAT_ID
                if token and chat_id:
                    from utils import send_telegram_message
                    label = JOB_LABEL.get(job, job)
                    send_telegram_message(
                        token, chat_id,
                        f"🔴 *{label} Job 미실행*\n\n"
                        f"{label} 자동매매가 오늘 실행되지 않았습니다.\n"
                        "(Morning 체결내역 업데이트 · Evening 주문 실행 · Aftermarket 시간외 추가매수)\n\n"
                        "*해결 방법*\n"
                        "① 서버에 원격 접속(RDP)\n"
                        "② 바탕화면이 뜨면 RDP 창 닫기 (× 버튼, 로그아웃 아님)\n\n"
                        "이후 콘솔에서 수동 실행하거나 내일부터 자동 재개됩니다. ✅",
                    )
                _agent_logger.warning(f"[{job}] 오늘 실행 기록 없음 — 텔레그램 알림 전송")
        except Exception as e:
            _agent_logger.error(f"job 로그 모니터 오류: {e}")
        time.sleep(300)  # 5분마다 체크


# 앱 시작 시 자동 업데이트 실행
_auto_update_on_startup()
