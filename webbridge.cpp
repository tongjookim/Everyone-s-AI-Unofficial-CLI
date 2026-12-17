// webbridge.cpp - AI 웹 서비스(에이닷올/이음큐브/톡톡박사)를 Chrome AppleScript JS 브리지로
//                 제어하는 C++17 CLI: 상태 확인, 대화 추출, 질문 전송.
//
// build:  c++ -std=c++17 -O2 -Wall -Wextra -o webbridge webbridge.cpp
//
// usage:
//   webbridge [<site>] check                 브리지/로그인 상태 확인
//   webbridge [<site>] pull [--out FILE]     현재 페이지 텍스트 추출
//   webbridge [<site>] ask "질문"            질문 전송 후 응답 완성 대기, 출력
//   webbridge [<site>] login [--open] [--url URL]
//
//   <site>: adot(기본) | eeum | toktok
//
// 전제: Chrome > 보기 > 개발자 > "Apple Events의 JavaScript 허용" 이 켜져 있어야 한다.
#include <array>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include <unistd.h>

// ---------------------------------------------------------------- sites

struct Site {
    const char* name;
    const char* urlPrefix;
    const char* inputSel;
    const char* sendSel;      // 비어 있으면 Enter 키 전송
    const char* answerMarker;  // 마커 기반 답변 추출 (비어 있으면 diff)
    const char* textSel;       // 추출 범위 (비어 있으면 main)
    const char* answerJs;      // 답변 전용 JS (있으면 우선)
    const char* pullJs;        // 추출 전용 JS (shadow DOM 등, 비어 있으면 textSel/main)
    const char* msgJs;         // 질문/답변 구분 추출: "U|...\\nA|..." 형식 반환
    const char* busyJs;        // 생성 중이면 '1', 아니면 '0' 반환 (완료 판정용, 선택)
};

static const Site SITES[] = {
    {"adot",   "https://all.adot.ai",      "textarea.modu-chat-input__field", "button.modu-chat-input__send", "응답된 메시지", "", "", "",
     "(() => { const t = (document.querySelector('main') || document.body).innerText;"
     " const parts = t.split(/(내가 입력한 메시지|응답된 메시지)/); const out = [];"
     " for (let i = 1; i + 1 < parts.length; i += 2) {"
     "   const role = parts[i] === '내가 입력한 메시지' ? 'U' : 'A';"
     "   const b = (parts[i + 1] || '').replace(/\\n\\s*(오전|오후) \\d+:\\d+\\s*$/, '').trim();"
     "   if (b) out.push(role + '|' + b.replace(/\\n+/g, ' ')); }"
     " return out.join('\\n'); })()", ""},
    {"eeum",   "https://eeumcube.daum.net", "textarea.moai-composer__input",   "", "", ".aio-chat-list__content",
     "(() => { const msgs = [...document.querySelectorAll('.aio-chat-msg')]"
     ".filter((m) => !m.classList.contains('aio-chat-login-divider') && !m.classList.contains('aio-chat-msg--user'));"
     " if (!msgs.length) return ''; const last = msgs[msgs.length - 1];"
     " const b = last.querySelector('.aio-chat-msg__bubble') || last; return b.innerText; })()",
     "",
     "(() => [...document.querySelectorAll('.aio-chat-msg')]"
     ".filter((m) => !m.classList.contains('aio-chat-login-divider'))"
     ".map((m) => { const role = m.classList.contains('aio-chat-msg--user') ? 'U' : 'A';"
     "  const b = m.querySelector('.aio-chat-msg__bubble') || m;"
     "  const t = b.innerText.replace(/\\n+/g, ' ').trim(); return t ? role + '|' + t : ''; })"
     ".filter(Boolean).join('\\n'))()", ""},
    {"toktok", "https://ai4all.kakao.com",  "textarea.chat-composer-input",    "button.chat-composer-send", "", "",
     "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '';"
     " const blocks = [...r.querySelectorAll('.chat_block.align_stretch')]; if (!blocks.length) return '';"
     " return blocks[blocks.length - 1].innerText.replace(/^AI Response\\s*/, ''); })()",
     "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot;"
     " const el = r ? (r.querySelector('.chat_thread') || r) : (document.querySelector('main') || document.body);"
     " return el.innerText; })()",
     "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '';"
     " return [...r.querySelectorAll('.chat_block')]"
     ".filter((e) => /user_bubble|align_stretch/.test((e.className || '').toString()))"
     ".map((e) => { const role = /user_bubble/.test((e.className || '').toString()) ? 'U' : 'A';"
     "  const t = e.innerText.replace(/^(AI Response|User Question)\\s*/, '').replace(/\\n+/g, ' ').trim();"
     "  return t ? role + '|' + t : ''; })"
     ".filter(Boolean).join('\\n'); })()",
     "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '0';"
     " const stop = r.querySelector('.btn_stop'); return stop && !stop.classList.contains('hidden') ? '1' : '0'; })()"},
};

static const Site* find_site(const std::string& name) {
    for (const auto& s : SITES)
        if (name == s.name) return &s;
    return nullptr;
}

// ---------------------------------------------------------------- helpers

static std::string json_escape(const std::string& s) {
    std::string o = "\"";
    for (unsigned char c : s) {
        switch (c) {
            case '"': o += "\\\""; break;
            case '\\': o += "\\\\"; break;
            case '\n': o += "\\n"; break;
            case '\r': o += "\\r"; break;
            case '\t': o += "\\t"; break;
            default:
                if (c < 0x20) {
                    char b[8];
                    snprintf(b, sizeof b, "\\u%04x", c);
                    o += b;
                } else {
                    o += (char)c;
                }
        }
    }
    o += '"';
    return o;
}

static std::string temp_path(const char* tag) {
    char buf[64];
    snprintf(buf, sizeof buf, "/tmp/webbridge-%s-%d", tag, getpid());
    return buf;
}

static std::string trim(const std::string& s) {
    size_t a = s.find_first_not_of(" \t\r\n");
    if (a == std::string::npos) return "";
    size_t b = s.find_last_not_of(" \t\r\n");
    return s.substr(a, b - a + 1);
}

static int run_osascript(const std::string& script, std::string& out) {
    std::string path = temp_path("osa");
    {
        std::ofstream f(path);
        f << script;
    }
    std::string cmd = "/usr/bin/osascript '" + path + "' 2>&1";
    FILE* p = popen(cmd.c_str(), "r");
    if (!p) return -1;
    out.clear();
    std::array<char, 4096> buf;
    size_t n;
    while ((n = fread(buf.data(), 1, buf.size(), p)) > 0) out.append(buf.data(), n);
    int rc = pclose(p);
    remove(path.c_str());
    while (!out.empty() && (out.back() == '\n' || out.back() == '\r')) out.pop_back();
    return rc;
}

// 해당 사이트 탭을 찾아 JS 를 실행하고 결과 문자열을 받는다.
static int chrome_js(const Site& site, const std::string& js, std::string& out) {
    std::string js_path = temp_path("js");
    {
        std::ofstream f(js_path);
        f << js;
    }
    std::ostringstream s;
    s << "on run\n"
      << "  set jsCode to do shell script \"cat " << js_path << "\"\n"
      << "  tell application \"Google Chrome\"\n"
      << "    repeat with w in windows\n"
      << "      repeat with t in tabs of w\n"
      << "        if (URL of t) starts with \"" << site.urlPrefix << "\" then\n"
      << "          return execute t javascript jsCode\n"
      << "        end if\n"
      << "      end repeat\n"
      << "    end repeat\n"
      << "  end tell\n"
      << "  return \"__NO_TAB__\"\n"
      << "end run\n";
    int rc = run_osascript(s.str(), out);
    remove(js_path.c_str());
    if (rc != 0) {
        std::cerr << "osascript 오류: " << out << "\n"
                  << "  - Chrome 실행 중 및 사이트 탭이 열려 있는지 확인하세요.\n"
                  << "  - Chrome > 보기 > 개발자 > \"Apple Events의 JavaScript 허용\" 필요.\n"
                  << "  - 처음 실행 시 Chrome 제어 권한 대화상자가 뜨면 허용하세요.\n";
        return 1;
    }
    if (out == "__NO_TAB__") {
        std::cerr << "탭을 찾지 못했습니다 (" << site.urlPrefix << ") - 브라우저에서 페이지를 열어두세요.\n";
        return 1;
    }
    return 0;
}

static int chrome_open(const std::string& url) {
    std::ostringstream s;
    s << "tell application \"Google Chrome\"\n"
      << "  open location \"" << url << "\"\n"
      << "end tell\n";
    std::string out;
    return run_osascript(s.str(), out) == 0 ? 0 : 1;
}

// ---------------------------------------------------------------- JS payloads

static const char* JS_TITLE = "document.title";

static const char* JS_LOGIN_STATE =
    "(() => {"
    " const text = document.body.innerText || '';"
    " const needLogin = /로그인이 필요|로그인하고|로그인 후|대화 횟수를 모두 사용/.test(text);"
    " const loginBtn = [...document.querySelectorAll('a,button')].some(el =>"
    "   el.offsetParent !== null && /^(로그인|sign in|login)/i.test((el.innerText || '').trim()));"
    " const input = [...document.querySelectorAll('textarea')].some(t => t.offsetParent !== null);"
    " if (needLogin) return 'OUT|' + location.href;"
    " if (input && !loginBtn) return 'IN|' + location.href;"
    " if (loginBtn && !input) return 'OUT|' + location.href;"
    " return 'UNKNOWN|' + location.href;"
    "})()";

static std::string js_pull(const Site& site) {
    if (site.pullJs[0]) return site.pullJs;  // shadow DOM 등 사이트 전용 추출
    std::ostringstream s;
    s << "(() => { const el = ";
    if (site.textSel[0]) s << "document.querySelector('" << site.textSel << "') || ";
    s << "document.querySelector('main') || document.body; return el.innerText; })()";
    return s.str();
}

static std::string js_send(const Site& site, const std::string& question) {
    std::ostringstream s;
    s << "(() => {\n"
      << "  const q = " << json_escape(question) << ";\n"
      << "  const ta = [...document.querySelectorAll('" << site.inputSel << "')].find(t => t.offsetParent !== null)"
      << " || document.querySelector('" << site.inputSel << "');\n"
      << "  if (!ta) return 'ERR:INPUT';\n"
      << "  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;\n"
      << "  setter.call(ta, q);\n"
      << "  ta.dispatchEvent(new Event('input', { bubbles: true }));\n";
    if (site.sendSel[0]) {
        s << "  const btn = document.querySelector('" << site.sendSel << "');\n"
          << "  if (!btn) return 'ERR:SEND';\n"
          << "  btn.click();\n";
    } else {
        s << "  ta.focus();\n"
          << "  for (const type of ['keydown', 'keypress', 'keyup']) {\n"
          << "    ta.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));\n"
          << "  }\n";
    }
    s << "  return 'SENT';\n"
      << "})()";
    return s.str();
}

// 현재 탭의 쿠키(document.cookie)와 호스트를 반환 - CLI 쿠키 저장소로 공유하기 위한 용도
static const char* JS_COOKIES =
    "(() => location.hostname + '|' + document.cookie)()";

// 새 대화 버튼 클릭 (에이닷올/이음큐브/톡톡박사 공통 패턴)
static const char* JS_NEW_CHAT =
    "(() => {"
    " const btn = [...document.querySelectorAll('button,a')].find(b =>"
    "   /^(새 대화|새로운 대화|새 채팅|New Chat|New chat)/.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));"
    " if (!btn) return 'NO_BUTTON';"
    " btn.click();"
    " return 'NEW_CHAT_CLICKED';"
    "})()";

// 짧은 대기 1회: secs 초 동안 1초 간격으로 폴링하되, JS 반환값이 바뀌면 즉시 반환.
// js 는 "C|" 또는 "S|" 접두 + 답변 후보를 반환해야 한다 (C = 갱신됨, S = 그대로).
static int chrome_js_wait_once(const Site& site, const std::string& js, int secs, std::string& out) {
    std::string js_path = temp_path("waitjs");
    {
        std::ofstream f(js_path);
        f << js;
    }
    std::ostringstream s;
    s << "on run\n"
      << "  set jsCode to do shell script \"cat " << js_path << "\"\n"
      << "  set res to \"\"\n"
      << "  tell application \"Google Chrome\"\n"
      << "    repeat with i from 1 to " << secs << "\n"
      << "      delay 1\n"
      << "      repeat with w in windows\n"
      << "        if res is \"\" then\n"
      << "          repeat with t in tabs of w\n"
      << "            if (URL of t) starts with \"" << site.urlPrefix << "\" then\n"
      << "              set res to execute t javascript jsCode\n"
      << "              exit repeat\n"
      << "            end if\n"
      << "          end repeat\n"
      << "        end if\n"
      << "      end repeat\n"
      << "      if res is not \"\" then\n"
      << "        if res starts with \"C|\" then return res\n"
      << "      end if\n"
      << "    end repeat\n"
      << "  end tell\n"
      << "  return res\n"
      << "end run\n";
    int rc = run_osascript(s.str(), out);
    remove(js_path.c_str());
    if (rc != 0) {
        std::cerr << "osascript 오류: " << out << "\n";
        return 1;
    }
    return 0;
}

// ---------------------------------------------------------------- answer extraction

static bool is_timestamp_line(const std::string& l) {
    return (l.rfind("오전 ", 0) == 0 || l.rfind("오후 ", 0) == 0) &&
           l.find(':') != std::string::npos && l.size() <= 12;
}

static bool is_ui_label(const std::string& l) {
    static const char* labels[] = {"Share", "공유", "복사", "Copy", "좋아요", "싫어요", "더보기", "메뉴"};
    for (const char* x : labels)
        if (l == x) return true;
    return false;
}

static std::string strip_trailing_meta(std::string text) {
    std::vector<std::string> lines;
    std::istringstream in(text);
    std::string l;
    while (std::getline(in, l)) lines.push_back(l);
    while (!lines.empty() && (trim(lines.back()).empty() || is_timestamp_line(trim(lines.back())) ||
                              is_ui_label(trim(lines.back()))))
        lines.pop_back();
    std::string out;
    for (auto& x : lines) out += x + "\n";
    return trim(out);
}

// 마커 기반 (에이닷올): 마지막 "응답된 메시지" 이후
// 폴링용 JS: 답변 후보 문자열만 반환 (전송 후 매 초 실행됨).
// - 마커 사이트(에이닷올): 마지막 마커 이후
// - 그 외: 전송 전 텍스트(before)와의 공통 접두부를 제외한 새 텍스트
static std::string js_poll(const Site& site, const std::string& before) {
    std::string inner;
    if (site.answerJs[0]) {
        inner = site.answerJs;  // 사이트 전용 답변 추출
    } else {
        std::ostringstream e;
        e << "(() => {\n"
          << "  const m = document.querySelector('main') || document.body;\n"
          << "  const text = m.innerText;\n";
        if (site.answerMarker[0]) {
            e << "  const i = text.lastIndexOf(" << json_escape(site.answerMarker) << ");\n"
              << "  return i >= 0 ? text.slice(i + " << std::string(site.answerMarker).size() << ") : '';\n";
        } else {
            e << "  const before = " << json_escape(before) << ";\n"
              << "  let i = 0;\n"
              << "  while (i < before.length && i < text.length && before[i] === text[i]) i++;\n"
              << "  return text.slice(i);\n";
        }
        e << "})()";
        inner = e.str();
    }
    // 페이지에 이전 값을 저장해 "바뀜(C)/그대로(S)" 접두를 붙인다 - AppleScript가 즉시 반환 판단에 사용
    return "(() => { const cur = " + inner + ";"
           " const prev = window.__wbPrev || ''; window.__wbPrev = cur;"
           " return (cur !== prev ? 'C|' : 'S|') + cur; })()";
}

// ---------------------------------------------------------------- commands

static int cmd_check(const Site& site) {
    std::string out;
    if (chrome_js(site, JS_TITLE, out)) return 1;
    std::cout << "✅ [" << site.name << "] 브리지 정상 · 탭 제목: " << out << "\n";
    std::string st;
    if (!chrome_js(site, JS_LOGIN_STATE, st)) {
        bool in = st.rfind("IN", 0) == 0;
        bool out_ = st.rfind("OUT", 0) == 0;
        std::cout << (in ? "✅ 로그인/입력창 감지됨"
                        : out_ ? "⚠️ 로그인이 필요할 수 있습니다 (webbridge " + std::string(site.name) + " login)"
                               : "❔ 입력창을 찾지 못했습니다 - 페이지 상태를 확인하세요")
                  << "\n";
    }
    return 0;
}

static int cmd_pull(const Site& site, const std::string& out_path) {
    std::string text;
    if (chrome_js(site, js_pull(site), text)) return 1;
    if (out_path.empty()) {
        std::cout << text << "\n";
    } else {
        std::ofstream f(out_path);
        if (!f) {
            std::cerr << "파일 쓰기 실패: " << out_path << "\n";
            return 1;
        }
        f << text << "\n";
        std::cout << "저장됨: " << out_path << " (" << text.size() << " bytes)\n";
    }
    return 0;
}

static int focus_site_tab(const Site& site);  // 아래에서 정의 (cmd_ask 전방 선언)

static std::string js_input_state(const Site& site) {
    std::ostringstream s;
    s << "(() => { const ta = [...document.querySelectorAll('" << site.inputSel
      << "')].find(t => t.offsetParent !== null) || document.querySelector('" << site.inputSel
      << "'); return ta && ta.value ? 'HAS_TEXT' : 'EMPTY'; })()";
    return s.str();
}

static int cmd_ask(const Site& site, const std::string& question) {
    focus_site_tab(site);  // 백그라운드 탭 스로틀링 방지 (실패해도 계속)
    std::string before;
    if (chrome_js(site, js_pull(site), before)) return 1;
    std::string out;
    if (chrome_js(site, js_send(site, question), out)) return 1;
    if (out != "SENT") {
        std::cerr << "질문 전송 실패: " << out << " (입력창/전송 방식 확인 필요)\n";
        return 1;
    }
    std::cout << "전송됨. 응답 대기 중 (·=갱신, .=대기)" << std::flush;

    // 전송 검증: 3초 뒤에도 입력창에 텍스트가 남아 있으면 제출되지 않은 것
    std::this_thread::sleep_for(std::chrono::seconds(3));
    std::string istate;
    if (!chrome_js(site, js_input_state(site), istate) && istate == "HAS_TEXT") {
        std::cerr << "\n⚠️ 전송이 되지 않은 것 같습니다 (입력창에 텍스트가 남아 있음).\n"
                  << "   이 사이트는 신뢰 입력(실제 키 입력)만 받는 구조일 수 있습니다.\n"
                  << "   브라우저에서 직접 전송하거나 CDP 기반 도구를 사용하세요.\n";
        return 1;
    }

    std::string dummy;
    chrome_js(site, "window.__wbPrev = '';", dummy);  // 변경 감지 기준 초기화

    int max_secs = 300;  // WEBBRIDGE_MAX_POLLS 로 조정 (기본 5분)
    if (const char* e = getenv("WEBBRIDGE_MAX_POLLS")) max_secs = atoi(e);
    std::string pollJs = js_poll(site, before);

    // 전송 직후 값을 기준점으로: 이전 답변이 그대로면 새 답변으로 보지 않는다
    std::string res, initial;
    if (!chrome_js_wait_once(site, pollJs, 1, res))
        initial = res.size() > 2 ? res.substr(2) : "";

    std::string last = initial, answer, shown;
    int stable = 0, elapsed = 0;
    while (elapsed < max_secs) {
        if (chrome_js_wait_once(site, pollJs, 2, res)) return 1;
        elapsed += 2;
        bool changed = res.rfind("C|", 0) == 0;
        std::string cur = res.size() > 2 ? res.substr(2) : "";
        // 실시간 스트리밍: 자라난 부분만 이어서 출력 (질문 에코는 제외)
        std::string view = cur;
        if (!site.answerMarker[0]) {
            size_t q = view.find(question);
            if (q != std::string::npos && q < 200) view = view.substr(q + question.size());
        }
        if (!view.empty() && cur != initial) {
            if (view.rfind(shown, 0) == 0 && view.size() > shown.size()) {
                std::cout << view.substr(shown.size()) << std::flush;
                shown = view;
            } else if (view != shown) {
                std::cout << "\n-----\n" << view << std::flush;
                shown = view;
            }
        } else if (!changed) {
            std::cout << "." << std::flush;
        }
        if (cur != initial && !cur.empty() && cur == last) {
            if (++stable >= 2) {  // 4초간 변화 없음 + 생성 중 아님 = 완료
                bool busy = false;
                if (site.busyJs[0]) {
                    std::string bs;
                    if (!chrome_js(site, site.busyJs, bs)) busy = bs == "1";
                }
                if (!busy) {
                    answer = cur;
                    break;
                }
                stable = 0;
            }
        } else {
            stable = 0;
        }
        last = cur;
    }
    std::cout << "\n";

    if (answer.empty()) {
        if (!last.empty() && last != initial) {
            std::cout << "\n(부분 응답 - 아직 생성 중일 수 있습니다)\n";
        } else {
            std::cerr << "응답이 완료되지 않았습니다 (시간 초과 또는 응답 없음).\n";
        }
        return 1;
    }
    if (!site.answerMarker[0]) {  // 질문 에코 제거
        size_t q = answer.find(question);
        if (q != std::string::npos && q < 200) answer = answer.substr(q + question.size());
    }
    answer = strip_trailing_meta(answer);
    // 스트리밍에서 아직 못 보여준 꼬리만 마저 출력
    if (answer.rfind(shown, 0) == 0 && answer.size() > shown.size())
        std::cout << answer.substr(shown.size()) << "\n";
    else if (answer != shown)
        std::cout << "\n" << answer << "\n";
    return 0;
}

static int cmd_new(const Site& site) {
    std::string out;
    if (chrome_js(site, JS_NEW_CHAT, out)) return 1;
    std::cout << "[" << site.name << "] " << out << "\n";
    return out == "NEW_CHAT_CLICKED" ? 0 : 1;
}

// 질문/답변을 구분해 출력
static int cmd_chat(const Site& site) {
    std::string out;
    if (chrome_js(site, site.msgJs, out)) return 1;
    std::istringstream in(out);
    std::string line;
    while (std::getline(in, line)) {
        if (line.rfind("U|", 0) == 0)
            std::cout << "👤 질문: " << line.substr(2) << "\n";
        else if (line.rfind("A|", 0) == 0)
            std::cout << "🤖 답변: " << line.substr(2) << "\n";
    }
    return 0;
}

static int cmd_cookies(const Site& site) {
    std::string out;
    if (chrome_js(site, JS_COOKIES, out)) return 1;
    std::cout << out << "\n";
    return 0;
}

// 사이트 탭 보장: 있으면 활성화, 없으면 새 탭으로 열기
static int cmd_open(const Site& site) {
    std::ostringstream s;
    s << "on run\n"
      << "  tell application \"Google Chrome\"\n"
      << "    repeat with w in windows\n"
      << "      set idx to 0\n"
      << "      repeat with t in tabs of w\n"
      << "        set idx to idx + 1\n"
      << "        if (URL of t) starts with \"" << site.urlPrefix << "\" then\n"
      << "          set active tab index of w to idx\n"
      << "          return \"EXISTING\"\n"
      << "        end if\n"
      << "      end repeat\n"
      << "    end repeat\n"
      << "    if (count of windows) is 0 then make new window\n"
      << "    make new tab at end of tabs of window 1 with properties {URL:\"" << site.urlPrefix << "/\"}\n"
      << "  end tell\n"
      << "  return \"OPENED\"\n"
      << "end run\n";
    std::string out;
    if (run_osascript(s.str(), out) != 0) {
        std::cerr << "브라우저 탭 열기 실패: " << out << "\n";
        return 1;
    }
    std::cout << "[" << site.name << "] " << out << " " << site.urlPrefix << "\n";
    return 0;
}

// 해당 사이트 탭을 활성 탭으로 (백그라운드 탭 스로틀링으로 답변이 느려지는 문제 방지)
static int focus_site_tab(const Site& site) {
    std::ostringstream s;
    s << "on run\n"
      << "  tell application \"Google Chrome\"\n"
      << "    repeat with w in windows\n"
      << "      set idx to 0\n"
      << "      repeat with t in tabs of w\n"
      << "        set idx to idx + 1\n"
      << "        if (URL of t) starts with \"" << site.urlPrefix << "\" then\n"
      << "          set active tab index of w to idx\n"
      << "          return \"FOCUSED\"\n"
      << "        end if\n"
      << "      end repeat\n"
      << "    end repeat\n"
      << "  end tell\n"
      << "  return \"NOT_FOUND\"\n"
      << "end run\n";
    std::string out;
    return run_osascript(s.str(), out) == 0 ? 0 : 1;
}

static int cmd_login(const Site& site, const std::string& url, bool do_open) {
    std::string st;
    if (chrome_js(site, JS_LOGIN_STATE, st)) return 1;
    if (st.rfind("IN", 0) == 0) {
        std::cout << "✅ [" << site.name << "] 이미 로그인 상태입니다.\n";
        return 0;
    }
    std::cout << "🔗 로그인 링크: " << url << "\n";
    if (do_open) {
        if (chrome_open(url) == 0)
            std::cout << "   (Chrome에서 열었습니다)\n";
        else
            std::cout << "   (자동 열기 실패 - 위 링크를 브라우저에 붙여넣으세요)\n";
    }
    std::cout << "브라우저에서 로그인을 완료하면 자동 감지합니다..." << std::flush;
    for (int i = 0; i < 100; ++i) {  // 3초 간격, 최대 5분
        std::this_thread::sleep_for(std::chrono::seconds(3));
        std::string cur;
        if (chrome_js(site, JS_LOGIN_STATE, cur)) return 1;
        if (cur.rfind("IN", 0) == 0) {
            std::cout << "\n✅ 로그인 완료.\n";
            return 0;
        }
        std::cout << "." << std::flush;
    }
    std::cout << "\n⚠️ 시간 초과 - 로그인 후 다시 실행하세요.\n";
    return 1;
}

// ---------------------------------------------------------------- main

int main(int argc, char** argv) {
    if (argc < 2) {
        std::cerr << "usage: webbridge [adot|eeum|toktok] check|pull [--out F]|ask \"질문\"|login [--open]\n";
        return 2;
    }
    const Site* site = find_site(argv[1]);
    int argi = 1;
    if (site) {
        ++argi;  // 사이트 이름 소비
    } else {
        site = find_site("adot");  // 하위 호환: webbridge check
    }
    if (argi >= argc) {
        std::cerr << "명령이 없습니다. check|pull|ask|login\n";
        return 2;
    }
    std::string cmd = argv[argi++];
    if (cmd == "check") return cmd_check(*site);
    if (cmd == "new") return cmd_new(*site);
    if (cmd == "open") return cmd_open(*site);
    if (cmd == "chat") return cmd_chat(*site);
    if (cmd == "cookies") return cmd_cookies(*site);
    if (cmd == "pull") {
        std::string out_path;
        for (int i = argi; i + 1 < argc; ++i)
            if (std::string(argv[i]) == "--out") out_path = argv[i + 1];
        return cmd_pull(*site, out_path);
    }
    if (cmd == "ask") {
        std::string q;
        for (int i = argi; i < argc; ++i) {
            if (!q.empty()) q += ' ';
            q += argv[i];
        }
        if (q.empty()) {
            std::cerr << "질문이 비어 있습니다: webbridge " << site->name << " ask \"질문\"\n";
            return 2;
        }
        return cmd_ask(*site, q);
    }
    if (cmd == "login") {
        std::string url = std::string(site->urlPrefix) + "/";
        bool do_open = false;
        for (int i = argi; i < argc; ++i) {
            std::string a = argv[i];
            if (a == "--open") do_open = true;
            else if (a == "--url" && i + 1 < argc) url = argv[++i];
        }
        return cmd_login(*site, url, do_open);
    }
    std::cerr << "unknown command: " << cmd << "\n";
    return 2;
}
