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


def _balance_paths(root: Path, user: str, account_index: int) -> tuple[Path, Path]:
    return (root / "stock_balance_processed" / f"stock_balance_processed_{user}_{account_index}.csv",
            root / "foreign_deposit_raw" / f"foreign_deposit_raw_{user}_{account_index}.csv")


def _fetch_balance(client: MeritzClient):
    logging.info(">>>>> [API] 보유잔고·외화예수금 조회 <<<<<")
    df_bal = holdings_to_balance_df(client.holdings())
    logging.info(f"[API] 보유잔고\n{df_bal}")
    return df_bal, client.currencies()


def _write_balance(df_bal, currencies, bal_path: Path, fx_path: Path) -> None:
    save_csv(df_bal, str(bal_path.parent), bal_path.name)
    fx_path.parent.mkdir(parents=True, exist_ok=True)
    with open(fx_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["통화", "외화예수금", "외화추정예수금", "기준환율", "원화평가금액(\\)"])
        for c in currencies:
            w.writerow([c["currency"], f"{c['deposit']:.2f}", f"{c['est_deposit']:.2f}",
                        f"{c['exchange_rate']:.2f}", f"{c['krw_value']:.0f}"])
    logging.info(f"[API] 외화예수금 {[(c['currency'], c['est_deposit']) for c in currencies]} → {fx_path}")


def save_balance_via_api(client: MeritzClient, user: str, account_index: int, data_dir: Path | None = None) -> None:
    """보유잔고·외화예수금만 API로 받아 HTS 경로와 같은 CSV로 저장 (저녁 작업용 — HTS [6104] 저장 대신).
    실패하면 예외, 예전 파일은 먼저 지워 주문 판단에 묵은 잔고를 쓰지 않게 한다."""
    root = Path(data_dir) if data_dir else BASE_DIR / "data"
    bal_path, fx_path = _balance_paths(root, user, account_index)
    for p in (bal_path, fx_path):
        p.unlink(missing_ok=True)
    df_bal, currencies = _fetch_balance(client)
    _write_balance(df_bal, currencies, bal_path, fx_path)


def save_executions_via_api(client: MeritzClient, user: str, account_index: int,
                            inquiry_start_date: str | None = None, inquiry_end_date: str | None = None,
                            data_dir: Path | None = None) -> None:
    """체결내역만 API로 받아 HTS 경로와 같은 CSV로 저장 (시간외 작업용 — HTS [6114] 저장·전처리 대신)."""
    start = inquiry_start_date or _yesterday()
    end = inquiry_end_date or _yesterday()
    root = Path(data_dir) if data_dir else BASE_DIR / "data"
    exec_dir = root / "all_order_execution_processed"
    exec_name = f"all_order_execution_processed_{user}_{account_index}_{start}-{end}.csv"
    (exec_dir / exec_name).unlink(missing_ok=True)
    logging.info(f">>>>> [API] 체결내역 조회 {start}~{end} <<<<<")
    df_exec = history_to_execution_df(client.orders_history(start, end))
    logging.info(f"[API] 주문·체결 {len(df_exec)}건 (정정·취소 제외)\n{df_exec}")
    save_csv(df_exec, str(exec_dir), exec_name)


def collect_account_via_api(client: MeritzClient, user: str, account_index: int,
                            inquiry_start_date: str | None = None, inquiry_end_date: str | None = None,
                            data_dir: Path | None = None) -> None:
    """체결내역·보유잔고·외화예수금을 API로 받아 HTS 경로와 같은 CSV로 저장한다 (아침 작업용).
    하나라도 실패하면 예외 — 일부만 저장된 채로 Supabase에 반영되지 않게 (예전 파일은 먼저 지움)."""
    start = inquiry_start_date or _yesterday()
    end = inquiry_end_date or _yesterday()
    root = Path(data_dir) if data_dir else BASE_DIR / "data"

    exec_dir = root / "all_order_execution_processed"
    exec_name = f"all_order_execution_processed_{user}_{account_index}_{start}-{end}.csv"
    bal_path, fx_path = _balance_paths(root, user, account_index)
    for p in (exec_dir / exec_name, bal_path, fx_path):
        p.unlink(missing_ok=True)

    # 세 가지를 모두 받은 뒤에 저장 — 중간에 실패하면 아무 파일도 남기지 않는다
    logging.info(f">>>>> [API] 체결내역 조회 {start}~{end} <<<<<")
    df_exec = history_to_execution_df(client.orders_history(start, end))
    logging.info(f"[API] 주문·체결 {len(df_exec)}건 (정정·취소 제외)\n{df_exec}")
    df_bal, currencies = _fetch_balance(client)

    save_csv(df_exec, str(exec_dir), exec_name)
    _write_balance(df_bal, currencies, bal_path, fx_path)


# ─────────────────────────────────────
# 일별 계좌수익률 (HTS [2363] 대신)
# ─────────────────────────────────────

_MAX_FILL_DAYS = 14   # 이보다 오래 비면 직전 값으로 채우지 않고 오늘만 (몇 주씩 같은 값으로 채우면 차트가 거짓이 됨)
_NOT_CASHFLOW_WORDS = ("세금", "배당", "이자", "이용료", "환전")   # 입금·출금이 이름에 있어도 수익·내부 이동인 것


def is_cashflow(tx: dict) -> bool:
    """거래내역 한 줄이 계좌 밖과의 입출금인지 (외화대체입금·외화대체출금·전자계좌출금 등).
    배당·이용료·세금·환전·RP·매매는 입출금이 아님 — 2026년 실계좌 HTS 입출금 3건과 같게 맞춘 규칙."""
    name = str(tx.get("smcd_name") or "")
    if str(tx.get("cncl_yn") or "N") == "Y":
        return False
    if str(tx.get("tr_type_code") or "") not in ("01", "02"):
        return False
    if not ("입금" in name or "출금" in name):
        return False
    return not any(w in name for w in _NOT_CASHFLOW_WORDS)


def cashflow_by_date(transactions: list[dict]) -> dict[str, float]:
    """{'YYYY-MM-DD': 원화 입출금 합 (입금 +, 출금 −)}."""
    out: dict[str, float] = {}
    for t in transactions:
        if not is_cashflow(t):
            continue
        d = str(t.get("tr_date") or "")
        if len(d) != 8:
            continue
        key = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        amt = float(t.get("tr_amt") or 0)
        out[key] = out.get(key, 0.0) + (amt if str(t.get("io_cls_code")) == "1" else -amt)
        logging.info(f"[API] 입출금 {key} {t.get('smcd_name')} {'+' if str(t.get('io_cls_code')) == '1' else '-'}{amt:,.0f}원")
    return out


def _last_daily_return(user: str, account_index: int) -> tuple[str, float] | None:
    """Supabase에 저장된 이 계좌의 마지막 (날짜, 계좌평가액). 없으면 None. 조회 실패는 예외."""
    from supabase_client import get_supabase_client
    from automation_target_store import get_auth_user_id_for, get_account_id_for
    sb = get_supabase_client()
    uid, aid = get_auth_user_id_for(user), get_account_id_for(user, account_index)
    if sb is None or not uid or not aid:
        raise RuntimeError("Supabase 또는 계좌 정보를 찾지 못함")
    res = (sb.table("account_daily_return").select("snapshot_date, account_value_krw")
           .eq("auth_user_id", uid).eq("account_id", aid).order("snapshot_date", desc=True).limit(1).execute())
    if not res.data:
        return None
    return str(res.data[0]["snapshot_date"])[:10], float(res.data[0].get("account_value_krw") or 0)


def save_daily_return_via_api(client: MeritzClient, user: str, account_index: int,
                              today: dt.date | None = None, last: tuple[str, float] | None | bool = False,
                              data_dir: Path | None = None) -> Path:
    """일별 계좌수익률을 HTS [2363] CSV와 같은 모양(일자·계좌평가액·매매금액·입출금액, 원화)으로 저장한다
    → daily_return_update_supabase.sync_daily_return_to_db 가 그대로 올린다.

    HTS는 주말까지 모든 날짜 값을 주지만 API는 조회한 순간의 값뿐이라:
    - 오늘: 계좌평가액 = 자산평가 조회 aset_vltn_amt (HTS 당일 값과 원 단위까지 같았음)
    - 마지막 저장일 ~ 어제의 빈 날: 직전 저장 값을 그대로 (작업이 안 도는 일·월 — 미국장이 없어 환율 차이 정도)
      (콘솔 총자산은 날짜별로 모든 계좌를 더하므로 한 계좌만 비면 그날 총자산이 꺼져 보인다)
    - 입출금액: 거래내역의 실제 날짜(tr_date)로, 마지막 저장일 것도 다시 계산 (그날 아침 이후 입출금 반영)
    - 매매금액: 그날 주문의 체결금액 합 × 지금 환율 (화면 표시용 근사 — HTS는 그날 환율)
    last: 테스트용 — 주면 Supabase 조회 대신 씀 (None = 저장된 값 없음).
    """
    today = today or dt.date.today()
    root = Path(data_dir) if data_dir else BASE_DIR / "data"
    path = root / "daily_return_raw" / f"daily_return_raw_{user}_{account_index}.csv"
    path.unlink(missing_ok=True)   # 중간에 실패하면 예전 파일이 이번 결과로 올라가지 않게
    if last is False:
        last = _last_daily_return(user, account_index)
    start = today
    if last:
        last_date = dt.date.fromisoformat(last[0])
        if last_date > today:
            raise RuntimeError(f"저장된 마지막 날짜({last[0]})가 오늘보다 뒤")
        if (today - last_date).days <= _MAX_FILL_DAYS:
            start = last_date
        else:
            logging.warning(f"[API] 일별 수익률 마지막 저장일 {last[0]}이 {_MAX_FILL_DAYS}일보다 오래돼 빈 날을 채우지 않고 오늘만 저장")
    s8, e8 = start.strftime("%Y%m%d"), today.strftime("%Y%m%d")

    value_now = float(client.valuation().get("aset_vltn_amt") or 0)
    if value_now <= 0:
        raise RuntimeError("자산평가 조회 결과가 0 — 저장하지 않음")
    flows = cashflow_by_date(client.transactions(s8, e8))
    rate = next((c["exchange_rate"] for c in client.currencies() if c["currency"] == "USD"), 0.0)
    trade_usd: dict[str, float] = {}
    for _, r in history_to_execution_df(client.orders_history(s8, e8)).iterrows():
        if int(r["체결수량"] or 0):
            trade_usd[r["주문일자"]] = trade_usd.get(r["주문일자"], 0.0) + abs(int(r["체결수량"])) * float(r["체결단가"])

    rows = []
    d = start
    while d <= today:
        key = d.isoformat()
        if d == today:
            value = value_now
        else:
            value = last[1]   # 마지막 저장일은 그 값 그대로, 그 뒤 빈 날은 직전 값
        rows.append([key, f"{value:.0f}", f"{trade_usd.get(key, 0.0) * rate:.0f}", f"{flows.get(key, 0.0):.0f}"])
        d += dt.timedelta(days=1)

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["일자", "계좌평가액", "매매금액", "입출금액"])
        w.writerows(rows)
    logging.info(f"[API] 일별 계좌수익률 {len(rows)}일 ({rows[0][0]}~{rows[-1][0]}) → {path}\n{rows}")
    return path
