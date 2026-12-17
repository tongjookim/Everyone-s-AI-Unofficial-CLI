# Everyone's AI Unofficial CLI

「모두의 AI(톡톡박사)」「에이닷올」「이음큐브」 등 AI 웹 서비스를 터미널에서 함께 쓰기 위한 비공식 개인용 CLI 모음입니다.

## 구성

| 파일 | 설명 |
|---|---|
| `aiforeveryone` | 통합 CLI (Python 3, 표준 라이브러리만 사용) — 문서 위젯, Gmail 에이전트 점검, 모델 선택, CLI 전용 브라우저, 에이닷올 대화 동기화, 웹 브리지 연동 |
| `webbridge.cpp` | Chrome AppleScript JS 브리지 (C++17) — 에이닷올/이음큐브/톡톡박사 탭에서 상태 확인, 대화 추출, 질문 전송, 새 대화 시작 |

## 설치

```bash
# 1) 통합 CLI
cp aiforeveryone /usr/local/bin/aiforeveryone
chmod +x /usr/local/bin/aiforeveryone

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
aiforeveryone model                 # 사용 가능한 모델 목록/선택
aiforeveryone browser example.com   # CLI 전용 텍스트 브라우저
aiforeveryone web adot check        # 웹 브리지 상태 확인 (adot|eeum|toktok)
aiforeveryone adot                  # 에이닷올 동기화 파일 미리보기

webbridge adot pull                 # 에이닷올 대화 텍스트 추출
webbridge toktok ask "질문"          # 톡톡박사에 질문 전송·응답 대기
webbridge eeum new                  # 이음큐브에서 새 대화 시작
```

REPL 안에서는 `status`, `docs`, `gmail`, `browser`, `web`, `model`, `reset` 등의 명령과 자유 텍스트(선택한 모델에 질문)를 쓸 수 있습니다.

## 참고

- 개인 환경 기준으로 작성되어 `/Users/kimtongjoo` 경로가 기본값으로 들어 있습니다. 다른 사용자명이라면 스크립트 상단의 `BASE` 값을 바꾸세요.
- 비공식 도구이며 각 서비스와 무관합니다. 서비스 약관을 지켜 사용하세요.
