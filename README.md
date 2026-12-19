# Everyone's AI Unofficial CLI

「모두의 AI(톡톡박사)」「에이닷올」「이음큐브」 등 AI 웹 서비스를 터미널에서 함께 쓰기 위한 비공식 개인용 CLI 모음입니다.

## 구성

| 파일 | 설명 |
|---|---|
| `aiforeveryone` | 통합 CLI (Python 3, 표준 라이브러리만 사용) — 모델 선택, CLI 전용 브라우저, 웹 브리지 연동 |
| `webbridge.cpp` | Chrome AppleScript JS 브리지 (C++17) — 에이닷올/이음큐브/톡톡박사 탭에서 상태 확인, 대화 추출, 질문 전송, 새 대화 시작 |

## 설치

```bash
# 1) 통합 CLI
cp aiforeveryone /usr/local/bin/aiforeveryone
chmod +x /usr/local/bin/aiforeveryone
ln -sf aiforeveryone /usr/local/bin/afe   # (선택) 짧은 이름: afe 로도 호출 가능

# 2) 웹 브리지 (macOS, Xcode Command Line Tools 필요)
c++ -std=c++17 -O2 -o /usr/local/bin/webbridge webbridge.cpp
ln -sf /usr/local/bin/webbridge /usr/local/bin/adot   # (선택) 하위 호환 이름
```

### 전제
- macOS + Google Chrome
- Chrome 메뉴: **보기 > 개발자 > Apple Events의 JavaScript 허용** 켜기
- 처음 실행 시 뜨는 Chrome 제어 권한 승인

## 사용법

```bash
aiforeveryone                       # 프롬프트 입력창 (REPL)
afe                                 # 위와 동일 (짧은 이름)
aiforeveryone model                 # 사용 가능한 모델 목록/선택
aiforeveryone browser example.com   # CLI 전용 텍스트 브라우저
aiforeveryone web adot check        # 웹 브리지 상태 확인 (adot|eeum|toktok)
aiforeveryone adot check            # 에이닷올 브리지 상태 확인

webbridge adot pull                 # 에이닷올 대화 텍스트 추출
webbridge toktok ask "질문"          # 톡톡박사에 질문 전송·응답 대기
webbridge eeum new                  # 이음큐브에서 새 대화 시작
```

REPL 안에서는 `status`, `browser`, `web`, `model`, `reset` 등의 명령과 자유 텍스트(선택한 모델에 질문)를 쓸 수 있습니다.

## 참고

- 설정/쿠키는 `~/.openclaw/`(`aiforeveryone.json`, `cookies.txt`) 아래에 저장됩니다.
- 비공식 도구이며 각 서비스와 무관합니다. 서비스 약관을 지켜 사용하세요.

---

## Linux / 헤드리스 서버용 (`linux/`)

브라우저가 없는 서버에서 쓰는 버전입니다. macOS 버전과 별개이며, `webbridge` 를 **Python + Playwright** 로 구현했습니다 (`linux/webbridge.py`).
개인 자동화 명령(문서 위젯, Gmail 에이전트 등)은 포함하지 않은 공개용 구성입니다.

### 설치

```bash
pip3 install playwright        # Chrome 이 없으면: playwright install chromium
sudo ./linux/install.sh        # /usr/local/bin/aiforeveryone, /usr/local/bin/webbridge
```

### 임시 포트 원격 로그인

서버에 브라우저가 없어도, 서버가 **임시 포트**를 열고 내 PC 브라우저로 로그인할 수 있습니다.

```bash
aiforeveryone login-eeum      # 이음큐브 (login-adot: 에이닷올, login-toktok: 톡톡박사)
```

- 출력된 주소(`http://<서버>:<포트>/<토큰>/`)로 접속하면 서버의 헤드리스 Chrome 화면이 보이고, 클릭/키 입력이 전달됩니다.
- 로그인이 감지되면 세션을 저장하고 **포트를 자동으로 닫습니다** (시간 초과 기본 10분).
- 주소의 토큰이 비밀번호 역할을 합니다. **HTTP(평문)** 이므로 신뢰할 수 없는 네트워크에서는 `--host 127.0.0.1` + SSH 터널을 쓰세요. 방화벽은 변경하지 않습니다.
- 세션은 `~/.openclaw/webbridge/<site>.json`(권한 600)에 저장됩니다. **저장소에 커밋하지 마세요.**

### 사용

```bash
aiforeveryone                      # Claude Code 풍 입력창 (/ 로 명령 메뉴, Running... 표시, Esc 중단)
aiforeveryone model eeum           # 모델 선택 (adot|eeum|toktok|로컬 모델)
aiforeveryone code "calc.py 만들어줘" --dir ~/proj --dry-run
aiforeveryone new                  # 새 세션: 선택한 웹 AI 에서 새 대화 열기 (new all: 3곳 전부)
aiforeveryone --new                # 새 세션으로 입력창 시작 (입력창 안에서는 /new)
```

- 답변은 **본문만** 추출합니다 (버튼, 추천 질문, 면책 문구, 출처 칩 제외). 코드블록은 ``` 펜스와 들여쓰기를 보존합니다.
- `/new`: 화면과 대화 문맥을 비우고 웹 AI 에서 새 대화를 엽니다. 로컬 모델은 호출마다 독립이라 문맥만 비웁니다.
- `code`: 모델 답변의 `FILE: 경로` + 코드블록을 서버 파일로 반영합니다. 기준 폴더(`--dir`) 밖에는 쓰지 않고, diff 확인 후 `[y/N]` 승인을 받으며, 덮어쓰는 파일은 `.aif-backup/` 에 백업합니다. 코드를 실행하지는 않습니다.
- 서비스 화면(DOM) 구조가 바뀌면 `webbridge.py` 의 `SITES` 셀렉터를 고쳐야 할 수 있습니다.
