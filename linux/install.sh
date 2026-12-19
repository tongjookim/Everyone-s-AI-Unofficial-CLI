#!/usr/bin/env bash
# Linux/서버용 설치: aiforeveryone + webbridge(Python/Playwright 버전)
set -euo pipefail
PREFIX="${PREFIX:-/usr/local}"
here="$(cd "$(dirname "$0")" && pwd)"

command -v python3 >/dev/null || { echo "python3 가 필요합니다" >&2; exit 1; }
python3 -c "import playwright" 2>/dev/null || {
  echo "Playwright 가 없습니다: pip3 install playwright  (Chrome 이 없으면 'playwright install chromium' 도)" >&2
}

install -d "$PREFIX/bin"
install -m 755 "$here/aiforeveryone" "$PREFIX/bin/aiforeveryone"
install -m 755 "$here/webbridge.py"  "$PREFIX/bin/webbridge"
ln -sf aiforeveryone "$PREFIX/bin/afe"      # 짧은 이름
echo "설치 완료: $PREFIX/bin/aiforeveryone (afe), $PREFIX/bin/webbridge"
[ "$PREFIX" = "/usr/local" ] || echo "PREFIX 가 /usr/local 이 아니면: export AIF_WEBBRIDGE=$PREFIX/bin/webbridge"
echo "다음: aiforeveryone login-eeum   (임시 포트로 원격 로그인)"
