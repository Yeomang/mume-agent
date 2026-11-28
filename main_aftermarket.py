# C:\mume-agent\main_aftermarket.py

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
    logging.error("=== Uncaught Exception ===")
    logging.error("".join(traceback.format_exception(exctype, value, tb)))

sys.excepthook = log_uncaught_exceptions

import os
import json

from utils import set_log_context, install_log_context_filter, hide_job_console
install_log_context_filter()
hide_job_console()   # 스케줄러 실행 때 뜬 cmd 창 숨기기
from hts_login import hts_login
from hts_orders_execution_save_to_csv import save_data_order_execution
from order_execution_data_preprocessing import order_execution_data_preprocessing
from hts_orders_aftermarket import hts_orders_aftermarket
from hts_tax_trades import run_tax_trades
from utils import kill_window_by_title, to_yyyymmdd
from job_control import register_job_pid, unregister_job_pid
from automation_target_store import load_automation_target
from config import Config
from api_collect import get_api_client, save_executions_via_api


def run_aftermarket_job(is_test_mode: bool = False, manual: bool = False):
    """
    Aftermarket 추가 주문 전체 플로우.
    - is_test_mode: True면 테스트 모드
    - manual: 웹에서 수동 실행 여부
    """
    os.chdir(BASE_DIR)

    # ─────────────────────────────────────
    # 1) 환경변수로 사용자/계좌/사이클/테스트모드/조회기간 override
    # ─────────────────────────────────────
    env_user_accounts_json = os.getenv("JOB_USER_ACCOUNTS")
    env_test_mode = os.getenv("JOB_TEST_MODE")
    env_date_from = os.getenv("JOB_DATE_FROM")
    env_date_to = os.getenv("JOB_DATE_TO")

    saved_user_accounts = load_automation_target(job="aftermarket")
    user_accounts = saved_user_accounts

    if env_test_mode == "1":
        is_test_mode = True

    if env_user_accounts_json:
        try:
            parsed = json.loads(env_user_accounts_json)
            user_accounts = {}
            for name, items in parsed.items():
                if not items:
                    continue
                acc_cycles = {}
                for item in items:
                    if isinstance(item, dict):
                        acc = int(item.get("account", 0))
                        cycle = item.get("cycle")
                        if acc not in acc_cycles:
                            acc_cycles[acc] = []
                        if cycle is not None:
                            acc_cycles[acc].append(int(cycle))
                    else:
                        acc = int(item)
                        acc_cycles[acc] = None

                user_accounts[str(name)] = [
                    {"account": acc, "cycles": cycles if cycles else None}
                    for acc, cycles in acc_cycles.items()
                ]
        except Exception as e:
            logging.warning(f"[WARN] JOB_USER_ACCOUNTS 파싱 실패, 기본 설정 사용: {e}")
            user_accounts = saved_user_accounts

    inquiry_start_date = to_yyyymmdd(env_date_from)
    inquiry_end_date = to_yyyymmdd(env_date_to)

    # ─────────────────────────────────────
    # 2) 고정 설정값 (.env 파일에서 로드)
    # ─────────────────────────────────────
    exe_path = Config.HTS_EXE_PATH
    hts_window_name = Config.HTS_WINDOW_NAME

    # ─────────────────────────────────────
    # 3) 메인 플로우
    # ─────────────────────────────────────
    set_log_context(job="aftermarket")
    logging.info(f"자동실행대상: {user_accounts}")
    for user, account_items in user_accounts.items():
        if not account_items:
            continue

        set_log_context(job="aftermarket", user=user)
        # Open API 앱키가 있는 계좌는 HTS 없이 API로 (모든 계좌가 API면 HTS 로그인 생략)
        api_clients = {item["account"]: get_api_client(user, item["account"], read_only=is_test_mode)
                       for item in account_items}
        need_hts = any(c is None for c in api_clients.values())
        login_ok = False
        if need_hts:
            login_ok = hts_login(exe_path, user)
            if not login_ok:
                logging.error(f"[{user}] HTS 로그인 실패 — 이 사용자의 HTS 계좌 작업을 건너뜁니다 (API 계좌는 진행).")
                kill_window_by_title(hts_window_name)
        else:
            logging.info(f"[{user}] 모든 계좌가 Open API — HTS 로그인 생략")

        for item in account_items:
            account_index = item["account"]
            cycles = item.get("cycles")
            set_log_context(job="aftermarket", user=user, account=account_index)
            api_client = api_clients[account_index]
            if not api_client and not login_ok:
                continue
            both = bool(inquiry_start_date and inquiry_end_date)

            if api_client:
                try:
                    save_executions_via_api(api_client, user, account_index,
                                            inquiry_start_date if both else None, inquiry_end_date if both else None)
                except Exception as e:
                    logging.error(f"[{user}/{account_index}번] API 체결내역 조회 실패 — 이 계좌 시간외 주문을 건너뜁니다: {type(e).__name__}: {e}")
                    continue
            elif both:
                save_data_order_execution(user, account_index, inquiry_start_date, inquiry_end_date)
                order_execution_data_preprocessing(user, account_index, inquiry_start_date, inquiry_end_date)
            else:
                save_data_order_execution(user, account_index)
                order_execution_data_preprocessing(user, account_index)
            placed = hts_orders_aftermarket(
                user,
                account_index,
                is_test_mode,
                inquiry_start_date if both else None,
                inquiry_end_date if both else None,
                cycles,
                api_client=api_client,
            )

            # 절세 매매 (콘솔에서 예약한 '같은 수량 팔고 다시 사기') — 사이클을 골라 실행한 수동 작업에서는 하지 않음
            if not cycles:
                try:
                    run_tax_trades(user, account_index, is_test_mode,
                                   trade_ymd=inquiry_end_date if inquiry_start_date == inquiry_end_date else None,
                                   busy_tickers=placed or set(), api_client=api_client)
                except Exception:
                    logging.error(f"[절세매매] {user}/{account_index} 실행 실패\n{traceback.format_exc()}")

        if need_hts:
            kill_window_by_title(hts_window_name)
    set_log_context()


def main():
    """엔트리 포인트 래퍼: 여기서 예외 한 번 더 잡아서 traceback 남김"""
    register_job_pid("aftermarket")

    try:
        run_aftermarket_job(is_test_mode=False, manual=False)
    except Exception:
        logging.error("=== Exception in main_aftermarket.py::main() ===")
        logging.error(traceback.format_exc())
        raise
    finally:
        unregister_job_pid("aftermarket")


if __name__ == "__main__":
    main()
