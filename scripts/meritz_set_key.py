"""
계좌별 메리츠 Open API 앱키를 이 서버의 Windows 자격 증명 관리자에 저장한다 (서버에서 직접 실행).

사용:
  python scripts/meritz_set_key.py 홍승표 3          # 앱키·시크릿을 화면에 보이지 않게 입력받아 저장 후 조회로 확인
  python scripts/meritz_set_key.py 홍승표 3 --delete # 저장된 앱키 삭제

앱키 하나 = 계좌 하나. 앱키는 이 서버에만 남고 콘솔·DB로 보내지 않는다.
저장되면 아침 작업이 그 계좌의 체결내역·잔고·예수금을 HTS 화면 대신 API로 받는다.
"""
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from meritz_api import MeritzApiError, MeritzClient  # noqa: E402
from secrets_manager import delete_api_credentials, set_api_credentials  # noqa: E402


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    user, account_index = sys.argv[1], int(sys.argv[2])

    if "--delete" in sys.argv[3:]:
        ok = delete_api_credentials(user, account_index)
        print("삭제했습니다." if ok else "저장된 앱키가 없습니다.")
        return

    app_key = getpass.getpass("앱키(App Key): ").strip()
    app_secret = getpass.getpass("앱 시크릿(App Secret): ").strip()
    if not app_key or not app_secret:
        print("앱키와 시크릿을 모두 입력해야 합니다.")
        sys.exit(1)

    # 저장 전에 실제로 되는지 확인 (조회만)
    client = MeritzClient(app_key, app_secret, read_only=True)
    try:
        holdings = client.holdings()
    except MeritzApiError as e:
        print(f"확인 실패 — 저장하지 않았습니다: {e}")
        sys.exit(1)
    print("이 앱키 계좌의 보유 종목: " + (", ".join(f"{h['symbol']} {h['qty']:g}주" for h in holdings) or "없음"))
    if input(f"'{user}' {account_index}번 계좌가 맞으면 y: ").strip().lower() != "y":
        print("저장하지 않았습니다.")
        return
    set_api_credentials(user, account_index, app_key, app_secret)
    print(f"저장했습니다 — 다음 아침 작업부터 {user} {account_index}번 계좌는 API로 수집합니다.")


if __name__ == "__main__":
    main()
