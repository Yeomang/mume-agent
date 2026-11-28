# C:\mume_meritz\main_cancel_orders.py

import logging
import sys
import traceback
from pathlib import Path

# ─────────────────────────────
# 로깅 최우선 설정 — import 실패도 반드시 기록
# ─────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "log.log"

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    encoding="utf-8",
)

def log_uncaught_exceptions(exctype, value, tb):
    """전역(마지막까지 처리 안 된) 예외를 모두 log.log에 traceback 포함해서 기록"""
    logging.error("=== Uncaught Exception ===")
    logging.error("".join(traceback.format_exception(exctype, value, tb)))

# 모든 처리 안 된 예외는 여기로 들어옴
sys.excepthook = log_uncaught_exceptions

import os
import json

import httpx

from utils import set_log_context, install_log_context_filter, hide_job_console
install_log_context_filter()
hide_job_console()   # 스케줄러 실행 때 뜬 cmd 창 숨기기
from hts_login import hts_login
from hts_cancel_orders import hts_cancel_orders
from utils import kill_window_by_title, send_telegram_message
from job_control import register_job_pid, unregister_job_pid
from automation_target_store import load_automation_target, get_auth_user_id_for
from config import Config
from api_collect import get_api_client
from api_orders import cancel_all_unfilled as api_cancel_all_unfilled


def _clear_order_status(auth_user_id: str, account_index: int):
    """콘솔에 취소 완료를 알려 해당 계좌의 order_status를 삭제한다."""
    console_url = Config.CONSOLE_URL.rstrip("/") if Config.CONSOLE_URL else ""
    agent_key = Config.HTS_AGENT_KEY
    if not console_url:
        return
    headers = {"X-Agent-Key": agent_key} if agent_key else {}
    try:
        resp = httpx.post(
            f"{console_url}/api/order-status/clear",
            json={"auth_user_id": auth_user_id, "account_index": account_index},
            headers=headers,
            timeout=10.0,
        )
        data = resp.json()
        debug = data.get('debug', '')
        logging.info(f"[order-status] 취소 후 정리: {data.get('deleted', 0)}건 삭제 ({debug})")
    except Exception as e:
        logging.warning(f"[order-status] 취소 후 정리 실패: {e}")


def run_cancel_orders_job(is_test_mode: bool = False, manual: bool = False):
    """
    미체결 주문 일괄 취소 전체 플로우.
    - is_test_mode: True면 테스트 모드 (실제 취소 X)
    - manual: 웹에서 수동 실행 여부
    """
    os.chdir(BASE_DIR)

    # ─────────────────────────────────────
    # 1) 환경변수로 사용자/계좌/테스트모드 override
    # ─────────────────────────────────────
    env_user_accounts_json = os.getenv("JOB_USER_ACCOUNTS")
    env_test_mode = os.getenv("JOB_TEST_MODE")
    
    # 기본값: Supabase에서 자동 실행 대상 조회 (실패 시 로컬 파일 폴백)
    saved_user_accounts = load_automation_target(job="cancel_orders")
    user_accounts = saved_user_accounts

    if env_test_mode == "1":
        is_test_mode = True

    # JOB_USER_ACCOUNTS 가 있으면 그걸 그대로 사용 (웹UI에서 선택한 경우)
    if env_user_accounts_json:
        try:
            parsed = json.loads(env_user_accounts_json)
            user_accounts = {}
            for name, items in parsed.items():
                if not items:
                    continue
                # 계좌별로 그룹화 (사이클은 취소 작업에서는 사용하지 않음)
                acc_set = set()
                for item in items:
                    if isinstance(item, dict):
                        acc = int(item.get("account", 0))
                        acc_set.add(acc)
                    else:
                        # 하위 호환: 기존 형식 [1, 2, 3]
                        acc = int(item)
                        acc_set.add(acc)
                
                user_accounts[str(name)] = [
                    {"account": acc, "cycles": None}
                    for acc in sorted(acc_set)
                ]
        except Exception as e:
            logging.warning(f"[WARN] JOB_USER_ACCOUNTS 파싱 실패, 기본 설정 사용: {e}")
            # 파싱 실패 시 저장된 자동 실행 대상으로 복원
            user_accounts = saved_user_accounts

    # ─────────────────────────────────────
    # 2) 고정 설정값 (.env 파일에서 로드)
    # ─────────────────────────────────────
    exe_path = Config.HTS_EXE_PATH
    hts_window_name = Config.HTS_WINDOW_NAME

    # ─────────────────────────────────────
    # 3) 메인 플로우
    # ─────────────────────────────────────
    set_log_context(job="cancel")
    logging.info(f"자동실행대상: {user_accounts}")
    results = []  # 결과 수집용

    for user, account_items in user_accounts.items():
        if not account_items:
            continue

        set_log_context(job="cancel", user=user)
        auth_uid = get_auth_user_id_for(user)
        # Open API 앱키가 있는 계좌는 HTS 없이 API로 취소 (모든 계좌가 API면 HTS 로그인 생략)
        api_clients = {item["account"]: get_api_client(user, item["account"], read_only=is_test_mode)
                       for item in account_items}
        need_hts = any(c is None for c in api_clients.values())
        login_ok = False
        if need_hts:
            # 공동인증서 로그인
            login_ok = hts_login(exe_path, user)
            if not login_ok:
                logging.error(f"[{user}] HTS 로그인 실패 — 이 사용자의 HTS 계좌 작업을 건너뜁니다 (API 계좌는 진행).")
                kill_window_by_title(hts_window_name)

        for item in account_items:
            account_index = item["account"]
            set_log_context(job="cancel", user=user, account=account_index)
            api_client = api_clients[account_index]
            if not api_client and not login_ok:
                continue

            logging.info(f">>>>> {user}님의 {account_index}번 계좌 미체결 주문 일괄 취소 시작{' (API)' if api_client else ''} <<<<<")

            # 미체결 주문 일괄 취소 실행
            if api_client:
                success, error = api_cancel_all_unfilled(api_client, user, account_index, is_test_mode)
            else:
                success, error = hts_cancel_orders(
                    user,
                    account_index,
                    is_test_mode,
                )

            if success and error == "미체결 주문 없음":
                logging.info(f"[{user} | {account_index}번 계좌] 미체결 주문 없음")
                results.append(f"ℹ️ {user} | {account_index}번 계좌: 미체결 주문 없음")
            elif success:
                logging.info(f"[{user} | {account_index}번 계좌] 미체결 주문 일괄 취소 성공")
                results.append(f"✅ {user} | {account_index}번 계좌: 취소 완료")
            else:
                logging.error(f"[{user} | {account_index}번 계좌] 미체결 주문 일괄 취소 실패: {error}")
                results.append(f"❌ {user} | {account_index}번 계좌: 실패 - {error}")

            # 성공이면 항상 order_status 정리 (미체결 없음/취소 완료 모두)
            if success and not is_test_mode and auth_uid:
                _clear_order_status(auth_uid, account_index)

        # HTS 프로그램 종료
        if need_hts:
            kill_window_by_title(hts_window_name)
    set_log_context()

    # ─────────────────────────────────────
    # 4) 텔레그램 알림 전송
    # ─────────────────────────────────────
    if results and Config.TELEGRAM_BOT_TOKEN_ORDER and Config.TELEGRAM_CHAT_ID:
        test_label = " [테스트]" if is_test_mode else ""
        result_lines = "\n".join(results)
        message = (
            f"📋 *미체결 주문 일괄취소 완료{test_label}*\n\n"
            f"{result_lines}"
        )
        send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID, message)


def main():
    """엔트리 포인트 래퍼: 여기서 예외 한 번 더 잡아서 traceback 남김"""
    # ★ 여기서 cancel_orders job PID 등록
    register_job_pid("cancel_orders")

    try:
        run_cancel_orders_job(is_test_mode=False, manual=False)
    except Exception:
        # 여기서 한 번 로그로 남기고
        logging.error("=== Exception in main_cancel_orders.py::main() ===")
        logging.error(traceback.format_exc())
        # 다시 던지면 sys.excepthook이 또 전체 traceback을 log로 남김
        raise
    finally:
    # ★ 정상/비정상 종료와 관계없이 PID 등록 해제
        unregister_job_pid("cancel_orders")


if __name__ == "__main__":
    main()

