"""
아침 작업의 HTS 화면 수집(CSV 저장 + 전처리)을 메리츠 Open API로 대신하는 모듈.

HTS 경로와 **같은 파일에 같은 모양으로** 써서, 뒤의 Supabase 동기화 코드는 그대로 쓴다.
- data/all_order_execution_processed/all_order_execution_processed_{user}_{acc}_{시작}-{끝}.csv
- data/stock_balance_processed/stock_balance_processed_{user}_{acc}.csv
- data/foreign_deposit_raw/foreign_deposit_raw_{user}_{acc}.csv  (통화·외화예수금·외화추정예수금·기준환율·원화평가금액)

앱키가 있는 계좌만 API로 처리한다 (get_api_client 가 None 이면 HTS 경로).
"""
import csv
import datetime as dt
import logging
import os
from pathlib import Path

from meritz_api import MeritzClient
from meritz_convert import history_to_execution_df, holdings_to_balance_df
from utils import save_csv

BASE_DIR = Path(__file__).resolve().parent


def get_api_client(user: str, account_index: int, read_only: bool = True) -> MeritzClient | None:
    """그 계좌의 Open API 클라이언트. 앱키가 없으면 None.

    앱키 위치: Windows 자격 증명 관리자(secrets_manager.set_api_credentials) 우선,
    없으면 .env 의 MERITZ_APP_KEY/MERITZ_APP_SECRET — 이때는 MERITZ_ACCOUNT("사용자:계좌순번")가
    이 계좌와 같을 때만 쓴다 (다른 계좌 앱키로 조회해 엉뚱한 계좌 데이터를 반영하지 않게).
    """
    creds = None
    try:
        from secrets_manager import get_api_credentials
        creds = get_api_credentials(user, account_index)
    except Exception:
        pass   # keyring 없는 환경(macOS 개발 등)
    if not creds:
        key, secret = os.getenv("MERITZ_APP_KEY", ""), os.getenv("MERITZ_APP_SECRET", "")
        if key and secret and os.getenv("MERITZ_ACCOUNT", "").strip() == f"{user}:{int(account_index)}":
            creds = (key, secret)
    if not creds:
        return None
    return MeritzClient(creds[0], creds[1], read_only=read_only)


def _yesterday() -> str:
    return (dt.date.today() - dt.timedelta(days=1)).strftime("%Y%m%d")


def collect_account_via_api(client: MeritzClient, user: str, account_index: int,
                            inquiry_start_date: str | None = None, inquiry_end_date: str | None = None,
                            data_dir: Path | None = None) -> None:
    """체결내역·보유잔고·외화예수금을 API로 받아 HTS 경로와 같은 CSV로 저장한다.
    하나라도 실패하면 예외 — 일부만 저장된 채로 Supabase에 반영되지 않게 (예전 파일은 먼저 지움)."""
    start = inquiry_start_date or _yesterday()
    end = inquiry_end_date or _yesterday()
    root = Path(data_dir) if data_dir else BASE_DIR / "data"

    exec_dir = root / "all_order_execution_processed"
    exec_name = f"all_order_execution_processed_{user}_{account_index}_{start}-{end}.csv"
    bal_dir = root / "stock_balance_processed"
    bal_name = f"stock_balance_processed_{user}_{account_index}.csv"
    fx_dir = root / "foreign_deposit_raw"
    fx_path = fx_dir / f"foreign_deposit_raw_{user}_{account_index}.csv"
    for p in (exec_dir / exec_name, bal_dir / bal_name, fx_path):
        p.unlink(missing_ok=True)

    # 세 가지를 모두 받은 뒤에 저장 — 중간에 실패하면 아무 파일도 남기지 않는다
    logging.info(f">>>>> [API] 체결내역 조회 {start}~{end} <<<<<")
    df_exec = history_to_execution_df(client.orders_history(start, end))
    logging.info(f"[API] 주문·체결 {len(df_exec)}건 (정정·취소 제외)\n{df_exec}")
    logging.info(">>>>> [API] 보유잔고·외화예수금 조회 <<<<<")
    df_bal = holdings_to_balance_df(client.holdings())
    logging.info(f"[API] 보유잔고\n{df_bal}")
    currencies = client.currencies()

    save_csv(df_exec, str(exec_dir), exec_name)
    save_csv(df_bal, str(bal_dir), bal_name)
    fx_dir.mkdir(parents=True, exist_ok=True)
    with open(fx_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["통화", "외화예수금", "외화추정예수금", "기준환율", "원화평가금액(\\)"])
        for c in currencies:
            w.writerow([c["currency"], f"{c['deposit']:.2f}", f"{c['est_deposit']:.2f}",
                        f"{c['exchange_rate']:.2f}", f"{c['krw_value']:.0f}"])
    logging.info(f"[API] 외화예수금 {[(c['currency'], c['est_deposit']) for c in currencies]} → {fx_path}")
