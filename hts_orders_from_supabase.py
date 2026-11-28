"""
Supabase에서 주문 데이터를 읽어 HTS 매도/매수 주문을 실행하는 모듈.
기존 hts_orders_from_gspread.py를 Supabase 기반으로 대체.
"""
from utils import (
    send_telegram_message,
    is_trading_day_today,
    is_after_regular_session,
    is_aftermarket_open,
    load_csv_if_exists,
)
from hts_order_buy import hts_order_buy
from hts_order_sell import hts_order_sell
from config import Config
from supabase_client import get_supabase_client, supabase_fetch_all
import logging
import traceback
import httpx
import yfinance as yf
from hts_orders_history_save_to_csv import save_orders_history, get_unfilled_tickers_dict
from order_history_data_preprocessing import order_history_data_preprocessing
from tax_trades_store import has_tax_trade, avg_and_pnl_text
from api_orders import (unfilled_tickers_dict as api_unfilled_tickers_dict, place_orders as api_place_orders,
                        save_order_history as api_save_order_history)
import datetime as _dt
from datetime import timezone as _tz, timedelta as _td
import json
import os

# 이미 알린 거부 주문 기록 — 같은 날 저녁 작업을 다시 돌려도 그 전에 거부된 주문은 다시 알리지 않는다
_REJECTED_ALERTED_FILE = './data/rejected_alerted.json'
_REJECTED_ALERTED_KEEP_HOURS = 36  # 주문번호는 날마다 새로 매겨지므로 하루 반만 기억


def _rejected_order_key(selected_user, account_index, row) -> str:
    """거부 주문 한 건의 식별 키 (주문번호 + 내용)."""
    return "|".join(str(v) for v in (
        selected_user, account_index, row.get('주문#', ''), row.get('주문시간', ''),
        row.get('종목코드', ''), row.get('매매구분', ''), row.get('주문가', ''), row.get('주문량', ''),
    ))


def _filter_new_rejections(selected_user, account_index, df_rejected):
    """처음 보는 거부 주문만 남기고, 남긴 것은 '알림' 기록에 넣는다.
    기록 파일을 읽거나 쓰지 못하면 거부 주문 전체를 그대로 돌려준다 (알림이 빠지는 것보다 중복이 낫다)."""
    now = _dt.datetime.now()
    try:
        with open(_REJECTED_ALERTED_FILE, encoding='utf-8') as f:
            alerted = json.load(f)
    except FileNotFoundError:
        alerted = {}
    except Exception as e:
        logging.warning(f"[거부알림] 기록 파일을 읽지 못해 모두 알림: {e}")
        return df_rejected
    cutoff = now - _td(hours=_REJECTED_ALERTED_KEEP_HOURS)
    alerted = {k: t for k, t in alerted.items() if _dt.datetime.fromisoformat(t) >= cutoff}

    keys = [_rejected_order_key(selected_user, account_index, row) for _, row in df_rejected.iterrows()]
    is_new = [k not in alerted for k in keys]
    for k, new in zip(keys, is_new):
        if new:
            alerted[k] = now.isoformat(timespec='seconds')
    try:
        os.makedirs(os.path.dirname(_REJECTED_ALERTED_FILE), exist_ok=True)
        with open(_REJECTED_ALERTED_FILE, 'w', encoding='utf-8') as f:
            json.dump(alerted, f, ensure_ascii=False, indent=1)
    except Exception as e:
        logging.warning(f"[거부알림] 기록 파일 저장 실패: {e}")
    return df_rejected[is_new]



def _get_aftermarket_price(ticker: str) -> float | None:
    """yfinance로 현재 애프터마켓/정규장 가격 조회.

    주의: fast_info.last_price는 장 시작 전/주말 등 시세 갱신 전 구간에서
    직전 종가를 그대로 반환하는 경우가 있다 (실시간가 아님). HTS 잔고 CSV의
    실제 브로커 시세를 구할 수 있으면 _get_live_price()에서 이 함수보다
    우선 사용한다.
    """
    try:
        t = yf.Ticker(ticker)
        info = t.fast_info if hasattr(t, "fast_info") else t.info
        price = getattr(info, "last_price", None) or info.get("regularMarketPrice")
        return float(price) if price else None
    except Exception as e:
        logging.warning(f"[aftermarket] {ticker} 현재가 조회 실패: {e}")
        return None


def _get_live_price(ticker: str, hts_current_price=None) -> float | None:
    """실시간가를 구한다. HTS 잔고 CSV의 실제 브로커 시세(hts_current_price)가
    있으면 그것을 우선 사용하고, 없으면(신규 사이클 등 CSV에 값이 없는 경우)
    yfinance(_get_aftermarket_price)로 폴백한다.

    HTS CSV 값은 브로커가 직접 내려준 잔고 기준 현재가라서, 장 시작 전/주말
    등의 구간에서 직전 종가를 반환할 수 있는 yfinance fast_info보다 신뢰도가
    높다.
    """
    try:
        if hts_current_price not in (None, "", 0, "0"):
            price = float(hts_current_price)
            if price > 0:
                return price
    except (TypeError, ValueError):
        pass
    return _get_aftermarket_price(ticker)


def _convert_orders_for_aftermarket(sell_orders, buy_orders, ticker, hts_current_price=None):
    """장 마감 후: LOC/MOC 주문을 지정가로 변환.

    - LOC매도(3) → 지정가매도(0), 같은 가격 유지
    - MOC매도(5) → 지정가매도(0), 현재가 × 0.97
    - LOC매수(3) → 지정가매수(0), 현재가 × 1.03
    - 지정가매도(0) → 변경 없음
    """
    current_price = _get_live_price(ticker, hts_current_price)
    if current_price is None:
        logging.warning(f"[aftermarket] {ticker} 현재가를 조회할 수 없어 LOC/MOC 주문을 변환할 수 없습니다.")
        return sell_orders, buy_orders, 0  # 변환 실패 → 원본 그대로 (HTS에서 거부될 수 있음)

    logging.info(f"[aftermarket] {ticker} 현재가: ${current_price:.2f}")

    new_sell_orders = []
    for o in sell_orders:
        oti = o.get("order_type_index", 0)
        if oti == 5:  # MOC → 지정가, 현재가 × 0.97
            new_price = round(current_price * 0.97, 2)
            logging.info(f"[aftermarket] MOC매도 → 지정가매도 @ ${new_price:.2f} (현재가×0.97)")
            new_sell_orders.append({**o, "order_type_index": 0, "price": new_price})
        elif oti == 3:  # LOC → 지정가, 같은 가격
            logging.info(f"[aftermarket] LOC매도 → 지정가매도 @ ${o['price']}")
            new_sell_orders.append({**o, "order_type_index": 0})
        else:
            new_sell_orders.append(o)

    new_buy_orders = []
    buy_price_override = round(current_price * 1.03, 2)
    for o in buy_orders:
        new_buy_orders.append({**o, "price": buy_price_override})
    if new_buy_orders:
        logging.info(f"[aftermarket] 매수 가격 → 지정가 ${buy_price_override:.2f} (현재가×1.03)")

    return new_sell_orders, new_buy_orders, 0  # order_type_index for buy = 0 (지정가)


def _get_active_cycles(sb, selected_user, account_index, auth_user_ids=None, cycles=None):
    """cycle_master에서 활성 사이클 목록 조회"""
    from automation_target_store import get_auth_user_ids
    uids = auth_user_ids or get_auth_user_ids()
    res = supabase_fetch_all(
        lambda s, e: sb.table("cycle_master")
        .select("id, cycle_seq, status, method, stock_code, principal, split_count, target_rate, dip_buy_rate, max_drop_rate, start_date")
        .in_("status", ["진행중", "시작전"])
        .in_("auth_user_id", uids)
        .eq("user_name", selected_user)
        .eq("account_index", account_index)
        .eq("broker", "메리츠")
        .order("cycle_seq", desc=False)
        .range(s, e)
        .execute()
    )
    rows = res.data or []
    if cycles is not None:
        rows = [r for r in rows if r["cycle_seq"] in cycles]
    return rows


def _record_order_status(cycle_id: int, orders: list):
    """콘솔에 주문 상태를 기록한다."""
    console_url = Config.CONSOLE_URL.rstrip("/") if Config.CONSOLE_URL else ""
    agent_key = Config.HTS_AGENT_KEY
    if not console_url:
        return
    headers = {"X-Agent-Key": agent_key} if agent_key else {}
    try:
        httpx.post(
            f"{console_url}/api/order-status",
            json={"cycle_id": cycle_id, "orders": orders},
            headers=headers,
            timeout=10.0,
        )
    except Exception as e:
        logging.warning(f"[order-status] 기록 실패: {e}")


def _trigger_recompute_with_live_price(cycle_id: int, ticker: str):
    """저녁 매수주문 직전, 프리장 실시간가로 콘솔 recompute를 재트리거한다.

    아침 recompute 때 박힌 current_price는 정규장 종가에 고정돼 있어
    저녁 주문 시점(프리장)의 실제 가격과 크게 어긋날 수 있다 (특히 3배 레버리지 ETF).
    큰수매수가(dip_buy_price)가 실시간가를 반영해야 평단LOC/별%LOC 매수가
    현재가와 너무 벌어져 주문거부되는 것을 안전장치가 제대로 막아낸다.

    가격 조회나 recompute 호출이 실패해도 조용히 넘어가 기존 computed를 그대로 쓴다
    (저녁 job 전체가 이 단계 때문에 중단되면 안 됨).
    """
    live_price = None
    try:
        info = yf.Ticker(ticker).info
        live_price = info.get("preMarketPrice") or info.get("regularMarketPrice")
    except Exception as e:
        logging.warning(f"[recompute] {ticker} 실시간가 조회 실패, 기존 computed 사용: {e}")
        return

    if not live_price or float(live_price) <= 0:
        logging.info(f"[recompute] {ticker} 실시간가 없음 → recompute 재트리거 스킵, 기존 computed 사용")
        return

    console_url = Config.CONSOLE_URL.rstrip("/") if Config.CONSOLE_URL else ""
    agent_key = Config.HTS_AGENT_KEY
    if not console_url:
        return
    headers = {"X-Agent-Key": agent_key} if agent_key else {}
    try:
        resp = httpx.post(
            f"{console_url}/recompute/{cycle_id}",
            params={"current_price": float(live_price)},
            headers=headers,
            timeout=60.0,
        )
        resp.raise_for_status()
        logging.info(f"[recompute] 사이클 {cycle_id} 실시간가(${live_price}) 기준 재계산 완료")
    except Exception as e:
        logging.warning(f"[recompute] 사이클 {cycle_id} 실시간가 재계산 실패, 기존 computed 사용: {e}")


def _get_latest_computed(sb, cycle_id):
    """cycle_trades_latest에서 최신 computed JSON 조회, cycle_trades에서 갱신 시각 조회.

    cycle_trades_latest는 VIEW이므로 updated_at 컬럼이 없음.
    computed 갱신 시각은 cycle_trades.computed_updated_at 에서 가져온다.
    컬럼이 아직 없거나 조회 실패 시 현재 시각을 반환(신선한 것으로 간주)하여 주문을 차단하지 않는다.
    """
    res = sb.table("cycle_trades_latest").select("computed").eq("cycle_id", cycle_id).execute()
    computed = res.data[0].get("computed") or {} if res.data else {}

    updated_at = None
    try:
        ts_res = (
            sb.table("cycle_trades")
            .select("computed_updated_at")
            .eq("cycle_id", cycle_id)
            .order("id", desc=True)
            .limit(1)
            .execute()
        )
        if ts_res.data:
            updated_at = ts_res.data[0].get("computed_updated_at")
    except Exception:
        pass

    # 갱신 시각을 알 수 없고 computed 데이터가 있으면 현재 시각 반환 (신선한 것으로 간주)
    if updated_at is None and computed:
        import datetime as _now_dt
        updated_at = _now_dt.datetime.now(_now_dt.timezone.utc).isoformat()

    return computed, updated_at



def _is_computed_fresh(updated_at_str, cycle_seq, selected_user, account_index, method_ver, ticker):
    """computed 데이터가 주문 가능한 상태인지 확인.

    computed 이력이 아예 없는 경우(None)만 차단.
    시간 기반 신선도 체크 없음 — 체결이 없어도 계획은 유효하며,
    중복 주문은 별도 HTS CSV 기반 방지 로직에서 처리.
    """
    if updated_at_str is None:
        msg = (
            f"⚠️ *[무매사이클 #{cycle_seq}] 주문 건너뜀*\n\n"
            f"▶ 계좌: {selected_user} | {account_index}번째 계좌\n"
            f"▶ 종목: {ticker} ({method_ver})\n"
            f"▶ 사유: 계산 데이터(computed) 이력 없음\n"
            f"▶ 아침 체결수집(Morning)을 수동 실행해주세요."
        )
        logging.warning(f"사이클 #{cycle_seq}: computed 이력 없음 → 주문 건너뜀")
        send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID, msg)
        return False
    return True


def _extract_order_list_v22(computed, log=True):
    """V2.2 주문 리스트 추출 (computed JSON 기반)"""
    quarter_mode = computed.get("quarter_mode", "")

    if quarter_mode == "쿼터손절모드":
        if log:
            logging.info("[쿼터손절모드]")
        qn10_loc_sell_price = computed.get("qn10_loc_sell_price")
        order_type_index_qn10_sell = 5 if qn10_loc_sell_price == "MOC매도" else 3
        sell_orders = [
            {"quantity": computed.get("q10_limit_sell_qty"), "price": computed.get("q10_limit_sell_price"), "order_type_index": 0},
            {"quantity": computed.get("qn10_loc_sell_qty"), "price": qn10_loc_sell_price, "order_type_index": order_type_index_qn10_sell},
        ]
        buy_orders = [
            {"quantity": computed.get("qn10_loc_buy_qty"), "price": computed.get("qn10_loc_buy_price")},
            {"quantity": computed.get("q_dip_buy_qty"), "price": computed.get("q_dip_buy_price")},
        ]
    else:
        sell_orders = [
            {"quantity": computed.get("limit_sell_qty"), "price": computed.get("limit_sell_price"), "order_type_index": 0},
            {"quantity": computed.get("star_loc_sell_qty"), "price": computed.get("star_loc_sell_price"), "order_type_index": 3},
        ]
        buy_orders = [
            {"quantity": computed.get("avg_loc_buy_qty"), "price": computed.get("avg_loc_buy_price")},
            {"quantity": computed.get("star_loc_buy_qty"), "price": computed.get("star_loc_buy_price")},
            {"quantity": computed.get("dip_buy_qty"), "price": computed.get("dip_buy_price")},
        ]

    # 하락대비 추가 LOC 매수
    extra_qty = computed.get("extra_loc_buy_qty", 0) or 0
    extra_prices = computed.get("extra_loc_buy_prices", []) or []
    if extra_qty and extra_prices:
        for i in range(min(int(extra_qty), len(extra_prices))):
            if extra_prices[i]:
                buy_orders.append({"quantity": 1, "price": extra_prices[i], "extra": True})

    if log:
        logging.info(f"매도 주문 리스트 : {sell_orders}")
        logging.info(f"매수 주문 리스트 : {buy_orders}")
    return sell_orders, buy_orders


def _extract_order_list_v30(computed, log=True):
    """V3.0 주문 리스트 추출 (computed JSON 기반)"""
    star_loc_sell_price = computed.get("star_loc_sell_price")
    if star_loc_sell_price == "MOC매도":
        order_type_index_loc_sell = 5  # MOC
    else:
        order_type_index_loc_sell = 3  # LOC

    sell_orders = [
        {"quantity": computed.get("limit_sell_qty"), "price": computed.get("limit_sell_price"), "order_type_index": 0},
        {"quantity": computed.get("star_loc_sell_qty"), "price": star_loc_sell_price, "order_type_index": order_type_index_loc_sell},
    ]
    buy_orders = [
        {"quantity": computed.get("avg_loc_buy_qty"), "price": computed.get("avg_loc_buy_price")},
        {"quantity": computed.get("star_loc_buy_qty"), "price": computed.get("star_loc_buy_price")},
        {"quantity": computed.get("dip_buy_qty"), "price": computed.get("dip_buy_price")},
    ]

    # 하락대비 추가 LOC 매수
    extra_qty = computed.get("extra_loc_buy_qty", 0) or 0
    extra_prices = computed.get("extra_loc_buy_prices", []) or []
    if extra_qty and extra_prices:
        for i in range(min(int(extra_qty), len(extra_prices))):
            if extra_prices[i]:
                buy_orders.append({"quantity": 1, "price": extra_prices[i], "extra": True})

    if log:
        logging.info(f"매도 주문 리스트 : {sell_orders}")
        logging.info(f"매수 주문 리스트 : {buy_orders}")
    return sell_orders, buy_orders


def _extract_order_list_v40(computed, log=True):
    """V4.0 주문 리스트 추출 (computed JSON 기반)

    V4.0 은 일반 모드와 리버스 모드 두 가지가 있다.
    리버스 모드 여부는 computed["v4_mode"] 필드로 판별.

    일반 모드: V3.0 과 동일한 필드 구조 (star_loc_sell, limit_sell, avg_loc_buy,
              star_loc_buy, dip_buy, extra_loc_buy 사용)
    리버스 모드: star_loc_sell (MOC 또는 LOC) + star_loc_buy 만 사용.
              avg_loc_buy / dip_buy / extra_loc_buy 는 비활성.
    """
    v4_mode = computed.get("v4_mode", "normal")
    star_loc_sell_price = computed.get("star_loc_sell_price")
    if star_loc_sell_price == "MOC매도":
        order_type_index_loc_sell = 5  # MOC
    else:
        order_type_index_loc_sell = 3  # LOC

    if v4_mode == "reverse":
        if log:
            logging.info("[V4.0 리버스 모드]")
        sell_orders = [
            {"quantity": computed.get("star_loc_sell_qty"), "price": star_loc_sell_price, "order_type_index": order_type_index_loc_sell},
        ]
        buy_orders = [
            {"quantity": computed.get("star_loc_buy_qty"), "price": computed.get("star_loc_buy_price")},
        ]
    else:
        # 일반 모드 (V3.0 과 동일한 구조)
        sell_orders = [
            {"quantity": computed.get("limit_sell_qty"), "price": computed.get("limit_sell_price"), "order_type_index": 0},
            {"quantity": computed.get("star_loc_sell_qty"), "price": star_loc_sell_price, "order_type_index": order_type_index_loc_sell},
        ]
        buy_orders = [
            {"quantity": computed.get("avg_loc_buy_qty"), "price": computed.get("avg_loc_buy_price")},
            {"quantity": computed.get("star_loc_buy_qty"), "price": computed.get("star_loc_buy_price")},
            {"quantity": computed.get("dip_buy_qty"), "price": computed.get("dip_buy_price")},
        ]

        # 하락대비 추가 LOC 매수
        extra_qty = computed.get("extra_loc_buy_qty", 0) or 0
        extra_prices = computed.get("extra_loc_buy_prices", []) or []
        if extra_qty and extra_prices:
            for i in range(min(int(extra_qty), len(extra_prices))):
                if extra_prices[i]:
                    buy_orders.append({"quantity": 1, "price": extra_prices[i], "extra": True})

    if log:
        logging.info(f"매도 주문 리스트 : {sell_orders}")
        logging.info(f"매수 주문 리스트 : {buy_orders}")
    return sell_orders, buy_orders


_VERSION_MAP = {
    "V2.2": _extract_order_list_v22,
    "V3.0": _extract_order_list_v30,
    "V4.0": _extract_order_list_v40,
}

# 주문으로 내면 안 되는 수량/가격 값
_INVALID_ORDER_VALUES = {"", "0", 0, "쿼터손절모드", "None", "#N/A", "N/A", "#VALUE!", "#DIV/0!", None}


def _valid_orders(orders):
    return [
        o for o in orders
        if str(o["quantity"]).strip() not in _INVALID_ORDER_VALUES
        and str(o["price"]).strip() not in _INVALID_ORDER_VALUES
    ]


def _order_amount(orders) -> float:
    total = 0.0
    for o in orders:
        try:
            total += float(o["quantity"]) * float(o["price"])
        except (ValueError, TypeError):
            pass
    return total


def buy_amounts(method_ver, computed) -> tuple[float, float]:
    """computed 기준 매수 금액 (본 주문, 하락대비추가매수) — 실제로 낼 매수 주문 목록으로 계산."""
    extract = _VERSION_MAP.get(method_ver)
    if not extract or not computed:
        return 0.0, 0.0
    _, buys = extract(computed, log=False)
    buys = _valid_orders(buys)
    return (_order_amount([o for o in buys if not o.get("extra")]),
            _order_amount([o for o in buys if o.get("extra")]))


# 수량을 줄인 본 주문이 수수료 때문에 다시 거부되지 않게 남겨 두는 여유 (0.5%)
_FEE_BUFFER = 1.005


def _cap_core_buys(buy_orders, budget):
    """본 매수 주문을 budget 안으로 맞춘다 — 앞 주문부터 채우고, 남은 돈보다 큰 주문은 살 수 있는 수량으로 줄인다
    (통째로 거부되는 것보다 낫다). 하락대비추가매수는 그대로 둔다. (주문 목록, [(원래 수량, 줄인 수량, 가격)]) 반환."""
    result, changes, left = [], [], budget
    for o in buy_orders:
        if o.get("extra"):
            result.append(o)
            continue
        try:
            qty, price = int(o["quantity"]), float(o["price"])
        except (ValueError, TypeError):
            result.append(o)
            continue
        if qty * price > left:
            new_qty = max(0, int(left // (price * _FEE_BUFFER)))
            changes.append((qty, new_qty, price))
            if new_qty == 0:
                continue
            o = {**o, "quantity": new_qty}
        result.append(o)
        left -= int(o["quantity"]) * price
    return result, changes


def _trim_extra_buys(buy_orders, budget):
    """하락대비추가매수를 budget 안에서만 남긴다 — 높은 가격(체결 가능성 큰 것)부터 채우고 넘치는 낮은 가격은 뺀다.
    본 주문은 그대로 둔다. (남길 주문, 뺀 하락대비추가매수) 반환."""
    extras = sorted([o for o in buy_orders if o.get("extra")], key=lambda o: float(o["price"]), reverse=True)
    keep_ids, used = set(), 0.0
    for o in extras:
        amt = _order_amount([o])
        if used + amt > budget:
            break
        keep_ids.add(id(o))
        used += amt
    kept = [o for o in buy_orders if not o.get("extra") or id(o) in keep_ids]
    dropped = [o for o in extras if id(o) not in keep_ids]
    return kept, dropped


def hts_orders_from_supabase(
    selected_user,
    account_index,
    is_test_mode,
    cycles=None,
    usd_deposit=None,
    api_client=None,
):
    """
    Supabase에서 주문 데이터를 가져와 HTS 매도/매수 주문 실행.
    - api_client: 그 계좌의 Open API 클라이언트(api_collect.get_api_client). 주면 미체결 조회·주문·주문내역을
      HTS 화면 대신 API로 한다 (판단 로직·텔레그램은 같음).
    - cycles: 실행할 사이클 번호 리스트 (None이면 해당 계좌의 모든 활성 사이클 실행)
    - usd_deposit: 주문 전 USD 예수금. 주면 계좌 안 모든 사이클의 본 매수 금액을 먼저 떼어 두고,
      하락대비추가매수는 남는 돈 안에서만 낸다 (앞 사이클의 하락대비추가매수가 뒤 사이클 본 주문 자리를 먹지 않게).
      본 매수가 남은 예수금보다 크면 살 수 있는 수량으로 줄인다.
    """
    if not is_test_mode:
        if not is_trading_day_today():
            return
    else:
        logging.info("테스트모드이므로 휴장일 여부와 관계없이 함수를 실행합니다.")

    sb = get_supabase_client()
    if sb is None:
        logging.error("Supabase 클라이언트를 초기화할 수 없습니다.")
        return

    active_cycles = _get_active_cycles(sb, selected_user, account_index, cycles=cycles)
    logging.info(f"| 사용자 '{selected_user}' | HTS계좌순번 '{account_index}' | 활성 사이클: {[c['cycle_seq'] for c in active_cycles]}")

    # 예수금 배분: 사이클별 본 매수 금액(주문 직전 recompute 전 값이라 근사치)을 미리 구해 둔다
    _cash_left = None
    _core_est = {}
    if usd_deposit and usd_deposit > 0 and active_cycles:
        try:
            _lat = sb.table("cycle_trades_latest").select("cycle_id, computed").in_(
                "cycle_id", [c["id"] for c in active_cycles]).execute()
            _comp_by_id = {r["cycle_id"]: (r.get("computed") or {}) for r in (_lat.data or [])}
            _core_est = {c["id"]: buy_amounts(c.get("method", ""), _comp_by_id.get(c["id"]))[0] for c in active_cycles}
            _cash_left = float(usd_deposit)
            logging.info(f"[예수금배분] 예수금 ${_cash_left:,.2f}, 사이클별 본 매수 추정: "
                         f"{ {c['cycle_seq']: round(_core_est[c['id']], 2) for c in active_cycles} }")
        except Exception as e:
            logging.warning(f"[예수금배분] 본 매수 금액 추정 실패 — 예수금 배분 없이 진행: {e}")
            _cash_left = None

    # 중복 방지: 미체결 탭에서 현재 주문 상태 조회
    # 조회 자체가 실패하면(창을 못 찾음, CSV가 새로 안 써짐 등) 진짜 미체결 여부를
    # 알 수 없는 상태이므로, 빈 dict로 넘기지 않고 전체 스킵한다 — 실거래 봇이라
    # "확인 못 함"을 "미체결 없음"으로 오인해 중복 주문을 내는 쪽이 훨씬 위험함.
    _unfilled_dict = {}
    _unfilled_check_failed = False
    if not is_test_mode:
        try:
            _unfilled_dict = (api_unfilled_tickers_dict(api_client) if api_client
                              else get_unfilled_tickers_dict(selected_user, account_index))
            logging.info(f"[중복방지] 미체결 조회 완료: {list(_unfilled_dict.keys())}")
        except Exception as e:
            _unfilled_check_failed = True
            _err_detail = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (메시지 없음, log.log의 traceback 참고)"
            logging.error(f"[중복방지] 미체결 조회 실패 — 이번 실행의 전체 매도/매수를 안전하게 스킵합니다: {_err_detail}")
            send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                f"🚨 *[{selected_user} | {account_index}번 계좌] 미체결 조회 실패*\n\n"
                f"사유: {_err_detail}\n"
                f"▶ 실제 미체결 상태를 확인할 수 없어 이번 실행의 매도/매수 주문을 전체 스킵합니다.\n"
                f"▶ HTS에서 직접 미체결 탭을 확인해주세요."
            )

    for iternum, cycle in enumerate(active_cycles, start=1):
        cycle_id = cycle["id"]
        cycle_seq = cycle["cycle_seq"]
        method_ver = cycle.get("method", "")
        ticker = cycle.get("stock_code", "")

        from utils import set_log_context, _log_context
        set_log_context(job=_log_context.get("job", ""), user=selected_user, account=account_index, cycle=f"{cycle_seq} {ticker}")
        logging.info(f">>>>> 사이클 #{cycle_seq} 매도/매수 진행중... ({len(active_cycles)}개 사이클 중 {iternum}번째)")
        logging.info(f"주문 실행할 종목 : {ticker}")
        logging.info(f"적용 방법론 : {method_ver}")

        # 매수주문 직전 프리장 실시간가로 recompute 재트리거 (큰수매수가 최신화)
        if ticker:
            _trigger_recompute_with_live_price(cycle_id, ticker)

        # 최신 computed 데이터 조회
        computed, computed_updated_at = _get_latest_computed(sb, cycle_id)
        # 시작전 + computed 없음 = 자동재시작 직후 첫 주문 케이스 → 신선도 체크 스킵
        is_fresh_start = cycle.get("status") == "시작전" and not computed
        if not is_fresh_start:
            if not _is_computed_fresh(computed_updated_at, cycle_seq, selected_user, account_index, method_ver, ticker):
                continue
        if not computed:
            logging.info(f"사이클 #{cycle_seq}의 계산 데이터가 없습니다. 첫 주문(시작전 상태) 실행.")

        # 텔레그램 메시지용 방법론 라벨 — V4.0 리버스모드는 별도 표시
        # (일반모드와 매매 로직이 크게 달라서 리버스모드 여부를 모르면 주문 내역만
        # 보고는 판단이 안 됨. 리버스모드에서만 "리버스모드"를 덧붙인다)
        _mode_label = method_ver + (" 리버스모드" if method_ver == "V4.0" and computed.get("v4_mode") == "reverse" else "")

        progress_rate_raw = computed.get("progress_rate", 0)
        progress_rate = f"{progress_rate_raw * 100:.1f}%"
        holding_qty_from_db = computed.get("holding_qty", 0)
        logging.info(f"현재 진행률 : {progress_rate}")

        quarter_progress = ""
        if method_ver == "V2.2":
            quarter_mode = computed.get("quarter_mode", "")
            if quarter_mode == "쿼터손절모드":
                quarter_rate = computed.get("quarter_progress", 0)
                quarter_progress = f" (쿼터손절모드 {quarter_rate}/10회)"
        elif method_ver in ("V3.0", "V4.0") and computed.get("in_quarter"):
            # 쿼터매도기간: 별%LOC매도가 MOC로 전환되는 사이클 종료 임박 구간.
            # V4.0은 같은 T값 시점에 리버스모드가 먼저 선점해서 실제로는 거의
            # 발생하지 않지만(리버스모드 미진입 시 대비) 방어적으로 표시.
            quarter_progress = " (쿼터매도기간)"
        elif method_ver == "V3.0" and computed.get("cash_exhausted"):
            # 잔금소진: 잔금으로 1주도 못 사서 별%LOC매도가 MOC매도(보유수의 1/4)로 전환, 매수 없음
            quarter_progress = " (잔금소진 → MOC매도)"

        # HTS 잔고 CSV와 DB 보유수 비교
        logging.info("HTS로부터 가져온 해외주식 보유잔고 데이터와 DB에 기록된 최신 보유수가 일치하는지 확인중...")
        file_path = f'./data/stock_balance_processed/stock_balance_processed_{selected_user}_{account_index}.csv'
        df_balance = load_csv_if_exists(file_path)

        balance_from_hts = 0
        current_price = 0
        average_price = 0
        profit = 0
        profit_rate_pct = 0
        eval_amount = 0
        purchase_amount = 0

        if df_balance is not None and not df_balance.empty:
            filtered = df_balance[df_balance['종목코드'] == ticker]
            if not filtered.empty:
                balance_from_hts = str(filtered['보유수량'].iloc[0])
                current_price = filtered['현재가'].iloc[0]
                average_price = filtered['평균가'].iloc[0]
                profit = filtered['평가손익'].iloc[0]
                profit_rate_pct = filtered['수익률(%)'].iloc[0]
                eval_amount = filtered['평가금액(외화)'].iloc[0]
                purchase_amount = filtered['매입금액(외화)'].iloc[0]

                logging.info(f"HTS 해외주식 보유잔고 : {balance_from_hts}")
                logging.info(f"DB에 기록된 최신 보유수 : {holding_qty_from_db}")

                if int(float(str(balance_from_hts).replace(',', ''))) == int(float(str(holding_qty_from_db))):
                    logging.info("데이터 일치하므로 매매 진행")
                else:
                    logging.info("데이터 불일치하므로 매매 진행하지 않고 다음 사이클로 넘어감")
                    message = (
                        f"📉 *[무매사이클 #{cycle_seq}] 주문 실패❌*\n\n"
                        f"▶ 계좌: {selected_user} | 메리츠 | {account_index}번째 계좌\n"
                        f"▶ 종목: {ticker} ({_mode_label})\n"
                        f"▶ 보유수량: {balance_from_hts}주\n"
                        f"▶ 진행률: {progress_rate}{quarter_progress}\n"
                        f"▶ 평가금액: ${eval_amount} | 총매입금액: ${purchase_amount}\n"
                        f"▶ 현재가: ${current_price} | 평단가: ${average_price}\n"
                        f"▶ 평가손익 : ${profit} ({profit_rate_pct}%)\n"
                        f"▶ 에러내역\n"
                        f"(HTS로부터 가져온 해외주식 보유잔고 데이터와 DB에 기록된 최신 보유수가 일치하지 않음. DB 및 HTS 재확인 필요)"
                    )
                    send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID, message)
                    continue
            else:
                # CSV에 해당 종목이 없음: 시작전(보유수0)이면 정상, 진행중이면 경고
                if holding_qty_from_db > 0:
                    logging.warning(f"[경고] 종목코드 '{ticker}' 가 df_balance에 존재하지 않지만 DB 보유수는 {holding_qty_from_db}주. 스킵합니다.")
                    send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                        f"⚠️ *[무매사이클 #{cycle_seq}] 잔고 확인 불가*\n\n"
                        f"▶ 종목: {ticker} ({_mode_label})\n"
                        f"▶ DB 보유수: {holding_qty_from_db}주\n"
                        f"▶ HTS 잔고 CSV에 해당 종목 없음\n"
                        f"▶ 잔고 확인 불가로 주문을 건너뜁니다."
                    )
                    continue
                else:
                    logging.info(f"종목코드 '{ticker}'가 df_balance에 없지만 DB 보유수도 0이므로 정상 (시작전 사이클)")
        else:
            # CSV 파일 자체가 없음
            if holding_qty_from_db > 0:
                logging.warning(f"해외주식 보유잔고 CSV 파일이 없고 DB 보유수는 {holding_qty_from_db}주. 진행중 사이클이므로 스킵합니다.")
                send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                    f"⚠️ *[무매사이클 #{cycle_seq}] 잔고 CSV 없음*\n\n"
                    f"▶ 종목: {ticker} ({_mode_label})\n"
                    f"▶ DB 보유수: {holding_qty_from_db}주\n"
                    f"▶ 보유잔고 CSV 저장 실패로 잔고 확인 불가\n"
                    f"▶ 주문을 건너뜁니다."
                )
                continue
            else:
                logging.info("해외주식 보유잔고 CSV 파일이 없지만 DB 보유수가 0이므로 진행 (시작전 사이클)")

        # 주문 리스트 추출
        # 시작전 사이클이고 computed가 비어있으면 첫 매수 주문 직접 계산
        if cycle.get("status") == "시작전" and (not computed or not computed.get("avg_loc_buy_qty")):
            # 전일종가 실시간 조회
            prev_close = None
            try:
                t = yf.Ticker(ticker)
                info = t.fast_info if hasattr(t, 'fast_info') else {}
                prev_close = getattr(info, 'previous_close', None) or info.get('previousClose')
                if prev_close and float(prev_close) > 0:
                    logging.info(f"시작전 사이클: 전일종가 실시간 조회 ${prev_close}")
                else:
                    prev_close = None
            except Exception as e:
                logging.warning(f"전일종가 실시간 조회 실패: {e}")
            principal = float(cycle.get("principal") or 0)
            split_count = int(cycle.get("split_count") or 1)
            max_drop_rate = float(cycle.get("max_drop_rate") or -30)
            if prev_close and float(prev_close) > 0 and principal > 0 and split_count >= 1:
                pc = float(prev_close)
                per_buy = principal / split_count
                avg_loc_buy_price = round(pc * 1.1, 2)
                avg_loc_buy_qty = int(per_buy / avg_loc_buy_price) if avg_loc_buy_price > 0 else 0
                # 폭락대비 추가 LOC 매수
                max_drop_price = round(pc * (1 + max_drop_rate / 100), 2)
                extra_loc_buy_qty = max(0, int(per_buy // max_drop_price) - avg_loc_buy_qty) if max_drop_price > 0 else 0
                extra_loc_buy_prices = []
                for n in range(1, extra_loc_buy_qty + 1):
                    total = avg_loc_buy_qty + n
                    if total > 0 and per_buy > 0:
                        extra_loc_buy_prices.append(round(per_buy / total, 2))
                if avg_loc_buy_qty > 0:
                    computed["avg_loc_buy_qty"] = avg_loc_buy_qty
                    computed["avg_loc_buy_price"] = avg_loc_buy_price
                    computed["max_drop_price"] = max_drop_price
                    computed["extra_loc_buy_qty"] = extra_loc_buy_qty
                    computed["extra_loc_buy_prices"] = extra_loc_buy_prices
                    logging.info(f"시작전 사이클 첫 매수: LOC {avg_loc_buy_qty}주 @ ${avg_loc_buy_price}, 추가LOC {extra_loc_buy_qty}주")

        if method_ver not in _VERSION_MAP:
            logging.info(f"'{method_ver}'은(는) 지원하지 않는 방법론 버전입니다. 빈 리스트를 반환합니다.")

        sell_orders, buy_orders = _VERSION_MAP.get(
            method_ver,
            lambda *_: ([], [])
        )(computed)

        # LOC 매도가는 계산가 그대로 주문한다 (실시간가 기준 자동 보정 없음).
        # 브로커가 NBBO 이탈로 거부하면 거부된 채로 두고, 애프터마켓 job이
        # 거부된 매도 주문을 감지해 재주문한다 (hts_orders_aftermarket.py).

        # V3.0 잔금소진(실제 예수금 기준): 엔진 잔금으로는 1주를 살 수 있어도 계좌 예수금으로
        # 별%LOC매수 1주도 못 사면, 엔진 잔금소진 때와 똑같이 별%LOC매도를 MOC매도로 바꾸고 그날 매수를 쉰다.
        # 엔진 잔금과 실제 예수금이 조금만 어긋나도(원금 입력 차이 등) 매수가 0주로 막혀 T가 멈추는 것을 막는다.
        _trim_note = ""
        if (method_ver == "V3.0" and _cash_left is not None and holding_qty_from_db
                and not computed.get("in_quarter") and not computed.get("cash_exhausted")):
            try:
                _star_buy = float(computed.get("star_loc_buy_price") or 0)
            except (TypeError, ValueError):
                _star_buy = 0.0
            if _star_buy > 0 and _cash_left < _star_buy and len(sell_orders) > 1:
                sell_orders[1] = {**sell_orders[1], "price": "MOC매도", "order_type_index": 5}
                buy_orders = []
                quarter_progress = " (잔금소진 → MOC매도)"
                logging.warning(f"[예수금배분] 사이클 #{cycle_seq}: 남은 예수금 ${_cash_left:,.2f} < 별%LOC매수가 ${_star_buy:,.2f} "
                                f"→ 잔금소진, 별%LOC매도를 MOC매도로 바꾸고 매수 쉼")
                _trim_note += (f"\n▶ 실제 예수금 ${_cash_left:,.2f}로 별%LOC매수가 ${_star_buy:,.2f} 1주도 못 사서 "
                               f"잔금소진 → 별%LOC매도를 MOC매도로 바꾸고 오늘은 매수를 쉽니다")

        _raw_buy_orders = list(buy_orders)

        # 유효하지 않은 주문 필터링
        sell_orders = _valid_orders(sell_orders)
        buy_orders = _valid_orders(buy_orders)

        # 원금 부족 감지: qty=0이지만 price는 유효한 주문 → per_buy < 주가
        _zero_qty_buy_orders = [
            o for o in _raw_buy_orders
            if str(o.get("quantity", "")).strip() in {"0", 0}
            and str(o.get("price", "")).strip() not in _INVALID_ORDER_VALUES
        ]

        # [중요] quantity를 int로 변환 — float(1.0) 상태로 HTS에 입력하면
        # "1.0" → "10"으로 잘못 입력되는 문제 방지
        for o in sell_orders:
            if o.get("quantity") is not None:
                o["quantity"] = int(o["quantity"])
        for o in buy_orders:
            if o.get("quantity") is not None:
                o["quantity"] = int(o["quantity"])

        # 장 마감 후 실행 시: LOC/MOC → 지정가 전환 (애프터마켓 모드)
        aftermarket_mode = is_after_regular_session()
        order_type_index = 3  # LOC (기본)

        if aftermarket_mode:
            if not is_aftermarket_open():
                logging.warning("═══ 애프터마켓 시간 초과 (ET 19:50 이후): 주문 불가. 이 사이클을 건너뜁니다. ═══")
                send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                    f"⚠️ *[무매사이클 #{cycle_seq}] 주문 불가*\n\n"
                    f"▶ 종목: {ticker} ({_mode_label})\n"
                    f"▶ 사유: 애프터마켓 시간(ET 16:00~19:50) 초과\n"
                    f"▶ 다음 거래일 evening job에서 자동 실행됩니다."
                )
                continue
            logging.info("═══ 애프터마켓 모드: 정규장 마감 후 실행. LOC/MOC → 지정가 전환 ═══")
            sell_orders, buy_orders, order_type_index = _convert_orders_for_aftermarket(
                sell_orders, buy_orders, ticker, current_price
            )

        # 미체결 조회 자체가 실패했으면 진짜 상태를 모르는 것 — 안전하게 이 사이클 전체 스킵
        if not is_test_mode and _unfilled_check_failed:
            logging.info(f"[중복방지] 사이클 #{cycle_seq}: 미체결 조회 실패로 전체 스킵.")
            continue

        # 중복 주문 방지: 루프 전 조회한 미체결 주문 기반으로 판단
        skip_sell = False
        skip_buy = False
        if not is_test_mode and _unfilled_dict:
            _ticker_orders = _unfilled_dict.get(ticker, {})
            if _ticker_orders:
                _has_sell = _ticker_orders.get("sell", False)
                _has_buy = _ticker_orders.get("buy", False)
                if _has_sell and _has_buy:
                    logging.info(f"[중복방지] 사이클 #{cycle_seq}: 미체결에 매도+매수 모두 존재. 전체 스킵.")
                    continue
                if _has_sell:
                    logging.info(f"[중복방지] 사이클 #{cycle_seq}: 미체결에 매도만 존재. 매도 스킵, 매수만 실행.")
                    skip_sell = True
                if _has_buy:
                    logging.info(f"[중복방지] 사이클 #{cycle_seq}: 미체결에 매수만 존재. 매수 스킵, 매도만 실행.")
                    skip_buy = True

        if sell_orders and not skip_sell:
            if api_client:
                sell_success, sell_err = api_place_orders(api_client, selected_user, account_index, ticker, "SELL",
                                                          sell_orders, None, is_test_mode)
            else:
                sell_success, sell_err = hts_order_sell(selected_user, account_index, ticker, sell_orders, is_test_mode)
            # order_status 기록은 CSV 저장 후 실제 HTS 주문내역 기반으로 수행
        elif skip_sell:
            logging.info(">>>>> 매도 주문은 이미 존재하므로 스킵합니다. <<<<<")
        else:
            logging.info(">>>>> 매도할 데이터가 없으므로 주문을 SKIP합니다. <<<<<")

        # 예수금 배분: 본 매수는 남은 예수금 안으로(넘치면 수량을 줄임),
        # 하락대비추가매수는 뒤 사이클 본 매수 몫까지 남긴 돈 안에서만 낸다
        if _cash_left is not None and buy_orders and not skip_buy:
            buy_orders, _capped = _cap_core_buys(buy_orders, _cash_left)
            for _q0, _q1, _p in _capped:
                logging.warning(f"[예수금배분] 사이클 #{cycle_seq}: 남은 예수금 ${_cash_left:,.2f} → 본 매수 ${_p:,.2f} {_q0}주를 {_q1}주로 줄임")
                _trim_note += (f"\n▶ 예수금 부족으로 본 매수 ${_p:,.2f} {_q0}주 → {_q1}주로 줄여 주문"
                               if _q1 else f"\n▶ 예수금 부족으로 본 매수 ${_p:,.2f} {_q0}주 주문 못 함")
            _later_core = sum(_core_est.get(c["id"], 0.0) for c in active_cycles[iternum:])
            _core_now = _order_amount([o for o in buy_orders if not o.get("extra")])
            buy_orders, _dropped = _trim_extra_buys(buy_orders, _cash_left - _core_now - _later_core)
            if _dropped:
                _dropped_prices = [float(o["price"]) for o in _dropped]
                logging.warning(f"[예수금배분] 사이클 #{cycle_seq}: 남은 예수금 ${_cash_left:,.2f}, 이번 본 매수 ${_core_now:,.2f}, "
                                f"뒤 사이클 본 매수 ${_later_core:,.2f} → 하락대비추가매수 {len(_dropped)}건 제외 {_dropped_prices}")
                _trim_note += (f"\n▶ 예수금 부족으로 하락대비추가매수 {len(_dropped)}건 제외 "
                               f"(${min(_dropped_prices):,.2f}~${max(_dropped_prices):,.2f}, 합계 ${_order_amount(_dropped):,.2f})")
            _cash_left -= _order_amount(buy_orders)

        if buy_orders and not skip_buy:
            if api_client:
                buy_success, buy_err = api_place_orders(api_client, selected_user, account_index, ticker, "BUY",
                                                        buy_orders, order_type_index, is_test_mode)
            else:
                buy_success, buy_err = hts_order_buy(selected_user, account_index, ticker, buy_orders, order_type_index, is_test_mode)
            # order_status 기록은 CSV 저장 후 실제 HTS 주문내역 기반으로 수행
        elif skip_buy:
            logging.info(">>>>> 매수 주문은 이미 존재하므로 스킵합니다. <<<<<")
        else:
            logging.info(">>>>> 매수할 데이터가 없으므로 주문을 SKIP합니다. <<<<<")
            if _zero_qty_buy_orders:
                _principal_val = float(cycle.get("principal") or 0)
                _split_count_val = int(cycle.get("split_count") or 10)
                _per_buy_val = float(
                    computed.get("dynamic_per_buy") or computed.get("repeating_per_buy") or computed.get("per_buy")
                    or (_principal_val / _split_count_val if _split_count_val else 0)
                )
                _max_loc_price = max(float(o["price"]) for o in _zero_qty_buy_orders)
                # qty=0인 이유가 "1회매수금액으로 1주도 못 사서"가 맞을 때만 원금부족 알림.
                # 리버스모드 첫날(매수 없음이 설계), 쿼터매도 당일(그날은 매수시도 안 함) 등은
                # 원금과 무관하게 의도적으로 qty=0이 계산되고, 이때도 가격 필드는 참고용으로
                # 채워져 있어 이 조건이 없으면 오탐(허위 원금부족 알림)이 발생한다.
                _actually_insufficient = _per_buy_val > 0 and _per_buy_val < _max_loc_price
            else:
                _actually_insufficient = False
            if _actually_insufficient:
                _recommended_principal = round(_max_loc_price / _per_buy_val * _principal_val)
                _loc_prices_str = ", ".join([f"${float(o['price']):,.2f}" for o in _zero_qty_buy_orders])
                send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                    f"⚠️ *[무매사이클 #{cycle_seq}] 원금 부족 - 매수 주문 SKIP*\n\n"
                    f"▶ 계좌: {selected_user} | 메리츠 | {account_index}번째 계좌\n"
                    f"▶ 종목: *{ticker}* ({_mode_label})\n"
                    f"▶ 1회매수금액: *${_per_buy_val:,.2f}*\n"
                    f"▶ LOC 주문가: {_loc_prices_str}\n"
                    f"→ 1회매수금액으로 1주도 매수 불가\n\n"
                    f"💡 *원금 조정 안내*\n"
                    f"▶ 현재 원금: *${_principal_val:,.0f}* (분할수 {_split_count_val})\n"
                    f"▶ 권장 원금: *${_recommended_principal:,.0f}* 이상"
                )

        if not is_test_mode:
            if api_client:
                try:
                    api_save_order_history(api_client, selected_user, account_index)
                except Exception as e:
                    # 이전 실행의 CSV를 지워 묵은 주문내역을 이번 결과로 보이지 않게 한다
                    logging.error(f"[API] 당일 주문내역 조회 실패: {type(e).__name__}: {e}")
                    from pathlib import Path as _P
                    _P(f'./data/order_history_processed/order_history_processed_{selected_user}_{account_index}.csv').unlink(missing_ok=True)
            else:
                save_orders_history(selected_user, account_index)
                order_history_data_preprocessing(selected_user, account_index)
            file_path = f'./data/order_history_processed/order_history_processed_{selected_user}_{account_index}.csv'
            df_order_history = load_csv_if_exists(file_path)
            if df_order_history is None or df_order_history.empty:
                order_lines = "(주문내역 CSV 없음)"
            else:
                df_order_history = df_order_history.sort_values(by='주문시간').reset_index(drop=True)
                df_order_history_filtered = df_order_history[df_order_history['종목코드'] == ticker]
                # 가격 내림차순 정렬
                df_order_history_filtered = df_order_history_filtered.copy()
                df_order_history_filtered['_price'] = df_order_history_filtered['주문가'].apply(lambda x: float(str(x).replace(',', '')) if x else 0)
                df_order_history_filtered = df_order_history_filtered.sort_values(by='_price', ascending=False)

                # 거부된 주문은 브로커에 접수조차 안 된 것 — 주문내역 목록·주문 상태 기록에서 빼고 따로 알린다
                if '상태' in df_order_history_filtered.columns:
                    _is_rejected = df_order_history_filtered['상태'] == '거부'
                    df_rejected = df_order_history_filtered[_is_rejected]
                    df_order_history_filtered = df_order_history_filtered[~_is_rejected]
                else:
                    df_rejected = df_order_history_filtered.iloc[0:0]

                def _fmt_order_history_line(row):
                    if row['주문유형'] == 'MOC':
                        price_str = "시장가"
                    else:
                        price_str = f"${float(str(row['주문가']).replace(',', '')):,.2f}"
                    side_str = '-' if '매도' in row['매매구분'] else ''
                    qty_str = f"{int(float(str(row['주문량']).replace(',', '')))}주"
                    type_str = '지정가' if row['주문유형'] == '보통' else row['주문유형']
                    return f"   •  {price_str}  |  {side_str}{qty_str}  |  {type_str}"

                order_lines = "\n".join([
                    _fmt_order_history_line(row) for _, row in df_order_history_filtered.iterrows()
                ]) or "   •  (접수된 주문 없음)"

                # [개선] 브로커 거부 주문 즉시 알림
                # '상태'가 "거부"인 주문은 미체결(주문은 살아있으나 안 맞음)과 달리
                # 애초에 브로커에 접수조차 안 된 것이라 별도로 알려야 한다.
                # 기존엔 이 컬럼을 아예 안 봐서 거부돼도 조용히 넘어갔음
                # (2026-07-31 사이클 #294 매도 거부가 아침까지 발견 안 된 사례).
                # 같은 날 다시 실행해도 이미 알린 거부 주문은 다시 알리지 않는다.
                if not df_rejected.empty:
                    df_rejected = _filter_new_rejections(selected_user, account_index, df_rejected)
                    if not df_rejected.empty:
                        rejected_lines = "\n".join([
                            f"▶ {row['매매구분']} {row['종목코드']} {row['주문량']}주 "
                            f"@ ${float(str(row['주문가']).replace(',', '')):,.2f} ({row['주문유형']})"
                            + (f"\n   사유: {row['거부사유']}" if str(row.get('거부사유') or '').strip() not in ('', 'nan') else "")
                            for _, row in df_rejected.iterrows()
                        ])
                        send_telegram_message(
                            Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID,
                            f"🚨 *[무매사이클 #{cycle_seq}] 주문 거부됨*\n\n"
                            f"{rejected_lines}\n\n"
                            f"▶ 브로커가 거부한 주문입니다 — HTS에서 사유 확인 필요\n"
                            f"▶ (가격이 실시간가 대비 과도하게 벗어났을 가능성 등)"
                        )

                # [개선] order_status를 HTS 실제 주문내역 CSV 기반으로 기록
                # 기존: 매도/매수 함수 직후 기록 → HTS에서 실제 접수 안 됐어도 "ordered" 기록
                # 개선: CSV 저장 후 실제 들어간 건만 기록 → 정확한 상태 반영
                _csv_orders_for_status = []
                for _, row in df_order_history_filtered.iterrows():
                    _side = "sell" if "매도" in row["매매구분"] else "buy"
                    _otype = row.get("주문유형", "")
                    if _otype == "보통":
                        _order_type = "limit_sell" if _side == "sell" else "limit_buy"
                    elif _otype == "LOC":
                        _order_type = "loc_sell" if _side == "sell" else "loc_buy"
                    else:
                        _order_type = _otype
                    _row_price = float(str(row["주문가"]).replace(",", ""))
                    _status_entry = {
                        "order_type": _order_type,
                        "side": _side,
                        "qty": int(float(str(row["주문량"]).replace(",", ""))),
                        "price": _row_price,
                    }
                    _csv_orders_for_status.append(_status_entry)
                if _csv_orders_for_status:
                    _record_order_status(cycle_id, _csv_orders_for_status)
        else:
            order_lines = "테스트모드"

        # 추가 정보 계산
        principal = float(cycle.get("principal") or 0)
        split_count = int(cycle.get("split_count") or 1)
        t_value = computed.get("t_value", 0) or 0
        per_buy_val = computed.get("dynamic_per_buy") or computed.get("repeating_per_buy") or computed.get("per_buy") or (principal / split_count if split_count else 0)
        # V4.0 리버스는 1회매수금(잔금/(분할수-T))을 쓰지 않고 현금/4만큼 산다 — 막바지에 커지는 1회매수금 대신 실제 매수금 표시
        if method_ver == "V4.0" and computed.get("v4_mode") == "reverse":
            per_buy_text = f"리버스 매수금(현금/4): ${float(computed.get('cash_balance') or 0) / 4:,.0f}"
        else:
            per_buy_text = f"1회매수금: ${per_buy_val:,.0f}"
        cumulative_pnl = computed.get("cumulative_pnl", 0) or 0
        t_display = f"{float(t_value):.1f}T" if t_value else "0T"
        pnl_sign = "+" if cumulative_pnl >= 0 else "-"

        start_date = cycle.get("start_date") or "-"
        # 절세 매매를 한 사이클은 증권사 평균단가가 사이클 평단과 달라 사이클 평단 기준으로 보여 줌
        _avg_text, _pnl_text = avg_and_pnl_text(average_price, profit, profit_rate_pct, computed.get("avg_price"),
                                                current_price, balance_from_hts, has_tax_trade(sb, cycle_id))

        message = (
            f"📝 *[무매사이클 #{cycle_seq}] 매매 주문 내역*\n\n"
            f"▶ 계좌: 메리츠 | {selected_user} | {account_index}번째 계좌\n"
            f"▶ 종목: *{ticker} ({_mode_label})*\n"
            f"▶ 원금: ${principal:,.0f} | {split_count}분할 | {per_buy_text}\n"
            f"▶ 시작일: {start_date}\n"
            f"▶ 보유수량: {balance_from_hts}주 | 진행률: {progress_rate} ({t_display}){quarter_progress}\n"
            f"▶ 현재가: ${current_price} | 평단가: {_avg_text}\n"
            f"▶ 평가손익: {_pnl_text}\n"
            f"▶ 실현손익금: {pnl_sign}${abs(cumulative_pnl):,.2f}\n"
            f"▶ 실제 HTS 주문내역\n"
            f"{order_lines}"
            f"{_trim_note}"
        )
        send_telegram_message(Config.TELEGRAM_BOT_TOKEN_ORDER, Config.TELEGRAM_CHAT_ID, message)


if __name__ == "__main__":
    # ------------------------------------------------------------
    # 로컬 테스트용 실행 블록
    # - TEST_USER / TEST_ACCOUNT 를 직접 지정 가능. None 이면 Supabase 자동 로드.
    # - IS_TEST_MODE=True 면 주문 확인 팝업까지만 진행 (실제 주문하지 않음).
    # ------------------------------------------------------------
    TEST_USER: str | None = None
    TEST_ACCOUNT: int | None = None
    IS_TEST_MODE = True

    try:
        from automation_target_store import resolve_first_user_account

        selected_user, account_index = resolve_first_user_account(TEST_USER, TEST_ACCOUNT)
        hts_orders_from_supabase(selected_user, account_index, is_test_mode=IS_TEST_MODE)

    except Exception as e:
        logging.info("에러가 발생했습니다:")
        logging.info(f"에러 메시지: {e}")
        logging.error(traceback.format_exc())
