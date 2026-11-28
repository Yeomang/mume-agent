# mume-agent

무한매수법 자동매매 에이전트. Windows 환경에서 메리츠증권 HTS(iMeritz)를 GUI 자동화하여 해외주식 주문을 자동 실행하고, 체결 데이터를 수집해 Supabase와 동기화한다.

웹 콘솔([mume-console](../mume-console))에서 HTTP API로 제어하며, 스케줄 또는 수동으로 작업을 실행한다.

> **최종 업데이트:** 2026-11-28

---

## 변경 히스토리

| 날짜 | 내용 |
|------|------|
| 2026-11-28 | [`api-migration`] Linux 준비 — `requirements.txt`의 `pywin32`·`pywinauto`에 Windows 전용 표시(`sys_platform == "win32"`, Windows 설치는 그대로), Ubuntu 서버 기본 세팅 `scripts/linux_setup.sh`(자동 보안 업데이트·Asia/Seoul·방화벽 SSH만·mume 사용자·가상환경, 여러 번 실행 가능, 앱키는 넣지 않음) |
| 2026-11-28 | [`api-migration`] 콘솔 웹 앱키 등록용 엔드포인트 — `GET /api-key/public-key`(이 서버 전용 RSA-OAEP 공개키, 개인키는 Credential Manager — 못 쓰면 `data/.api_key_rsa.pem` 권한 600), `GET /api-key/status`, `POST /api-key/verify`(풀어서 조회만, 콘솔 기록 잔고와 비교), `POST /api-key/save`(같은 암호문 재확인 후 저장), `POST /api-key/delete`. 암호문 안의 사용자·계좌가 요청과 다르거나 10분 지나면 거부(`api_key_crypto.py`). `requirements.txt`에 `cryptography` |
| 2026-11-28 | [`api-migration`] 일별 계좌수익률 API(`api_collect.save_daily_return_via_api`) — HTS [2363] CSV와 같은 모양으로 저장해 기존 `sync_daily_return_to_db`로 올림. 오늘 계좌평가액 = 자산평가 `aset_vltn_amt`, 마지막 저장일 뒤 빈 날(작업 안 도는 일·월)은 직전 값(콘솔 총자산이 날짜별 전 계좌 합이라 한 계좌만 비면 그날이 꺼져 보임, 14일 넘게 비면 오늘만), 입출금은 거래내역 실제 날짜로(입금·출금 적요 중 배당·세금·이자·이용료·환전 제외 — 2026년 HTS 입출금 3건과 원 단위 일치), 매매금액은 그날 주문 체결금액 × 지금 환율(근사). 실패해도 체결 반영은 계속. 이제 아침 작업도 모든 계좌가 API면 HTS 로그인 생략 → API 계좌는 네 작업 모두 HTS 없이 동작. 거래내역 '자료 없음' 5822 처리, 토큰 발급 연결 실패 시 5초 뒤 1회 재시도 |
| 2026-11-28 | [`api-migration`] 절세 매매 API(`hts_tax_trades`) — 앱키 있는 계좌는 체결·잔고 확인, 매도·재매수 주문, 덜 체결된 주문 취소를 API로. 취소는 이 절세 매매의 주문번호만(`api_orders.cancel_orders`) — HTS 일괄취소는 같은 시간외 작업의 다른 종목 주문까지 취소할 수 있었음. 응답 없는 주문은 다시 내지 않음(두 번 팔리거나 사지 않게). 이제 시간외 작업도 모든 계좌가 API면 HTS 로그인 생략. `place_orders`가 접수 주문번호·결과 불확실 여부를 돌려줌 |
| 2026-11-28 | [`api-migration`] 실주문 시험 스크립트 `scripts/meritz_order_test.py` — 사람이 직접 실행, 주문마다 y 확인. 체결 안 될 가격의 1주 LOC 매수·지정가 매수·LOC 매도와 MOC 매수·MOC 매도를 넣고 접수·상태·취소까지 확인 (MOC 매수 접수 여부, 시간외 지정가 확인용) |
| 2026-11-28 | [`api-migration`] 시간외·미체결 취소 작업 API — 앱키가 있는 계좌는 시간외 작업의 체결내역 조회(`save_executions_via_api`)와 거부 매도 재주문·보충매수를 API로, 미체결 일괄 취소는 당일 살아 있는 주문을 하나씩 API 취소(`api_orders.cancel_all_unfilled`, 원주문의 주문구분코드 그대로). 취소 작업은 모든 계좌가 API면 HTS 로그인 생략. 절세 매매는 아직 HTS라 시간외 작업의 HTS 로그인은 그대로 |
| 2026-11-28 | [`api-migration`] 저녁 작업 API 주문(`api_orders.py`) — 앱키가 저장된 계좌는 잔고·예수금 조회(`save_balance_via_api`), 미체결 확인, 매도·매수 주문, 당일 주문내역 저장을 HTS 화면 대신 API로 (판단 로직·예수금 배분·텔레그램은 그대로, HTS 주문유형 번호 0/3/5 → 지정가/LOC/MOC). 사용자의 모든 계좌가 API면 HTS 로그인 생략, HTS 로그인이 실패해도 API 계좌는 진행. 테스트 모드는 보낼 주문을 로그로만 남김. 주문 응답이 없으면 재전송하지 않고 '접수 여부 확인 필요'로 알림, 당일 주문내역이 잘려 오면(연속조회 미지원) 미체결을 확인할 수 없다고 보고 그 계좌 주문 전체 스킵, 잔고 조회 실패 시 그 계좌 주문 스킵. 거부 알림에 브로커 거부 사유 표시. 실주문 시험은 아직 |
| 2026-11-28 | [`api-migration`] 아침 작업 API 수집(`api_collect.py`) — Open API 앱키가 저장된 계좌는 체결내역·보유잔고·외화예수금을 HTS 화면 대신 API로 받아 HTS 경로와 같은 CSV(`all_order_execution_processed`·`stock_balance_processed`·`foreign_deposit_raw`)로 저장, 뒤의 Supabase 동기화는 그대로. 앱키는 계좌별로 Credential Manager(`secrets_manager.set_api_credentials`, 등록 `scripts/meritz_set_key.py`)에, 개발용 `.env`는 `MERITZ_ACCOUNT=사용자:계좌순번`이 맞을 때만 사용. 앱키 없는 계좌는 기존 HTS 그대로. 일별 계좌수익률은 아직 HTS. 실계좌로 11/27 체결·잔고 8개 컬럼·추정예수금·기준환율이 HTS가 넣은 Supabase 값과 같음을 확인 |
| 2026-11-28 | [`api-migration`] `meritz_convert.py` 추가 — API 기간 주문체결내역·잔고를 HTS CSV 전처리 결과와 같은 컬럼의 DataFrame으로 변환(정정·취소 제거 규칙 동일, 거부는 `주문상태`='거부'), 기존 Supabase 동기화 코드를 그대로 쓰기 위함. 실계좌 11월 체결 76건·보유수량·평단이 Supabase 기록과 모두 일치함을 확인 |
| 2026-11-28 | [`api-migration`] `meritz_api`: 현재가·장운영 조회가 성공 코드를 `0000`으로 돌려줘 실패로 잘못 판정되던 것 수정 (실계좌 연결 시험에서 확인) |
| 2026-11-28 | [API 전환 1단계·`api-migration` 브랜치] 메리츠 Open API 클라이언트 `meritz_api.py` 추가 — HTS 화면 자동화를 REST 호출로 바꾸기 위한 해외주식 조회(잔고·외화예수금·주문가능금액·당일/기간 주문체결내역·현재가·장운영·영업일)와 주문(LOC/MOC/LOO/MOO/지정가/시장가 매수·매도, 취소). 앱키 하나 = 계좌 하나, mac_address 헤더 필수, rsp_cd로 성공 판정(조회 5766/5762/5820, 주문 0001), 토큰 무효 시 1회 재발급, 초당 한도(EGW00200) 재시도, 연속조회 키 원본 유지, 주문 시간초과는 재전송 안 함, 경고/보류(warn_cls_code≠0) 주문은 자동 재전송 안 하고 실패 처리, 기본 조회 전용(read_only). 연결 시험 `scripts/meritz_smoke_test.py`(조회만, 키·토큰·계좌번호 출력 안 함) |
| 2026-11-26 | [보안] `/deploy` 배포 URL 검사 강화(`hts_agent._is_allowed_release_url`) — 예전엔 `github.com/yeomang` 앞부분만 봐서 `github.com/yeomangx/...` 같은 다른 계정·저장소 zip도 받아 코드를 바꿀 수 있었음. 이제 `https://github.com/Yeomang/mume-agent/releases/download/`로 시작하는 주소만 허용(https·github.com·기본 포트만, 사용자정보·쿼리·`..`·`%`·`//`·역슬래시 거부). 콘솔·Actions가 보내는 주소는 이것뿐이라 배포는 그대로 |
| 2026-11-26 | 아침 체결 메시지: 브로커가 거부한 주문은 빼고 표시 (저녁에 거부 알림을 이미 보냈고, '미체결'로 보이면 헷갈림) |
| 2026-11-26 | 저녁 작업 거부 주문 처리(`hts_orders_from_supabase.py`) — 주문내역 메시지와 콘솔 주문 상태 기록에서 거부된 주문을 뺌(접수조차 안 된 주문이 '실제 HTS 주문내역'에 섞여 새 주문과 헷갈림, 주문 상태엔 '주문됨'으로 잘못 기록), 거부 알림은 처음 보는 거부 주문만 보냄(`data/rejected_alerted.json`에 36시간 기록) — 2026-11-25 V4.0 리버스 매수가 수정 후 저녁 작업을 다시 돌렸을 때 앞서 거부된 $40.24 주문이 목록에 남고 거부 알림이 또 온 사례. 접수된 주문이 하나도 없으면 '(접수된 주문 없음)' 표시 |
| 2026-11-23 | **절세 매매 실행** 추가(`hts_tax_trades.py`, `tax_trades_store.py`) — 콘솔에서 예약한 '같은 수량 팔고 다시 사기'를 시간외 작업이 계좌별 처리 뒤 **한 번에 끝냄**: 예수금으로 다시 살 수 있는 만큼만 시간외 현재가×0.97 지정가로 팔고, 같은 세션에서 +1%→+3%→+5% 지정가로 다시 삼(매번 그때 예수금 안에서, 덜 사지면 미체결 취소 후 다음 단계, 주문창 오류는 한 번 더). 주문을 넣기 **직전에** 그 주문(날짜·매수/매도·수량·가격)을 `tax_trades.orders`에 적고(기록이 안 되면 주문 안 함), 수량은 [6104] 보유잔고 전후 차이, 체결가·주문번호는 [6114]에서 확정. 아침 체결 반영·시간외 보충 판단은 이 기록과 주문번호로 절세 매매 주문을 빼고(`split_tax_rows`), 다시 못 산 수량은 그날 매도가로 '절세 미매수분' 사이클 매도 한 줄을 넣어 보유수를 HTS와 바로 맞춤. 에이전트가 실행 중 멈춘 건(실행중 15분 넘게 그대로)은 아침 체결 반영이 체결내역으로 결과를 정리. 기록 조회가 실패하면 그 종목만 이번 반영을 건너뜀(10시 2차 수집에서 다시). 절세 매매를 한 사이클의 텔레그램 평단가·평가손익은 사이클 평단 기준(증권사 평균단가 병기). 이번 작업에서 보충매수·재주문을 낸 종목은 다음 거래일로 미룸, 사이클 지정 수동 실행에선 실행 안 함. USD 예수금 읽기를 `utils.read_usd_deposit`로 옮김(저녁 주문과 공용) |
| 2026-11-20 | 저녁 주문: V3.0 **실제 예수금 기준 잔금소진** — 엔진 잔금으로는 1주를 살 수 있어도 계좌 예수금(앞 사이클 배분 뒤 남은 돈)으로 별%LOC매수 1주도 못 사면 별%LOC매도를 MOC매도로 바꾸고 그날 매수를 쉼(`hts_orders_from_supabase.py`). 엔진 잔금과 실제 예수금이 조금만 어긋나도(5번 계좌 약 $77) 매수가 0주로 막혀 T가 멈추고 MOC매도도 안 나가던 위험 대응. 예수금을 못 읽으면 판정하지 않음, 쿼터매도기간·엔진 잔금소진은 엔진 결과 그대로 |
| 2026-11-19 | V3.0 잔금소진 표시 — 콘솔 엔진이 잔금(실제 현금)으로 1주도 못 사는 날 별%LOC매도를 MOC매도로 바꾸는 규칙(mume-console calc_engine)에 맞춰 주문/체결 메시지에 '(잔금소진 → MOC매도)' 표시 |
| 2026-11-11 | 텔레그램 표시 수정 — ① V4.0 리버스모드는 주문/체결 메시지의 '1회매수금' 대신 실제로 쓰는 **리버스 매수금(현금/4)** 표시(1회매수금=잔금/(분할수-T)는 막바지에 커져 #302에서 $6,699로 보였으나 리버스에선 안 씀) ② 예수금 부족 경고에서 본 매수가 예수금보다 클 때 문구를 '살 수 있는 수량까지 줄여 주문'으로 바로잡음(전엔 줄이기 전 문구 '일부 실패할 수 있습니다'가 남아 있었음), '하락대비추가매수은' 조사 오타 수정 |
| 2026-11-11 | 애프터마켓: V2.2가 쿼터손절모드면 체결 0건이어도 보충매수를 하지 않음 — 쿼터손절모드는 평단 -10% 이하에서 쿼터 1회매수금만 사는 구간이라 미체결이 전략상 정상인데, 1회매수금(원금/분할수)을 현재가+3%로 사버리던 문제. 거부 알림·거부된 매도 재주문은 그대로 |
| 2026-11-10 | 저녁 주문 예수금 배분 — ① 본 매수(평단·큰수·dip 등)가 남은 예수금보다 크면 살 수 있는 수량으로 줄여 주문(통째로 거부되지 않게, 수수료 여유 0.5%) ② 하락대비추가매수는 뒤 사이클 본 매수 몫까지 남긴 돈 안에서만 높은 가격부터 낸다(넘치는 낮은 가격은 뺌). 줄이거나 뺀 내용은 주문 내역 메시지에 표시. 앞 사이클 하락대비추가매수가 예수금을 먼저 묶어 뒤 사이클 본 주문이 통째로 실패하던 문제(11/10 홍승표 5번 SOXL→TQQQ). 예수금 부족 경고의 예상 매수 합계에 하락대비추가매수 포함(본 주문/하락대비추가매수 나눠 표시). 실현손익금이 음수인데 마이너스 없이 나가던 텔레그램 표시 수정(2026-04-21부터) |
| 2026-11-08 | 보낸 텔레그램 메시지를 Supabase `telegram_message_log`에 한 건씩 기록(`utils.send_telegram_message` → `_log_telegram_message`) — 콘솔 관리자 페이지 'Telegram 발송 이력'에서 조회. 받는 사람은 이 에이전트 텔레그램 설정의 주인(`Config.TELEGRAM_OWNER_ID`, 콘솔 지연 알림은 그 사이클 주인), 작업 이름(`JOB_NAME`)·봇 종류·성공 여부·실패 사유(봇 토큰은 가림) 포함. 기록이 실패해도 알림은 그대로 |
| 2026-11-04 | CSV 저장·컨트롤 탐색·아침 작업 보강 — ① `find_control_by_criteria`가 컨트롤이 없으면 다시 찾지 않고 바로 None을 돌려주던 버그 수정(`retries`대로 재시도, `silent`는 그대로 1회) ② CSV 저장을 `save_csv_via_dialog`로 통일: 예전 파일 삭제 → 저장 창 닫힘·새 파일 생성 확인 → 실패 시 1회 재입력, 그래도 안 되면 저장 창을 닫고 예외 (예전 파일을 이번 결과로 읽거나 남은 저장 창이 다음 화면을 막던 문제 — 11/04 홍승표 4번 [6104] 실패) ③ 저장 전 남아 있던 '다른 이름으로 저장' 창 닫기 (HTS 프로세스 창만 — 메모장 등 다른 프로그램 창은 건드리지 않음) ④ 아침 작업: 계좌 하나가 실패해도 HTS 재로그인 후 다음 계좌 진행, 끝나면 실패 계좌 텔레그램 알림 + 작업은 오류로 종료 |
| 2026-11-02 | hts_agent: 포트 9000 리슨 감시 추가 — Windows asyncio가 접속 수락 오류(WinError 64)로 리슨 소켓을 닫아 프로세스는 살아 있는데 오프라인이 되던 문제, 3번 연속 접속 실패 시 프로세스 종료 → bat가 재시작 |
| 2026-11-01 | 배포 시점·버전 표시 — GitHub Actions가 배포 zip에 `agent_version.py`(SHA·커밋 시각·메시지)를 넣고 `/deploy-status`가 `version`으로 알려줌(수동 배포는 sha가 "manual"이라 콘솔 값으로는 알 수 없었음). `deploy_info.deployed_at`은 실제로 파일이 바뀐 배포 시각만('이미 최신' 확인은 `checked_at`) |
| 2026-11-01 | 로그인 직후 순서 변경: 팝업 감시 시작 → 알려진 팝업이 닫힐 때까지 대기(`wait_known_popups_closed`) → ESC 10회 — CDD 모달이 떠 있는 동안 보낸 ESC가 공지사항 창([9501])에 닿지 않아 김경민 HTS에 공지 창이 계속 남던 문제 |
| 2026-11-01 | 작업 실행 때 cmd 창이 뜨지 않게 — `/run`은 `CREATE_NEW_CONSOLE` → `CREATE_NO_WINDOW`(에이전트와 콘솔 분리는 유지, 창만 없음), 스케줄러(main_*.bat)로 실행돼 뜬 창은 `main_*.py` 시작 때 `hide_job_console()`로 숨김. CDD 팝업 '확인'은 글자 없는 버튼(win32 Button 4개·UIA 이름 없음, 서버 로그)이라 `KNOWN_POPUPS`에 `pick: "bottom"`(보이는 버튼 중 맨 아래)으로 지정, 고른 버튼 id·위치를 로그에 남김 |
| 2026-11-01 | `hts_popups.click_button`: UIA 버튼 찾기 대기를 5초 → 1초로(그동안 팝업이 자동화를 막지 않게), 버튼을 못 찾으면 그 창의 win32·UIA 컨트롤 구조를 한 번 로그에 남김 — CDD 팝업 '확인'이 win32·UIA 이름으로 안 잡혀 창 닫기로 처리된 것 확인(2026-11-01 서버 로그) |
| 2026-11-01 | `hts_popups.click_button`: 팝업이 어떤 방법(win32 버튼 / UIA 버튼 / 창 닫기)으로 닫혔는지 로그에 남김 — CDD 팝업의 '확인'을 정확히 누르는지 서버에서 확인하기 위해 |
| 2026-11-01 | `hts_popups.py` 추가(vr-agent와 같은 파일) — 로그인 뒤 백그라운드에서 알려진 팝업(CDD 재이행 도래 고객 안내)을 '확인'으로 자동으로 닫고 텔레그램 알림(모달이 떠 있으면 [6104] 탭 클릭이 막혀 잔고 조회가 실패하던 문제). GUI 작업이 실패하면 그때 떠 있던 HTS 창 제목·문구를 로그·텔레그램으로 보고(`with_desktop_retry`) — 처음 보는 팝업을 목록에 추가하기 위해 |
| 2026-11-01 | `cert_guard.py` 추가(vr-agent와 같은 파일) — HTS 로그인 중 '인증서 만료공지'를 '확인'으로 닫고 작업별 봇으로 텔레그램 알림·`/cert-status`로 콘솔 표시(공지가 로그인을 막아 300초 대기 후 실패하던 문제), VR의 공동인증서 비밀번호 거부 차단을 무매에도 적용(`/cert-unlock`, `/password-status`의 `cert_rejected`), 갱신 후 인증서가 여러 개면 만료일이 가장 늦은 것 선택 |
| 2026-10-19 | `GET /vr/logs` — VR 에이전트 로그(vr-agent/log.log) 끝부분을 원격으로 확인 (서버 화면 없이 VR 문제 진단) |
| 2026-10-19 | VR 감시(워치독) — 무매 에이전트가 5분마다 VR 에이전트(main_vr.py)를 확인해 꺼져 있거나(창 닫힘) 멈춰 있으면(`vr-agent/data/alive.json` 20분 이상 정지, HTS가 떠 있으면 90분까지 대기) VR만 PID로 종료 후 자동 시작 작업으로 다시 켬(시간당 최대 3회, `vr_config.json`의 `watchdog: false`로 끔). `GET /vr/agent-status`·`POST /vr/agent-restart`(웹 '다시 시작' 버튼) 추가. 서버에 무매 에이전트만 켜져 있으면 VR도 유지되도록 — VR 에이전트 창이 닫혀 18시간 오프라인이던 사례 |
| 2026-10-15 | [보안] DB 접속을 '에이전트 DB 토큰'으로 — 콘솔 `/api/agent/db-token`(X-Agent-Key)에서 6시간 JWT(이 서버 사용자 목록)를 받아 접속, 만료 30분 전 갱신. 무매 테이블 RLS 적용 대비(공개 키로는 행이 안 보이게 됨). 토큰 실패 시 공개 키 폴백, 현재 방식은 `/deploy-status`의 `db_mode` |
| 2026-10-13 | VR 설치에서 HTS 사용자 입력 제거(웹 '계좌 관리'의 계좌마다 지정) + `/vr/passwords` 추가 — 무매 '비밀번호 등록'처럼 사용자별 인증서·계좌별 계좌 비밀번호를 VR 전용으로 저장/초기화(없으면 무매 것 사용) |
| 2026-10-13 | `/vr/configure` 조회: 알림 방식 기록이 없는 예전 설치는 저장된 봇 토큰이 무한매수 봇과 같은지로 판단(VR 전용 봇을 무매 봇으로 잘못 표시하던 문제) |
| 2026-10-13 | 배포 시 `vr_installer.py`가 바뀌어도 에이전트 재시작 — 지금까지는 hts_agent.py가 바뀔 때만 재시작해 import된 모듈 변경(/vr/configure 추가)이 반영되지 않았음 |
| 2026-10-13 | VR 설치 옵션 — 알림 방식(무매 주문 봇 공유/VR 전용 봇/끔)과 무매와 다른 VR 계좌 비밀번호를 설치 때 선택, 설치 후 `/vr/configure`로 재설치 없이 변경 |
| 2026-10-13 | VR 예약주문 에이전트 원격 설치(`vr_installer.py`, `/vr/install`·`/vr/install-status`) — VR 웹 콘솔 설정에서 [서버에 설치]를 누르면 이 에이전트가 vr-agent를 mume-agent 옆 `vr-agent` 폴더에 내려받아(VR 콘솔 주소만 허용, 연결 키 인증) 가상환경·패키지 설치, 팬딩 로그인 확인 후 비밀번호·연결 키 저장, 설정 생성(HTS 경로·텔레그램은 이 에이전트 값 재사용, 인증서·계좌 비밀번호는 mume 항목을 vr-agent가 직접 읽음), 로그온 자동 실행(`VR_Agent_Startup`) 등록·시작. 기존 mume 작업·파일과 무관 |
| 2026-09-02 | 8/27경부터 매수 LOC 주문이 전부 지정가(보통)로 잘못 접수되던 버그 수정(`hts_order_buy.py`). 메리츠 HTS 매수화면에 새 알고리즘 주문유형(LOO 등)이 추가되며 automation_id="3865"로 매칭되는 컨트롤이 2개→3개로 늘어, 실제 유형 드롭다운을 찾는 `CTRL_INDEX_DROPDOWN_TYPE_BUY`가 index=1(엉뚱한 무관 컨트롤)을 클릭하고 있었음 — 진단 스크립트(`diagnose_buy_type_dropdown.py`)로 실주문 없이 `{PGUP}{DOWN N}{ENTER}` 결과를 N별로 직접 확인해 index=2가 실제 드롭다운임을 확정. `order_type_index` 값(0=보통, 3=LOC 등)은 그대로 유효함을 함께 확인 — 컨트롤을 못 찾아 값 자체를 못 넣고 있었을 뿐 |
| 2026-08-22 | LOC 매도가 실시간가 기준 자동 보정(`_apply_price_guard()`, 8/1~8/4 도입)을 제거 — LOC 매도가는 다시 계산가 그대로 주문한다. 재검토 결과 매도 주문가 자체를 바꾸는 건 원치 않는 방향으로 결론(`hts_orders_from_supabase.py`). 대신 브로커가 거부한 매도 주문을 애프터마켓 job이 감지해 원래 가격 그대로 지정가로 재주문하도록 신규 추가 — 거부 후 장중 상승으로 원래 체결됐어야 하는 케이스를 놓치지 않기 위함(현재가 사전 체크 없이 지정가로 넣어 시장에 맡김)(`hts_orders_aftermarket.py`) |
| 2026-08-04 | 일별 계좌수익률([2363] 화면) 조회기간 시작일/종료일 지정 기능 추가(`hts_daily_return_save_to_csv.py` — automation_id 3835/3840) + 콘솔에서 수동으로 재조회할 수 있는 `refresh_daily_return` 잡 추가(`main_refresh_daily_return.py`, `hts_agent.py`, mume-console `automation.js`/`index.html`). 이전엔 화면 기본값(최근 1개월)만 조회 가능해 과거 기간을 보충하려면 '다음' 버튼이 스스로 활성화될 때까지 기다리는 수밖에 없었음 |
| 2026-08-04 | `_apply_price_guard()`가 가격을 보정했을 때 보정된 주문(`sell_orders`/`buy_orders`)에 `note`(예: "가격보정: 계산가 $96.54 → $97.51 (...)")를 태깅(`hts_orders_from_supabase.py`). `order_status` 기록은 이 dict가 아니라 HTS 실제 주문내역 CSV 기반으로 별도 구성되기 때문에, (side, 보정된 가격)으로 매칭해 CSV 기반 기록에도 note를 붙이도록 함. mume-console `/api/order-status`가 이 note를 저장하고, 사이클 상세 차트 툴팁에 "이 날 가격보정 있었음"으로 표시(`order_status.note` 컬럼 추가 — `043_add_order_status_note.sql`) |
| 2026-08-03 | 텔레그램 진행률 표시에 V3.0/V4.0 쿼터매도기간("(쿼터매도기간)") 추가 — mume-console `calc_engine.py`가 새로 노출한 `computed.in_quarter` 필드 사용(`hts_orders_from_supabase.py`, `order_execution_update_supabase.py`). V2.2 쿼터손절모드와 같은 표시 방식. 겸사겸사 `order_execution_update_supabase.py`(체결 내역 메시지)엔 V2.2 쿼터손절모드 표시 자체가 원래 없었던 사각지대도 같이 채움 |
| 2026-08-03 | 텔레그램 주문/체결 메시지의 종목 표시를 "SOXL (V4.0)"처럼 방법론 버전만 보여주던 것에서, V4.0 리버스모드일 땐 "SOXL (V4.0 리버스모드)"로 구분 표시하도록 수정(`hts_orders_from_supabase.py`, `order_execution_update_supabase.py`). 리버스모드는 일반모드와 매매 로직이 크게 달라서(매도가 정상적으로 나가는 구조) 표시 없이는 리버스모드 진입 사실을 메시지만 보고 알 수 없었음 |
| 2026-08-03 | `_apply_reverse_price_guard()`를 `_apply_price_guard()`로 일반화하고 버그 2건 수정(`hts_orders_from_supabase.py`). ① 매도가가 클램프될 때 짝지어진 리버스모드 매수가(별지점−0.01)를 독립적으로 같은 경계값에 클램프해버려 매도/매수가 동일 가격이 되며 설계된 1센트 스프레드가 사라지던 버그 — 매도만 클램프하고 매수는 "보정된 매도가−0.01"로 파생하도록 수정. ② 실시간가 소스로 쓰던 `_get_aftermarket_price()`(yfinance fast_info)가 장 시작 전 등 시세 갱신 전 구간에서 직전 종가를 반환하던 문제 — 이미 로드된 HTS 잔고 CSV의 실제 브로커 현재가를 우선 쓰는 `_get_live_price()`로 교체(`_convert_orders_for_aftermarket()`도 동일 적용). ③ 가드 적용 범위를 리버스모드 전용에서 "LOC로 나가는 모든 매도 주문"(일반모드 별%LOC매도가, 쿼터손절모드 -10%LOC매도가 포함)으로 확장 — 매수 쪽은 이미 큰수매수가(dip_buy_price)가 실시간가 기반 안전장치 역할을 하므로 이 확장 대상에서 제외 |
| 2026-08-03 | main_evening.py: `account_cash_balance` upsert에서 `deposit`/`krw_value`/`withdrawable` 필드 제거 — mume-console 쪽 Supabase 테이블 필드 전수 분석 중, 이 값들은 쓰기만 되고 콘솔·에이전트 어디서도 저장 이후 다시 읽지 않는 죽은 컬럼임을 확인(실제 화면·계산엔 `estimated_deposit`/`exchange_rate`만 사용됨). mume-console의 `042_drop_batch_dead_columns.sql`로 해당 컬럼 자체도 제거 |
| 2026-08-01 | V4.0 리버스모드 매도/매수 주문가(직전 5거래일 종가평균 기반)가 실시간가 대비 사이클 설정값(`dip_buy_rate`, 기본 15%)을 넘게 벌어지면 브로커 거부(NBBO 이탈)를 막기 위해 실시간가 기준으로 자동 보정하는 `_apply_reverse_price_guard()` 추가(`hts_orders_from_supabase.py`) — 2026-07-31 사이클 #294에서 매도 주문이 "96.54>24.88% Limit 20.00% thru nbbo" 사유로 브로커 거부됐는데 아무도 알지 못했던 사례가 계기. 저녁/애프터마켓 양쪽에서 브로커 거부("주문상태"="거부") 주문을 즉시 텔레그램으로 알림하도록 추가 — 기존엔 이 상태를 아예 안 봐서 거부돼도 조용히 넘어갔음. 짝을 이루는 mume-console 수정: V3.0 쿼터매도 진입 첫날 매도(MOC)+매수(LOC)가 동시에 나가던 버그(`calc_engine.py`) |
| 2026-07-29 | config.py: HTS_EXE_PATH 하드코딩 기본값을 실제 근거 없이 지어낸 값(C:\MeritzFire\iMeritz\imeritzmain.exe)에서 실제 확인된 설치 경로(C:\메리츠증권\iMERITZ XII\Main\imeritz.exe)로 수정. 새 서버(Lightsail)에 처음 배포할 때 imeritzmain.exe를 직접 실행하면 "실제 서버에서는 [imeritzmain] 로그인을 통하여 실행해주십시오" HTS 자체 팝업이 뜨며 멈추는 문제를 발견 — imeritz.exe(정식 런처)를 거친 적 없는 새 기기에서만 발생. 기존에 이미 DB(agent_settings.hts_exe_path)나 .env에 경로를 저장해둔 계정은 영향 없음, 신규 온보딩 시의 폴백 기본값만 변경됨 |
| 2026-07-28 | get_unfilled_tickers_dict: 그리드가 비어 팝업이 안 떴을 때 보내던 send_keys("{ESC}")가, 열려있는 팝업이 없는 상태라 [06100] 주문 창 자체를 닫아버려 그 직후 order_window.close()가 ElementNotVisible로 실패하던 버그 수정. ESC 전송 제거 + 모든 order_window.close() 호출을 실패해도 무시하도록 방어 |
| 2026-07-28 | get_unfilled_tickers_dict/hts_orders_from_supabase.py: 미체결 조회 실패 로그가 str(e)만 남겨 빈 문자열 예외(일부 COM 에러 등)의 원인을 알 수 없던 문제 수정. 예외 타입 + traceback을 함께 남기도록 로깅 보강 |
| 2026-07-28 | get_unfilled_tickers_dict: send_keys("{ESCAPE}") 오타 수정 → "{ESC}" (pywinauto에서 정의되지 않은 코드라 "Unknown code: ESCAPE" 예외 발생). 이전엔 wait_for_window 버그로 이 분기가 실행된 적이 없어 드러나지 않다가, 그 버그를 고치자마자 처음 실행되며 발견됨 |
| 2026-07-28 | hts_agent.py: /deploy가 실행 중인 작업 때문에 거부되면(409) 요청을 PENDING_DEPLOY로 기억해두고, 백그라운드 스레드(30초 주기)가 작업 종료를 감지해 자동으로 재적용하도록 개선. 이전엔 콘솔에서 수동으로 /deploy를 다시 눌러야 했음 |
| 2026-07-28 | get_unfilled_tickers_dict: wait_for_window가 못 찾을 때 예외를 던진다고 잘못 가정해 try/except로 감쌌던 버그 수정 (실제로는 None 반환 — utils.py:449). 이 때문에 미체결 그리드가 비어있어 저장창이 안 떠도 "정상 없음" 분기가 전혀 실행되지 않고 항상 "CSV 생성 안 됨" 실패로 빠지고 있었음. 리턴값을 직접 확인하는 방식으로 교체 |
| 2026-07-28 | get_unfilled_tickers_dict: 화면 진입/탭 클릭/그리드 우클릭/메뉴 선택 등 단계별 로그를 다른 CSV 저장 함수들과 동일한 수준으로 추가 (실패 시 정확히 어느 단계에서 멈췄는지 로그만으로 진단 가능하도록) |
| 2026-07-28 | get_unfilled_tickers_dict(미체결 조회): CSV 저장이 조용히 실패하며 며칠 전 파일을 계속 재사용해 미체결 오판(evening job 전체 스킵)이 8일간 지속되던 근본 버그 수정. 저장 전 기존 파일 삭제 + 실패 지점을 예외로 승격해 호출부(hts_orders_from_supabase.py)가 "확인된 없음"과 "확인 실패"를 구분해 안전 스킵하도록 변경. save_orders_history(주문내역 저장)에도 동일한 파일 삭제 적용 |
| 2026-07-27 | main_cancel_orders.py: logging.basicConfig() 호출 순서를 다른 import보다 앞으로 이동 (다른 모듈이 root logger에 먼저 핸들러를 붙여 log.log에 아무 로그도 안 남던 버그 수정) |
| 2026-06-27 | README 최초 작성 — 전체 아키텍처, 파일 구조, 작업 흐름, 데이터 파이프라인 문서화 |

---

## 목차

- [시스템 개요](#시스템-개요)
- [파일 구조](#파일-구조)
- [주요 컴포넌트](#주요-컴포넌트)
  - [HTTP API 서버 (hts_agent.py)](#http-api-서버-hts_agentpy)
  - [진입점 스크립트 (main_*.py)](#진입점-스크립트-main_py)
  - [HTS 자동화 모듈](#hts-자동화-모듈)
  - [데이터 파이프라인 모듈](#데이터-파이프라인-모듈)
  - [인프라 모듈](#인프라-모듈)
- [일별 작업 흐름](#일별-작업-흐름)
  - [저녁 작업 (Evening Job)](#저녁-작업-evening-job)
  - [아침 작업 (Morning Job)](#아침-작업-morning-job)
  - [시간외 작업 (Aftermarket Job)](#시간외-작업-aftermarket-job)
  - [미체결 취소 작업 (Cancel Orders Job)](#미체결-취소-작업-cancel-orders-job)
- [HTS GUI 자동화 패턴](#hts-gui-자동화-패턴)
- [데이터 파이프라인](#데이터-파이프라인)
- [설정 및 환경 변수](#설정-및-환경-변수)
- [보안](#보안)
- [배포 파이프라인](#배포-파이프라인)
- [실행 방법](#실행-방법)
- [크로스 플랫폼 참고사항](#크로스-플랫폼-참고사항)

---

## 시스템 개요

```
┌─────────────────────────────────────────────────────────────────┐
│                         mume-console (웹)                        │
│              FastAPI + Supabase + 프론트엔드 대시보드             │
└────────────────────────┬────────────────────────────────────────┘
                         │  HTTP API (X-Agent-Key 인증)
                         ▼  POST /run?job=evening 등
┌─────────────────────────────────────────────────────────────────┐
│                   hts_agent.py (포트 9000)                       │
│          FastAPI HTTP 서버 — 웹콘솔 ↔ 에이전트 브릿지            │
│  /run  /stop  /status  /logs  /processes  /deploy  /passwords   │
└──────────┬───────────────┬──────────────────┬───────────────────┘
           │ subprocess    │ subprocess        │ subprocess
           ▼               ▼                  ▼
    main_evening.py  main_morning.py   main_aftermarket.py
    main_cancel_orders.py
           │
           ▼
    ┌──────────────────────────────┐
    │  HTS (iMeritz) GUI 자동화    │
    │  pywinauto + win32gui        │
    │  [6100] 주문  [6104] 잔고    │
    │  [6114] 체결내역             │
    └──────────┬───────────────────┘
               │  CSV 내보내기
               ▼
    ┌──────────────────────────────┐
    │  전처리 (pandas)             │
    │  order_execution / balance   │
    └──────────┬───────────────────┘
               │  upsert/insert
               ▼
    ┌──────────────────────────────┐
    │       Supabase (DB)          │
    │  cycle_master / cycle_trades │
    │  account_stock_balance       │
    │  account_cash_balance        │
    └──────────────────────────────┘
```

---

## 파일 구조

```
mume-agent/
│
├── hts_agent.py                  # FastAPI HTTP 서버 (웹콘솔 ↔ 에이전트 통신)
│
├── main_evening.py               # 저녁 작업 진입점 (잔고조회 + 매도/매수 주문)
├── main_morning.py               # 아침 작업 진입점 (체결내역 수집 + Supabase 동기화)
├── main_aftermarket.py           # 시간외 작업 진입점 (추가 매수)
├── main_cancel_orders.py         # 미체결 주문 일괄 취소 진입점
├── main_refresh_balance.py       # 잔고 수동 갱신
├── main_refresh_daily_return.py  # 일별 계좌수익률 수동 재조회 (기간 지정 가능)
│
├── hts_login.py                  # HTS 실행 + 공동인증서 로그인
├── cert_guard.py                 # 공동인증서 로그인 보호 (vr-agent와 같은 파일 — scripts/check_shared.sh로 확인)
├── hts_popups.py                 # HTS 팝업 감시: 알려진 팝업 자동 닫기 + 실패 때 떠 있던 창 보고 (vr-agent와 같은 파일)
├── hts_order_buy.py              # 해외주식 매수 주문 ([6100] 화면)
├── hts_order_sell.py             # 해외주식 매도 주문 ([6100] 화면)
├── hts_cancel_orders.py          # 미체결 주문 일괄 취소 ([6100] 미체결 탭)
├── hts_orders_from_supabase.py   # Supabase 주문 데이터 → HTS 주문 실행 (핵심 비즈니스 로직)
├── hts_orders_aftermarket.py     # 시간외 추가 매수 로직
├── hts_tax_trades.py             # 절세 매매(같은 수량 팔고 다시 사기) 실행 — 시간외 작업에서 호출
├── tax_trades_store.py           # 절세 매매 DB 조회·갱신, 체결내역에서 절세 매매 주문 제외·미매수분 사이클 매도 줄
├── hts_orders_execution_save_to_csv.py  # 체결내역 CSV 저장 ([6114] 화면)
├── hts_orders_history_save_to_csv.py    # 주문내역 CSV 저장 ([6100] 주문체결 탭)
├── hts_stock_balance_save_to_csv.py     # 보유잔고 CSV 저장 ([6104] 화면)
├── hts_daily_return_save_to_csv.py      # 일별 계좌수익률 CSV 저장 ([2363] 화면)
│
├── order_execution_data_preprocessing.py # 체결내역 CSV 전처리 (이중 헤더 처리)
├── order_history_data_preprocessing.py   # 주문내역 CSV 전처리
├── stock_balance_data_preprocessing.py   # 잔고 CSV 전처리
├── order_execution_update_supabase.py    # 전처리된 체결 데이터 → Supabase 동기화
├── daily_return_update_supabase.py       # 일별 계좌수익률 CSV → Supabase 동기화 + 콘솔 재계산 트리거
│
├── config.py                     # 환경 변수 로드 + DB 설정 병합
├── secrets_manager.py            # Windows Credential Manager 래퍼 (비밀번호·Open API 앱키 관리)
├── supabase_client.py            # Supabase 클라이언트 싱글톤 + 페이지네이션
├── automation_target_store.py    # 자동화 대상 사용자/계좌 조회 (Supabase)
├── job_control.py                # 작업 PID 추적 (pids/ 디렉터리)
├── utils.py                      # 윈도우 관리, UI 컨트롤, 프로세스, 텔레그램, 거래일 판별
├── meritz_api.py                 # 메리츠 Open API 클라이언트 (해외주식 조회·주문, HTS 대체용 — API 전환 작업 중)
├── meritz_convert.py             # 메리츠 API 응답 → HTS CSV 전처리 결과와 같은 DataFrame (체결내역·잔고)
├── api_collect.py                # 아침 작업 API 수집 — 앱키 있는 계좌의 체결·잔고·예수금을 HTS 경로와 같은 CSV로 저장
├── api_orders.py                 # 저녁 작업 API 주문 — 미체결 확인·매도/매수 주문·당일 주문내역 (HTS 주문 화면 대신)
├── api_key_crypto.py             # 콘솔 웹 앱키 등록용 서버 키 (브라우저가 공개키로 암호화 → 이 서버만 풂)
│
├── hts_agent.bat                 # 무한루프 래퍼 — 에이전트 종료 시 자동 재시작
├── main_morning.bat              # 아침 작업 직접 실행 bat
├── main_evening.bat              # 저녁 작업 직접 실행 bat
├── main_aftermarket.bat          # 시간외 작업 직접 실행 bat
├── main_cancel_orders.bat        # 미체결 취소 직접 실행 bat
├── setup.bat                     # 원클릭 Windows 설치 스크립트
├── scripts/meritz_smoke_test.py   # 메리츠 Open API 연결 시험 (조회 전용, .env의 MERITZ_APP_KEY/SECRET 사용)
├── scripts/meritz_set_key.py      # 서버에서 계좌별 Open API 앱키를 Credential Manager에 등록·삭제
├── scripts/meritz_order_test.py   # Open API 실주문 시험 (사람이 실행, 1주·체결 안 될 가격, 접수→취소 확인)
├── scripts/linux_setup.sh         # Ubuntu 서버 기본 세팅 (방화벽 SSH만, 가상환경·의존성) — Linux 전환 준비
│
├── requirements.txt              # Python 패키지 의존성
├── .env.example                  # 환경 변수 예시
├── .gitignore
│
├── data/                         # 런타임 데이터 (gitignore 대상)
│   ├── all_order_execution_raw/      # HTS 체결내역 원본 CSV
│   ├── all_order_execution_processed/ # 전처리된 체결내역
│   ├── order_history_raw/            # HTS 주문내역 원본 CSV
│   ├── order_history_processed/      # 전처리된 주문내역
│   ├── stock_balance_raw/            # HTS 잔고 원본 CSV
│   ├── stock_balance_processed/      # 전처리된 잔고
│   ├── foreign_deposit_raw/          # 외화예수금 원본 CSV
│   ├── daily_return_raw/             # HTS 일별 계좌수익률 원본 CSV
│   └── rejected_alerted.json         # 이미 알린 거부 주문 (36시간 보관, 같은 날 재실행 때 중복 알림 방지)
│
└── pids/                         # 작업별 PID 파일 (running job 추적)
```

---

## 주요 컴포넌트

### HTTP API 서버 (hts_agent.py)

웹 콘솔과 에이전트 사이의 브릿지. FastAPI로 구현되며 포트 9000에서 실행된다.

모든 엔드포인트는 `X-Agent-Key` 헤더로 인증한다 (`/health` 제외). 키가 설정되지 않으면 `/health` 외 모든 요청을 차단한다 (타이밍 공격 방지를 위해 `hmac.compare_digest` 사용).

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/health` | 헬스체크 (인증 불필요) |
| POST | `/run?job=<type>` | 작업 실행 subprocess 생성 |
| POST | `/stop?job=<type>` | 작업 중지 + HTS 프로세스 종료 + 입력 잠금 해제 |
| GET | `/status?job=<type>` | 작업 상태 조회 (`never_run` / `running` / `success` / `error` / `stopped`) |
| GET | `/logs` | log.log tail 조회 |
| GET | `/processes` | HTS/Python 프로세스 상태 조회 |
| GET | `/password-status?users=<csv>` | 비밀번호 설정 여부 확인 (+ `cert_rejected`: 공동인증서 비밀번호 거부 기록) |
| POST | `/cert-unlock` | 공동인증서 비밀번호 거부 기록 해제 (`{"user"}` — 같은 비밀번호가 실제로 맞을 때) |
| GET | `/cert-status` | 인증서 만료공지로 확인한 사용자별 만료 예정 (`{"certs": [{user, expire, days_left, seen_at, message}]}`) |
| POST | `/update-passwords` | 비밀번호 저장 (Windows Credential Manager) |
| POST | `/delete-passwords` | 비밀번호 삭제 |
| POST | `/deploy` | 원격 배포 (GitHub Release zip 다운로드 & 적용) |
| POST | `/vr/install` | VR 예약주문 에이전트 원격 설치 (vr_installer.py, VR 웹 콘솔이 호출) |
| GET | `/vr/install-status` | VR 설치 단계별 진행 |
| GET/POST | `/vr/configure` | VR 알림(무매 봇/VR 전용 봇/끔) 변경 |
| GET/POST | `/vr/passwords` | VR 비밀번호 등록 상태 조회·VR 전용 비밀번호 저장/초기화 (값은 돌려주지 않음) |
| GET | `/deploy-status` | 마지막 배포 시각(`deployed_at` — 실제로 파일이 바뀐 때, `checked_at` — 마지막 확인) + 설치 버전(`version`: 배포 zip의 `agent_version.py`) + `db_mode`(token/anon) |
| GET | `/api-key/public-key` | [api-migration] 앱키 암호화용 이 서버 공개키 |
| GET | `/api-key/status?accounts=사용자:계좌,…` | [api-migration] 계좌별 Open API 앱키 등록 여부 |
| POST | `/api-key/verify` · `/api-key/save` · `/api-key/delete` | [api-migration] 암호화된 앱키 확인(조회만)·저장·삭제 |

**작업 실행 흐름 (`/run`):**

`/run` 호출 시 `subprocess.Popen`으로 별도 프로세스를 생성한다 (`CREATE_NO_WINDOW` — 에이전트와 콘솔은 분리되고 cmd 창은 뜨지 않음). 웹콘솔이 선택한 사용자/계좌/사이클 정보는 환경 변수로 전달된다.

```
환경 변수 전달 목록:
  JOB_NAME          — 작업 타입 (morning/evening/aftermarket/cancel_orders/refresh_balance/refresh_daily_return)
  JOB_USER_ACCOUNTS — 사용자별 계좌/사이클 JSON
  JOB_TEST_MODE     — "1" 이면 테스트 모드 (실주문 없음)
  JOB_DATE_FROM     — 조회 시작일 (morning/aftermarket/refresh_daily_return, 미지정 시 작업별 기본값)
  JOB_DATE_TO       — 조회 종료일
```

---

### 진입점 스크립트 (main_*.py)

각 작업 유형마다 독립적인 Python 스크립트가 존재한다. `/run` API 또는 `.bat` 파일로 직접 실행 가능하다.

모든 스크립트는 동일한 구조를 따른다:

```python
# 1. 로깅 설정 (가장 먼저 — import 실패도 기록)
logging.basicConfig(filename="log.log", ...)
sys.excepthook = log_uncaught_exceptions  # 미처리 예외도 로그에 기록

# 2. 모듈 import

# 3. run_*_job() 함수 — 실제 비즈니스 로직

# 4. main() — PID 등록 + run_*_job() 호출 + PID 해제
def main():
    register_job_pid("evening")
    try:
        run_evening_job(...)
    finally:
        unregister_job_pid("evening")
```

| 파일 | 작업 시점 | 주요 역할 |
|------|-----------|-----------|
| `main_evening.py` | 장 마감 후 저녁 | 잔고 조회 → 예수금 체크 → 매도/매수 주문 실행 |
| `main_morning.py` | 장 개시 전 아침 | 체결내역 수집 → 전처리 → Supabase 동기화 |
| `main_aftermarket.py` | 시간외 거래 시간 | 추가 매수 주문 실행 |
| `main_cancel_orders.py` | 수동 또는 긴급 | 미체결 주문 일괄 취소 |
| `main_refresh_balance.py` | 수동 | 잔고만 수동 갱신 |
| `main_refresh_daily_return.py` | 수동 | 일별 계좌수익률만 수동 재조회 (기간 지정 가능) |

---

### HTS 자동화 모듈

#### hts_login.py — HTS 실행 및 공동인증서 로그인

```
실행 흐름:
  1. imeritz.exe 기존 프로세스 강제 종료 (TASKKILL)
  2. 관리자 권한으로 HTS 재실행 (ShellExecuteEx "runas")
  3. "인증서 선택" 창이 뜰 때까지 대기 (최대 300초)
  0. (시작 전) 저장된 공동인증서 비밀번호가 거부 기록에 있으면 HTS를 켜지 않고 실패 + 텔레그램
  4. 인증서 목록에서 "증권(개인)" + 사용자명 조건으로 항목 선택 (여러 개면 만료일이 가장 늦은 것)
  5. Windows Credential Manager에서 비밀번호 조회 후 입력
  6. "인증서 선택(확인)" 버튼 클릭
  7. 로그인 결과 대기 (cert_guard.wait_login_result, 최대 300초)
     - "iMeritz" 메인 창 → 성공
     - "인증서 만료공지" → '확인'만 클릭('갱신'·Enter 금지 — 로그인이 중단됨), 남은 일수·만료일 기록 + 텔레그램, 계속 대기
     - 비밀번호 거부 안내창 → 즉시 중단, 거부 기록 저장, HTS 종료, 텔레그램
  8. 창 포커싱/최대화 → 알려진 팝업 감시 시작·닫힐 때까지 대기 (hts_popups) → ESC 10회로 공지사항 등 정리
  9. 데스크톱 세션 끊김 감지 시 2회까지 자동 재시도
```

#### hts_popups.py — HTS 팝업 감시 (mume·VR 공통)

vr-agent에도 **똑같은 파일**이 있다 (`scripts/check_shared.sh`).

- **알려진 팝업 자동 닫기**: 로그인 성공 뒤 백그라운드 스레드가 0.5초마다 `KNOWN_POPUPS`의 *정확한 제목* 창을 찾아 정해진 버튼만 누른다 (BM_CLICK → UIA Invoke → 허용 시 창 닫기, 마우스 이동 없음). 처음 보는 창은 누르지 않는다 (주문 확인창 등을 잘못 처리하지 않게).
  | 제목 | 버튼 | 알림 |
  |------|------|------|
  | `CDD 재이행 도래 고객 안내 팝업` | 확인 (글자 없는 버튼 → `pick: "bottom"` 맨 아래 버튼, 실패 시 창 닫기) | 고객확인(CDD) 재등록 안내 (사용자·날짜당 1회) |
- **실패 때 떠 있던 창 보고**: `@with_desktop_retry` GUI 함수가 예외로 실패하면 HTS 프로세스(imeritz*)의 메인 창 외 보이는 창 제목·문구를 로그와 텔레그램으로 남긴다. 처음 보는 팝업이면 `KNOWN_POPUPS`에 한 줄 추가.
- 한계: 팝업이 뜬 뒤 감시가 닫기까지(최대 0.5초) 사이의 클릭은 막힐 수 있어 그 단계는 실패할 수 있다.

#### cert_guard.py — 공동인증서 로그인 보호 (mume·VR 공통)

vr-agent에도 **똑같은 파일**이 있다. 한쪽을 고치면 다른 쪽에 그대로 복사하고 `scripts/check_shared.sh`로 확인한다.
프로그램마다 다른 것은 알림 보내는 곳뿐이라 `set_notifier(함수)`로 넘긴다 (무매: 현재 작업 `JOB_NAME`의 봇 — morning·refresh_daily_return은 체결 봇, 나머지는 주문 봇).

| 기능 | 내용 |
|------|------|
| 인증서 선택 | 조건에 맞는 인증서가 여러 개(갱신 후 예전 것이 남은 경우)면 목록에 보이는 날짜가 가장 늦은 것. 날짜를 못 읽으면 첫 번째 |
| 비밀번호 거부 | 확인 버튼 뒤 '인증서 선택' 창이 남은 채 "비밀번호…틀림/불일치" 류 짧은 안내창이 뜨면 거부로 판단. 기록은 Credential Manager `meritz_cert_rejected/<사용자>` (예전 VR 기록 `vr_cert_rejected`도 읽음) — 같은 서버의 무매·VR이 함께 본다. 다른 비밀번호를 저장하면 자동으로 풀리고, 같은 비밀번호가 맞으면 콘솔 '잠금 풀기'(`/cert-unlock`) |
| 만료공지 | 로그인 중 "인증서 만료공지" 창을 '확인'으로 닫고 `data/cert_status.json`에 사용자별 만료일 기록 + 로그인할 때마다 알림. 공지 없이 로그인하면(갱신 완료) 기록 삭제. 콘솔은 `/cert-status`로 읽어 접속 팝업·배너 표시 |

#### hts_order_buy.py / hts_order_sell.py — 매수/매도 주문

HTS의 [6100] 해외주식 주문 화면을 GUI로 제어한다.

```
실행 흐름:
  1. 입력 잠금 (block_input(True))
  2. HTS 창 핸들 찾기 + 포커싱
  3. 화면번호 "6100" 입력 → 해외주식 주문 창 열기
  4. 계좌번호 드롭다운에서 account_index에 해당하는 계좌 선택
  5. 계좌 비밀번호 입력 (팝업 처리)
  6. 종목코드 입력
  7. 주문 유형 선택 (지정가/LOC/MOC 등)
  8. 수량 + 가격 입력
  9. F1(매수) / F2(매도) 단축키로 주문 실행
  10. 주문 확인 팝업에서 "매수/매도" 클릭 (테스트 모드에서는 "닫기" 클릭)
  finally: block_input(False) — 예외 시에도 반드시 잠금 해제
```

#### hts_cancel_orders.py — 미체결 주문 일괄 취소

```
실행 흐름:
  1. [6100] 해외주식 주문 창 열기
  2. 계좌 선택 + 비밀번호 입력
  3. 하단 [미체결] 탭 클릭
  4. 그리드 헤더의 전체 선택 체크박스 클릭
  5. [일괄취소] 버튼 클릭
  6. "해외주식 일괄 취소주문 확인창" 팝업에서 [취소주문] 클릭
```

#### hts_orders_execution_save_to_csv.py — 체결내역 CSV 저장

[6114] 해외주식 주문체결내역 화면에서 날짜 범위 조회 후 CSV로 내보내기

#### hts_stock_balance_save_to_csv.py — 잔고 CSV 저장

[6104] 해외주식 보유잔고 화면에서 계좌별 잔고를 CSV로 내보내기

#### hts_daily_return_save_to_csv.py — 일별 계좌수익률 CSV 저장

[2363] 일별 계좌수익률 화면(탭 5개짜리 리포트 창)에서 계좌별 일별 수익률을 CSV로 내보내기.

```
실행 흐름:
  1. 화면번호 "2363" 입력 → 리포트 창 열기 → '일별 계좌수익률' 탭 클릭
  2. 계좌 선택
  3. inquiry_start_date/inquiry_end_date를 지정한 경우에만 조회기간
     시작일(automation_id 3835)/종료일(3840) 입력 — 미지정 시 화면 기본값(최근 1개월) 사용
  4. '조회' 버튼(3810) 클릭
  5. 조회 결과가 화면 최대치를 넘어 '다음' 버튼(3815)이 활성화되면
     비활성화될 때까지 반복 클릭 — 최근 2년 이내까지 누적 로딩 (MAX_NEXT_CLICKS=60)
  6. 데이터 테이블(3825) 우클릭 → 파일로 보내기 → CSV 저장
```

매일 실행하는 정상 케이스는 날짜 미지정으로 호출해 화면 기본값(최근 1개월)만 조회하고, 겹치는 날짜는 콘솔 upsert가 덮어쓴다. 과거 기간을 직접 보충하고 싶을 때(콘솔 `refresh_daily_return` 수동 실행)만 조회기간을 지정한다.

---

### 데이터 파이프라인 모듈

#### hts_orders_from_supabase.py — 핵심 비즈니스 로직

Supabase에서 무한매수법 계산 결과(`cycle_trades_latest.computed`)를 읽어 실제 HTS 주문을 생성하는 가장 중요한 모듈.

```
처리 흐름:
  1. cycle_master에서 "진행중"/"시작전" 사이클 목록 조회
  2. 사이클별 computed JSON 조회 (calc_engine이 계산해둔 값)
     - 데이터 신선도 검사: 1시간 이내 갱신된 computed만 사용
  3. computed에서 주문 대상 추출:
     - avg_loc_sell_price/qty → LOC 매도 주문
     - avg_loc_buy_price/qty → LOC 매수 주문
     - 기타 star/dip/quarter 매수 등
  4. 장 마감 후이면 LOC/MOC → 지정가 변환 (현재가 ×0.97/×1.03)
  5. hts_order_sell() / hts_order_buy() 호출
  6. 콘솔 API에 주문 상태 기록 (POST /api/order-status)
  7. 텔레그램으로 주문 결과 알림 전송
```

#### hts_orders_aftermarket.py — 시간외 추가 매수

전일 체결내역을 기반으로 시간외 거래 시간에 추가 매수가 필요한지 판단 후 실행한다. 주문을 낸 종목을 돌려주고, `main_aftermarket.py`는 계좌 처리 뒤 `hts_tax_trades.run_tax_trades`로 콘솔에서 예약한 절세 매매를 실행한다(그 종목은 다음 거래일로 미룸).

#### hts_tax_trades.py — 절세 매매

예약 수량을 시간외 지정가로 팔고 같은 세션 안에서 곧바로 같은 수만큼 다시 산다(+1%→+3%→+5%). 주문 직전에 주문 내용을 `tax_trades.orders`에 먼저 적고, 수량은 보유잔고 전후 차이로, 주문번호·체결가는 주문체결내역에서 확정한다. 사이클(평단가·T값)에는 넣지 않으며 아침 체결 반영이 `tax_trades_store.split_tax_rows`로 이 주문들을 빼고, 다시 못 산 수량만 사이클 매도로 넣는다.

#### order_execution_data_preprocessing.py — 체결내역 전처리

HTS가 내보내는 CSV는 이중 헤더 구조를 가진다. 이를 pandas로 정규화하고, 종목코드 포맷 통일, 수량/가격 타입 변환, 중복 제거 등을 처리한다.

#### order_execution_update_supabase.py — Supabase 동기화

전처리된 체결 데이터를 `cycle_trades` 테이블에 INSERT하고, 콘솔 API의 `/recompute/{cycle_id}`를 호출하여 계산 결과를 갱신한다. 실패 시 1회 재시도한다.

#### daily_return_update_supabase.py — 일별 계좌수익률 Supabase 동기화

일별 계좌수익률 CSV를 파싱해 `account_daily_return`에 upsert한다. 입출금 분류(`cashflow_status`)는 건드리지 않고 DB 기본값 `pending`으로 남기며, 미분류 입출금이 있으면 텔레그램(EXECUTION 봇)으로 알림한다. upsert 후 콘솔의 재계산 트리거 API를 호출해 `asset_daily_snapshots`(broker_reported)까지 갱신한다. 계좌에 기록이 전혀 없던 상태에서 처음 동기화되면, iMeritz가 최근 2년치까지만 조회 가능하다는 제약을 텔레그램으로 안내한다(그 이전 기록은 콘솔 CSV 업로드로 보충).

---

### 인프라 모듈

#### config.py — 설정 관리

2계층 설정 구조:
- **부트스트랩 설정 (.env 파일)**: `SUPABASE_URL`, `SUPABASE_KEY`, `HTS_AGENT_KEY`, `CONSOLE_URL`
- **운영 설정 (Supabase DB)**: 텔레그램 토큰, HTS 경로 등

모듈 import 시 자동으로 `Config.load_from_console_db()`를 호출하여 DB에서 설정을 로드한다. `HTS_AGENT_KEY`로 `agent_settings` 테이블을 조회한다.

```python
# 설정 우선순위: DB > .env > 기본값
Config.TELEGRAM_BOT_TOKEN_ORDER  # 텔레그램 주문 봇 토큰
Config.HTS_EXE_PATH              # HTS 실행 파일 경로
Config.HTS_WINDOW_NAME           # HTS 창 제목
```

#### secrets_manager.py — 비밀번호 안전 저장

Windows Credential Manager(keyring)를 사용하여 민감 정보를 OS 보안 저장소에 보관한다. 파일에 비밀번호를 저장하지 않는다.

```python
# 공동인증서 비밀번호
set_cert_password(user="홍길동", password="****")
get_cert_password(user="홍길동")  # → "****"

# 계좌 비밀번호 (같은 사용자의 모든 계좌에 공통 적용)
set_account_password(user="홍길동", password="****")
get_account_password(user="홍길동")

# 메리츠 Open API 앱키·시크릿 (계좌별 — 앱키 하나 = 계좌 하나, 서비스명 mume_meritz_api, 이름 "사용자:계좌순번")
set_api_credentials(user="홍길동", account_index=3, app_key="****", app_secret="****")
get_api_credentials(user="홍길동", account_index=3)  # → (app_key, app_secret) 또는 None
```

콘솔 웹 등록(권장): 자동화 탭 초기 설정 ⑧ — 브라우저가 이 서버의 공개키로 암호화해 콘솔은 암호문만 전달. 서버에서 직접 등록: `python scripts/meritz_set_key.py 홍길동 3` (화면에 안 보이게 입력 → 잔고 조회로 계좌 확인 → 저장). 앱키는 콘솔·DB로 보내지 않는다.

#### automation_target_store.py — 자동화 대상 관리

Supabase `user_accounts` 테이블에서 `is_automation_target=true`인 계좌를 조회하여 작업 대상 목록을 반환한다.

```python
# 반환 형태
{
  "홍길동": [{"account": 1, "cycles": None}, {"account": 2, "cycles": None}],
  "김영희": [{"account": 3, "cycles": None}]
}
```

`HTS_AGENT_KEY`로 `agent_settings` 역조회하여 어느 콘솔 계정의 에이전트인지 자동 판별한다 (멀티 사용자 지원).

#### job_control.py — PID 추적

각 작업 실행 시 PID를 `pids/{job}.pid` 파일에 기록하고, 종료 시 제거한다. `/stop` API 호출 시 이 파일을 읽어 해당 프로세스를 강제 종료한다.

#### utils.py — 공통 유틸리티

| 기능 | 함수 |
|------|------|
| GUI 입력 잠금/해제 | `block_input(True/False)` |
| HTS 창 핸들 찾기 | `get_window_handle(title)` |
| HTS 창 포커싱/최대화 | `setup_window(hwnd)` |
| UI 컨트롤 탐색 | `find_control_by_criteria(window, type, automation_id, title)` — 없으면 `retries`번까지 다시 찾음 (`silent=True`는 '없어도 되는' 확인용이라 1회) |
| CSV 저장 ('다른 이름으로 저장' 창) | `save_csv_via_dialog(path, label)` — 예전 파일 삭제 → 경로 입력 → 저장 창 닫힘·새 파일 확인 (창이 안 뜨면 False, 떴는데 저장 안 되면 창 닫고 예외) / `close_save_dialogs(reason)` — 남아 있던 저장 창 닫기 |
| 텍스트 입력 | `set_focus_and_type(control, text)` |
| HTS 프로세스 종료 | `kill_window_by_title(title)` |
| 텔레그램 전송 | `send_telegram_message(token, chat_id, text, auth_user_id=None)` — 결과를 `telegram_message_log`에 기록 |
| 거래일 판별 | `is_trading_day_today()` |
| 시간외 거래 여부 | `is_aftermarket_open()` |
| RDP 세션 복원 | `ensure_active_desktop()` |
| CSV 로드 | `load_csv_if_exists(path)` |
| 데스크톱 재시도 데코레이터 | `@with_desktop_retry` |
| 로그 컨텍스트 설정 | `set_log_context(job, user, account, cycle)` |

---

## 일별 작업 흐름

### 저녁 작업 (Evening Job)

미국 장 개시 전, 주문을 준비하고 실행하는 메인 작업.

```
1. automation_target_store → 자동화 대상 사용자/계좌 목록 조회 (Supabase)
2. 사용자별 루프:
   a. hts_login() — HTS 실행 + 공동인증서 로그인 ([api-migration] 모든 계좌가 Open API면 생략)
   b. 계좌별 루프:
      i.  [6104] 보유잔고 CSV 저장 → 전처리 ([api-migration] API 계좌는 api_collect.save_balance_via_api)
      ii. 외화예수금 CSV → Supabase account_cash_balance 동기화
      iii. 보유잔고 CSV → Supabase account_stock_balance 동기화
      iv. 예수금 부족 체크 → 부족 시 텔레그램 경고 (예상 매수 = 본 주문 + 하락대비추가매수)
      v.  hts_orders_from_supabase(usd_deposit=…) — Supabase computed 값으로 실제 주문 실행
          (예수금 배분: 본 매수는 예수금 안으로 수량 조정, 하락대비추가매수는 뒤 사이클 본 매수 몫을 남긴 돈 안에서 높은 가격부터)
          [api-migration] api_client를 넘기면 미체결 확인·주문·당일 주문내역을 api_orders로 (HTS 화면 대신)
   c. kill_window_by_title() — HTS 종료
```

### 아침 작업 (Morning Job)

미국 장 마감 후, 전날 체결내역을 수집하여 Supabase를 갱신하는 작업.

```
1. automation_target_store → 자동화 대상 조회
2. 사용자별 루프:
   a. hts_login() — HTS 로그인 ([api-migration] 모든 계좌가 Open API면 생략)
   b. 계좌별 루프 (_run_account):
      i.  [6114] 체결내역 CSV 저장 (지정 기간 또는 기본 기간)
      ii. 체결내역 CSV 전처리 (이중 헤더 정규화, 중복 제거)
      iii. [6104] 보유잔고 CSV 저장 → 전처리
          ※ [api-migration] Open API 앱키가 저장된 계좌는 i~iii 대신 api_collect.collect_account_via_api()
            — API로 받아 같은 경로·같은 모양의 CSV를 저장 (외화예수금 CSV 포함)
      iv. 외화예수금 + 보유잔고 → Supabase 동기화
      v.  [2363] 일별 계좌수익률 CSV 저장 → Supabase 동기화 ([api-migration] API 계좌는 api_collect.save_daily_return_via_api)
      vi. order_execution_update_supabase() — 체결 데이터 cycle_trades INSERT
                                           → 콘솔 /recompute 트리거
      ※ 계좌 하나가 실패하면 기록해 두고 HTS 재로그인 후 다음 계좌 진행
        (재로그인 실패 시 그 사용자의 남은 계좌는 건너뜀, 데스크톱 세션 끊김은 즉시 중단)
   c. kill_window_by_title() — HTS 종료
3. 2주 이상 된 order_status 레코드 자동 정리 (수동 실행 시 스킵)
4. 실패한 계좌가 있으면 텔레그램(체결 알림 봇)으로 알리고 작업을 오류로 종료 (콘솔에 '오류' 표시)
```

### API 전환 메모 (`api-migration` 브랜치, 실계좌로 확인한 것)

- **체결·잔고·예수금**: API 결과가 HTS CSV 전처리 결과와 같음 (11월 체결 76건, 잔고 8개 컬럼, 추정예수금·기준환율).
- **일별 계좌수익률** (`save_daily_return_via_api`) — 대응 규칙:
  - 계좌평가액 = `/accounts/v1/me/valuation`의 `aset_vltn_amt` (조회 시점 값, HTS 당일 행과 원 단위까지 같음)
  - 입출금액 = `/accounts/v1/me/transactions` 중 입금·출금 적요(예: 007310 외화대체입금 +, 007320 외화대체출금 −, 102020 전자계좌출금 −)의 `tr_amt`, 날짜는 `tr_date` — 2026년 HTS 입출금 3건과 같음. 배당·이용료·세금환급·환전·RP(슈퍼365)는 입출금 아님
  - 매매금액 = 그날 주문의 체결금액 합 × 그날 환율 (거래내역 `tr_date`는 결제일이라 HTS 날짜와 다름, 화면 표시용 값이라 근사로 충분)
  - HTS는 주말 포함 모든 날짜 행을 주지만 API는 조회한 날 값만 있음 → 빈 날은 직전 값으로 채움. 주말(토→화)은 사이에 미국장이 없어 맞지만, 평일 아침 작업이 실패해 빈 날은 그 사이 미국장 결과가 빠져 부정확 (다음 성공한 날 값은 정확)
- **SOXL 거래소**: 아멕스 (주문·잔고 `0066`, 시세 `AX`).
- **브로커 가격 제한**: 거부 사유 `LimitPrice {40.24 > 40.01% Limit 30.00% thru nbbo}` — 지정가가 매도호가보다 30% 넘게 높으면 거부로 보임.

### 시간외 작업 (Aftermarket Job)

미국 시간외 거래 시간에 추가 매수 주문을 실행하는 작업.

```
1. automation_target_store → 자동화 대상 조회
2. 사용자별 루프:
   a. hts_login() — HTS 로그인 ([api-migration] 모든 계좌가 Open API면 생략)
   b. 계좌별 루프:
      i.  체결내역 CSV 저장 + 전처리 ([api-migration] API 계좌는 api_collect.save_executions_via_api)
      ii. hts_orders_aftermarket() — 시간외 추가매수 주문 ([api-migration] API 계좌는 api_orders.place_orders)
      iii. 절세 매매 (run_tax_trades — [api-migration] API 계좌는 API, 덜 체결 주문은 그 주문번호만 취소)
   c. HTS 종료
```

시간외 주문 로직:
- 전일 미체결/체결 데이터를 분석
- 추가 매수가 필요한 사이클 판별
- LOC 매수 → 지정가 변환 (yfinance 현재가 × 1.03)
- 보충매수를 하지 않는 경우: V4.0 종가가 LOC 가격보다 높아 자연 미체결인 날, V2.2 쿼터손절모드

### 미체결 취소 작업 (Cancel Orders Job)

```
1. automation_target_store → 자동화 대상 조회
2. 사용자별 루프:
   a. hts_login() — HTS 로그인 ([api-migration] 모든 계좌가 Open API면 생략)
   b. 계좌별 루프:
      i.  hts_cancel_orders() — [6100] 미체결 탭 전체 일괄 취소
          ([api-migration] API 계좌는 api_orders.cancel_all_unfilled — 살아 있는 주문을 하나씩 취소)
      ii. 성공 시 콘솔 API POST /api/order-status/clear 호출
   c. HTS 종료
3. 취소 결과 텔레그램 전송
```

---

## HTS GUI 자동화 패턴

모든 HTS 자동화 모듈이 공유하는 패턴:

```python
@with_desktop_retry  # RDP 세션 끊김 시 자동 재시도
def hts_order_buy(...):
    order_window = None
    try:
        block_input(True)  # 1. 마우스/키보드 잠금

        hwnd = win32gui.FindWindow(None, "iMeritz")  # 2. HTS 창 찾기
        setup_window(hwnd)                            #    포커싱 + 최대화

        app = Application(backend="uia").connect(handle=hwnd)  # 3. pywinauto 연결
        main_window = app.window(handle=hwnd)

        # 4. UI 컨트롤 탐색 (automation_id 우선, title 폴백)
        control = find_control_by_criteria(
            main_window, "Edit", automation_id="3860"
        )

        set_focus_and_type(control, value)  # 5. 입력
        control.click_input()               #    또는 클릭
        send_keys("{F1}")                   #    또는 단축키

    except Exception as e:
        logging.exception(...)
        raise
    finally:
        block_input(False)  # 6. 반드시 잠금 해제 (예외 시에도)
```

**HTS 화면 번호:**

| 화면번호 | 설명 |
|----------|------|
| `6100` | 해외주식 주문 (매수/매도/미체결/주문체결 탭) |
| `6104` | 해외주식 보유잔고 |
| `6114` | 해외주식 주문체결내역 (날짜 범위 조회) |
| `2363` | 일별 계좌수익률 (탭 5개짜리 리포트 창, 날짜 범위 조회) |

---

## 데이터 파이프라인

```
HTS 화면 → CSV 내보내기 → pandas 전처리 → Supabase 업데이트

[6114] 체결내역
  → data/all_order_execution_raw/all_order_execution_raw_{user}_{account}.csv
  → data/all_order_execution_processed/...csv
  → cycle_trades INSERT + /recompute 트리거

[6100] 주문체결탭
  → data/order_history_raw/...csv
  → data/order_history_processed/...csv

[6104] 보유잔고
  → data/stock_balance_raw/...csv
  → data/stock_balance_processed/...csv
  → account_stock_balance upsert

외화예수금 화면
  → data/foreign_deposit_raw/foreign_deposit_raw_{user}_{account}.csv
  → account_cash_balance upsert

[2363] 일별 계좌수익률
  → data/daily_return_raw/daily_return_raw_{user}_{account}.csv
  → account_daily_return upsert + 콘솔 asset_daily_snapshots 재계산 트리거
```

**Supabase 주요 테이블:**

| 테이블 | 설명 |
|--------|------|
| `cycle_master` | 무한매수법 사이클 파라미터 (원금, 분할수, 종목 등) |
| `cycle_trades` | 개별 거래 내역 + 계산 결과(computed) |
| `cycle_trades_latest` | 최신 상태 VIEW (사이클당 최신 1건) |
| `user_accounts` | 사용자 증권 계좌 + 자동화 대상 여부 |
| `account_stock_balance` | 계좌별 보유잔고 |
| `account_cash_balance` | 계좌별 외화예수금 |
| `account_daily_return` | 계좌별 일별 수익률 (자산 대시보드 차트 소스) |
| `agent_settings` | 에이전트 설정 (텔레그램 토큰, HTS 경로 등) |
| `order_status` | 당일 주문 상태 (취소 시 삭제됨) |

---

## 설정 및 환경 변수

`.env` 파일에서 로드 (`.env.example` 참조):

```ini
# Supabase (필수)
SUPABASE_URL=https://xxxx.supabase.co
SUPABASE_KEY=eyJ...

# HTS 에이전트 인증 키 (콘솔의 HTS_AGENT_SECRET과 동일)
HTS_AGENT_KEY=your-secret-key

# 콘솔 API URL (recompute 트리거 + order-status 정리용)
CONSOLE_URL=https://your-app.vercel.app

# HTS 실행 파일 경로 (기본값: C:\메리츠증권\iMERITZ XII\Main\imeritz.exe — 실제 설치 경로는 다를 수 있으니 탐색기에서 확인 후 설정)
HTS_EXE_PATH=C:\메리츠증권\iMERITZ XII\Main\imeritz.exe
HTS_WINDOW_NAME=iMeritz

# 텔레그램 알림 (DB에서 자동 로드되므로 선택)
TELEGRAM_BOT_TOKEN_ORDER=
TELEGRAM_BOT_TOKEN_EXECUTION=
TELEGRAM_CHAT_ID=

# [api-migration] 메리츠 Open API — 개발·시험용 (운영 서버는 Credential Manager에 계좌별 저장)
MERITZ_APP_KEY=
MERITZ_APP_SECRET=
MERITZ_ACCOUNT=홍길동:3   # 이 앱키의 계좌 (사용자:계좌순번) — 맞는 계좌에만 쓰임
```

텔레그램 토큰, HTS 경로 등 운영 설정은 `.env`가 없어도 Supabase `agent_settings` 테이블에서 자동 로드된다.

---

## 보안

- **비밀번호 저장**: Windows Credential Manager(keyring). 파일/코드에 비밀번호 절대 저장 안 함.
- **공동인증서 잠김 방지**: 증권사에서 거부된 공동인증서 비밀번호로는 다시 로그인하지 않음 (cert_guard).
- **API 인증**: 모든 엔드포인트에 `X-Agent-Key` 헤더 필수. `hmac.compare_digest`로 타이밍 공격 방지.
- **키 미설정 보호**: `HTS_AGENT_KEY`가 비어있으면 `/health` 제외 모든 요청 차단.
- **테스트 모드**: `JOB_TEST_MODE=1` 시 실제 주문 대신 "닫기" 버튼 클릭. 주문 확인 팝업까지만 진행.
- **에러 복구**: `finally` 블록에서 반드시 `block_input(False)` 호출. 예외 발생 시에도 마우스/키보드 잠금 해제.

---

## 배포 파이프라인

```
git push main
  → .github/workflows/release-deploy.yml
    → GitHub Release zip 생성 (소스 코드 패키징)
    → 콘솔 webhook 트리거
      → mume-console → 각 Windows 서버에 POST /deploy
        → 에이전트가 GitHub Release zip 다운로드
          → .py / .bat 파일만 덮어쓰기 (데이터/설정 보존)
```

- 배포 시점에 해당 서버에서 morning/evening/aftermarket/cancel_orders 중 하나라도 실행 중이면 `/deploy`는 409로 거부되지만, 요청 내용을 에이전트가 기억해뒀다가 작업이 끝나는 대로(최대 30초 이내) 자동으로 재적용한다 — 콘솔에서 수동으로 다시 배포를 트리거할 필요 없음.
- **`setup.bat`**: 신규 서버 원클릭 설치 스크립트. Python, 가상환경, pip 패키지, `.env`, 방화벽 규칙, Windows 스케줄러 등록 자동화.
- **`hts_agent.bat`**: 에이전트를 무한 루프로 실행. 프로세스 종료 시 자동 재시작.

---

## 실행 방법

```bash
# 에이전트 HTTP 서버 실행 (포트 9000)
uvicorn hts_agent:app --host 0.0.0.0 --port 9000

# 개별 작업 직접 실행 (테스트용)
python main_evening.py
python main_morning.py
python main_aftermarket.py
python main_cancel_orders.py

# 의존성 설치
pip install -r requirements.txt
```

---

## 크로스 플랫폼 참고사항

코드는 macOS/Linux에서도 import/편집 가능하도록 `platform.system() == "Windows"` 분기 처리가 되어 있다.

**실제 HTS GUI 자동화 실행은 Windows 전용**이다. 아래 라이브러리는 Windows에서만 동작한다:
- `pywinauto` — Windows UI 자동화
- `win32gui`, `win32com` — Win32 API 바인딩
- `ctypes.windll` — `block_input()` 구현 (마우스/키보드 잠금)
- `keyring` — Windows Credential Manager 연동

macOS에서는 `win32gui = None` 분기로 처리되어 import는 되지만 GUI 자동화 함수 호출 시 예외가 발생한다.

---

## 관련 프로젝트

- [mume-console](../mume-console) — 웹 콘솔 (FastAPI + Supabase + 프론트엔드 대시보드)
