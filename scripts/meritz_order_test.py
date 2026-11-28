"""
메리츠 Open API 실주문 시험 (사람이 직접 실행 — 주문마다 y 확인을 받는다).

체결되지 않을 가격으로 1주 주문을 넣어 접수되는지 보고 바로 취소한다. 주문 접수 시간(평일 한국 저녁 등)에 실행.
  python scripts/meritz_order_test.py [종목, 기본 SOXL]

시험 항목 (각각 y/n):
  1. LOC 매수   현재가의 50% — 체결 안 됨
  2. 지정가 매수 현재가의 50% — 체결 안 됨 (장 마감 후 실행하면 시간외 지정가 시험)
  3. LOC 매도   현재가의 200% — 체결 안 됨 (1주 이상 보유 필요)
  4. MOC 매수   ⚠️ 시장가라 취소 못 하면 장 마감에 1주 체결됨 — 접수 직후 바로 취소
  5. MOC 매도   ⚠️ 같음 — 취소 못 하면 장 마감에 1주 팔림 (1주 이상 보유 필요)
각 주문은 접수 → 당일 주문내역으로 상태 확인 → 취소 → 취소 확인까지 한다.
.env 의 MERITZ_APP_KEY / MERITZ_APP_SECRET 계좌로 주문한다.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

from api_orders import _ASPR_TO_CLS, _live_orders, vendor_for  # noqa: E402
from meritz_api import ORDER_TYPES, MeritzApiError, MeritzClient, _num  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))


def _row(client, order_no):
    return next((r for r in client.orders_today() if str(r.get("oder_no")) == str(order_no)), None)


def _show(r):
    if not r:
        return "당일 주문내역에 없음"
    return (f"상태코드 {r.get('ovrs_stck_oder_stat_cls_code')} 호가유형 {r.get('aspr_type_code')} "
            f"수량 {r.get('odqt')} 체결 {r.get('cntg_qty')} 취소가능 {r.get('oder_able_qty')} "
            f"{('거부사유 ' + r['ovrs_stck_rfus_reas']) if r.get('ovrs_stck_rfus_reas') else ''}").strip()


def run_case(client, side, symbol, vendor, otype, price):
    desc = f"{'매수' if side == 'BUY' else '매도'} {symbol} {otype} 1주 @ {'시장가' if price is None else f'${price:.2f}'}"
    if input(f"\n▶ {desc} 주문을 낼까요? (y/n): ").strip().lower() != "y":
        print("  건너뜀")
        return
    try:
        order_no = client.place_order(side, symbol, vendor, otype, 1, price)
    except MeritzApiError as e:
        print(f"  ❌ 접수 실패: {e}")
        return
    except Exception as e:
        print(f"  ⚠️ 응답 없음 ({type(e).__name__}: {e}) — 접수됐을 수 있으니 MTS/HTS에서 확인 후 직접 취소하세요")
        return
    print(f"  ✅ 접수 — 주문번호 {order_no}")
    time.sleep(1)
    r = _row(client, order_no)
    print(f"  조회: {_show(r)}")
    if not r or str(r.get("ovrs_stck_oder_stat_cls_code")) != "0":
        return
    qty = int(_num(r.get("oder_able_qty"))) or 1
    try:
        cno = client.cancel_order(str(r.get("oder_date")), str(order_no), _ASPR_TO_CLS.get(str(r.get("aspr_type_code")), ORDER_TYPES[otype][0]), qty)
        print(f"  ✅ 취소 접수 — 취소번호 {cno}")
    except Exception as e:
        print(f"  ❌ 취소 실패: {e} — MTS/HTS에서 직접 취소하세요!")
        return
    time.sleep(1)
    live = [x for x in _live_orders(client.orders_today()) if str(x.get("oder_no")) == str(order_no)]
    print("  취소 확인: " + ("원주문이 더 이상 살아 있지 않음 ✅" if not live else f"아직 살아 있음 — {_show(live[0])} (MTS/HTS 확인)"))


def main():
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "SOXL").upper()
    client = MeritzClient(os.getenv("MERITZ_APP_KEY", ""), os.getenv("MERITZ_APP_SECRET", ""), read_only=False)
    p = client.find_price(symbol)
    if not p:
        print(f"{symbol} 현재가를 찾지 못했습니다.")
        return
    vendor = vendor_for(client, symbol)
    held = next((h for h in client.holdings() if h["symbol"] == symbol), None)
    held_text = f"보유 {held['qty']:g}주" if held else "보유 없음"
    print(f"계좌 메모: {os.getenv('MERITZ_ACCOUNT_NOTE', '-')} | {symbol} 거래소 {vendor} 현재가 ${p['price']:.2f} | {held_text}")
    low, high = round(p["price"] * 0.5, 2), round(p["price"] * 2.0, 2)

    run_case(client, "BUY", symbol, vendor, "LOC", low)
    run_case(client, "BUY", symbol, vendor, "LIMIT", low)
    if held and held["sellable_qty"] >= 1:
        run_case(client, "SELL", symbol, vendor, "LOC", high)
    else:
        print("\n▶ LOC 매도 시험: 매도 가능 수량이 없어 건너뜀")
    print("\n⚠️ 다음은 MOC 매수·매도입니다. 접수 직후 취소하지만, 취소가 안 되면 장 마감에 1주가 시장가로 체결됩니다.")
    run_case(client, "BUY", symbol, vendor, "MOC", None)
    if held and held["sellable_qty"] >= 1:
        run_case(client, "SELL", symbol, vendor, "MOC", None)
    else:
        print("\n▶ MOC 매도 시험: 매도 가능 수량이 없어 건너뜀")
    print("\n끝. 마지막으로 MTS/HTS 미체결 목록이 비어 있는지 확인하세요.")


if __name__ == "__main__":
    main()
