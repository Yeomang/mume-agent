"""
저녁·시간외 작업의 HTS 주문 화면 자동화를 메리츠 Open API로 대신하는 모듈.

hts_orders_from_supabase 가 HTS 함수 대신 부를 수 있게 입출력을 맞춘다.
- unfilled_tickers_dict      ↔ hts_orders_history_save_to_csv.get_unfilled_tickers_dict
- place_orders               ↔ hts_order_sell / hts_order_buy  (반환 (성공여부, 실패내용))
- save_order_history         ↔ save_orders_history + order_history_data_preprocessing
                                (order_history_processed CSV를 같은 컬럼으로 저장)
"""
import logging
from pathlib import Path

import pandas as pd

from config import Config
from meritz_api import ASPR_TYPE_NAMES, REJECTED_STATUS, VENDOR_TO_MARKET, MeritzApiError, MeritzClient, _num
from utils import save_csv, send_telegram_message

BASE_DIR = Path(__file__).resolve().parent

# HTS 주문 화면 유형 드롭다운 순번 → API 주문 유형 (hts_order_sell/buy 와 같은 번호)
_HTS_TYPE_INDEX = {0: "LIMIT", 3: "LOC", 5: "MOC"}
_MARKET_TO_VENDOR = {m: v for v, m in VENDOR_TO_MARKET.items()}
# HTS 주문내역의 '주문유형' 표기 (지정가는 '보통')
_HTS_TYPE_NAMES = {**ASPR_TYPE_NAMES, "2": "보통", "1": "시장가"}
HISTORY_COLUMNS = ['주문#', '매매구분', '종목코드', '주문가', '주문량', '원주문', '주문시간', '주문유형', '상태', '거부사유']


def vendor_for(client: MeritzClient, symbol: str, _cache: dict = {}) -> str:
    """종목의 거래소 벤더 코드 (주문에 필요). 보유 종목이면 잔고에서, 아니면 현재가 조회로 찾는다."""
    if symbol in _cache:
        return _cache[symbol]
    vendor = ""
    try:
        vendor = next((h["vendor"] for h in client.holdings() if h["symbol"] == symbol and h["vendor"]), "")
    except MeritzApiError:
        pass
    if not vendor:
        p = client.find_price(symbol)
        vendor = _MARKET_TO_VENDOR.get(p["market"], "") if p else ""
    if not vendor:
        raise MeritzApiError(f"{symbol} 거래소를 찾지 못함 (잔고·현재가 조회 모두 실패)")
    _cache[symbol] = vendor
    return vendor


def _live_orders(rows: list[dict]) -> list[dict]:
    """당일 주문 원본 행 중 정정·취소로 대체된 원주문과 취소 행을 뺀 '현재 살아 있는 주문 행'."""
    replaced = {str(r.get("orgl_oder_no")) for r in rows
                if str(r.get("oder_rctf_cncl_cls_code") or "0") in ("1", "2") and str(r.get("orgl_oder_no") or "0") != "0"}
    return [r for r in rows
            if str(r.get("oder_rctf_cncl_cls_code") or "0") != "2" and str(r.get("oder_no")) not in replaced]


def unfilled_tickers_dict(client: MeritzClient) -> dict:
    """현재 미체결 주문이 있는 종목별 매도/매수 여부. {"TQQQ": {"sell": True, "buy": False}, ...}
    조회가 실패하면 예외 (호출부가 '확인 못 함'을 '미체결 없음'으로 오인하지 않게 — HTS 함수와 같은 약속)."""
    out: dict = {}
    for r in _live_orders(client.orders_today(fill="0")):
        if str(r.get("ovrs_stck_oder_stat_cls_code") or "0") != "0":
            continue   # 거부·자동취소·미접수는 살아 있는 주문이 아님
        remaining = _num(r.get("oder_able_qty"))
        if remaining <= 0:
            remaining = _num(r.get("odqt")) - _num(r.get("cntg_qty"))
        if remaining <= 0:
            continue
        sym = r.get("ovrs_stck_symb_iscd") or str(r.get("iscd") or "").split(".")[0]
        side = "sell" if str(r.get("seln_byov_clcd")) == "1" else "buy"
        out.setdefault(sym, {"sell": False, "buy": False})[side] = True
    logging.info(f"[API] 미체결 종목: {out}")
    return out


def place_orders(client: MeritzClient, selected_user, account_index, ticker: str, side: str, orders: list[dict],
                 order_type_index: int | None = None, is_test_mode: bool = False,
                 result: dict | None = None) -> tuple[bool, str]:
    """주문 목록을 API로 낸다. side "SELL"/"BUY".
    orders 의 각 항목은 HTS 함수와 같은 모양 {"quantity", "price", "order_type_index"(매도)}; 매수는 order_type_index 인자를 쓴다.
    테스트 모드면 보낼 내용만 로그로 남기고 주문하지 않는다.
    result 를 주면 {"order_nos": 접수된 주문번호 목록, "uncertain": 응답이 없어 접수 여부를 모르는 주문이 있었는지}를 채운다
    (uncertain 이면 호출부는 같은 주문을 다시 내면 안 된다).
    반환: (하나라도 접수됐는지 — 모두 실패면 False, 실패 내용 문자열)."""
    label = "매도" if side == "SELL" else "매수"
    if result is not None:
        result.setdefault("order_nos", [])
        result.setdefault("uncertain", False)
    logging.info(f">>>>> [API] {ticker} {label} 주문 {len(orders)}건 시작{' (테스트 모드 — 주문 안 함)' if is_test_mode else ''} <<<<<")
    failed = []
    try:
        vendor = vendor_for(client, ticker)
    except Exception as e:
        reason = f"거래소 확인 실패: {e}"
        logging.error(f"[API] {ticker} {label} 전체 실패 — {reason}")
        failed = [{"quantity": o.get("quantity"), "price": o.get("price"), "reason": reason} for o in orders]
        vendor = None

    if vendor:
        for o in orders:
            qty = int(o.get("quantity") or 0)
            oti = o.get("order_type_index", order_type_index)
            otype = _HTS_TYPE_INDEX.get(oti)
            price = None if otype == "MOC" else o.get("price")
            desc = f"{label} {ticker} {otype or oti} {qty}주 @ {'시장가' if otype == 'MOC' else f'${price}'}"
            if not otype:
                failed.append({"quantity": qty, "price": o.get("price"), "reason": f"알 수 없는 주문 유형 {oti}"})
                continue
            if is_test_mode:
                logging.info(f"[API 테스트] 보낼 주문: {desc} (거래소 {vendor})")
                continue
            try:
                order_no = client.place_order(side, ticker, vendor, otype, qty, float(price) if price is not None else None)
                logging.info(f"[API] 주문 접수: {desc} → 주문번호 {order_no}")
                if result is not None:
                    result["order_nos"].append(order_no)
            except MeritzApiError as e:
                logging.warning(f"[API] 주문 실패: {desc} — {e}")
                failed.append({"quantity": qty, "price": o.get("price"), "reason": e.rsp_msg or str(e)})
            except Exception as e:
                # 네트워크 오류 등 — 접수됐는지 알 수 없다. 재전송하지 않고 주문내역 확인을 요청한다.
                logging.error(f"[API] 주문 결과 불확실: {desc} — {type(e).__name__}: {e}")
                if result is not None:
                    result["uncertain"] = True
                failed.append({"quantity": qty, "price": o.get("price"),
                               "reason": f"응답 없음({type(e).__name__}) — 접수 여부 주문내역 확인 필요"})

    if failed:
        lines = [f"  ${f['price']} x {f['quantity']}주 ({f['reason']})" for f in failed]
        try:
            send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                                  f"⚠️ [{selected_user} | {account_index}번 계좌] {ticker} 일부 {label} 주문 실패 (API)\n" + "\n".join(lines))
        except Exception:
            pass
    detail = "; ".join(f"${f['price']} x {f['quantity']}주 ({f['reason']})" for f in failed)
    logging.info(f">>>>> [API] {ticker} {label} 주문 완료 (실패 {len(failed)}건) <<<<<")
    return (len(failed) < len(orders)), detail


def _hms(ymdh) -> str:
    s = str(ymdh or "").strip()
    return s.split(" ")[-1] if " " in s else s


def _status_name(r: dict) -> str:
    code = str(r.get("ovrs_stck_oder_stat_cls_code") or "0")
    if code in REJECTED_STATUS:
        return "거부"
    return {"3": "자동취소", "4": "미접수"}.get(code, "체결" if _num(r.get("cntg_qty")) > 0 else "접수")


def save_order_history(client: MeritzClient, selected_user, account_index, data_dir: Path | None = None) -> pd.DataFrame:
    """당일 주문내역을 HTS 주문체결 탭 전처리 결과(order_history_processed)와 같은 컬럼으로 저장하고 돌려준다.
    정정·취소된 주문은 빼고(HTS 전처리와 같음), 거부는 '상태'='거부'와 '거부사유'를 남긴다."""
    rows = _live_orders(client.orders_today(fill="0"))
    out = []
    for r in rows:
        aspr = str(r.get("aspr_type_code") or "")
        out.append({
            "주문#": str(r.get("oder_no") or ""),
            "매매구분": "매도" if str(r.get("seln_byov_clcd")) == "1" else "매수",
            "종목코드": r.get("ovrs_stck_symb_iscd") or str(r.get("iscd") or "").split(".")[0],
            "주문가": round(_num(r.get("ovrs_stck_oder_prc")), 4),
            "주문량": int(round(_num(r.get("odqt")))),
            "원주문": str(r.get("orgl_oder_no") or "") if str(r.get("orgl_oder_no") or "0") != "0" else "",
            "주문시간": _hms(r.get("oder_exec_ymdh")),
            "주문유형": _HTS_TYPE_NAMES.get(aspr, aspr),
            "상태": _status_name(r),
            "거부사유": r.get("ovrs_stck_rfus_reas") or "",
        })
    df = pd.DataFrame(out, columns=HISTORY_COLUMNS)
    root = Path(data_dir) if data_dir else BASE_DIR / "data"
    save_csv(df, str(root / "order_history_processed"), f"order_history_processed_{selected_user}_{account_index}.csv")
    logging.info(f"[API] 당일 주문내역 {len(df)}건\n{df}")
    return df


# 호가유형코드(조회) → 주문구분코드(취소 요청에 원주문 것을 그대로 넣음)
_ASPR_TO_CLS = {"1": "05", "2": "01", "4": "31", "5": "32", "6": "33", "7": "34"}


def cancel_all_unfilled(client: MeritzClient, selected_user, account_index, is_test_mode: bool = False) -> tuple[bool, str]:
    """미체결 주문 일괄 취소 (hts_cancel_orders 와 같은 반환: (성공, "" | "미체결 주문 없음" | 실패내용)).
    조회가 실패하면 (False, 사유)."""
    try:
        rows = _live_orders(client.orders_today(fill="0"))
    except Exception as e:
        return False, f"당일 주문내역 조회 실패: {e}"
    targets = []
    for r in rows:
        if str(r.get("ovrs_stck_oder_stat_cls_code") or "0") != "0":
            continue
        qty = int(_num(r.get("oder_able_qty")))
        if qty > 0:
            targets.append((r, qty))
    if not targets:
        logging.info(f"[API] {selected_user}/{account_index}번 미체결 주문 없음")
        return True, "미체결 주문 없음"

    failed = []
    for r, qty in targets:
        sym = r.get("ovrs_stck_symb_iscd") or str(r.get("iscd") or "").split(".")[0]
        desc = f"#{r.get('oder_no')} {sym} {'매도' if str(r.get('seln_byov_clcd')) == '1' else '매수'} {qty}주 @ {r.get('ovrs_stck_oder_prc')}"
        cls = _ASPR_TO_CLS.get(str(r.get("aspr_type_code") or ""))
        if not cls:
            failed.append(f"{desc} (알 수 없는 호가유형 {r.get('aspr_type_code')})")
            continue
        if is_test_mode:
            logging.info(f"[API 테스트] 취소할 주문: {desc}")
            continue
        try:
            no = client.cancel_order(str(r.get("oder_date")), str(r.get("oder_no")), cls, qty)
            logging.info(f"[API] 취소 접수: {desc} → 취소번호 {no}")
        except Exception as e:
            logging.warning(f"[API] 취소 실패: {desc} — {e}")
            failed.append(f"{desc} ({e})")
    if failed:
        return False, f"{len(failed)}/{len(targets)}건 취소 실패: " + "; ".join(failed)[:500]
    return True, ""


def cancel_orders(client: MeritzClient, order_nos) -> tuple[bool, str]:
    """주어진 주문번호 가운데 아직 살아 있는(취소 가능 수량이 남은) 주문만 취소한다.
    다른 주문(같은 작업이 낸 보충매수 등)은 건드리지 않는다 — HTS 일괄취소와 다른 점."""
    wanted = {str(n) for n in order_nos if str(n)}
    if not wanted:
        return True, "취소할 주문 없음"
    try:
        rows = _live_orders(client.orders_today(fill="0"))
    except Exception as e:
        return False, f"당일 주문내역 조회 실패: {e}"
    failed, done = [], 0
    for r in rows:
        if str(r.get("oder_no")) not in wanted or str(r.get("ovrs_stck_oder_stat_cls_code") or "0") != "0":
            continue
        qty = int(_num(r.get("oder_able_qty")))
        if qty <= 0:
            continue
        cls = _ASPR_TO_CLS.get(str(r.get("aspr_type_code") or ""))
        try:
            if not cls:
                raise MeritzApiError(f"알 수 없는 호가유형 {r.get('aspr_type_code')}")
            client.cancel_order(str(r.get("oder_date")), str(r.get("oder_no")), cls, qty)
            done += 1
            logging.info(f"[API] 취소 접수: #{r.get('oder_no')} {qty}주")
        except Exception as e:
            failed.append(f"#{r.get('oder_no')} ({e})")
    if failed:
        return False, "취소 실패: " + "; ".join(failed)
    return True, f"{done}건 취소"
