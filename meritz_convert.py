"""
메리츠 Open API 응답 → HTS CSV 전처리 결과와 같은 모양의 DataFrame.

API 전환 동안 기존 Supabase 동기화 코드(order_execution_update_supabase 등)를 그대로 쓰기 위한 변환층.
- history_to_execution_df: 기간 주문·체결내역 → all_order_execution_processed 와 같은 컬럼 (정정·취소 건 제거까지)
- holdings_to_balance_df: 잔고 → stock_balance_processed 와 같은 컬럼
"""
import pandas as pd

from meritz_api import ASPR_TYPE_NAMES, REJECTED_STATUS, _num

EXECUTION_COLUMNS = ['주문일자', '주문No', '원No', '주문구분', '정정/취소', '종목코드', '주문수량', '주문단가',
                     '체결수량', '체결단가', '주문조건', '주문시간', '체결시간', '주문상태']
BALANCE_COLUMNS = ['종목코드', '보유수량', '현재가', '평균가', '평가손익', '수익률(%)', '평가금액(외화)', '매입금액(외화)']

# HTS 주문조건 표기 (order_execution_update_supabase 는 'LOC'/'MOC' 외에는 지정가로 본다)
_COND_NAMES = {**ASPR_TYPE_NAMES, "1": "시장가", "2": "지정가"}
_RCTF_NAMES = {"0": "", "1": "정정", "2": "취소"}
_STATUS_NAMES = {"3": "자동취소", "4": "미접수"}


def _symbol(iscd: str) -> str:
    """'SOXL.AX' → 'SOXL' (HTS 전처리와 같게 거래소 접미어 제거)."""
    return str(iscd or "").split(".")[0].strip()


def _hms(ymdh: str) -> str:
    """'YYYY-MM-DD HH:MM:SS' → 'HH:MM:SS' (빈 값이면 '')."""
    s = str(ymdh or "").strip()
    return s.split(" ")[-1] if " " in s else ""


def _status(row: dict, filled_qty: int) -> str:
    code = str(row.get("ovrs_stck_oder_stat_cls_code") or "0")
    if code in REJECTED_STATUS:
        return "거부"
    if code in _STATUS_NAMES:
        return _STATUS_NAMES[code]
    return "체결" if filled_qty else "접수"


def history_to_execution_df(rows: list[dict]) -> pd.DataFrame:
    """MeritzClient.orders_history() 원본 행 → 체결내역 전처리 결과 DataFrame.
    HTS 전처리처럼 정정된 원주문, 취소된 원주문과 취소 행 자체를 뺀다."""
    out = []
    for r in rows:
        filled = int(round(_num(r.get("cntg_dqty"))))
        d = str(r.get("oder_date") or "")
        out.append({
            "주문일자": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else d,
            "주문No": str(r.get("oder_no") or ""),
            "원No": str(r.get("orgl_oder_no") or "") if str(r.get("orgl_oder_no") or "0") != "0" else None,
            "주문구분": "매도" if str(r.get("seln_byov_clcd")) == "1" else "매수",
            "정정/취소": _RCTF_NAMES.get(str(r.get("oder_rctf_cncl_cls_code") or "0"), r.get("rctf_cncl_cls_name") or ""),
            "종목코드": _symbol(r.get("iscd")),
            "주문수량": int(round(_num(r.get("oder_dqty")))),
            "주문단가": round(_num(r.get("ovrs_stck_oder_prc")), 4),
            "체결수량": filled,
            "체결단가": round(_num(r.get("cntg_crnc_prc")), 4) if filled else 0.0,
            "주문조건": _COND_NAMES.get(str(r.get("aspr_type_code") or ""), str(r.get("aspr_type_code") or "")),
            "주문시간": _hms(r.get("oder_exec_ymdh")),
            "체결시간": _hms(r.get("cntg_ymdh")),
            "주문상태": _status(r, filled),
        })
    df = pd.DataFrame(out, columns=EXECUTION_COLUMNS)
    if df.empty:
        return df

    modified = set(df.loc[df["정정/취소"] == "정정", "원No"].dropna())
    cancelled = set(df.loc[df["정정/취소"] == "취소", "원No"].dropna())
    df = df[~df["주문No"].isin(modified | cancelled) & (df["정정/취소"] != "취소")]
    return df.reset_index(drop=True)


def holdings_to_balance_df(holdings: list[dict]) -> pd.DataFrame:
    """MeritzClient.holdings() → 보유잔고 전처리 결과 DataFrame (소수점 잔고는 제외)."""
    out = []
    for h in holdings:
        if h.get("balance_type") == "2":
            continue
        buy_amount = h["qty"] * h["avg_price"]
        out.append({
            "종목코드": h["symbol"] or _symbol(h.get("iscd")),
            "보유수량": str(int(round(h["qty"]))),   # HTS 전처리도 문자열(콤마 제거)로 둔다
            "현재가": h["current_price"],
            "평균가": h["avg_price"],
            "평가손익": h["pnl"],
            "수익률(%)": round(h["pnl"] / buy_amount * 100, 2) if buy_amount else 0.0,
            "평가금액(외화)": h["eval_amount"],
            "매입금액(외화)": round(buy_amount, 2),
        })
    return pd.DataFrame(out, columns=BALANCE_COLUMNS)
