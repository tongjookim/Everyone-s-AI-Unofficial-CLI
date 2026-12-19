#!/usr/bin/env python3
"""webbridge - Linux headless Chrome (Playwright) bridge for adot / eeum / toktok.

Supports sharing cookies/storage state exported from an external computer's browser
so authenticated sessions work on headless servers without a desktop browser.
"""
import argparse
import http.server
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse

# 답변 영역에서 "본문 텍스트만" 뽑기 위한 공용 JS 프리루드.
# - shadow DOM(open)을 뚫고 들어가며, 버튼/아이콘/추천질문/폼 등 UI 요소와 숨김 요소는 제외한다.
# - __clean(el) → 정리된 본문 문자열. IIFE 안에서 이어 붙여 사용한다.
JS_WALK = r"""
  const __skip = new Set(['style','script','template','noscript','svg','button','dds-icon','dds-chat-suggestion',
    'aurora-button','aurora-image','aurora-source-chip','img','picture','nav','footer','form','textarea','input','select','audio','video']);
  const __blk = new Set(['p','div','li','tr','ul','ol','table','pre','blockquote','section','article',
    'h1','h2','h3','h4','h5','h6','aurora-block','aurora-text']);
  const __raw = (n) => {
    if (n.nodeType === 3) return n.textContent;
    if (n.nodeType !== 1) return '';
    const tag = n.tagName.toLowerCase();
    if (__skip.has(tag) || tag === 'span' && /(^|[-_ ])(copy|toolbar|lang)/i.test(String(n.className || ''))) return '';
    if (tag === 'br') return '\n';
    let s = '';
    for (const k of (n.shadowRoot ? n.shadowRoot.childNodes : n.childNodes)) s += __raw(k);
    return s;
  };
  const __txt = (n) => {
    if (n.nodeType === 3) return n.textContent.replace(/[ \t\r\n]+/g, ' ');
    if (n.nodeType !== 1) return '';
    const tag = n.tagName.toLowerCase();
    if (__skip.has(tag)) return '';
    if (n.getAttribute('aria-hidden') === 'true' || n.hidden) return '';
    const cn = String((n.className && n.className.baseVal !== undefined ? n.className.baseVal : n.className) || '');
    if (/(^|[-_ ])(source|sources|reference|references|citation|cite|related|suggestion|suggestions|disclaimer|feedback|image|imageblock)([-_ ]|$)/i.test(cn)
        || /^aurora-(source|reference|citation|related)/.test(tag)) return '';
    if (/(^|[\s])(screen_out|sr-only|visually-hidden)([\s]|$)/.test(cn)) return '';
    const cs = getComputedStyle(n);
    if (cs.display === 'none' || cs.visibility === 'hidden') return '';
    if (tag === 'br') return '\n';
    if (tag === 'aurora-code') {
      const lab = n.querySelector('.aurora-code__label');
      const pre = n.querySelector('pre');
      const lang = ((lab && lab.textContent) || '').trim().toLowerCase().replace(/[^a-z0-9+#.-]/g, '');
      return '\n```' + lang + '\n' + __raw(pre || n).replace(/\n+$/, '') + '\n```\n';
    }
    if (tag === 'pre') {
      const c = n.querySelector('code') || n;
      const lm = /language-([\w+#-]+)/.exec(String(c.className || '') + ' ' + String(n.className || ''));
      return '\n```' + (lm ? lm[1] : '') + '\n' + __raw(c).replace(/\n+$/, '') + '\n```\n';
    }
    let kids;
    if (tag === 'slot') { const a = n.assignedNodes({flatten: true}); kids = a.length ? a : n.childNodes; }
    else kids = n.shadowRoot ? n.shadowRoot.childNodes : n.childNodes;
    let s = '';
    for (const k of kids) s += __txt(k);
    if (tag === 'li') {
      const par = n.parentElement;
      const mark = par && par.tagName.toLowerCase() === 'ol' ? (Array.prototype.indexOf.call(par.children, n) + 1) + '. ' : '- ';
      return '\n' + mark + s.trim();
    }
    return __blk.has(tag) ? '\n' + s + '\n' : s;
  };
  const __clean = (el) => !el ? '' : __txt(el).split(/(```[\s\S]*?```)/).map((seg, i) => i % 2 ? seg
    : seg.replace(/[ \t]+\n/g, '\n').replace(/\n[ \t]+/g, '\n').replace(/\n{3,}/g, '\n\n')).join('').trim();
"""


def js_fn(body):
    """JS_WALK 프리루드 + 본문을 즉시실행 함수로 감싼다 (전역 const 충돌 방지)."""
    return '(() => {' + JS_WALK + body + '})()'


STATE_DIR = os.path.expanduser(
    os.environ.get('WEBBRIDGE_STATE_DIR') or '~/.openclaw/webbridge'
)
CHROME_PATH = os.environ.get('WEBBRIDGE_CHROME') or '/usr/bin/google-chrome'
USER_AGENT = os.environ.get(
    'WEBBRIDGE_UA',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
)

SITES = {
    'adot': {
        'name': 'adot',
        'label': '에이닷올',
        'urlPrefix': 'https://all.adot.ai',
        'homeUrl': 'https://all.adot.ai/modu/home',
        'defaultDomain': 'all.adot.ai',
        'domains': ('adot.ai', 'sktelecom.com', 'skt.co.kr'),
        'inputSel': 'textarea.modu-chat-input__field',
        'sendSel': 'button.modu-chat-input__send',
        'answerMarker': '응답된 메시지',
        'textSel': '',
        # 마지막 '응답된 메시지' 표식이 속한 메시지 영역에서 본문만 추출 (버튼/시간/부가 UI 제외).
        # 영역을 못 찾으면 기존 방식(표식 뒤 전체 텍스트)으로 되돌아간다.
        'answerJs': js_fn(r"""
          const MKS = ['응답된 메시지', '내가 입력한 메시지'];
          const root = document.querySelector('main') || document.body;
          const isMk = (e) => e.children.length === 0 && MKS.includes((e.textContent || '').trim());
          const marks = [...root.querySelectorAll('*')].filter((e) => isMk(e) && e.textContent.trim() === MKS[0]);
          const fallback = () => { const t = root.innerText || ''; const i = t.lastIndexOf(MKS[0]);
            return i >= 0 ? t.slice(i + MKS[0].length) : ''; };
          if (!marks.length) return '';
          const stripMk = (s) => s.split('\n').filter((l) => !MKS.includes(l.trim())).join('\n').trim();
          let el = marks[marks.length - 1];
          while (el.parentElement && el.parentElement !== root) {
            const p = el.parentElement;
            if ([...p.querySelectorAll('*')].filter(isMk).length > 1) break;
            el = p;
            const body = stripMk(__clean(el));
            if (body) return body;
          }
          const hasMk = (e) => isMk(e) || [...e.querySelectorAll('*')].some(isMk);
          const out = [];
          for (let s = el.nextElementSibling; s && !hasMk(s); s = s.nextElementSibling) out.push(__clean(s));
          const joined = out.join('\n').trim();
          return joined || fallback();
        """),
        'pullJs': '',
        'countJs': (
            "(() => [...(document.querySelector('main') || document.body).querySelectorAll('*')]"
            ".filter((e) => e.children.length === 0 && (e.textContent || '').trim() === '응답된 메시지').length)()"
        ),
        'msgJs': (
            "(() => { const t = (document.querySelector('main') || document.body).innerText;"
            " const parts = t.split(/(내가 입력한 메시지|응답된 메시지)/); const out = [];"
            " for (let i = 1; i + 1 < parts.length; i += 2) {"
            "   const role = parts[i] === '내가 입력한 메시지' ? 'U' : 'A';"
            "   const b = (parts[i + 1] || '').replace(/\\n\\s*(오전|오후) \\d+:\\d+\\s*$/, '').trim();"
            "   if (b) out.push(role + '|' + b.replace(/\\n+/g, ' ')); }"
            " return out.join('\\n'); })()"
        ),
        'busyJs': '',
    },
    'eeum': {
        'name': 'eeum',
        'label': '이음큐브',
        'urlPrefix': 'https://eeumcube.daum.net',
        'homeUrl': 'https://eeumcube.daum.net/moai?w=ai',
        'defaultDomain': 'eeumcube.daum.net',
        'domains': ('eeumcube.daum.net', 'daum.net', 'kakao.com'),
        'inputSel': 'textarea.moai-composer__input',
        'sendSel': '',
        'answerMarker': '',
        'textSel': '.aio-chat-list__content',
        # 답변은 .moai-chat-answer-body 안의 <aurora-ui> shadow DOM 에 들어 있다.
        # (면책 문구·좋아요/복사 버튼·추천 질문 칩은 body 밖이거나 button 이라 제외됨)
        'answerJs': js_fn(r"""
          const msgs = [...document.querySelectorAll('.aio-chat-msg--ai')];
          if (!msgs.length) return '';
          const last = msgs[msgs.length - 1];
          return __clean(last.querySelector('.moai-chat-answer-body') || last.querySelector('.aio-chat-msg__main'));
        """),
        'pullJs': '',
        'msgJs': js_fn(r"""
          return [...document.querySelectorAll('.aio-chat-msg')]
            .filter((m) => !m.classList.contains('aio-chat-login-divider'))
            .map((m) => {
              const user = m.classList.contains('aio-chat-msg--user');
              const raw = user ? (m.querySelector('.aio-chat-msg__bubble') || m).innerText
                : __clean(m.querySelector('.moai-chat-answer-body') || m.querySelector('.aio-chat-msg__main'));
              const t = (raw || '').replace(/\n+/g, ' ').trim();
              return t ? (user ? 'U|' : 'A|') + t : '';
            }).filter(Boolean).join('\n');
        """),
        # 게스트(비로그인) 상태일 때 사이드바에 나타나는 로그인 안내, 로그인 시작용 버튼
        'countJs': "document.querySelectorAll('.aio-chat-msg--ai').length",
        'guestSel': '.aio-chat-conversations-login',
        'loginSel': '.moai-chat-notice__button',
        'busyJs': '',
    },
    'toktok': {
        'name': 'toktok',
        'label': '톡톡박사',
        'urlPrefix': 'https://ai4all.kakao.com',
        'homeUrl': 'https://ai4all.kakao.com/',
        'defaultDomain': 'ai4all.kakao.com',
        'domains': ('ai4all.kakao.com', 'kakao.com'),
        'inputSel': 'textarea.chat-composer-input',
        'sendSel': 'button.chat-composer-send',
        'answerMarker': '',
        'textSel': '',
        'answerJs': js_fn(r"""
          const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '';
          const blocks = [...r.querySelectorAll('.chat_block.align_stretch')]; if (!blocks.length) return '';
          const last = blocks[blocks.length - 1];
          const rbs = [...last.querySelectorAll('.response_block')];
          // 진행 상태 문구('생각 중', '웹 검색 중' 등)는 답변이 아니므로 제외. 응답 블록이 없으면 블록 전체에서 추출.
          const raw = rbs.length ? rbs.map(__clean).filter(Boolean).join('\n\n')
            : __clean(last).replace(/^AI (Response|응답)\s*/, '');
          return raw.split('\n')
            .filter((l) => !/^\s*(생각|웹 ?검색|검색|분석|답변 ?생성)[^\n]{0,8}중\.*\s*$/.test(l)).join('\n').trim();
        """),
        'countJs': (
            "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot;"
            " return r ? r.querySelectorAll('.chat_block.align_stretch').length : 0; })()"
        ),
        'pullJs': (
            "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot;"
            " const el = r ? (r.querySelector('.chat_thread') || r) : (document.querySelector('main') || document.body);"
            " return el ? el.innerText : ''; })()"
        ),
        'msgJs': (
            "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '';"
            " return [...r.querySelectorAll('.chat_block')]"
            ".filter((e) => /user_bubble|align_stretch/.test((e.className || '').toString()))"
            ".map((e) => { const role = /user_bubble/.test((e.className || '').toString()) ? 'U' : 'A';"
            "  const t = e.innerText.replace(/^(AI Response|User Question)\\s*/, '').replace(/\\n+/g, ' ').trim();"
            "  return t ? role + '|' + t : ''; })"
            ".filter(Boolean).join('\\n'); })()"
        ),
        'busyJs': (
            "(() => { const h = document.querySelector('ai-chatkit'); const r = h && h.shadowRoot; if (!r) return '0';"
            " const stop = r.querySelector('.btn_stop'); return stop && !stop.classList.contains('hidden') ? '1' : '0'; })()"
        ),
    },
}

QUIET = bool(os.environ.get('WEBBRIDGE_QUIET'))   # 진행 표시(전송됨/점) 생략 — 호출 CLI 가 자체 UI 로 표시
EXIT_LOGIN_REQUIRED = 3   # ask: 로그인이 필요함 (호출 측이 login 을 안내/실행)

JS_TITLE = 'document.title'

JS_LOGIN_STATE = """(() => {
  const text = document.body ? (document.body.innerText || '') : '';
  const needLogin = /로그인이 필요|로그인하고|로그인 후|대화 횟수를 모두 사용/.test(text);
  const loginBtn = [...document.querySelectorAll('a,button')].some(el =>
    el.offsetParent !== null && /^(로그인|sign in|login)$/i.test((el.innerText || '').trim()));
  const input = [...document.querySelectorAll('textarea')].some(t => t.offsetParent !== null);
  if (needLogin) return 'OUT|' + location.href;
  if (input && !loginBtn) return 'IN|' + location.href;
  if (loginBtn) return 'OUT|' + location.href;
  return 'UNKNOWN|' + location.href;
})()"""

JS_NEW_CHAT = """(() => {
  const btn = [...document.querySelectorAll('button,a')].find(b =>
    /^(새 대화|새로운 대화|새 채팅|New Chat|New chat)/.test(
      ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));
  if (!btn) return 'NO_BUTTON';
  btn.click();
  return 'NEW_CHAT_CLICKED';
})()"""


def ensure_state_dir():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass


def state_path(site_name):
    return os.path.join(STATE_DIR, f'{site_name}.json')


def meta_path(site_name):
    return os.path.join(STATE_DIR, f'{site_name}.meta.json')


def load_state(site_name):
    p = state_path(site_name)
    if not os.path.isfile(p):
        return {'cookies': [], 'origins': []}
    try:
        with open(p, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {'cookies': [], 'origins': []}
        cookies = data.get('cookies') if isinstance(data.get('cookies'), list) else []
        origins = data.get('origins') if isinstance(data.get('origins'), list) else []
        return {'cookies': cookies, 'origins': origins}
    except Exception:
        return {'cookies': [], 'origins': []}


def save_state(site_name, state):
    ensure_state_dir()
    p = state_path(site_name)
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def load_meta(site_name):
    p = meta_path(site_name)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_meta(site_name, meta):
    ensure_state_dir()
    p = meta_path(site_name)
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _norm_samesite(val):
    if val is None:
        return 'Lax'
    s = str(val).strip().lower()
    if s in ('strict',):
        return 'Strict'
    if s in ('no_restriction', 'none'):
        return 'None'
    return 'Lax'


def normalize_cookie(raw, default_domain=''):
    """Normalize Cookie-Editor / Netscape / Playwright / Header cookie dicts."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get('name') or '').strip()
    if not name:
        return None
    value = '' if raw.get('value') is None else str(raw.get('value'))
    domain = str(raw.get('domain') or raw.get('host') or default_domain or '').strip()
    if not domain:
        return None
    path = str(raw.get('path') or '/').strip() or '/'
    if not path.startswith('/'):
        path = '/' + path

    secure = bool(raw.get('secure', False))
    http_only = bool(raw.get('httpOnly', raw.get('http_only', False)))
    same_site = _norm_samesite(raw.get('sameSite', raw.get('same_site')))

    if same_site == 'None':
        secure = True
    if name.startswith('__Host-'):
        secure = True
        path = '/'
        domain = domain.lstrip('.')
    elif name.startswith('__Secure-'):
        secure = True

    cookie = {
        'name': name,
        'value': value,
        'domain': domain,
        'path': path,
        'httpOnly': http_only,
        'secure': secure,
        'sameSite': same_site,
    }

    exp = raw.get('expires', raw.get('expirationDate', raw.get('expiry')))
    if exp is not None and exp != '' and not raw.get('session', False):
        try:
            exp_f = float(exp)
            if exp_f > 0:
                cookie['expires'] = int(exp_f)
        except (TypeError, ValueError):
            pass

    return cookie


def parse_cookie_input(text, default_domain=''):
    """Parse JSON (storage_state / Cookie-Editor), Netscape cookies.txt, or HTTP Cookie header.

    Returns: (cookies_list, origins_list)
    """
    raw = (text or '').strip()
    if not raw:
        return [], []

    # 1) JSON
    if raw.startswith('{') or raw.startswith('['):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if data is not None:
            cookies_raw = []
            origins = []
            if isinstance(data, dict):
                if isinstance(data.get('cookies'), list):
                    cookies_raw = data['cookies']
                    if isinstance(data.get('origins'), list):
                        origins = [
                            o for o in data['origins']
                            if isinstance(o, dict) and o.get('origin')
                        ]
                elif 'name' in data and 'value' in data:
                    cookies_raw = [data]
            elif isinstance(data, list):
                cookies_raw = data
            out = []
            for item in cookies_raw:
                c = normalize_cookie(item, default_domain=default_domain)
                if c:
                    out.append(c)
            if out or origins:
                return out, origins

    # 2) Netscape cookies.txt (7 tab-separated columns, optionally #HttpOnly_ prefixed)
    lines = [l.rstrip('\r\n') for l in raw.splitlines() if l.strip()]
    netscape_cookies = []
    looks_netscape = False
    for line in lines:
        http_only = False
        body = line
        if body.startswith('#HttpOnly_'):
            http_only = True
            body = body[len('#HttpOnly_'):]
        elif body.startswith('#'):
            if 'netscape' in body.lower():
                looks_netscape = True
            continue
        parts = body.split('\t')
        if len(parts) >= 7:
            looks_netscape = True
            domain, _flag, path, sec, exp, name, val = parts[:7]
            c = normalize_cookie({
                'name': name,
                'value': val,
                'domain': domain.strip(),
                'path': path.strip(),
                'secure': sec.strip().upper() == 'TRUE',
                'httpOnly': http_only,
                'expires': exp.strip(),
            }, default_domain=default_domain)
            if c:
                netscape_cookies.append(c)
    if netscape_cookies or looks_netscape:
        return netscape_cookies, []

    # 3) Raw HTTP Cookie header: "Cookie: a=1; b=2" or "a=1; b=2"
    if not default_domain:
        return [], []

    header_parts = []
    for line in lines:
        s = line.strip()
        if s.lower().startswith('cookie:'):
            s = s[7:].strip()
        header_parts.append(s)
    combined = '; '.join(p for p in header_parts if p)

    header_cookies = []
    for pair in combined.split(';'):
        pair = pair.strip()
        if not pair or '=' not in pair:
            continue
        name, val = pair.split('=', 1)
        name = name.strip()
        val = val.strip()
        if not name:
            continue
        c = normalize_cookie({
            'name': name,
            'value': val,
            'domain': default_domain,
            'path': '/',
            'secure': True,
        }, default_domain=default_domain)
        if c:
            header_cookies.append(c)
    return header_cookies, []


def domain_matches(cookie_domain, suffix):
    cd = (cookie_domain or '').lstrip('.').lower()
    sf = (suffix or '').lstrip('.').lower()
    return cd == sf or cd.endswith('.' + sf)


def route_sites_for_domain(domain):
    """Map a cookie/origin domain to matching target sites."""
    cd = (domain or '').lstrip('.').lower()
    if not cd:
        return []
    if domain_matches(cd, 'ai4all.kakao.com'):
        return ['toktok']
    if domain_matches(cd, 'daum.net'):
        return ['eeum']
    if any(domain_matches(cd, d) for d in SITES['adot']['domains']):
        return ['adot']
    if domain_matches(cd, 'kakao.com'):
        return ['toktok', 'eeum']
    return []


def merge_storage_state(existing, new_cookies, new_origins):
    by_key = {}
    order = []
    for c in existing.get('cookies', []):
        key = (c.get('name', ''), c.get('domain', ''), c.get('path', '/'))
        if key not in by_key:
            order.append(key)
        by_key[key] = c
    for c in new_cookies:
        key = (c.get('name', ''), c.get('domain', ''), c.get('path', '/'))
        if key not in by_key:
            order.append(key)
        by_key[key] = c

    orig_map = {}
    orig_order = []
    for o in existing.get('origins', []):
        origin = o.get('origin')
        if not origin:
            continue
        if origin not in orig_map:
            orig_order.append(origin)
        orig_map[origin] = dict(o)
    for o in new_origins:
        origin = o.get('origin')
        if not origin:
            continue
        if origin not in orig_map:
            orig_order.append(origin)
            orig_map[origin] = {'origin': origin, 'localStorage': []}
        ls_map = {
            item['name']: item['value']
            for item in orig_map[origin].get('localStorage', [])
            if isinstance(item, dict) and 'name' in item
        }
        for item in o.get('localStorage', []):
            if isinstance(item, dict) and 'name' in item:
                ls_map[str(item['name'])] = '' if item.get('value') is None else str(item['value'])
        orig_map[origin]['localStorage'] = [
            {'name': k, 'value': v} for k, v in ls_map.items()
        ]

    return {
        'cookies': [by_key[k] for k in order],
        'origins': [orig_map[k] for k in orig_order],
    }


def import_cookies_text(text, site=None):
    """Import cookies/origins into one site or auto-routed across matching sites."""
    default_domain = site['defaultDomain'] if site else ''
    cookies, origins = parse_cookie_input(text, default_domain=default_domain)
    if not cookies and not origins:
        return {}

    per_site = {}
    if site:
        per_site[site['name']] = (cookies, origins)
    else:
        for c in cookies:
            for sname in route_sites_for_domain(c.get('domain', '')):
                per_site.setdefault(sname, ([], []))[0].append(c)
        for o in origins:
            host = urllib.parse.urlparse(o.get('origin', '')).hostname or ''
            for sname in route_sites_for_domain(host):
                per_site.setdefault(sname, ([], []))[1].append(o)

    counts = {}
    for sname, (sc, so) in per_site.items():
        if not sc and not so:
            continue
        existing = load_state(sname)
        merged = merge_storage_state(existing, sc, so)
        save_state(sname, merged)
        meta = load_meta(sname)
        meta['updated_at'] = int(time.time())
        save_meta(sname, meta)
        counts[sname] = (len(sc), len(so))
    return counts


# ---------------------------------------------------------------- Playwright runner

def _open_page(playwright, site, save_on_close=True, start_url=None):
    launch_kwargs = {
        'headless': True,
        'args': [
            '--no-sandbox',
            '--disable-dev-shm-usage',
            '--disable-blink-features=AutomationControlled',
        ],
    }
    if os.path.exists(CHROME_PATH):
        launch_kwargs['executable_path'] = CHROME_PATH

    browser = playwright.chromium.launch(**launch_kwargs)
    ctx_kwargs = {
        'locale': 'ko-KR',
        'timezone_id': 'Asia/Seoul',
        'user_agent': USER_AGENT,
        'viewport': {'width': 1280, 'height': 900},
    }
    sp = state_path(site['name'])
    if os.path.isfile(sp):
        ctx_kwargs['storage_state'] = sp

    context = browser.new_context(**ctx_kwargs)
    page = context.new_page()

    meta = load_meta(site['name'])
    target_url = start_url or meta.get('last_url') or site['homeUrl']
    if not str(target_url).startswith(site['urlPrefix']):
        target_url = site['homeUrl']

    page.goto(target_url, wait_until='domcontentloaded', timeout=30000)
    try:
        page.wait_for_load_state('networkidle', timeout=5000)
    except Exception:
        page.wait_for_timeout(1500)

    return browser, context, page


def _persist_session(site, context, page):
    ensure_state_dir()
    sp = state_path(site['name'])
    tmp = sp + '.tmp'
    context.storage_state(path=tmp)
    os.chmod(tmp, 0o600)
    os.replace(tmp, sp)
    meta = load_meta(site['name'])
    if page.url.startswith(site['urlPrefix']):
        meta['last_url'] = page.url
    meta['checked_at'] = int(time.time())
    save_meta(site['name'], meta)


def _with_page(site, fn):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright가 설치되어 있지 않습니다 (pip3 install playwright).', file=sys.stderr)
        return 1

    with sync_playwright() as p:
        browser = None
        context = None
        try:
            browser, context, page = _open_page(p, site)
            rc = fn(context, page)
            _persist_session(site, context, page)
            return rc
        except Exception as e:
            print(f'브라우저 오류 ({site["name"]}): {e}', file=sys.stderr)
            return 1
        finally:
            try:
                if context:
                    context.close()
            except Exception:
                pass
            try:
                if browser:
                    browser.close()
            except Exception:
                pass


# ---------------------------------------------------------------- JS helpers

def js_pull(site):
    if site.get('pullJs'):
        return site['pullJs']
    sel = f"document.querySelector({json.dumps(site['textSel'])}) || " if site['textSel'] else ''
    return f"(() => {{ const el = {sel}document.querySelector('main') || document.body; return el ? el.innerText : ''; }})()"


def js_input_state(site):
    inp = json.dumps(site['inputSel'])
    return (
        f"(() => {{ const ta = [...document.querySelectorAll({inp})].find(t => t.offsetParent !== null)"
        f" || document.querySelector({inp}); return ta && ta.value ? 'HAS_TEXT' : 'EMPTY'; }})()"
    )


def js_send(site, question):
    q = json.dumps(question, ensure_ascii=False)
    inp = json.dumps(site['inputSel'])
    if site['sendSel']:
        send_part = (
            f"  const btn = document.querySelector({json.dumps(site['sendSel'])});\n"
            "  if (!btn) return 'ERR:SEND';\n"
            "  btn.click();\n"
        )
    else:
        send_part = (
            "  ta.focus();\n"
            "  for (const type of ['keydown', 'keypress', 'keyup']) {\n"
            "    ta.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));\n"
            "  }\n"
        )
    return (
        "(() => {\n"
        f"  const q = {q};\n"
        f"  const ta = [...document.querySelectorAll({inp})].find(t => t.offsetParent !== null)\n"
        f"    || document.querySelector({inp});\n"
        "  if (!ta) return 'ERR:INPUT';\n"
        "  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;\n"
        "  setter.call(ta, q);\n"
        "  ta.dispatchEvent(new Event('input', { bubbles: true }));\n"
        + send_part
        + "  return 'SENT';\n"
        + "})()"
    )


def js_poll(site, before):
    if site['answerJs']:
        return site['answerJs']
    if site['answerMarker']:
        mk = json.dumps(site['answerMarker'], ensure_ascii=False)
        return (
            "(() => {\n"
            "  const m = document.querySelector('main') || document.body;\n"
            "  const text = m ? m.innerText : '';\n"
            f"  const i = text.lastIndexOf({mk});\n"
            f"  return i >= 0 ? text.slice(i + {len(site['answerMarker'])}) : '';\n"
            "})()"
        )
    bf = json.dumps(before, ensure_ascii=False)
    return (
        "(() => {\n"
        "  const m = document.querySelector('main') || document.body;\n"
        "  const text = m ? m.innerText : '';\n"
        f"  const before = {bf};\n"
        "  let i = 0;\n"
        "  while (i < before.length && i < text.length && before[i] === text[i]) i++;\n"
        "  return text.slice(i);\n"
        "})()"
    )


def is_timestamp_line(line):
    return (line.startswith('오전 ') or line.startswith('오후 ')) and ':' in line and len(line) <= 12


def strip_trailing_meta(text):
    lines = text.splitlines()
    while lines and (not lines[-1].strip() or is_timestamp_line(lines[-1].strip())):
        lines.pop()
    return '\n'.join(lines).strip()


# ---------------------------------------------------------------- commands

def cmd_check(site):
    st_data = load_state(site['name'])
    has_saved = bool(st_data['cookies'] or st_data['origins'])

    def run(_ctx, page):
        title = page.evaluate(JS_TITLE)
        print(f'✅ [{site["name"]}] 브리지 정상 · 탭 제목: {title}')
        st = str(page.evaluate(JS_LOGIN_STATE) or '')
        if st.startswith('IN|'):
            if site.get('guestSel') and page.query_selector(site['guestSel']):
                print(f'⚠️ 입력창은 있으나 비로그인(게스트) 상태입니다: webbridge {site["name"]} login')
                return 0
            print('✅ 로그인/입력창 감지됨')
            return 0
        if st.startswith('OUT|'):
            print(f'⚠️ 로그인이 필요합니다: webbridge {site["name"]} login (임시 포트로 원격 로그인)')
            if not has_saved:
                print('   현재 저장된 쿠키가 없습니다.')
            return 0
        print('❔ 입력창을 찾지 못했습니다 - 페이지 상태를 확인하세요')
        return 0

    return _with_page(site, run)


def cmd_pull(site, out_path):
    def run(_ctx, page):
        text = str(page.evaluate(js_pull(site)) or '')
        if not out_path:
            print(text)
            return 0
        with open(out_path, 'w', encoding='utf-8') as f:
            f.write(text + '\n')
        print(f'저장됨: {out_path} ({len(text.encode("utf-8"))} bytes)')
        return 0

    return _with_page(site, run)


def cmd_ask(site, question):
    def run(_ctx, page):
        st = str(page.evaluate(JS_LOGIN_STATE) or '')
        if st.startswith('OUT|'):
            print(
                f'⚠️ [{site["name"]}] 로그인이 필요합니다. '
                f'webbridge {site["name"]} login 으로 로그인하세요 (임시 포트 원격 로그인).',
                file=sys.stderr,
            )
            return EXIT_LOGIN_REQUIRED
        if site.get('guestSel') and page.query_selector(site['guestSel']):
            print(f'ℹ️ [{site["name"]}] 비로그인(게스트) 상태입니다 — 질문 횟수가 제한될 수 있습니다.', file=sys.stderr)

        def count_answers():
            if not site.get('countJs'):
                return 0
            try:
                return int(page.evaluate(site['countJs']) or 0)
            except Exception:
                return 0

        before = str(page.evaluate(js_pull(site)) or '')
        n0 = count_answers()
        out = str(page.evaluate(js_send(site, question)) or '')
        if out != 'SENT':
            print(f'질문 전송 실패: {out} (입력창/전송 방식 확인 필요)', file=sys.stderr)
            return 1
        if not QUIET:
            print('전송됨. 응답 대기 중...', flush=True)

        # 전송 검증: 3초 뒤에도 입력창에 텍스트가 남아 있으면 Playwright 신뢰 입력으로 재시도
        page.wait_for_timeout(3000)
        if str(page.evaluate(js_input_state(site)) or '') == 'HAS_TEXT':
            try:
                loc = page.locator(site['inputSel']).first
                loc.fill(question)
                if site['sendSel']:
                    page.locator(site['sendSel']).first.click()
                else:
                    loc.press('Enter')
                page.wait_for_timeout(2000)
            except Exception:
                pass
            if str(page.evaluate(js_input_state(site)) or '') == 'HAS_TEXT':
                print('⚠️ 전송이 되지 않았습니다 (입력창에 텍스트가 남아 있음).', file=sys.stderr)
                return 1

        max_secs = int(os.environ.get('WEBBRIDGE_MAX_POLLS') or 120)
        poll_code = js_poll(site, before)
        initial = strip_trailing_meta(str(page.evaluate(poll_code) or ''))
        last_text = initial
        shown = ''
        answer = ''
        stable_count = 0
        n_changed = False
        elapsed = 0
        while elapsed < max_secs:
            page.wait_for_timeout(2000)
            elapsed += 2
            cur_text = strip_trailing_meta(str(page.evaluate(poll_code) or ''))
            changed = cur_text != initial or count_answers() > n0
            n_changed = n_changed or changed
            view = cur_text
            if not site['answerMarker']:
                idx = view.find(question)
                if 0 <= idx < 200:
                    view = view[idx + len(question):]
            if view and changed:
                if view.startswith(shown) and len(view) > len(shown):
                    sys.stdout.write(view[len(shown):])
                    sys.stdout.flush()
                    shown = view
                elif view != shown:
                    sys.stdout.write('\n-----\n' + view)
                    sys.stdout.flush()
                    shown = view
            elif not QUIET:
                sys.stdout.write('.')
                sys.stdout.flush()

            if changed and cur_text.strip() and cur_text == last_text:
                stable_count += 1
                if stable_count >= 2:
                    busy = False
                    if site.get('busyJs'):
                        busy = str(page.evaluate(site['busyJs']) or '') == '1'
                    if not busy:
                        answer = cur_text
                        break
                    stable_count = 0
            else:
                stable_count = 0
            last_text = cur_text

        print()
        if not answer:
            if last_text and (last_text != initial or n_changed):
                print('\n(부분 응답 - 아직 생성 중일 수 있습니다)')
            else:
                print('응답이 완료되지 않았습니다 (시간 초과 또는 응답 없음).', file=sys.stderr)
            return 1

        if not site['answerMarker']:
            idx = answer.find(question)
            if 0 <= idx < 200:
                answer = answer[idx + len(question):]
        answer = strip_trailing_meta(answer)
        if answer.startswith(shown) and len(answer) > len(shown):
            print(answer[len(shown):])
        elif answer != shown:
            print('\n' + answer)
        return 0

    return _with_page(site, run)


def cmd_chat(site):
    def run(_ctx, page):
        out = str(page.evaluate(site['msgJs']) or '')
        for line in out.splitlines():
            if line.startswith('U|'):
                print('👤 질문: ' + line[2:])
            elif line.startswith('A|'):
                print('🤖 답변: ' + line[2:])
        return 0

    return _with_page(site, run)


def cmd_new(site):
    def run(_ctx, page):
        out = str(page.evaluate(JS_NEW_CHAT) or '')
        if out != 'NEW_CHAT_CLICKED':
            page.goto(site['homeUrl'], wait_until='domcontentloaded', timeout=30000)
            page.wait_for_timeout(1000)
            out = 'NAVIGATED_HOME'
        else:
            page.wait_for_timeout(1000)
        print(f'[{site["name"]}] {out}')
        return 0

    return _with_page(site, run)


def _read_cookie_paste():
    print('쿠키 데이터를 붙여넣고 입력을 마치세요 (JSON / Netscape cookies.txt / Cookie 헤더):')
    print('  · 마지막에 빈 줄에서 Enter 를 두 번 누르거나 Ctrl-D 로 완료합니다.')
    lines = []
    empty_streak = 0
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            empty_streak += 1
            if lines and (empty_streak >= 1 and (lines[0].lstrip().startswith(('{', '[')) is False or len(lines) > 1)):
                # JSON 한 줄/여러 줄 입력 중 빈 줄이 나오면 완료로 간주 (단, json 파싱 가능할 때)
                candidate = '\n'.join(lines).strip()
                if candidate.startswith(('{', '[')):
                    try:
                        json.loads(candidate)
                        break
                    except json.JSONDecodeError:
                        if empty_streak >= 2:
                            break
                        lines.append(line)
                        continue
                break
        else:
            empty_streak = 0
            lines.append(line)
            candidate = '\n'.join(lines).strip()
            if candidate.startswith(('{', '[')):
                try:
                    json.loads(candidate)
                    # 완전한 JSON 이면 바로 종료할지 묻지 않고 한 번 더 엔터/EOF 또는 즉시 처리
                    if len(lines) == 1:
                        break
                except json.JSONDecodeError:
                    pass
    return '\n'.join(lines)


def _print_cookie_guide(site):
    url = site['homeUrl'] if site else 'https://all.adot.ai / https://eeumcube.daum.net / https://ai4all.kakao.com'
    sname = site['name'] if site else '<사이트>'
    print(f'🔐 외부 컴퓨터에서 로그인 쿠키 공유 안내 ({sname})')
    print(f'   대상 주소: {url}')
    print('   방법 1 (권장 · HttpOnly 쿠키 포함):')
    print('     1) 외부 PC 브라우저에서 위 주소에 로그인')
    print('     2) Cookie-Editor(JSON) 또는 Get cookies.txt LOCALLY(cookies.txt) 로 내보내기')
    print(f'     3) 서버로 복사 후 실행: webbridge {sname if site else ""} cookie import cookies.json')
    print('   방법 2 (확장 프로그램 없이 · Chrome 개발자도구 F12):')
    print('     1) Network 탭 → 아무 API/문서 요청 선택 → Request Headers의 cookie 값 복사')
    print(f'     2) 실행: webbridge {site["name"] if site else "adot"} cookie set "복사한_쿠키_문자열"')
    print('   방법 3 (대화형 붙여넣기):')
    print(f'     webbridge {site["name"] if site else "adot"} login')


def cmd_cookie_snippet(site=None):
    print('📋 외부 컴퓨터 브라우저 콘솔(F12 → Console)용 세션 추출 스니펫:')
    print('   (참고: HttpOnly 쿠키는 보안상 JS 로 읽을 수 없으므로, 로그인 쿠키가 HttpOnly 인 경우')
    print('    Cookie-Editor 확장 또는 Network 탭의 Cookie 헤더 복사를 사용하세요.)\n')
    snippet = (
        "copy(JSON.stringify({"
        "cookies:document.cookie.split('; ').filter(Boolean).map(s=>{"
        "const i=s.indexOf('=');return{name:s.slice(0,i),value:s.slice(i+1),"
        "domain:location.hostname,path:'/'};}),"
        "origins:[{origin:location.origin,"
        "localStorage:Object.entries(localStorage).map(([name,value])=>({name,value}))}]"
        "}))"
    )
    print('  ' + snippet)
    if site:
        print(f'\n위 코드를 {site["homeUrl"]} 콘솔에서 실행하면 클립보드에 JSON이 복사됩니다.')
        print(f'복사한 JSON을 서버에서 `webbridge {site["name"]} cookie import` 에 붙여넣으세요.')
    return 0


def cmd_cookie_status(site=None):
    targets = [site['name']] if site else list(SITES.keys())
    now = time.time()
    print(f'🍪 저장된 쿠키 상태 ({STATE_DIR})\n')
    for sname in targets:
        s = SITES[sname]
        sp = state_path(sname)
        st = load_state(sname)
        meta = load_meta(sname)
        cookies = st.get('cookies', [])
        origins = st.get('origins', [])
        expired = sum(1 for c in cookies if c.get('expires') and c['expires'] < now)
        domains = sorted({c.get('domain', '') for c in cookies if c.get('domain')})
        if not os.path.isfile(sp) or (not cookies and not origins):
            print(f'  [{sname}] {s["label"]}: 저장된 쿠키 없음')
            continue
        upd = meta.get('updated_at')
        upd_s = time.strftime('%Y-%m-%d %H:%M', time.localtime(upd)) if upd else '-'
        print(
            f'  [{sname}] {s["label"]}: 쿠키 {len(cookies)}개'
            + (f' (만료 {expired}개)' if expired else '')
            + f', localStorage 출처 {len(origins)}개 · 갱신 {upd_s}'
        )
        if domains:
            print(f'    도메인: {", ".join(domains[:8])}' + (' …' if len(domains) > 8 else ''))
        if meta.get('last_url'):
            print(f'    마지막 URL: {meta["last_url"]}')
    return 0


def cmd_cookie_clear(site=None):
    targets = [site['name']] if site else list(SITES.keys())
    for sname in targets:
        removed = False
        for p in (state_path(sname), meta_path(sname)):
            if os.path.isfile(p):
                os.remove(p)
                removed = True
        print(f'[{sname}] {"삭제됨" if removed else "저장된 데이터 없음"}')
    return 0


def _do_import_and_verify(text, site=None, verify=True):
    counts = import_cookies_text(text, site=site)
    if not counts:
        print(
            '⚠️ 유효한 쿠키를 찾지 못했습니다. JSON / Netscape cookies.txt / Cookie 헤더 형식을 확인하세요.',
            file=sys.stderr,
        )
        if not site:
            print('   (참고: raw Cookie 헤더 문자열은 사이트 이름이 필요합니다. 예: webbridge adot cookie set "...")', file=sys.stderr)
        return 1

    for sname, (nc, no) in counts.items():
        print(f'✅ [{sname}] 저장 완료: 쿠키 {nc}개, localStorage 출처 {no}개 -> {state_path(sname)}')

    if verify:
        for sname in counts:
            cmd_check(SITES[sname])
    return 0


def cmd_cookie_import(site, source_arg, verify=True):
    if source_arg and source_arg != '-':
        if not os.path.isfile(source_arg):
            print(f'파일을 찾을 수 없습니다: {source_arg}', file=sys.stderr)
            return 1
        with open(source_arg, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        text = _read_cookie_paste()
    return _do_import_and_verify(text, site=site, verify=verify)


# ---------------------------------------------------------------- remote login relay
# 브라우저가 없는 서버에서 로그인하기 위한 기능:
#  서버의 headless Chrome 화면을 임시 포트(HTTP)로 중계하고, 내 PC 브라우저에서 클릭/입력을 전달한다.
#  로그인이 감지되면 세션을 저장하고 포트를 닫는다. URL 에는 1회용 랜덤 토큰이 들어 있다.

LOGIN_HTML = r"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>webbridge 원격 로그인 · __LABEL__</title>
<style>
 body{margin:0;font:14px/1.4 system-ui,sans-serif;background:#111;color:#eee}
 header{padding:8px 12px;background:#222;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
 header b{margin-right:8px} #st{flex:1;min-width:160px;color:#9cf}
 #bar{padding:8px 12px;background:#1a1a1a;display:flex;gap:6px;flex-wrap:wrap;align-items:center}
 input[type=text],input[type=password]{flex:1;min-width:180px;padding:7px;border-radius:4px;border:1px solid #555;background:#000;color:#fff}
 button{padding:7px 10px;border-radius:4px;border:1px solid #555;background:#333;color:#eee;cursor:pointer}
 #wrap{padding:8px;text-align:center} #v{max-width:100%;border:1px solid #444;background:#fff;cursor:pointer;touch-action:manipulation}
 .done{color:#6f6} .err{color:#f88}
</style></head><body>
<header><b>🔐 __LABEL__ 원격 로그인</b><span id="st">연결 중…</span></header>
<div id="bar">
 <input id="txt" type="text" placeholder="입력할 글자 (아이디/비밀번호/인증번호) → 보내기" autocomplete="off">
 <label><input id="mask" type="checkbox"> 가리기</label>
 <button id="sendtxt">보내기</button>
 <button data-k="Enter">Enter</button><button data-k="Tab">Tab</button>
 <button data-k="Backspace">⌫</button><button data-k="Escape">Esc</button>
 <button id="reload">새로고침</button>
</div>
<div id="wrap"><img id="v" alt="원격 화면" draggable="false"></div>
<script>
const base = location.pathname.replace(/[^/]*$/, '');
const v = document.getElementById('v'), txt = document.getElementById('txt'), st = document.getElementById('st');
let chain = Promise.resolve();
function send(ev){ chain = chain.then(() => fetch(base + 'ev', {method:'POST', body:JSON.stringify(ev)})).catch(() => {}); }
function pos(e){ const r = v.getBoundingClientRect();
  return {x:(e.clientX-r.left)*v.naturalWidth/r.width, y:(e.clientY-r.top)*v.naturalHeight/r.height}; }
function refresh(){ v.src = base + 'shot.jpg?' + Date.now(); }
v.onload = () => setTimeout(refresh, 300); v.onerror = () => setTimeout(refresh, 1200);
v.addEventListener('click', (e) => { send(Object.assign({t:'click'}, pos(e))); });
v.addEventListener('wheel', (e) => { e.preventDefault(); send(Object.assign({t:'wheel', dx:e.deltaX, dy:e.deltaY}, pos(e))); }, {passive:false});
const SPECIAL = ['Enter','Tab','Backspace','Escape','Delete','ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Home','End','PageUp','PageDown'];
document.addEventListener('keydown', (e) => {
  if (document.activeElement === txt) { if (e.key === 'Enter') { e.preventDefault(); doText(); } return; }
  if (SPECIAL.includes(e.key)) { e.preventDefault(); send({t:'key', key:e.key}); }
  else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); send({t:'text', text:e.key}); }
});
function doText(){ if (!txt.value) return; send({t:'text', text:txt.value}); txt.value = ''; }
document.getElementById('sendtxt').onclick = doText;
document.getElementById('mask').onchange = (e) => { txt.type = e.target.checked ? 'password' : 'text'; };
document.getElementById('reload').onclick = () => send({t:'reload'});
document.querySelectorAll('button[data-k]').forEach((b) => b.onclick = () => send({t:'key', key:b.dataset.k}));
async function poll(){
  try { const r = await (await fetch(base + 'status')).json();
    st.className = r.state === 'done' ? 'done' : (r.state === 'timeout' ? 'err' : '');
    st.textContent = r.message + (r.url ? '  ·  ' + r.url.slice(0, 70) : '');
    if (r.state === 'done' || r.state === 'timeout') return;
  } catch (e) { st.className = 'err'; st.textContent = '서버 연결 끊김 (로그인 완료로 종료되었을 수 있음)'; return; }
  setTimeout(poll, 1500);
}
refresh(); poll();
</script></body></html>
"""

_KEY_WHITELIST = {
    'Enter', 'Tab', 'Backspace', 'Escape', 'Delete', 'ArrowUp', 'ArrowDown', 'ArrowLeft',
    'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown',
}
_VIEWPORT = (1280, 900)
JS_CLICK_LOGIN = """(sel) => {
  const vis = (el) => el.offsetParent !== null;
  let b = sel ? document.querySelector(sel) : null;
  if (!b) b = [...document.querySelectorAll('a,button')].find((el) => vis(el) &&
      /^(로그인|sign in|login)$/i.test((el.innerText || '').trim()));
  if (!b) return 'NONE';
  b.click(); return 'CLICKED';
}"""


class _Relay:
    def __init__(self, token):
        self.token = token
        self.events = queue.Queue(maxsize=500)
        self.shot = b''
        self.state = 'waiting'
        self.message = '화면 불러오는 중…'
        self.url = ''
        self.last_seen = 0.0

    def status(self):
        return {'state': self.state, 'message': self.message, 'url': self.url}


def _make_handler(relay, label):
    page_html = LOGIN_HTML.replace('__LABEL__', label).encode('utf-8')

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'webbridge'

        def log_message(self, *_a):
            pass

        def _route(self):
            """토큰이 맞는 경로면 하위 경로를, 아니면 None 을 돌려준다."""
            path = urllib.parse.urlparse(self.path).path
            parts = path.split('/')
            if len(parts) < 2 or not secrets.compare_digest(parts[1], relay.token):
                return None
            return '/'.join(parts[2:])

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            sub = self._route()
            if sub is None:
                return self._send(404, b'not found', 'text/plain')
            relay.last_seen = time.time()
            if sub == '':
                return self._send(200, page_html, 'text/html; charset=utf-8')
            if sub == 'shot.jpg':
                return self._send(200, relay.shot or b'', 'image/jpeg') if relay.shot \
                    else self._send(503, b'', 'text/plain')
            if sub == 'status':
                return self._send(200, json.dumps(relay.status(), ensure_ascii=False).encode(),
                                  'application/json')
            return self._send(404, b'not found', 'text/plain')

        def do_POST(self):
            sub = self._route()
            if sub != 'ev':
                return self._send(404, b'not found', 'text/plain')
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if n <= 0 or n > 8192:
                    raise ValueError
                ev = json.loads(self.rfile.read(n).decode('utf-8'))
                if not isinstance(ev, dict):
                    raise ValueError
            except Exception:
                return self._send(400, b'bad request', 'text/plain')
            relay.last_seen = time.time()
            try:
                relay.events.put_nowait(ev)
            except queue.Full:
                pass
            return self._send(200, b'ok', 'text/plain')

    return Handler


def _apply_event(page, ev):
    """중계 서버가 받은 입력 이벤트를 Playwright 페이지에 적용한다 (값은 모두 검증/클램프)."""
    t = ev.get('t')
    w, h = _VIEWPORT

    def num(k, lo, hi):
        return max(lo, min(hi, float(ev.get(k) or 0)))

    if t == 'click':
        page.mouse.click(num('x', 0, w - 1), num('y', 0, h - 1))
    elif t == 'wheel':
        page.mouse.move(num('x', 0, w - 1), num('y', 0, h - 1))
        page.mouse.wheel(num('dx', -2000, 2000), num('dy', -2000, 2000))
    elif t == 'key' and ev.get('key') in _KEY_WHITELIST:
        page.keyboard.press(ev['key'])
    elif t == 'text':
        text = str(ev.get('text') or '')[:500]
        if text:
            page.keyboard.type(text, delay=15)
    elif t == 'reload':
        page.reload(wait_until='domcontentloaded', timeout=30000)


def _site_logged_in(site, page):
    """사이트 페이지에서 로그인(입력창 있음 + 로그인 버튼/게스트 안내 없음) 여부."""
    try:
        if not page.url.startswith(site['urlPrefix']):
            return False
        if not str(page.evaluate(JS_LOGIN_STATE) or '').startswith('IN|'):
            return False
        if site.get('guestSel') and page.query_selector(site['guestSel']):
            return False
        return True
    except Exception:
        return False


def _local_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))  # UDP connect: 패킷은 전송되지 않는다
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips and not ip.startswith('127.'):
                ips.append(ip)
    except Exception:
        pass
    return ips


def cmd_login_serve(site, host='0.0.0.0', port=0, timeout=600):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright가 설치되어 있지 않습니다 (pip3 install playwright).', file=sys.stderr)
        return 1

    relay = _Relay(secrets.token_urlsafe(18))
    try:
        httpd = http.server.ThreadingHTTPServer((host, port), _make_handler(relay, site['label']))
    except OSError as e:
        print(f'포트를 열 수 없습니다 ({host}:{port}): {e}', file=sys.stderr)
        return 1
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f'🔐 [{site["name"]}] {site["label"]} 원격 로그인 — 임시 포트 {port} 열림 (최대 {timeout // 60}분, 로그인 완료 시 자동 종료)')
    print('   내 PC 브라우저에서 아래 주소로 접속해 직접 로그인하세요:')
    shown = _local_ips() if host in ('0.0.0.0', '::') else [host]
    for ip in shown or ['<서버IP>']:
        print(f'     http://{ip}:{port}/{relay.token}/')
    print('   · 주소의 긴 토큰이 비밀번호 역할을 합니다. 타인에게 공유하지 마세요.')
    print('   · HTTP(평문)이므로 신뢰할 수 없는 네트워크에서는 SSH 터널을 권장합니다:')
    print(f'       서버에서: webbridge {site["name"]} login --host 127.0.0.1 --port {port}')
    print(f'       내 PC에서: ssh -L {port}:127.0.0.1:{port} <사용자>@<서버>  →  http://127.0.0.1:{port}/{relay.token}/')
    print('   · 방화벽에서 이 포트가 막혀 있으면 접속되지 않습니다 (방화벽은 변경하지 않습니다).', flush=True)

    rc = 1
    with sync_playwright() as p:
        browser = context = None
        try:
            browser, context, page = _open_page(p, site, start_url=site['homeUrl'])
            page.set_viewport_size({'width': _VIEWPORT[0], 'height': _VIEWPORT[1]})
            active = [page]
            probing = [False]
            context.on('page', lambda pg: None if probing[0] else active.__setitem__(0, pg))
            probe = None
            next_probe = 0.0
            last_state = ''

            try:
                page.evaluate(JS_CLICK_LOGIN, site.get('loginSel') or '')
                page.wait_for_timeout(1500)
            except Exception:
                pass

            deadline = time.time() + timeout
            next_check = 0.0
            last_shot = 0.0
            ok_streak = 0
            relay.message = '로그인을 진행하세요'
            try:
                relay.shot = active[0].screenshot(type='jpeg', quality=65)   # 첫 접속에서 503 이 나지 않게 미리 1장
            except Exception:
                pass
            while time.time() < deadline:
                cur = active[0]
                if cur.is_closed():
                    alive = [pg for pg in context.pages if not pg.is_closed()]
                    if not alive:
                        break
                    cur = active[0] = alive[-1]
                for _ in range(40):
                    try:
                        ev = relay.events.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        _apply_event(cur, ev)
                    except Exception:
                        pass
                now = time.time()
                relay.url = cur.url
                if now - relay.last_seen < 8 and now - last_shot >= 0.3:
                    last_shot = now
                    try:
                        relay.shot = cur.screenshot(type='jpeg', quality=65)
                    except Exception:
                        pass
                if now >= next_check:
                    next_check = now + 2
                    hit = next((pg for pg in {id(x): x for x in (page, cur)}.values()
                                if not pg.is_closed() and _site_logged_in(site, pg)), None)
                    # 사이트 안이지만 입력창이 없는 중간 화면(동의/안내 등)에 머문 경우: 보조 탭으로 홈을 열어 판정.
                    # (로그인 진행 중인 외부 도메인 화면에서는 건드리지 않는다)
                    if not hit and now >= next_probe and cur.url.startswith(site['urlPrefix']):
                        next_probe = now + 8
                        probing[0] = True
                        try:
                            if probe is None or probe.is_closed():
                                probe = context.new_page()
                            probe.goto(site['homeUrl'], wait_until='domcontentloaded', timeout=20000)
                            probe.wait_for_timeout(2500)
                            if _site_logged_in(site, probe):
                                hit = probe
                        except Exception:
                            pass
                        finally:
                            probing[0] = False
                    try:
                        last_state = str(cur.evaluate(JS_LOGIN_STATE) or '').split('|')[0]
                    except Exception:
                        last_state = '?'
                    ok_streak = ok_streak + 1 if hit else 0
                    if ok_streak >= 2:   # 리다이렉트 중 순간 오탐 방지: 연속 2회 확인
                        _persist_session(site, context, hit)
                        relay.state = 'done'
                        relay.message = '✅ 로그인 완료 · 세션 저장됨. 이 창을 닫아도 됩니다.'
                        rc = 0
                        cur.wait_for_timeout(3000)   # 클라이언트가 완료 상태를 읽을 시간
                        break
                cur.wait_for_timeout(100)
            else:
                relay.state = 'timeout'
                relay.message = '시간 초과 — 서버에서 다시 실행하세요'
                print('⏱️ 시간 초과: 로그인이 완료되지 않아 임시 포트를 닫습니다.', file=sys.stderr)
                print(f'   마지막 화면: {relay.url[:120]}  (로그인 판정: {last_state or "-"})', file=sys.stderr)
                print('   이미 로그인했는데 이 메시지가 나오면 위 URL/판정을 알려 주세요.', file=sys.stderr)
        except KeyboardInterrupt:
            print('\n중단됨: 임시 포트를 닫습니다.', file=sys.stderr)
        except Exception as e:
            print(f'브라우저 오류 ({site["name"]}): {e}', file=sys.stderr)
        finally:
            httpd.shutdown()
            httpd.server_close()
            for obj in (context, browser):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass
    if rc == 0:
        print(f'✅ [{site["name"]}] 로그인 완료 · 세션 저장: {state_path(site["name"])}')
    return rc


def cmd_login(site, file_path='', cookie_header='', verify=True, serve=None,
              host='0.0.0.0', port=0, timeout=600):
    if file_path:
        return cmd_cookie_import(site, file_path, verify=verify)
    if cookie_header:
        return _do_import_and_verify(cookie_header, site=site, verify=verify)

    # 기본 동작: 대화형 터미널이면 임시 포트 원격 로그인. (--paste 로 예전 붙여넣기 방식, --serve 로 강제)
    if serve is None:
        serve = sys.stdin.isatty()
    if serve:
        return cmd_login_serve(site, host=host, port=port, timeout=timeout)

    if not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return _do_import_and_verify(text, site=site, verify=verify)
        _print_cookie_guide(site)
        return 1

    _print_cookie_guide(site)
    print()
    choice = input('지금 쿠키를 붙여넣거나 파일 경로를 입력할까요? (붙여넣기: Enter / 파일경로 / 취소: q) > ').strip()
    if choice.lower() in ('q', 'quit', 'n', 'no'):
        return 1
    if choice and os.path.isfile(os.path.expanduser(choice)):
        return cmd_cookie_import(site, os.path.expanduser(choice), verify=verify)
    if choice and ('=' in choice or choice.startswith(('{', '['))):
        # 사용자가 첫 줄에 이미 붙여넣었거나 한 줄짜리 JSON/Cookie 를 입력한 경우
        if choice.startswith(('{', '[')):
            try:
                json.loads(choice)
                return _do_import_and_verify(choice, site=site, verify=verify)
            except json.JSONDecodeError:
                pass
        elif '=' in choice and '\t' not in choice:
            return _do_import_and_verify(choice, site=site, verify=verify)
        rest = _read_cookie_paste()
        return _do_import_and_verify(choice + '\n' + rest, site=site, verify=verify)
    text = _read_cookie_paste()
    return _do_import_and_verify(text, site=site, verify=verify)


def cmd_cookies(site):
    st = load_state(site['name'])
    now = time.time()
    pairs = []
    for c in st.get('cookies', []):
        if c.get('expires') and c['expires'] < now:
            continue
        name = c.get('name', '')
        val = c.get('value', '')
        if name:
            pairs.append(f'{name}={val}')
    print(f'{site["defaultDomain"]}|' + '; '.join(pairs))
    return 0


def usage():
    print(
        'usage:\n'
        '  webbridge [adot|eeum|toktok] check\n'
        '  webbridge [adot|eeum|toktok] pull [--out FILE]\n'
        '  webbridge [adot|eeum|toktok] ask "질문"\n'
        '  webbridge [adot|eeum|toktok] chat\n'
        '  webbridge [adot|eeum|toktok] new\n'
        '  webbridge [adot|eeum|toktok] login [--host H] [--port N] [--timeout SEC]   임시 포트로 원격 로그인 (기본)\n'
        '  webbridge [adot|eeum|toktok] login --paste | --file FILE | --cookie "HEADER" [--no-verify]\n'
        '  webbridge [adot|eeum|toktok] cookie import [FILE|-] [--no-verify]\n'
        '  webbridge <site>             cookie set "name1=val1; name2=val2" [--no-verify]\n'
        '  webbridge [adot|eeum|toktok] cookie status|clear|snippet',
        file=sys.stderr,
    )


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ('-h', '--help'):
        usage()
        return 0 if argv else 2

    explicit_site = None
    if argv[0] in SITES:
        explicit_site = SITES[argv[0]]
        argv = argv[1:]

    if not argv:
        usage()
        return 2

    cmd = argv[0]
    rest = argv[1:]
    site = explicit_site or SITES['adot']

    if cmd == 'check':
        return cmd_check(site)
    if cmd == 'new':
        return cmd_new(site)
    if cmd == 'chat':
        return cmd_chat(site)
    if cmd == 'cookies':
        return cmd_cookies(site)
    if cmd == 'pull':
        out_path = ''
        i = 0
        while i < len(rest):
            if rest[i] == '--out' and i + 1 < len(rest):
                out_path = rest[i + 1]
                i += 2
            else:
                i += 1
        return cmd_pull(site, out_path)
    if cmd == 'ask':
        q = ' '.join(rest).strip()
        if not q:
            print(f'질문이 비어 있습니다: webbridge {site["name"]} ask "질문"', file=sys.stderr)
            return 2
        return cmd_ask(site, q)
    if cmd == 'login':
        file_path = ''
        cookie_header = ''
        verify = True
        serve = None
        host = os.environ.get('WEBBRIDGE_LOGIN_HOST') or '0.0.0.0'
        port = 0
        timeout = 600
        i = 0
        while i < len(rest):
            if rest[i] == '--serve':
                serve = True
                i += 1
            elif rest[i] == '--paste':
                serve = False
                i += 1
            elif rest[i] == '--host' and i + 1 < len(rest):
                host = rest[i + 1]
                i += 2
            elif rest[i] == '--port' and i + 1 < len(rest):
                try:
                    port = int(rest[i + 1])
                except ValueError:
                    print('--port 는 숫자여야 합니다.', file=sys.stderr)
                    return 2
                i += 2
            elif rest[i] == '--timeout' and i + 1 < len(rest):
                try:
                    timeout = max(30, int(rest[i + 1]))
                except ValueError:
                    print('--timeout 은 초 단위 숫자여야 합니다.', file=sys.stderr)
                    return 2
                i += 2
            elif rest[i] == '--file' and i + 1 < len(rest):
                file_path = rest[i + 1]
                i += 2
            elif rest[i] == '--cookie' and i + 1 < len(rest):
                cookie_header = rest[i + 1]
                i += 2
            elif rest[i] == '--no-verify':
                verify = False
                i += 1
            elif rest[i] in ('--open', '--url'):
                i += 2 if rest[i] == '--url' else 1
            else:
                i += 1
        return cmd_login(site, file_path=file_path, cookie_header=cookie_header, verify=verify,
                         serve=serve, host=host, port=port, timeout=timeout)
    if cmd == 'cookie':
        sub = rest[0] if rest else 'status'
        srest = rest[1:]
        verify = '--no-verify' not in srest
        args = [a for a in srest if a != '--no-verify']
        if sub in ('status', 'list'):
            return cmd_cookie_status(explicit_site)
        if sub == 'clear':
            return cmd_cookie_clear(explicit_site)
        if sub == 'snippet':
            return cmd_cookie_snippet(explicit_site)
        if sub == 'import':
            src = args[0] if args else ''
            return cmd_cookie_import(explicit_site, src, verify=verify)
        if sub == 'set':
            if not explicit_site:
                print('사이트를 지정하세요: webbridge <adot|eeum|toktok> cookie set "..."', file=sys.stderr)
                return 2
            header = ' '.join(args).strip()
            if not header:
                print('쿠키 문자열이 비어 있습니다.', file=sys.stderr)
                return 2
            return _do_import_and_verify(header, site=explicit_site, verify=verify)
        print(f'알 수 없는 cookie 명령: {sub}', file=sys.stderr)
        return 2

    print(f'unknown command: {cmd}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
