"""
메리츠 Open API 연결 시험 (조회 전용) — 주문은 보내지 않는다.

사용:
  .env 에 MERITZ_APP_KEY / MERITZ_APP_SECRET 을 넣고
  python scripts/meritz_smoke_test.py [기간시작YYYYMMDD]

출력에는 앱키·시크릿·토큰·계좌번호를 찍지 않는다.
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

from meritz_api import ASPR_TYPE_NAMES, REJECTED_STATUS, MeritzApiError, MeritzClient  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))


def step(name, fn):
    try:
        result = fn()
        print(f"✅ {name}")
        return result
    except MeritzApiError as e:
        print(f"❌ {name}: {e}")
    except Exception as e:  # 시험 스크립트 — 무엇이 깨졌는지 보이게
        print(f"❌ {name}: {type(e).__name__}: {e}")
    return None


def main():
    client = MeritzClient(os.getenv("MERITZ_APP_KEY", ""), os.getenv("MERITZ_APP_SECRET", ""),
                          read_only=True)   # 이 스크립트는 .env 설정과 상관없이 항상 조회 전용
    print(f"계좌 메모: {os.getenv('MERITZ_ACCOUNT_NOTE', '-')}")

    if step("토큰 발급", client._get_token) is None:
        return

    holdings = step("해외주식 잔고", client.holdings) or []
    for h in holdings:
        print(f"   {h['symbol']:6} 거래소 {h['vendor']} 보유 {h['qty']:g}주 (매도가능 {h['sellable_qty']:g}) "
              f"평단 ${h['avg_price']:,.4f} 현재가 ${h['current_price']:,.2f}")

    for c in step("외화 예수금", client.currencies) or []:
        print(f"   {c['currency']} 예수금 {c['deposit']:,.2f} / 추정 {c['est_deposit']:,.2f}")

    amt = step("주문가능금액(USD)", lambda: client.orderable_amount("USD"))
    if amt is not None:
        print(f"   ${amt:,.2f}")

    for sym in ("SOXL", "TQQQ"):
        p = step(f"{sym} 현재가 (거래소 자동 탐색)", lambda s=sym: client.find_price(s))
        if p:
            print(f"   {sym} 거래소 {p['market']} 현재가 ${p['price']:,.2f} 전일종가 ${p['prev_close']:,.2f}")

    mh = step("미국 장운영 상태", client.market_hours)
    if mh:
        print(f"   상태 {mh.get('ovrs_mkop_cls_code')} 개장 {mh.get('mrkt_begn_time')} 마감 {mh.get('mrkt_fin_time')} (한국시간)")
    bd = step("나스닥 영업일", client.market_day)
    if bd:
        print(f"   {bd}")

    today = step("당일 주문·체결내역", client.orders_today)
    if today is not None:
        print(f"   {len(today)}건")

    start = sys.argv[1] if len(sys.argv) > 1 else (dt.date.today() - dt.timedelta(days=7)).strftime("%Y%m%d")
    end = dt.date.today().strftime("%Y%m%d")
    hist = step(f"기간 주문·체결내역 {start}~{end}", lambda: client.orders_history(start, end))
    for r in hist or []:
        status = "거부" if r.get("ovrs_stck_oder_stat_cls_code") in REJECTED_STATUS else ""
        kind = r.get("rctf_cncl_cls_name") or ""
        print(f"   {r.get('oder_date')} #{r.get('oder_no')} {r.get('iscd'):10} "
              f"{'매도' if r.get('seln_byov_clcd') == '1' else '매수'} "
              f"{ASPR_TYPE_NAMES.get(str(r.get('aspr_type_code')), r.get('aspr_type_code'))} "
              f"{_n(r.get('oder_dqty')):g}주 @ {r.get('ovrs_stck_oder_prc')} → 체결 {_n(r.get('cntg_dqty')):g}주 "
              f"@ {r.get('cntg_crnc_prc')} {kind} {status} {r.get('ovrs_stck_rfus_reas') or ''}".rstrip())


def _n(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


if __name__ == "__main__":
    main()
