"""
메리츠증권 Open API 클라이언트 — 해외주식(미국) 조회·주문에 필요한 것만.

HTS 화면 자동화(hts_*.py)를 대체하기 위한 모듈. 화면을 거치지 않고 REST로 바로 조회·주문한다.

[명세 요점 — 2026-11-28 포털 명세 기준]
  - 앱키 하나에 계좌 하나가 묶인다. 요청에 계좌번호를 넣지 않는다 → 계좌마다 클라이언트 하나.
  - 모든 거래·계좌·시세 API에 mac_address 헤더(12자리)가 필수다. 없으면 IGW50024로 거절.
  - 오류는 종류와 무관하게 HTTP 500으로 온다. 성공 판정은 API마다 다른 rsp_cd로 한다
    (조회 "5766" 완료 / "5762" 다음 페이지 있음 / "5820" 자료 없음, 주문 "0001" 접수 성공).
  - API마다 초당 10건. 넘기면 EGW00200 (재시도 가능).
  - 토큰 무효 EGW00121 / 만료 EGW00123 → 재발급 후 한 번 다시 보낸다.
  - 연속조회는 tr_cont="1" + 직전 응답의 tr_cont_key를 한 글자도 바꾸지 않고 쿼리로.
  - 주문 응답 warn_cls_code "1"(경고)·"3"(PTP 과세 확인)은 warn_cnfr_yn="Y"로 재전송해야 접수되는데,
    자동매매에서는 사람이 경고를 읽지 않으므로 재전송하지 않고 실패로 돌려준다.

[안전장치]
  - read_only=True(기본)이면 주문·정정·취소를 이 모듈에서 막는다.
  - 주문 POST는 시간 초과·연결 끊김이어도 다시 보내지 않는다 (접수됐을 수 있음 → 당일 주문내역으로 확인).
"""

import logging
import threading
import time
import uuid

import requests

PROD_BASE_URL = "https://openapi.imeritz.com:9443"

# 성공 응답 코드
RSP_QUERY_DONE = "5766"
RSP_QUERY_MORE = "5762"
RSP_QUERY_EMPTY = "5820"
RSP_QUERY_EMPTY_ALT = "5822"   # 거래내역 조회 등 일부 API의 '자료 없음'
RSP_ORDER_OK = "0001"
RSP_PLAIN_OK = "0000"   # 현재가·장운영 등 일부 조회 (실서버 확인 2026-11-28)

TOKEN_DEAD = {"EGW00121", "EGW00123"}
RATE_LIMITED = "EGW00200"

# 주문구분코드 → (oder_cls_code, oder_cond_cls_code)
ORDER_TYPES = {
    "LIMIT": ("01", "0"),   # 지정가
    "MARKET": ("05", "0"),  # 시장가
    "LOO": ("31", "2"),     # 장 개시 지정가
    "LOC": ("32", "7"),     # 장 마감 지정가
    "MOO": ("33", "2"),     # 장 개시 시장가
    "MOC": ("34", "7"),     # 장 마감 시장가
}
MARKET_PRICE_TYPES = {"MARKET", "MOO", "MOC"}   # 단가 칸에 0을 넣는 주문

# 조회·주문내역의 호가유형코드(aspr_type_code) → 우리 이름
ASPR_TYPE_NAMES = {"1": "MARKET", "2": "LIMIT", "4": "LOO", "5": "LOC", "6": "MOO", "7": "MOC"}

# 주문상태구분코드: "0" 정상, "1" 거부, "2" 자동거부, "3" 자동취소(체결후), "4" 미접수
REJECTED_STATUS = {"1", "2"}

# 거래소 벤더 코드(주문·잔고) ↔ 시세용 거래소 코드(현재가 조회)
VENDOR_TO_MARKET = {"0537": "OQ", "0321": "NY", "0066": "AX"}

_MIN_INTERVAL_SEC = 0.12   # API별 초당 10건 한도보다 조금 느리게

log = logging.getLogger("meritz_api")


class MeritzApiError(Exception):
    """API 호출 실패. rsp_cd/rsp_msg는 서버가 준 값 그대로."""

    def __init__(self, message: str, *, rsp_cd: str = "", rsp_msg: str = "", http_status: int | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.rsp_cd = rsp_cd
        self.rsp_msg = rsp_msg
        self.http_status = http_status
        self.retryable = retryable


def mac_address() -> str:
    """이 기기의 MAC 주소 12자리 (대문자 16진수)."""
    n = uuid.getnode()
    return "".join(f"{(n >> s) & 0xFF:02X}" for s in range(40, -1, -8))


def _num(v, default=0.0) -> float:
    try:
        return float(str(v).replace(",", "").strip() or default)
    except (TypeError, ValueError):
        return default


class MeritzClient:
    """앱키 하나(= 계좌 하나)에 대한 클라이언트."""

    def __init__(self, app_key: str, app_secret: str, *, base_url: str = PROD_BASE_URL,
                 read_only: bool = True, timeout: float = 15.0):
        if not app_key or not app_secret:
            raise MeritzApiError("앱키(App Key)와 시크릿(App Secret)이 필요합니다.")
        self._app_key = app_key
        self._app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self.read_only = read_only
        self.timeout = timeout
        self._token: str | None = None
        self._token_expires = 0.0
        self._lock = threading.Lock()
        self._last_call: dict[str, float] = {}
        self._session = requests.Session()
        self._mac = mac_address()

    def __repr__(self) -> str:   # 키가 로그에 찍히지 않게
        return f"MeritzClient(base_url={self.base_url!r}, read_only={self.read_only})"

    # ───────────────────────── 토큰

    def _get_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_expires:
                return self._token
        for attempt in range(2):   # 토큰 발급은 다시 요청해도 안전 — 연결 실패만 5초 뒤 한 번 더
            try:
                r = self._session.post(
                    f"{self.base_url}/oauth2/token",
                    data={"grant_type": "client_credentials", "client_id": self._app_key,
                          "client_secret": self._app_secret, "scope": "login"},
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    timeout=self.timeout)
                break
            except requests.RequestException as e:
                if attempt == 0:
                    log.warning(f"토큰 서버 연결 실패({type(e).__name__}) — 5초 뒤 다시 시도")
                    time.sleep(5)
                    continue
                raise MeritzApiError(f"토큰 서버 연결 실패: {type(e).__name__}", retryable=True) from None
        body = self._json(r)
        if r.status_code != 200 or not body.get("access_token"):
            raise MeritzApiError(
                f"토큰 발급 실패 (HTTP {r.status_code}) {body.get('rsp_cd', '')} {body.get('rsp_msg', '')}".strip(),
                rsp_cd=str(body.get("rsp_cd") or ""), rsp_msg=str(body.get("rsp_msg") or ""),
                http_status=r.status_code)
        ttl = int(_num(body.get("expires_in"), 43200))
        with self._lock:
            self._token = body["access_token"]
            self._token_expires = time.time() + ttl - 60   # 만료 1분 전에 새로 받음
            return self._token

    def _invalidate_token(self) -> None:
        with self._lock:
            self._token = None
            self._token_expires = 0.0

    # ───────────────────────── 공통 호출

    @staticmethod
    def _json(r: requests.Response) -> dict:
        try:
            d = r.json()
            return d if isinstance(d, dict) else {"data": d}
        except ValueError:
            return {}

    def _throttle(self, path: str) -> None:
        wait = self._last_call.get(path, 0.0) + _MIN_INTERVAL_SEC - time.time()
        if wait > 0:
            time.sleep(wait)
        self._last_call[path] = time.time()

    def _call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
              ok_codes: set[str], state_changing: bool = False, extra_headers: dict | None = None) -> dict:
        """한 번 호출하고 응답 본문(dict)을 돌려준다. ok_codes 밖의 rsp_cd면 MeritzApiError."""
        if state_changing and self.read_only:
            raise MeritzApiError(f"조회 전용 모드라 상태를 바꾸는 요청({path})을 보내지 않았습니다.")
        url = self.base_url + path
        token_retried = False
        rate_retries = 0
        while True:
            self._throttle(path)
            headers = {"authorization": f"Bearer {self._get_token()}", "mac_address": self._mac,
                       "content-type": "application/json; charset=utf-8"}
            headers.update(extra_headers or {})
            try:
                if method == "GET":
                    r = self._session.get(url, params=params, headers=headers, timeout=self.timeout)
                else:
                    r = self._session.post(url, json=body or {}, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                # 주문은 서버에 접수됐을 수 있으니 다시 보내지 않는다 — 호출한 쪽이 당일 주문내역으로 확인.
                raise MeritzApiError(f"{path} 연결 실패/시간 초과: {type(e).__name__}",
                                     retryable=not state_changing) from None
            data = self._json(r)
            rsp_cd = str(data.get("rsp_cd") or "")
            if rsp_cd in TOKEN_DEAD and not token_retried:
                log.info(f"[meritz] 토큰 무효({rsp_cd}) → 재발급 후 다시 호출")
                self._invalidate_token()
                token_retried = True
                continue
            if rsp_cd == RATE_LIMITED and rate_retries < 3:   # 게이트웨이에서 막힌 것이라 주문도 다시 보내도 안전
                rate_retries += 1
                time.sleep(1.0 * rate_retries)
                continue
            if r.status_code == 200 and rsp_cd in ok_codes:
                return data
            msg = " ".join(x for x in (str(data.get("rsp_msg") or ""), str(data.get("rsp_sub_msg") or "")) if x)
            raise MeritzApiError(f"{path} 실패 (HTTP {r.status_code}, {rsp_cd or '코드없음'}) {msg}".strip(),
                                 rsp_cd=rsp_cd, rsp_msg=msg, http_status=r.status_code,
                                 retryable=(rsp_cd == RATE_LIMITED))

    def _query(self, path: str, params: dict | None = None, ok_codes: set[str] | None = None) -> list | dict:
        """조회 한 번. 자료 없음(5820)이면 빈 리스트."""
        codes = ok_codes or {RSP_QUERY_DONE, RSP_QUERY_MORE, RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT, RSP_PLAIN_OK}
        data = self._call("GET", path, params=params, ok_codes=codes)
        if str(data.get("rsp_cd")) in (RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT):
            return []
        return data.get("data") if data.get("data") is not None else []

    def _query_all(self, path: str, params: dict | None = None, max_pages: int = 50) -> list:
        """연속조회(30건씩)를 끝까지 받아 이어 붙인다. 끝까지 못 받으면 예외 (일부만 쓰면 수량이 틀림)."""
        base = dict(params or {})
        req = dict(base)
        rows: list = []
        seen: set[str] = set()
        for _ in range(max_pages):
            data = self._call("GET", path, params=req,
                              ok_codes={RSP_QUERY_DONE, RSP_QUERY_MORE, RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT})
            if str(data.get("rsp_cd")) in (RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT):
                return rows
            page = data.get("data") or []
            rows += page if isinstance(page, list) else [page]
            if str(data.get("rsp_cd")) != RSP_QUERY_MORE:
                return rows
            key = data.get("tr_cont_key")   # 공백까지 원본 그대로
            if not key or key in seen:
                raise MeritzApiError(f"{path} 연속조회 키가 바뀌지 않아 중단 — 전체를 받지 못함")
            seen.add(key)
            req = dict(base, tr_cont="1", tr_cont_key=key)
        raise MeritzApiError(f"{path} 연속조회가 {max_pages}페이지를 넘음 — 전체를 받지 못함")

    # ───────────────────────── 조회

    def holdings(self) -> list[dict]:
        """해외주식 보유 종목. 수량은 정수로 바꿔 돌려준다 (소수점 잔고는 따로 표시)."""
        rows = self._query_all("/accounts/v1/me/overseas/holdings")
        out = []
        for r in rows:
            out.append({
                "symbol": r.get("ovrs_stck_symb_iscd") or "",
                "iscd": r.get("iscd") or "",
                "name": r.get("isnm") or "",
                "vendor": r.get("ovrs_exch_vndr_idno") or "",
                "currency": r.get("crcd") or "",
                "balance_type": r.get("rmnd_clcd") or "",   # "1" 일반 "2" 소수 "3" 대출
                "qty": _num(r.get("rmnd_dqty")),
                "sellable_qty": _num(r.get("seln_able_dqty")),
                "avg_price": _num(r.get("avrg_unpr")),
                "current_price": _num(r.get("psnt_prc")),
                "eval_amount": _num(r.get("frcr_vltn_amt")),
                "pnl": _num(r.get("vltn_prls_camt")),
            })
        return out

    def currencies(self) -> list[dict]:
        """통화별 외화 예수금."""
        rows = self._query("/accounts/v1/me/overseas/currencies")
        rows = rows if isinstance(rows, list) else [rows]
        return [{"currency": r.get("crcd") or "", "deposit": _num(r.get("frcr_amt")),
                 "est_deposit": _num(r.get("estm_frcr_amt")), "exchange_rate": _num(r.get("vltn_exrt")),
                 "krw_value": _num(r.get("excl_wncr_vltn_amt"))} for r in rows]

    def valuation(self) -> dict:
        """계좌 자산평가 요약 (원화). aset_vltn_amt 총자산, tfam 원화예수금, frcr_tfam 외화예수금 원화환산 등."""
        d = self._query("/accounts/v1/me/valuation")
        return d if isinstance(d, dict) else {}

    def transactions(self, start_yyyymmdd: str, end_yyyymmdd: str, max_pages: int = 300) -> list[dict]:
        """계좌 거래내역(입출금·매매·환전 등) 원본 행, 과거순. 한 페이지 10건이라 페이지 한도를 넉넉히."""
        return self._query_all("/accounts/v1/me/transactions",
                               {"from": start_yyyymmdd, "to": end_yyyymmdd, "sort": "ASC"}, max_pages=max_pages)

    def orderable_amount(self, currency: str = "USD") -> float | None:
        """주문가능금액(주문통화). 해당 통화 행이 없으면 None."""
        rows = self._query("/trading/v1/overseas/orders/estimate")
        for r in (rows if isinstance(rows, list) else [rows]):
            if (r.get("crcd") or "") == currency:
                return _num(r.get("oder_crnc_oder_able_camt"))
        return None

    def orders_today(self, fill: str = "0", side: str = "0") -> list[dict]:
        """당일 주문·체결 원본 행. fill "0" 전체 "1" 체결 "2" 미체결 / side "0" 전체 "1" 매도 "2" 매수.
        이 API는 연속조회가 안 되므로, 더 남았다는 응답이면 예외 — 일부만 보고 '미체결 없음'으로 판단해
        같은 주문을 또 내는 일이 없게."""
        data = self._call("GET", "/trading/v1/overseas/orders/today",
                          params={"cntg_cls_code": fill, "seln_byov_clcd": side},
                          ok_codes={RSP_QUERY_DONE, RSP_QUERY_MORE, RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT})
        if str(data.get("rsp_cd")) in (RSP_QUERY_EMPTY, RSP_QUERY_EMPTY_ALT):
            return []
        if str(data.get("rsp_cd")) == RSP_QUERY_MORE or str(data.get("tr_cont") or "0") == "1":
            raise MeritzApiError("당일 주문내역이 한 번에 다 오지 않음 — 전체를 확인할 수 없음",
                                 rsp_cd=str(data.get("rsp_cd") or ""))
        rows = data.get("data") or []
        return rows if isinstance(rows, list) else [rows]

    def orders_history(self, start_yyyymmdd: str, end_yyyymmdd: str, fill: str = "0") -> list[dict]:
        """기간 주문·체결 원본 행 (정정·취소도 별도 행)."""
        return self._query_all("/trading/v1/overseas/orders/history",
                               {"oder_sta_date": start_yyyymmdd, "oder_fin_date": end_yyyymmdd,
                                "seln_byov_clcd": "0", "cntg_cls_code": fill})

    def price(self, symbol: str, market: str) -> dict | None:
        """현재가. market은 시세용 거래소 코드("OQ"/"NY"/"AX"). 종목을 못 찾으면 None
        (명세: 잘못된 거래소면 오류 없이 iscd가 빈 값·가격 0으로 온다)."""
        d = self._query("/market/v1/overseas/prices",
                        {"mrkt_div_code": "OV", "mrkt_cls_code": market, "iscd": symbol,
                         "dely_rltm_cls_code": "0"})
        if not isinstance(d, dict) or not d.get("iscd"):
            return None
        return {"symbol": symbol, "market": market, "price": _num(d.get("prpr")),
                "prev_close": _num(d.get("prdy_clpr")), "open": _num(d.get("oprc")),
                "high": _num(d.get("hprc")), "low": _num(d.get("lprc"))}

    def find_price(self, symbol: str) -> dict | None:
        """거래소를 모를 때 나스닥 → 뉴욕 → 아멕스 순서로 현재가를 찾는다."""
        for market in ("OQ", "NY", "AX"):
            p = self.price(symbol, market)
            if p and p["price"] > 0:
                return p
        return None

    def market_hours(self, market_code: str = "01") -> dict:
        """장운영 상태 (시각은 한국시간 HHMM). market_code "01" 미국."""
        d = self._query("/reference/v1/overseas/market-hours", {"ovrs_stck_mrkt_tr_cls_code": market_code})
        return d if isinstance(d, dict) else {}

    def market_day(self, vendor: str = "0537") -> str:
        """그 거래소 기준 영업일자 (YYYYMMDD)."""
        d = self._query("/reference/v1/overseas/market-days", {"ovrs_exch_vndr_idno": vendor})
        return (d or {}).get("bsop_date", "") if isinstance(d, dict) else ""

    # ───────────────────────── 주문 (read_only=False 일 때만)

    def place_order(self, side: str, symbol: str, vendor: str, order_type: str, qty: int,
                    price: float | None = None) -> str:
        """매수/매도 주문 접수 → 주문번호(str). side "BUY"/"SELL", order_type은 ORDER_TYPES 키."""
        if side not in ("BUY", "SELL"):
            raise MeritzApiError(f"알 수 없는 매매 구분: {side}")
        if order_type not in ORDER_TYPES:
            raise MeritzApiError(f"알 수 없는 주문 유형: {order_type}")
        if int(qty) <= 0:
            raise MeritzApiError(f"주문 수량이 0 이하: {qty}")
        cls_code, cond_code = ORDER_TYPES[order_type]
        if order_type in MARKET_PRICE_TYPES:
            price_str = "0"
        else:
            if not price or price <= 0:
                raise MeritzApiError(f"{order_type} 주문에 단가가 없음")
            price_str = f"{float(price):.2f}"   # 미국 주식 호가 단위 0.01
        path = "/trading/v1/overseas/orders/buy" if side == "BUY" else "/trading/v1/overseas/orders/sell"
        data = self._call("POST", path, ok_codes={RSP_ORDER_OK}, state_changing=True, body={
            "ovrs_stck_symb_iscd": symbol, "ovrs_exch_vndr_idno": vendor,
            "oder_cls_code": cls_code, "oder_cond_cls_code": cond_code,
            "odqt": int(qty), "ovrs_stck_oder_prc": price_str,
        })
        d = data.get("data") or {}
        warn = str(d.get("warn_cls_code") or "0")
        if warn != "0":
            # 경고·보류 주문은 사람이 확인해야 하므로 자동으로 재전송하지 않는다
            raise MeritzApiError(f"주문이 경고/보류로 접수되지 않음 (warn_cls_code={warn}) {d.get('warn_msg', '')}".strip(),
                                 rsp_cd=str(data.get("rsp_cd") or ""), rsp_msg=str(d.get("warn_msg") or ""))
        order_no = d.get("oder_no")
        if order_no in (None, "", 0):
            raise MeritzApiError("주문 접수 응답에 주문번호가 없음")
        return str(order_no)

    def cancel_order(self, order_date: str, order_no: str, order_cls_code: str, qty: int) -> str:
        """주문 취소 → 취소 주문번호. order_cls_code는 원주문의 주문구분코드 그대로 ("32" 등)."""
        data = self._call("POST", "/trading/v1/overseas/orders/cancel", ok_codes={RSP_ORDER_OK},
                          state_changing=True, body={
                              "oder_date": order_date, "orgl_oder_no": int(order_no),
                              "oder_cls_code": order_cls_code, "odqt": int(qty)})
        d = data.get("data") or {}
        return str(d.get("oder_no") or "")
