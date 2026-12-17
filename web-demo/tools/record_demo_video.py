"""Record the README video from a second copy of the app on its own data folder and ports (see run.sh: TRADING_DEMO_HOME, PORT=8767, HERMES_PORT=8654), English UI.
Frames are sharp screenshots (2x) with their times; build.py turns them into an mp4, speeding up the waits."""
import json
import os
import shutil
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

BASE = os.environ.get("VIDEO_BASE", "http://127.0.0.1:8767")
OUT = os.environ.get("VIDEO_OUT", "/tmp/demo-video/")


def api(path, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")


def replied(since):
    d = api("/api/chat")
    msgs = d["messages"]
    return not d.get("busy") and msgs and msgs[-1]["role"] == "agent" and msgs[-1].get("at", 0) > since


def seed():
    api("/api/settings", {"lang": "en"})
    for q in ["My rule: I only add to my dividend stocks when the VIX is above 25. Does that rule hold up lately?",
              "NVDA bounced today, but I don't want to chase it. What would tell me a pullback is a better entry?"]:
        t = time.time()
        api("/api/chat", {"text": q})
        while not replied(t):
            time.sleep(2)
        print("seed reply:", api("/api/chat")["messages"][-1]["text"][:300], "\n")
    week = api("/api/reviews")["this_week"]
    api("/api/reviews", {"week": week})
    print("weekly written for", week)


def record():
    shutil.rmtree(OUT + "frames", ignore_errors=True)
    os.makedirs(OUT + "frames")
    frames, fast = [], []
    with sync_playwright() as p:
        b = p.webkit.launch()
        dev = dict(p.devices["iPhone 13"], device_scale_factor=2)
        page = b.new_context(**dev).new_page()
        t0 = time.time()

        def shot():
            f = f"{OUT}frames/{len(frames):05d}.png"
            page.screenshot(path=f)
            frames.append([f, round(time.time() - t0, 3)])

        def hold(sec, until=None):
            end = time.time() + sec
            while time.time() < end:
                shot()
                if until and page.evaluate(until):
                    end = min(end, time.time() + 1.5)
                    until = None

        def ask(q, hold_after=5):
            page.click("#chatIn")
            for i, ch in enumerate(q):
                page.keyboard.type(ch)
                if i % 3 == 2:
                    shot()
            hold(0.6)
            sent = time.time()
            page.click("#chatSend")
            hold(2.5)
            fast.append([round(time.time() - t0, 3), None])
            while not replied(sent):
                shot()
                time.sleep(1.2)
            hold(1.0)
            fast[-1][1] = round(time.time() - t0, 3)
            page.evaluate("document.querySelector('#chatLog').lastElementChild?.scrollIntoView({block:'start'})")
            hold(hold_after)

        page.goto(BASE)
        page.wait_for_timeout(3000)
        page.evaluate("scrollTo(0, document.body.scrollHeight)")
        hold(2.5)
        ask("How did Lennar's latest earnings go? Keep it short.", 6)
        ask("Show a 6-month chart of LEN against the homebuilder ETF ITB.", 5)
        ask("Save a short report on LEN's earnings to my library.", 3)
        page.locator("button[data-open-report]").last.click()
        hold(8, "!document.querySelector('#library').innerText.includes('Loading')")
        page.evaluate("scrollBy(0, 450)")
        hold(3)
        page.click("nav button[data-tab=today]")
        hold(4)
        page.evaluate("scrollBy(0, 650)")
        hold(3.5)
        page.click("nav button[data-tab=review]")
        hold(4)
        page.evaluate("scrollBy(0, 550)")
        hold(4)
        b.close()
    json.dump({"frames": frames, "fast": fast}, open(OUT + "frames.json", "w"))
    print(len(frames), "frames;", "fast:", fast, "end:", frames[-1][1])


if __name__ == "__main__":
    {"seed": seed, "record": record}[sys.argv[1]]()
