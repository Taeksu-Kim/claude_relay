"""Browser check of the receiver screen: real Chromium (headless) against demo data — no relay, no daemon, no model.

    python tools/browser_check.py [--shots <dir>]

Each scenario builds its own demo data folder (tools/demo_data.py) and its own screen server on a free port.
Prints `check` lines and `n/m PASS`; exit code 1 if anything failed.
"""
import argparse
import functools
import http.server
import json
import os
import socket
import subprocess
import sys
import shutil
import tempfile
import uuid
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from claude_relay.daemon import ReceiverStore  # noqa: E402
from claude_relay.screen import create_app  # noqa: E402

PY = sys.executable
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not ok else ""), flush=True)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


TMP = Path(tempfile.mkdtemp(prefix="relay_check_"))    # every demo folder of one run; removed at the end
# never the real home or the real claude: the screen's config check looks for the API key and runs `claude --version`
os.environ["CLAUDE_RELAY_SECRETS"] = str(TMP / "secrets")
os.environ["CLAUDE_RELAY_DATA"] = str(TMP / "data")
os.environ["CLAUDE_RELAY_CLAUDE_BIN"] = str(ROOT / "tests" / "fake_claude.py")
(TMP / "secrets").mkdir()
(TMP / "secrets" / "anthropic_api_key").write_text("demo-not-a-key")   # the demo's api_key skill is open


class Screen:
    """A demo data folder + a screen server in a thread (+ an optional fake daemon heartbeat)."""

    def __init__(self, *, empty=False, beat="connected"):
        self.dir = Path(tempfile.mkdtemp(prefix="relay_screen_", dir=TMP))
        subprocess.run([PY, str(ROOT / "tools" / "demo_data.py"), str(self.dir)] + (["--empty"] if empty else []),
                       check=True, capture_output=True)
        self.store = ReceiverStore(self.dir / "receiver.sqlite")
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}/"
        self.stop = threading.Event()
        if beat:
            def beater():
                while not self.stop.is_set():
                    self.store.beat(beat)
                    self.stop.wait(2)
            threading.Thread(target=beater, daemon=True).start()
        app = create_app(self.store, self.dir / "receivers" / "me.toml", port=self.port, me="me")
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))
        threading.Thread(target=self.server.run, daemon=True).start()
        for _ in range(40):
            try:
                urllib.request.urlopen(self.url + "api/overview", timeout=2)
                break
            except Exception:
                time.sleep(0.25)

    def contract(self, requester, state=None):
        q = "SELECT * FROM contracts WHERE requester=?" + (" AND state=?" if state else "")
        rows = self.store.db.execute(q, (requester, state) if state else (requester,)).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.stop.set()
        self.server.should_exit = True


def page_for(browser, url, errors):
    pg = browser.new_page(viewport={"width": 1280, "height": 900}, timezone_id="Asia/Seoul", locale="ko-KR")
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("console", lambda m: m.type == "error" and errors.append(m.text))
    pg.goto(url)
    pg.wait_for_selector("#h-forms")
    return pg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots")
    a = ap.parse_args()
    shots = Path(a.shots) if a.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        b = p.chromium.launch()

        # ── 1. 발급·바꿔 발급·거절·기록·회수 (데모 데이터, 받는 중)
        s = Screen()
        errs = []
        pg = page_for(b, s.url, errs)
        check("받는 중 표시", pg.inner_text("#live-t") == "받는 중", pg.inner_text("#live-t"))
        check("신청 2건이 신청서로", pg.locator(".form").count() == 2)
        check("신청이 있으면 트레이가 맨 위 왼쪽", pg.evaluate("Math.round(document.querySelector('.tray').getBoundingClientRect().top)")
              < pg.evaluate("Math.round(document.querySelector('#h-use').getBoundingClientRect().top)") + 40)
        jiwoo = s.contract("jiwoo", "pending")[0]
        held = s.store.db.execute("SELECT state FROM items WHERE contract_id=?", (jiwoo["id"],)).fetchall()
        check("발급 전 요청은 held (처리 대기열에 없음)", [r[0] for r in held] == ["held"], held)

        # 주 과업: 발급 — 클릭 1번
        pg.locator(".form", has_text="jiwoo").locator('[data-act="approve"]').click()
        pg.wait_for_function("document.querySelectorAll('.form').length === 1")
        c = s.store.contract(jiwoo["id"])
        st = [r[0] for r in s.store.db.execute("SELECT state FROM items WHERE contract_id=?", (jiwoo["id"],))]
        check("발급(클릭 1번) → 세션 열림, 요청이 차례 대기로", c["state"] == "open" and st == ["queued"], (c["state"], st))
        check("발급 뒤 알림 문구", "jiwoo 님 요청을 허용했습니다" in pg.inner_text("#toast"))
        check("발급 뒤 포커스가 신청 제목으로", pg.evaluate("document.activeElement.id") == "h-forms",
              pg.evaluate("document.activeElement.outerHTML.slice(0,80)"))
        check("발급한 것이 걸이판에", pg.locator(".pass", has_text="jiwoo").filter(has_text="ask-projectx").count() == 1)

        # 바꿔 발급: 잘못된 값 → 요청 안 보냄
        dahye = s.contract("dahye", "pending")[0]
        form = pg.locator(".form", has_text="dahye")
        form.locator('[data-act="adjust"][aria-controls]').click()
        check("바꿔 발급 펼치면 예산 칸에 포커스", pg.evaluate("document.activeElement.id") == f"b-{dahye['id']}")
        pg.fill(f"#b-{dahye['id']}", "0")
        form.locator('[data-act="approve-adj"]').click()
        check("예산 0 → 오류 문구, 발급 안 됨", pg.is_visible(f"#e-{dahye['id']}") and s.store.contract(dahye["id"])["state"] == "pending")
        if shots:
            form.screenshot(path=str(shots / "adjust-error.png"))
        pg.fill(f"#b-{dahye['id']}", "5")
        pg.fill(f"#d-{dahye['id']}", "3")
        t0 = time.time()
        form.locator('[data-act="approve-adj"]').click()
        pg.wait_for_function("document.querySelectorAll('.form').length === 0")
        c = s.store.contract(dahye["id"])
        check("바꿔 발급(클릭 2번 + 입력 2칸) → $5, 3일", c["budget_usd"] == 5 and abs(c["expires_at"] - (t0 + 3 * 86400)) < 120,
              (c["budget_usd"], c["expires_at"] - t0))
        check("신청 0건 → 트레이 한 줄", pg.locator(".tray.slim").count() == 1)

        # 같은 동작 2번: 다른 탭에서 이미 발급한 것을 또 발급
        r = pg.evaluate("""async id => { const r = await fetch(`/api/contracts/${id}/approve`, {method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-Relay-Token': document.querySelector('meta[name=relay-token]').content}, body: '{}'});
            return [r.status, (await r.json()).detail]; }""", dahye["id"])
        check("이미 발급한 것을 또 발급 → 409", r[0] == 409, r)
        errs[:] = [e for e in errs if "409" not in e]     # that 409 was this check's own request

        # 기록 서랍: 클릭으로 열고 Esc로 닫으면 포커스가 출입증으로
        pass_m = pg.locator(".pass", has_text="minho")
        pass_m.click()
        pg.wait_for_selector("#drawer.on")
        n_items = pg.locator("#drawer .log li").count()
        check("출입증 클릭 → 기록 9건", n_items == 9, n_items)
        check("서랍 열리면 닫기 버튼에 포커스", pg.evaluate("document.activeElement.classList.contains('x')"))
        if shots:
            pg.screenshot(path=str(shots / "drawer.png"))
        pg.keyboard.press("Escape")
        check("Esc → 서랍 닫힘, 포커스가 그 출입증으로",
              not pg.is_visible("#drawer") and "minho" in pg.evaluate("document.activeElement.innerText || ''"))

        # 발급 뒤 조정: 예산 늘리고 기간 연장 (서랍에서)
        minho = s.contract("minho", "open")[0]
        pg.locator(".pass", has_text="minho").click()
        pg.wait_for_selector("#drawer.on")
        pg.click('[data-act="adj-open"]')
        check("바꾸기 펼치면 예산 칸에 포커스", pg.evaluate("document.activeElement.id") == "adj-b")
        pg.fill("#adj-b", "1")
        pg.click('[data-act="adj"]')
        pg.wait_for_selector(".toast.err")
        check("쓴 것보다 작은 총예산 → 거부 문구, 그대로", "줄일 수 없음" in pg.inner_text("#toast") and s.store.contract(minho["id"])["budget_usd"] == 2)
        errs[:] = [e for e in errs if "409" not in e]     # the refusal above is this check's own request
        pg.fill("#adj-b", "4")
        pg.fill("#adj-d", "10")
        t0 = time.time()
        pg.click('[data-act="adj"]')
        pg.wait_for_function("document.querySelector('#drawer .facts dd').innerText.includes('$4.00')")
        c = s.store.contract(minho["id"])
        check("예산·기간 바꾸기(클릭 2번 + 입력 2칸) → $4, 10일", c["budget_usd"] == 4 and abs(c["expires_at"] - (t0 + 10 * 86400)) < 120,
              (c["budget_usd"], c["expires_at"] - t0))
        check("바꾼 뒤 서랍이 새 값으로 다시 열림", pg.is_visible("#drawer") and "$2.29 / $4.00" in pg.inner_text("#drawer .facts"),
              pg.inner_text("#drawer .facts")[:80])
        # 예산만 바꾸면 끝나는 때는 그대로 (기간 칸은 반올림한 일수라 같이 보내면 기간이 움직였다)
        before = s.store.contract(minho["id"])["expires_at"]
        pg.click('[data-act="adj-open"]')
        pg.fill("#adj-b", "5")
        pg.click('[data-act="adj"]')
        pg.wait_for_function("document.querySelector('#drawer .facts dd').innerText.includes('$5.00')")
        c = s.store.contract(minho["id"])
        check("예산만 바꾸면 끝나는 때 그대로", c["budget_usd"] == 5 and c["expires_at"] == before, (c["budget_usd"], c["expires_at"] - before))
        pg.keyboard.press("Escape")
        pg.wait_for_selector("#drawer:not(.on)", state="attached")

        # 회수
        pg.locator(".pass", has_text="minho").click()
        pg.wait_for_selector("#drawer.on")
        pg.click('[data-act="close-open"]')
        pg.fill("#close-note", "작업이 끝나서")
        pg.click('[data-act="close"]')
        pg.wait_for_selector("#drawer:not(.on)", state="attached")
        pg.wait_for_function("!document.querySelector('.pass[data-c=\"%s\"]')" % minho["id"])
        c = s.store.contract(minho["id"])
        check("회수(클릭 3번 + 이유) → 닫힘, 이유 저장", c["state"] == "closed" and c["note"] == "작업이 끝나서", (c["state"], c["note"]))
        check("회수한 것이 아래 목록에", pg.locator(".returned tr", has_text="작업이 끝나서").count() == 1)

        # 새로고침 뒤 그대로
        pg.reload()
        pg.wait_for_selector("#h-forms")
        check("새로고침 뒤 상태 유지", pg.locator(".tray.slim").count() == 1 and pg.locator(".pass", has_text="minho").count() == 0)

        # 차트: 키보드 포커스로 내역
        pg.focus(".chart .col[data-i='6']")
        check("막대에 포커스 → 내역 말풍선", pg.is_visible("#tip") and "합계" in pg.inner_text("#tip"))
        pg.keyboard.press("ArrowLeft")
        check("← → 전날 막대로", pg.evaluate("document.activeElement.dataset.i") == "5" and pg.is_visible("#tip"))

        # 폴링이 포커스를 뺏지 않음
        pg.focus(".pass")
        before = pg.evaluate("document.activeElement.dataset.c")
        pg.wait_for_timeout(6500)
        check("5초 갱신 뒤에도 포커스 유지", pg.evaluate("document.activeElement.dataset.c") == before)
        check("콘솔 오류 0 (시나리오 1)", not errs, errs[:3])
        pg.close()
        s.close()

        # ── 2. 거절 + 키보드만으로 발급
        s = Screen()
        errs = []
        pg = page_for(b, s.url, errs)
        dahye = s.contract("dahye", "pending")[0]
        form = pg.locator(".form", has_text="dahye")
        form.locator('[data-act="reject-open"][aria-controls]').click()
        pg.fill(f"#r-{dahye['id']}", "이번 주는 여유가 없어서")
        form.locator('[data-act="reject"]').click()
        pg.wait_for_function("document.querySelectorAll('.form').length === 1")
        c = s.store.contract(dahye["id"])
        st = [r[0] for r in s.store.db.execute("SELECT state FROM items WHERE contract_id=?", (dahye["id"],))]
        check("거절(클릭 2번 + 이유) → 거절, 요청도 처리 안 함", c["state"] == "rejected" and c["note"] == "이번 주는 여유가 없어서"
              and set(st) == {"rejected"}, (c["state"], st))
        pg.reload()                       # count from the top of a freshly opened page
        pg.wait_for_selector("#h-forms")
        tabs = 0
        for tabs in range(1, 40):
            pg.keyboard.press("Tab")
            if pg.evaluate("document.activeElement.dataset.act") == "approve":
                break
        pg.keyboard.press("Enter")
        pg.wait_for_function("document.querySelectorAll('.form').length === 0")
        check(f"키보드만으로 발급 (새로 연 화면에서 Tab {tabs}번 + Enter)", s.contract("jiwoo", "open") and pg.evaluate("document.activeElement.tagName") != "BODY",
              pg.evaluate("document.activeElement.tagName"))
        pg.keyboard.press("Tab")
        for _ in range(12):
            if pg.evaluate("document.activeElement.classList.contains('pass')"):
                break
            pg.keyboard.press("Tab")
        pg.keyboard.press("Enter")
        pg.wait_for_selector("#drawer.on")
        inside = []
        for _ in range(6):
            pg.keyboard.press("Tab")
            inside.append(pg.evaluate("document.getElementById('drawer').contains(document.activeElement)"))
        check("서랍 안에서 Tab이 밖으로 안 나감", all(inside), inside)
        check("콘솔 오류 0 (시나리오 2)", not errs, errs[:3])

        # 다른 출처의 페이지에서 승인 시도 (브라우저가 실제로 보내는 모양)
        other_port = free_port()
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=tempfile.mkdtemp(prefix="other_site_", dir=TMP))
        httpd = http.server.HTTPServer(("127.0.0.1", other_port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        evil = b.new_page()
        evil.goto(f"http://127.0.0.1:{other_port}/")
        minho = s.contract("minho", "open")[0]
        out = evil.evaluate("""async ([base, id]) => {
            const res = {};
            try { const r = await fetch(base + `api/contracts/${id}/close`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
                  res.json = r.status; } catch (e) { res.json = 'blocked'; }
            try { await fetch(base + `api/contracts/${id}/close`, {method: 'POST', mode: 'no-cors', headers: {'Content-Type': 'text/plain'}, body: '{}'});
                  res.nocors = 'sent'; } catch (e) { res.nocors = 'blocked'; }
            try { const r = await fetch(base + 'api/overview'); res.read = r.status; } catch (e) { res.read = 'blocked'; }
            return res; }""", [s.url, minho["id"]])
        check("다른 출처 페이지: JSON 승인 요청은 브라우저가 막음", out["json"] == "blocked", out)
        check("다른 출처 페이지: no-cors 요청은 서버가 거부 (세션 그대로)", s.store.contract(minho["id"])["state"] == "open", out)
        check("다른 출처 페이지: 기록 읽기 막힘 (CORS 없음)", out["read"] == "blocked", out)
        frame = evil.evaluate("""async url => { const f = document.createElement('iframe'); f.src = url; document.body.appendChild(f);
            await new Promise(r => setTimeout(r, 800)); try { return f.contentDocument ? 'readable' : 'blocked'; } catch (e) { return 'blocked'; } }""", s.url)
        check("다른 출처 페이지에 틀로 못 넣음", frame == "blocked", frame)
        httpd.shutdown()
        evil.close()
        pg.close()
        s.close()

        # ── 3. 빈 데이터 + 받기 꺼짐
        s = Screen(empty=True, beat=None)
        errs = []
        pg = page_for(b, s.url, errs)
        check("빈 데이터: 트레이 한 줄", pg.locator(".tray.slim").count() == 1)
        check("빈 데이터: 출입증·회수·7일 사용 판도 한 줄", pg.locator(".board.slim").count() == 1 and pg.locator(".returned.slim").count() == 1
              and pg.locator(".plate.wk.slim").count() == 1)
        check("받기 꺼짐: 상태와 켜는 법", pg.inner_text("#live-t") == "받기 꺼짐" and "serve" in pg.inner_text("#banner"))
        check("빈 데이터: 깨진 값 없음", not any(x in pg.inner_text("body") for x in ("undefined", "NaN", "null")))
        if shots:
            pg.screenshot(path=str(shots / "empty-off.png"), full_page=True)
        # 화면 서버가 꺼지면
        s.close()
        pg.wait_for_timeout(6500)
        check("화면 서버 꺼짐 → 안내", "닿지 않습니다" in pg.inner_text("#banner"), pg.inner_text("#banner"))
        check("콘솔 오류는 연결 실패뿐 (시나리오 3)", all("Failed to load" in e or "ERR_CONNECTION" in e or "fetch" in e.lower() for e in errs), errs[:3])
        pg.close()
        # ── 4. 새 권한 요청 알림 (탭 제목 건수 + 창이 뒤에 있을 때 브라우저 알림)
        s = Screen()
        errs = []
        pg = page_for(b, s.url, errs)
        check("탭 제목에 대기 건수", pg.title() == "(2) 협업 창구", pg.title())
        check("알림이 막혀 있으면 푸는 곳 안내", "사이트 설정" in pg.inner_text("#notify"), pg.inner_text("#notify"))  # headless = denied
        pg.close()
        pg = b.new_page(viewport={"width": 1280, "height": 900}, locale="ko-KR")
        pg.add_init_script("""let perm = "default";
          window.Notification = class { static get permission() { return perm; }
            static requestPermission() { perm = "granted"; return Promise.resolve(perm); } };""")
        pg.goto(s.url)
        pg.wait_for_selector("#h-forms")
        check("알림을 아직 안 정했으면 켜기 버튼", pg.locator("#notify-on").is_visible())
        pg.click("#notify-on")
        check("켜기를 누르면 켜짐 문구", "알림을 띄웁니다" in pg.inner_text("#notify"), pg.inner_text("#notify"))
        pg.close()
        pg = b.new_page(viewport={"width": 1280, "height": 900}, locale="ko-KR")
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        pg.add_init_script("""window.__notes = [];
          window.Notification = class { constructor(t, o) { window.__notes.push([t, o && o.body]); } close() {}
            static get permission() { return "granted"; } static requestPermission() { return Promise.resolve("granted"); } };
          document.hasFocus = () => false;""")      # permission given, and the window is behind another
        pg.goto(s.url)
        pg.wait_for_selector("#h-forms")
        check("알림을 켰으면 켜짐 문구", "알림을 띄웁니다" in pg.inner_text("#notify"), pg.inner_text("#notify"))
        pg.wait_for_timeout(6000)
        check("열 때 이미 있던 요청은 알리지 않음", pg.evaluate("window.__notes.length") == 0, pg.evaluate("window.__notes"))
        cid = uuid.uuid4().hex[:10]
        s.store.db.execute("INSERT INTO contracts(id,requester,skill,context_id,state,budget_usd,created_at,first_text) "
                           "VALUES(?,?,?,?,?,?,?,?)", (cid, "sora", "handbook", "ctx-new", "pending", 2.0, time.time(), "온보딩 문서 요약"))
        s.store.db.execute("INSERT INTO items(task_id,contract_id,requester,skill,context_id,text,origin,hop,state,created_at) "
                           "VALUES(?,?,?,?,?,?,?,?,?,?)", (uuid.uuid4().hex[:12], cid, "sora", "handbook", "ctx-new",
                                                        "온보딩 문서 요약해 줘", "human", 0, "held", time.time()))
        pg.wait_for_function("window.__notes.length > 0", timeout=12000)
        notes = pg.evaluate("window.__notes")
        check("새 요청이 오면 알림 한 번", len(notes) == 1 and "sora" in notes[0][0] and "handbook" in notes[0][1], notes)
        check("탭 제목 건수가 늘어남", pg.title() == "(3) 협업 창구", pg.title())
        pg.wait_for_timeout(6000)
        check("같은 요청은 다시 알리지 않음", pg.evaluate("window.__notes.length") == 1)
        if shots:
            pg.screenshot(path=str(shots / "notify.png"))
        check("콘솔 오류 0 (시나리오 4)", not errs, errs[:3])
        pg.close()
        s.close()

        b.close()

    print(f"{sum(results)}/{len(results)} PASS")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
