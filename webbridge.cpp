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
    const char* sendSel;  // 비어 있으면 Enter 키 전송
    const char* answerMarker;  // 비어 있으면 before/after diff 로 답변 추출
};

static const Site SITES[] = {
    {"adot",   "https://all.adot.ai",      "textarea.modu-chat-input__field", "button.modu-chat-input__send", "응답된 메시지"},
    {"eeum",   "https://eeumcube.daum.net", "textarea.moai-composer__input",   "", ""},
    {"toktok", "https://ai4all.kakao.com",  "textarea.chat-composer-input",    "", ""},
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
    " const input = [...document.querySelectorAll('textarea')].some(t => t.offsetParent !== null);"
    " const loginish = [...document.querySelectorAll('a,button')].some(el =>"
    "   /로그인|login|sign in/i.test((el.innerText || '') + ' ' + (el.getAttribute('href') || '')));"
    " return (input ? 'IN' : (loginish ? 'OUT' : 'UNKNOWN')) + '|' + location.href;"
    "})()";

static const char* JS_PULL =
    "(() => { const m = document.querySelector('main') || document.body;"
    " return m.innerText; })()";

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

// Enter 전송이 먹히지 않았을 때: 입력창이 비워졌으면 이미 전송, 아니면 전송 버튼 탐색 클릭
static std::string js_fallback(const Site& site) {
    std::ostringstream s;
    s << "(() => {\n"
      << "  const ta = [...document.querySelectorAll('" << site.inputSel << "')].find(t => t.offsetParent !== null)"
      << " || document.querySelector('" << site.inputSel << "');\n"
      << "  if (!ta) return 'NO_INPUT';\n"
      << "  if (!ta.value) return 'ALREADY_SENT';\n"
      << "  const box = ta.closest('form') || ta.closest('[class*=composer]') || ta.parentElement.parentElement;\n"
      << "  const btn = box && [...box.querySelectorAll('button')].find((b) => b.type === 'submit' ||"
      << "    /전송|send|보내기|submit/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.className || '')));\n"
      << "  if (btn) { btn.click(); return 'CLICKED'; }\n"
      << "  return 'NO_BUTTON';\n"
      << "})()";
    return s.str();
}

// 새 대화 버튼 클릭 (에이닷올/이음큐브/톡톡박사 공통 패턴)
static const char* JS_NEW_CHAT =
    "(() => {"
    " const btn = [...document.querySelectorAll('button,a')].find(b =>"
    "   /^(새 대화|새로운 대화|새 채팅|New Chat|New chat)/.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));"
    " if (!btn) return 'NO_BUTTON';"
    " btn.click();"
    " return 'NEW_CHAT_CLICKED';"
    "})()";

// ---------------------------------------------------------------- answer extraction

static bool is_timestamp_line(const std::string& l) {
    return (l.rfind("오전 ", 0) == 0 || l.rfind("오후 ", 0) == 0) &&
           l.find(':') != std::string::npos && l.size() <= 12;
}

static std::string strip_trailing_meta(std::string text) {
    std::vector<std::string> lines;
    std::istringstream in(text);
    std::string l;
    while (std::getline(in, l)) lines.push_back(l);
    while (!lines.empty() && (trim(lines.back()).empty() || is_timestamp_line(trim(lines.back()))))
        lines.pop_back();
    std::string out;
    for (auto& x : lines) out += x + "\n";
    return trim(out);
}

// 마커 기반 (에이닷올): 마지막 "응답된 메시지" 이후
static std::string extract_by_marker(const std::string& text, const std::string& marker) {
    size_t i = text.rfind(marker);
    if (i == std::string::npos) return "";
    return strip_trailing_meta(text.substr(i + marker.size()));
}

// diff 기반 (그 외 사이트): 전송 전 텍스트 대비 새로 붙은 부분, 질문 에코는 잘라낸다.
static std::string extract_delta(const std::string& before, const std::string& after,
                                 const std::string& question) {
    size_t i = 0;
    while (i < before.size() && i < after.size() && before[i] == after[i]) ++i;
    std::string d = after.substr(i);
    size_t q = d.find(question);
    if (q != std::string::npos && q < 200) d = d.substr(q + question.size());
    return strip_trailing_meta(d);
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
    if (chrome_js(site, JS_PULL, text)) return 1;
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

static int cmd_ask(const Site& site, const std::string& question) {
    std::string before;
    if (chrome_js(site, JS_PULL, before)) return 1;
    std::string out;
    if (chrome_js(site, js_send(site, question), out)) return 1;
    if (out != "SENT") {
        std::cerr << "질문 전송 실패: " << out << " (입력창/전송 방식 확인 필요)\n";
        return 1;
    }
    std::cout << "전송됨. 응답 대기 중..." << std::flush;

    int max_polls = 120;  // 2초 간격, 최대 4분
    if (const char* e = getenv("WEBBRIDGE_MAX_POLLS")) max_polls = atoi(e);
    std::string prev, answer;
    int stable = 0;
    bool fell_back = false;
    for (int i = 0; i < max_polls; ++i) {
        std::this_thread::sleep_for(std::chrono::seconds(2));
        std::string page;
        if (chrome_js(site, JS_PULL, page)) return 1;
        std::string cur = site.answerMarker[0]
                              ? extract_by_marker(page, site.answerMarker)
                              : extract_delta(before, page, question);
        if (!fell_back && i >= 8 && cur.empty()) {
            std::string fb;
            if (!chrome_js(site, js_fallback(site), fb) && fb == "CLICKED")
                std::cout << " (전송 버튼 클릭)" << std::flush;
            fell_back = true;
        }
        if (!cur.empty() && cur == prev) {
            if (++stable >= 3) {
                answer = cur;
                break;
            }
        } else {
            stable = 0;
        }
        prev = cur;
        std::cout << "." << std::flush;
    }
    std::cout << "\n";
    if (answer.empty()) {
        std::cerr << "응답이 완료되지 않았습니다 (시간 초과 또는 응답 없음).\n";
        return 1;
    }
    std::cout << "\n" << answer << "\n";
    return 0;
}

static int cmd_new(const Site& site) {
    std::string out;
    if (chrome_js(site, JS_NEW_CHAT, out)) return 1;
    std::cout << "[" << site.name << "] " << out << "\n";
    return out == "NEW_CHAT_CLICKED" ? 0 : 1;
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
