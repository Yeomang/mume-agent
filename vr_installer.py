"""
VR 예약주문 에이전트(vr-agent) 원격 설치 — VR 웹 콘솔(mume주소/vr → 설정 → '서버에 자동 설치')이
이 서버의 mume 에이전트에 설치를 요청하면, 사용자가 서버를 직접 만지지 않고 설치·실행까지 끝낸다.

  POST /vr/install          설치 시작 (백그라운드) — 이미 설치돼 있으면 코드만 갱신하고 설정·데이터는 유지
  GET  /vr/install-status   단계별 진행 상황
  POST /vr/configure        설치 후 알림(텔레그램)만 바꾸기 (재설치 없이)
  GET  /vr/configure        현재 알림 방식 (값은 돌려주지 않음)
  GET  /vr/passwords        VR 비밀번호 등록 상태 (사용자별 인증서·계좌별 계좌 비밀번호 — 설정 여부만)
  POST /vr/passwords        VR 전용 비밀번호 저장/초기화 (무매와 다를 때만 — 없으면 무매 것을 씀)
  GET  /vr/agent-status     VR 에이전트(main_vr.py) 실행 여부·마지막 응답·감시 기록
  POST /vr/agent-restart    VR 에이전트만 다시 켜기 (웹 '다시 시작' 버튼)
  GET  /vr/logs             VR 에이전트 로그 끝부분 (원격 진단)

VR 감시(워치독): 무매 에이전트가 5분마다 VR 에이전트를 확인해 꺼져 있거나(창이 닫힘) 멈춰 있으면(alive.json이
20분 넘게 안 바뀜) VR 에이전트만 다시 켠다 — 서버에 무매 에이전트만 켜져 있으면 VR도 유지되게.
VR 프로세스는 PID로만 종료한다(python 전체 종료 금지). HTS가 떠 있으면(주문 중일 수 있음) 90분까지 기다린다.

무한매수 쪽에서 이미 가진 것을 그대로 쓴다 (사용자가 다시 입력하지 않게):
  - 공동인증서·계좌 비밀번호: mume이 저장한 Credential Manager 항목 (vr-agent가 직접 읽음)
  - HTS 경로, 텔레그램 봇·채팅: 이 에이전트의 Config (콘솔 agent_settings에서 로드된 값)
새로 받는 것은 팬딩 이메일/비밀번호와 웹 연결 키뿐이다. HTS 사용자·계좌는 웹 '계좌 관리'의 계좌마다 정해져
플랜에 실려 오므로 설치 때 받지 않는다.

보안: 코드는 VR 웹 콘솔(mume-console.vercel.app) 주소에서만, 웹 연결 키로 인증해 받는다
(인증키가 새더라도 임의 주소의 코드를 설치시킬 수 없게 — /deploy의 GitHub 화이트리스트와 같은 취지).
기존 mume 작업·파일은 건드리지 않는다 (설치 위치: mume-agent 옆 vr-agent 폴더).
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, Body, HTTPException

from config import Config

router = APIRouter()

BASE_DIR = Path(__file__).resolve().parent
VR_DIR = BASE_DIR.parent / "vr-agent"
STATUS_FILE = BASE_DIR / "vr_install_status.json"
ALLOWED_CONSOLE_HOSTS = {"mume-console.vercel.app"}
TASK_NAME = "VR_Agent_Startup"
STEPS = [
    ("download", "VR 에이전트 코드 내려받기"),
    ("venv", "파이썬 환경 만들기"),
    ("packages", "패키지 설치 (처음엔 몇 분 걸려요)"),
    ("fanding", "팬딩 로그인 확인"),
    ("secrets", "연결 키·팬딩 비밀번호 저장"),
    ("config", "설정 파일 만들기"),
    ("autostart", "서버 켤 때 자동 실행 등록"),
    ("start", "VR 에이전트 시작"),
]
_LOCK = threading.Lock()
_RUNNING = {"on": False}
_STATUS: dict = {}


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _save():
    try:
        STATUS_FILE.write_text(json.dumps(_STATUS, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _step(key: str, state: str, message: str = ""):
    """state: running | done | skipped | error"""
    for s in _STATUS["steps"]:
        if s["key"] == key:
            s["state"], s["message"] = state, message
    _STATUS["updated_at"] = _now()
    _save()


def _venv_python() -> Path:
    return VR_DIR / ".venv" / "Scripts" / ("python.exe" if os.name == "nt" else "python")


def _run(cmd: list, timeout: int, env: dict | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=str(cwd) if cwd else None,
                          encoding="utf-8", errors="replace")


def _vr_running() -> bool:
    """VR 에이전트(main_vr.py)가 이미 실행 중인지."""
    if os.name != "nt":
        return False
    r = _run(["powershell", "-NoProfile", "-Command",
              "(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
              "Where-Object { $_.CommandLine -like '*main_vr.py*' } | Measure-Object).Count"], timeout=30)
    return r.stdout.strip() not in ("", "0")


# ───────────────────────────── VR 감시 (워치독)
import logging
import time

_log = logging.getLogger("hts_agent")
AUTOSTART_TASKS = (TASK_NAME, "VR Agent")       # 웹 설치 / 예전 수동 설치(setup_vr.py 안내) 작업 이름
ALIVE_FILE = VR_DIR / "data" / "alive.json"
WATCH_INTERVAL_SEC = 300
STALE_MIN = 20          # alive.json이 이만큼 안 바뀌면 멈춘 것으로 봄
STALE_HTS_MIN = 90      # HTS가 떠 있으면(주문 중일 수 있음) 이만큼까지 기다림
MAX_RESTARTS_PER_HOUR = 3
_WD: dict = {"started": False, "last_check": None, "actions": []}


def _ps(cmd: str, timeout: int = 30) -> str:
    return _run(["powershell", "-NoProfile", "-Command", cmd], timeout=timeout).stdout.strip()


def _pids(name: str, like: str) -> list[int]:
    """CommandLine에 like가 들어간 name 프로세스 PID들."""
    out = _ps(f"Get-CimInstance Win32_Process -Filter \"Name='{name}'\" | "
              f"Where-Object {{ $_.CommandLine -like '*{like}*' }} | ForEach-Object {{ $_.ProcessId }}")
    return [int(x) for x in out.split() if x.strip().isdigit()]


def _vr_pids() -> list[int]:
    return _pids("python.exe", "main_vr.py")


def _hts_open() -> bool:
    return bool(_ps("(Get-Process imeritz -ErrorAction SilentlyContinue | Measure-Object).Count") not in ("", "0"))


def _tasks() -> list[str]:
    return [t for t in AUTOSTART_TASKS if _run(["schtasks", "/query", "/tn", t], timeout=20).returncode == 0]


def _alive() -> dict | None:
    try:
        a = json.loads(ALIVE_FILE.read_text(encoding="utf-8"))
        a["age_min"] = round((dt.datetime.now() - dt.datetime.fromisoformat(a["at"])).total_seconds() / 60, 1)
        return a
    except Exception:
        return None


def _installed() -> bool:
    return (VR_DIR / "vr_config.json").exists() and (VR_DIR / "run_vr_agent.bat").exists()


def _record(action: str, detail: str):
    _WD["actions"] = (_WD["actions"] + [{"at": _now(), "action": action, "detail": detail}])[-20:]
    _log.warning(f"[VR 감시] {action}: {detail}")


def restart_vr(reason: str) -> dict:
    """VR 에이전트만 다시 켠다: 실행 창(run_vr_agent.bat)·main_vr.py를 PID로 종료 → 자동 시작 작업 실행."""
    if os.name != "nt":
        return {"ok": False, "detail": "Windows 전용"}
    killed = []
    for pid in _pids("cmd.exe", "run_vr_agent.bat") + _vr_pids():   # 창(루프)부터 — 남아 있으면 30초 뒤 또 켜므로
        r = _run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20)
        if r.returncode == 0:
            killed.append(pid)
    tasks = _tasks()
    for t in tasks:
        _run(["schtasks", "/end", "/tn", t], timeout=20)
    time.sleep(3)
    if tasks:
        r = _run(["schtasks", "/run", "/tn", tasks[0]], timeout=60)
        ok, how = r.returncode == 0, f"작업 스케줄러 '{tasks[0]}' 실행" + ("" if r.returncode == 0 else f" 실패: {r.stderr.strip()[-150:]}")
    else:  # 자동 시작 작업이 없는 설치 — 창을 직접 띄움 (이 에이전트처럼 관리자·데스크톱 세션)
        subprocess.Popen(["cmd", "/c", "start", "VR Agent", str(VR_DIR / "run_vr_agent.bat")], cwd=str(VR_DIR))
        ok, how = True, "실행 창 직접 시작 (자동 시작 작업 없음)"
    detail = f"{reason} — 종료 {len(killed)}개 · {how}"
    _record("restart" if ok else "restart_failed", detail)
    return {"ok": ok, "detail": detail, "killed": killed, "tasks": tasks}


def _recent_restarts() -> int:
    hour_ago = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    return sum(1 for a in _WD["actions"] if a["action"].startswith("restart") and a["at"] >= hour_ago)


def _watch_tick():
    _WD["last_check"] = _now()
    if os.name != "nt" or not _installed() or _RUNNING["on"]:
        return
    try:
        if json.loads((VR_DIR / "vr_config.json").read_text(encoding="utf-8-sig")).get("watchdog") is False:
            return
    except Exception:
        pass
    if _recent_restarts() >= MAX_RESTARTS_PER_HOUR:
        return
    if not _vr_pids():
        time.sleep(45)  # 업데이트·오류 재시작이면 실행 창이 30초 안에 다시 켬
        if not _vr_pids():
            restart_vr("VR 에이전트가 꺼져 있음")
        return
    a = _alive()
    if a and a["age_min"] >= STALE_MIN:
        if _hts_open() and a["age_min"] < STALE_HTS_MIN:
            return  # 주문 중일 수 있어 더 기다림
        restart_vr(f"VR 에이전트 응답 없음 ({a['age_min']:.0f}분)")


def _watch_loop():
    time.sleep(120)  # 서버가 막 켜졌으면 VR 자동 시작이 먼저 돌게
    while True:
        try:
            _watch_tick()
        except Exception as e:
            _log.warning(f"[VR 감시] 확인 실패: {e}")
        time.sleep(WATCH_INTERVAL_SEC)


def start_vr_watchdog():
    if _WD["started"] or os.name != "nt":
        return
    _WD["started"] = True
    threading.Thread(target=_watch_loop, daemon=True, name="vr-watchdog").start()


@router.get("/vr/agent-status")
def vr_agent_status():
    if not _installed():
        return {"installed": False}
    pids = _vr_pids() if os.name == "nt" else []
    return {"installed": True, "running": bool(pids), "pids": pids, "alive": _alive(),
            "tasks": _tasks() if os.name == "nt" else [], "watchdog": _WD}


@router.get("/vr/logs")
def vr_logs(max_lines: int = 300):
    """VR 에이전트 로그(vr-agent/log.log) 끝부분 — 원격 진단용 (비밀번호는 로그에 남기지 않음)."""
    path = VR_DIR / "log.log"
    if not path.exists():
        return {"text": "(로그 파일 없음)"}
    max_lines = max(10, min(int(max_lines), 3000))
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - max_lines * 300))
        text = f.read().decode("utf-8", errors="ignore")
    return {"text": "\n".join(text.splitlines()[-max_lines:])}


@router.post("/vr/stop")
def vr_stop():
    """VR을 Linux 서버로 옮길 때 — 이 서버의 VR을 멈추고 다시 켜지지 않게 한다 (감시 끄기·자동 시작 작업 끄기·프로세스 종료).
    설정·기록은 지우지 않는다 (되돌리려면 웹에서 VR을 다시 설치하면 됨)."""
    if not _installed():
        return {"ok": True, "detail": "VR 에이전트가 설치돼 있지 않아요"}
    if _RUNNING["on"]:
        raise HTTPException(status_code=409, detail="VR 설치가 진행 중이에요. 끝난 뒤 다시 시도해 주세요.")
    path = VR_DIR / "vr_config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        cfg["watchdog"] = False
        cfg["moved_to_linux"] = _now()
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"VR 설정을 바꾸지 못했어요: {e}")
    tasks = _tasks() if os.name == "nt" else []
    for t in tasks:
        _run(["schtasks", "/end", "/tn", t], timeout=20)
        _run(["schtasks", "/change", "/tn", t, "/disable"], timeout=20)
    killed = []
    if os.name == "nt":
        for pid in _pids("cmd.exe", "run_vr_agent.bat") + _vr_pids():
            if _run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20).returncode == 0:
                killed.append(pid)
    detail = f"VR 멈춤 (Linux로 옮김) — 종료 {len(killed)}개, 자동 시작 끔 {tasks}"
    _record("stop", detail)
    return {"ok": True, "detail": detail, "killed": killed, "tasks": tasks}


@router.post("/vr/agent-restart")
def vr_agent_restart():
    if not _installed():
        raise HTTPException(status_code=404, detail="VR 에이전트가 설치돼 있지 않아요.")
    if _RUNNING["on"]:
        raise HTTPException(status_code=409, detail="VR 설치가 진행 중이에요. 끝난 뒤 다시 시도해 주세요.")
    return restart_vr("웹에서 다시 시작")


def _apply_options(p: dict, cfg: dict) -> list[str]:
    """알림·계좌 비밀번호 옵션 적용. p['telegram'] = {'mode': 'mume'|'own'|'off', 'token', 'chat_id'},
    p['account_password'] = VR 계좌 공통 비밀번호(무매와 다를 때만, 빈 값이면 그대로). 반환: 적용 내용."""
    import keyring
    notes = []
    tg = p.get("telegram") or {}
    mode = tg.get("mode")
    if mode == "mume":
        if Config.TELEGRAM_BOT_TOKEN_ORDER and Config.TELEGRAM_CHAT_ID:
            # 무한매수 주문 알림 봇으로 VR 알림도 받는다 (무한매수 쪽은 보내기만 해서 충돌 없음)
            keyring.set_password("vr_telegram", "bot_token", Config.TELEGRAM_BOT_TOKEN_ORDER)
            cfg["telegram_chat_id"] = str(Config.TELEGRAM_CHAT_ID)
            notes.append("알림: 무한매수 주문 알림 봇")
        else:
            cfg["telegram_chat_id"] = ""
            notes.append("알림: 무한매수 봇 설정이 없어 웹 알림만")
        cfg["telegram_mode"] = "mume"
    elif mode == "own":
        if not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", tg.get("token") or "") or not re.fullmatch(r"-?\d{5,}", str(tg.get("chat_id") or "")):
            raise RuntimeError("VR 전용 텔레그램 봇 토큰·채팅 ID 형식이 올바르지 않아요")
        keyring.set_password("vr_telegram", "bot_token", tg["token"])
        cfg["telegram_chat_id"] = str(tg["chat_id"])
        cfg["telegram_mode"] = "own"
        notes.append("알림: VR 전용 봇")
    elif mode == "off":
        cfg["telegram_chat_id"] = ""
        cfg["telegram_mode"] = "off"
        notes.append("알림: 텔레그램 끔(웹만)")
    if p.get("account_password"):
        keyring.set_password("vr_meritz_account", "default", p["account_password"])
        notes.append("VR 계좌 비밀번호 저장")
    return notes


def _install(p: dict):
    try:
        # 1) 코드 내려받기 — 최상위 파일만 (vr_config.json·data·.venv 는 그대로)
        _step("download", "running")
        r = requests.get(f"{p['console_url']}/vr/agent/update/zip/{p['sha']}",
                         headers={"x-vr-agent-key": p["agent_key"]}, timeout=120)
        r.raise_for_status()
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        root = zf.namelist()[0].split("/")[0] + "/"
        VR_DIR.mkdir(parents=True, exist_ok=True)
        n = 0
        for name in zf.namelist():
            rel = name[len(root):]
            if not rel or rel.endswith("/") or "/" in rel or rel == "vr_config.json":
                continue
            (VR_DIR / rel).write_bytes(zf.read(name))
            n += 1
        (VR_DIR / "data").mkdir(exist_ok=True)
        (VR_DIR / "data" / "version.txt").write_text(p["sha"], encoding="utf-8")
        _step("download", "done", f"{n}개 파일 · 버전 {p['sha'][:7]} · {VR_DIR}")

        # 2) 가상환경
        _step("venv", "running")
        if _venv_python().exists():
            _step("venv", "skipped", "이미 있음")
        else:
            res = _run([sys.executable, "-m", "venv", str(VR_DIR / ".venv")], timeout=300)
            if res.returncode != 0:
                raise RuntimeError(f"가상환경 생성 실패: {res.stderr[-300:]}")
            _step("venv", "done")

        # 3) 패키지
        _step("packages", "running")
        env = dict(os.environ, PYTHONUTF8="1")
        res = _run([str(_venv_python()), "-m", "pip", "install", "-q", "-r", str(VR_DIR / "requirements.txt")],
                   timeout=1800, env=env)
        if res.returncode != 0:
            raise RuntimeError(f"패키지 설치 실패: {res.stderr[-300:]}")
        _step("packages", "done")

        # 4) 팬딩 로그인 확인 (비밀번호는 환경 변수로만 전달 — 명령줄·로그에 남기지 않음)
        _step("fanding", "running")
        check = ("import os, sys; sys.path.insert(0, os.getcwd()); from fanding_client import FandingClient; "
                 "FandingClient(os.environ['VR_FANDING_EMAIL'], os.environ['VR_FANDING_PW']).login(); print('ok')")
        res = _run([str(_venv_python()), "-c", check], timeout=120, cwd=VR_DIR,
                   env=dict(env, VR_FANDING_EMAIL=p["fanding_email"], VR_FANDING_PW=p["fanding_password"]))
        if res.returncode != 0 or "ok" not in res.stdout:
            tail = (res.stderr or res.stdout).strip().splitlines()[-1:] or [""]
            raise RuntimeError(f"팬딩 로그인 실패 — 이메일·비밀번호를 확인해 주세요 ({tail[0][-160:]})")
        _step("fanding", "done", p["fanding_email"])

        # 5) 비밀값 (이 PC의 Windows 자격 증명 관리자)
        _step("secrets", "running")
        import keyring
        keyring.set_password("vr_fanding", p["fanding_email"], p["fanding_password"])
        keyring.set_password("vr_console", "agent_key", p["agent_key"])
        cfg_path = VR_DIR / "vr_config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
        if cfg.pop("moved_to_linux", None):   # Linux로 옮겼다가 이 서버에 다시 설치 — 감시를 다시 켠다
            cfg.pop("watchdog", None)
        if not p.get("telegram") and not cfg.get("telegram_mode"):
            # 처음 설치: 무매 주문 알림 봇이 있으면 같이 쓰고, 없으면 웹 알림만 (나중에 웹 초기 설정에서 변경)
            p["telegram"] = {"mode": "mume" if Config.TELEGRAM_BOT_TOKEN_ORDER and Config.TELEGRAM_CHAT_ID else "off"}
        notes = _apply_options(p, cfg)
        _step("secrets", "done", ", ".join(notes))

        # 6) 설정 — 있으면 필요한 값만 갱신 (플랜·모드 등 기존 값 유지)
        _step("config", "running")
        if p["hts_user"]:  # 예전 콘솔 호환 — 지금은 플랜(계좌)마다 사용자가 정해짐
            cfg["hts_user"] = p["hts_user"]
        cfg.update({
            "hts_exe_path": cfg.get("hts_exe_path") or Config.HTS_EXE_PATH or r"C:\메리츠증권\iMERITZ XII\Main\imeritz.exe",
            "mume_agent_dir": str(BASE_DIR),
            "fanding_email": p["fanding_email"],
            "console_url": p["console_url"],
        })
        cfg.setdefault("dry_run", True)      # 처음엔 테스트 모드 — 웹 설정에서 실주문으로
        cfg.setdefault("plans", [])          # 플랜은 웹 '내 플랜'에서
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        _step("config", "done", "테스트 모드로 시작" if cfg["dry_run"] else "실주문 모드 유지")

        # 7) 자동 실행 (무한매수 에이전트처럼 로그온 시, 관리자 권한, 데스크톱 세션)
        _step("autostart", "running")
        if os.name == "nt":
            res = _run(["schtasks", "/create", "/tn", TASK_NAME, "/tr", f'"{VR_DIR / "run_vr_agent.bat"}"',
                        "/sc", "onlogon", "/rl", "highest", "/it", "/f"], timeout=60)
            _step("autostart", "done" if res.returncode == 0 else "error",
                  "" if res.returncode == 0 else f"등록 실패(설치는 계속): {res.stderr.strip()[-200:]}")
        else:
            _step("autostart", "skipped", "Windows 전용")

        # 8) 시작 — 이미 돌고 있으면 그 에이전트가 새 연결 키·코드를 스스로 반영(최대 10분)
        _step("start", "running")
        if _vr_running():
            _step("start", "skipped", "이미 실행 중 — 새 연결 키로 곧 다시 연결돼요")
        elif os.name == "nt":
            res = _run(["schtasks", "/run", "/tn", TASK_NAME], timeout=60)
            if res.returncode != 0:
                raise RuntimeError(f"VR 에이전트 시작 실패: {res.stderr.strip()[-200:]}")
            _step("start", "done", "웹 상단이 '에이전트 연결됨'으로 바뀌면 완료")
        else:
            _step("start", "skipped", "Windows 전용")
        _STATUS["state"] = "done"
    except Exception as e:
        cur = next((s for s in _STATUS["steps"] if s["state"] == "running"), None)
        if cur:
            _step(cur["key"], "error", str(e)[:400])
        _STATUS["state"], _STATUS["error"] = "error", str(e)[:400]
    finally:
        _STATUS["finished_at"] = _now()
        _save()
        _RUNNING["on"] = False


@router.post("/vr/install")
def vr_install(payload: dict = Body(...)):
    p = {k: (payload.get(k) or "").strip() if isinstance(payload.get(k), str) else payload.get(k)
         for k in ("console_url", "agent_key", "sha", "fanding_email", "fanding_password", "hts_user",
                   "account_password", "telegram")}
    p["hts_user"] = p["hts_user"] or ""
    u = urlparse(p["console_url"] or "")
    if u.scheme != "https" or (u.hostname or "") not in ALLOWED_CONSOLE_HOSTS:
        raise HTTPException(status_code=403, detail="허용되지 않은 콘솔 주소입니다.")
    p["console_url"] = f"https://{u.hostname}"
    if not re.fullmatch(r"vrk_[0-9a-f]{48}", p["agent_key"] or ""):
        raise HTTPException(status_code=400, detail="연결 키 형식이 올바르지 않습니다.")
    if not re.fullmatch(r"[0-9a-f]{7,40}", p["sha"] or ""):
        raise HTTPException(status_code=400, detail="버전 형식이 올바르지 않습니다.")
    if not p["fanding_email"] or not p["fanding_password"]:
        raise HTTPException(status_code=400, detail="팬딩 이메일·비밀번호를 입력해 주세요.")
    with _LOCK:
        if _RUNNING["on"]:
            raise HTTPException(status_code=409, detail="이미 설치가 진행 중이에요.")
        _RUNNING["on"] = True
    _STATUS.clear()
    _STATUS.update(state="running", started_at=_now(), hts_user=p["hts_user"], install_dir=str(VR_DIR),
                   steps=[{"key": k, "label": l, "state": "pending", "message": ""} for k, l in STEPS])
    _save()
    threading.Thread(target=_install, args=(p,), daemon=True, name="vr-install").start()
    return {"status": "started", "install_dir": str(VR_DIR)}


@router.get("/vr/install-status")
def vr_install_status():
    if _STATUS:
        return _STATUS
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "none"}


@router.get("/vr/configure")
def vr_configure_get():
    import keyring
    cfg_path = VR_DIR / "vr_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    mode = cfg.get("telegram_mode")
    if not mode:  # 예전 설치(모드 기록 없음) — 저장된 봇 토큰이 무한매수 봇과 같은지로 판단
        token = keyring.get_password("vr_telegram", "bot_token")
        mode = "off" if not (cfg.get("telegram_chat_id") and token) else (
            "mume" if token == Config.TELEGRAM_BOT_TOKEN_ORDER else "own")
    return {"installed": cfg_path.exists(), "telegram_mode": mode,
            "vr_account_password": bool(keyring.get_password("vr_meritz_account", "default")),
            "mume_telegram": bool(Config.TELEGRAM_BOT_TOKEN_ORDER and Config.TELEGRAM_CHAT_ID), "hts_user": cfg.get("hts_user", "")}


@router.post("/vr/configure")
def vr_configure(payload: dict = Body(...)):
    """설치 후 알림 방식·VR 계좌 비밀번호만 변경 — 적용은 VR 에이전트 재시작 때(웹이 재시작 명령을 함께 보냄)."""
    cfg_path = VR_DIR / "vr_config.json"
    if not cfg_path.exists():
        raise HTTPException(status_code=404, detail="VR 에이전트가 아직 설치돼 있지 않아요.")
    p = {"telegram": payload.get("telegram"), "account_password": (payload.get("account_password") or "").strip()}
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    try:
        notes = _apply_options(p, cfg)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"status": "ok", "applied": notes}


# ───────────────────────────── VR 비밀번호 등록 (무매 '⑦ HTS 비밀번호 등록'과 같은 방식)
# VR 에이전트가 찾는 순서 — 인증서: vr_meritz_cert/<사용자> → 무매 mume_meritz_cert/<사용자>
#                           계좌: vr_meritz_account/<계좌번호> → vr_meritz_account/default(예전 공통) → 무매 mume_meritz_account/<사용자>
# 여기서는 VR 전용 항목만 쓰고 지운다 (무매 비밀번호는 무매 화면에서만 바뀜).
_PW_KEY = {"cert": ("vr_meritz_cert", re.compile(r"^[^\s=,]{1,30}$")),
           "account": ("vr_meritz_account", re.compile(r"^\d{4}-\d{4}-\d{2}$"))}


@router.get("/vr/passwords")
def vr_passwords_status(users: str = "", accounts: str = ""):
    import keyring
    from secrets_manager import SERVICE_ACCOUNT, SERVICE_CERT
    has = lambda svc, key: bool(key and keyring.get_password(svc, key))
    names = [u.strip() for u in users.split(",") if u.strip()][:30]
    accs = [a.strip() for a in accounts.split(",") if a.strip()][:30]
    return {
        "users": [{"name": n, "cert_vr": has("vr_meritz_cert", n), "cert_mume": has(SERVICE_CERT, n),
                   "account_mume": has(SERVICE_ACCOUNT, n)} for n in names],
        "accounts": [{"account_no": a, "vr": has("vr_meritz_account", a)} for a in accs],
        "vr_default": has("vr_meritz_account", "default"),
    }


@router.post("/vr/passwords")
def vr_passwords_update(payload: dict = Body(...)):
    """{"kind": "cert"|"account", "key": 사용자 이름|계좌번호, "password": 새 값} — password가 없으면 VR 전용 항목 삭제.
    kind=account, key=default 삭제는 예전 '공통 VR 계좌 비밀번호' 정리용."""
    import keyring
    from keyring.errors import PasswordDeleteError
    kind, key = payload.get("kind"), str(payload.get("key") or "").strip()
    if kind not in _PW_KEY:
        raise HTTPException(status_code=400, detail="kind는 cert 또는 account")
    service, pattern = _PW_KEY[kind]
    password = str(payload.get("password") or "")
    legacy_default = kind == "account" and key == "default" and not password
    if not legacy_default and not pattern.match(key):
        raise HTTPException(status_code=400, detail="사용자 이름 또는 계좌번호 형식이 올바르지 않아요.")
    if password:
        if len(password) > 64:
            raise HTTPException(status_code=400, detail="비밀번호가 너무 길어요.")
        keyring.set_password(service, key, password)
        return {"status": "saved"}
    try:
        keyring.delete_password(service, key)
    except PasswordDeleteError:
        pass
    return {"status": "deleted"}
