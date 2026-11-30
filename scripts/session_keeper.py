#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话管家：用**专用浏览器 profile** 长期维持脉脉登录态。

## 为什么需要这个（踩过的坑）

旧逻辑 `ensure_login.py` 是「预检通过就跳过，0 成本」。但脉脉的会话依赖
**会话级 cookie**（session / csrftoken），它们只在浏览器运行时存在，
服务端还有约 5-6 天的活跃期。脚本每天只打 API、从不打开页面，
于是 11-23 导出的那份内存快照一路老化，最终被整体吊销 ——
日志里连续 8 天都是「预检通过」却突然死亡，就是这个原因。

**「能用就不做事」恰恰是会话必然过期的根因。**

## 三个关键设计

1. **专用 profile，不碰用户日常浏览器**
   项目内 `browser-profile/` 独立目录。之前 heal_via_browser 是复制
   用户 Chrome profile 到临时目录再打开，等于每次造一个新「设备」，
   很可能触发脉脉多端互踢。专用 profile 从头到尾只有一个身份。

2. **主动续期，不是失败才修**
   每 12 小时（可用 MAIMAI_KEEPALIVE_HOURS 调）强制打开一次同事圈页面，
   从 `ctx.cookies()`（内存态，权威）导出完整 cookie 覆盖写盘。
   这样能在服务端吊销**之前**把会话续上，而不是等死了再救。

3. **健康台账 + 失效即告警**
   `data/login_state.json` 记录上次成功、连续失败次数、上次续期时间。
   任何异常都能被看门狗发现，不再静默断更。

## 用法

  python scripts/session_keeper.py --login     # 首次：打开有头浏览器，人工扫码一次
  python scripts/session_keeper.py --refresh   # 续期并导出（默认无头）
  python scripts/session_keeper.py --status    # 查看健康状态
  python scripts/session_keeper.py --check     # 供定时任务调用：该续期就续，返回 JSON

退出码：0 成功 / 2 未登录 / 3 会话失效需重新登录 / 4 浏览器启动失败
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# tools/maimai/*.py → 项目根 = 上两级（与 run_daily.py / watchdog.py 一致）
ROOT = os.path.dirname(HERE)
DATA = os.environ.get("MAIMAI_DATA", os.path.join(ROOT, "data"))
PROFILE = os.environ.get("MAIMAI_PROFILE", os.path.join(ROOT, "browser-profile"))
COOKIE_FILE = os.environ.get("MAIMAI_COOKIE_FILE", os.path.join(ROOT, "cookies.json"))
STATE_FILE = os.path.join(DATA, "login_state.json")

CIRCLE_URL = "https://maimai.cn/company/gossip_discuss"
# 登录落地页：首页有「登录/注册」入口，返回 200；
# 同事圈页在未登录时是 403 ForbiddenError，没有二维码，根本没法登录。
HOME_URL = "https://maimai.cn/"
FEED = "https://maimai.cn/groundhog/gossip/v3/feed"

CHROME_EXE = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome",
                 "Application", "chrome.exe"),
]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# 会话级 cookie 的名字：缺了它们，光有 access_token 也可能被服务端拒
SESSION_KEYS = ("session", "csrftoken")
REQUIRED_KEYS = ("u", "access_token")


def _now() -> dt.datetime:
    return dt.datetime.now()


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def save_state(st: dict) -> None:
    os.makedirs(DATA, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=1)


def save_cookies(values: dict) -> None:
    os.makedirs(os.path.dirname(COOKIE_FILE), exist_ok=True)
    with open(COOKIE_FILE, "w", encoding="utf-8") as fh:
        json.dump(values, fh, ensure_ascii=False, indent=1)


def load_cookies() -> dict:
    try:
        with open(COOKIE_FILE, encoding="utf-8-sig") as fh:
            return {k: str(v) for k, v in json.load(fh).items()}
    except Exception:  # noqa: BLE001
        return {}


def _find_chrome() -> str | None:
    for p in CHROME_EXE:
        if os.path.isfile(p):
            return p
    return None


def probe(values: dict, webcid: str, timeout: int = 20) -> tuple:
    """验证一份 cookie 是否真的被服务端接受。"""
    import requests

    for k in REQUIRED_KEYS:
        if not values.get(k):
            return False, "缺少 %s" % k
    s = requests.Session()
    for k, v in values.items():
        s.cookies.set(k, v, domain=".maimai.cn")
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": CIRCLE_URL + "?webcid=" + webcid,
        "x-csrf-token": values.get("csrftoken", ""),
    })
    try:
        r = s.get(FEED, params={"webcid": webcid, "u": values.get("u"),
                                "channel": "www", "version": "4.0.0",
                                "page": 0, "count": 1}, timeout=timeout)
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        return False, "请求异常：%s" % str(exc)[:70]
    if data.get("error_code"):
        return False, "error_code=%s %s" % (data.get("error_code"),
                                           data.get("error") or "")
    if not data.get("data"):
        return False, "返回 data 为空"
    return True, "ok"


def open_session(webcid: str, headful: bool = False, wait_ms: int = 6000):
    """打开专用 profile 里的同事圈页面，返回内存态 maimai cookie。

    不用复制 profile —— 复制会造出新设备身份，疑似触发多端互踢。
    """
    from playwright.sync_api import sync_playwright

    os.makedirs(PROFILE, exist_ok=True)
    values = {}
    title = ""
    with sync_playwright() as p:
        launch = {"headless": not headful,
                  "args": ["--disable-blink-features=AutomationControlled"]}
        exe = _find_chrome()
        if exe:
            launch["executable_path"] = exe
        ctx = p.chromium.launch_persistent_context(PROFILE, user_agent=UA,
                                                   locale="zh-CN", **launch)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # 续期同样先落首页（200）再跳圈页：直接上圈页若会话恰好过期会吃 403，
        # 先过首页能让页面 JS 正常建立会话、刷新会话级 cookie。
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            print("  [keeper] 首页加载异常：%s" % str(exc)[:80], file=sys.stderr)
        url = CIRCLE_URL + "?webcid=" + webcid
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            print("  [keeper] 页面加载异常：%s" % str(exc)[:80], file=sys.stderr)
        page.wait_for_timeout(wait_ms)
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            pass
        values = {c["name"]: c["value"] for c in ctx.cookies()
                  if "maimai" in (c.get("domain") or "")}
        ctx.close()
    return values, title


def cmd_login(webcid: str) -> int:
    """首次登录：打开有头浏览器并保持窗口，人工扫码一次。

    关键两点（都踩过坑）：
      1. 不能用 open_session()（它打开就立刻 ctx.close()），用户来不及扫码。
      2. 落地页必须是**首页**：同事圈页未登录时是 403 ForbiddenError，
         没有登录入口，用户看到的是「加载失败」白页，无从下手。
         登录成功后再导航到同事圈页，让页面 JS 换取 access_token。
    """
    from playwright.sync_api import sync_playwright
    import time

    os.makedirs(PROFILE, exist_ok=True)
    print("正在打开浏览器窗口…")
    print("请点右上角的「登录/注册」，扫码或手机号登录脉脉。")
    print("登录成功后**不要关窗口**，脚本会自动检测、跳转、保存。\n")

    launch = {"headless": False,
              "args": ["--disable-blink-features=AutomationControlled"]}
    exe = _find_chrome()
    if exe:
        launch["executable_path"] = exe

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, user_agent=UA, locale="zh-CN", **launch)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # 落地首页（200，带登录入口），不要直接上同事圈页
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
            print("  已打开首页：%s" % page.title())
        except Exception as exc:  # noqa: BLE001
            print("  页面加载异常（可继续手动操作）：%s" % str(exc)[:80])

        values, ok, detail = {}, False, ""
        navigated = False
        # 最多等 5 分钟，每 3 秒看一次内存态 cookie
        for i in range(100):
            values = {c["name"]: c["value"] for c in ctx.cookies()
                      if "maimai" in (c.get("domain") or "")}

            # 登录信号：出现会话级凭证（登录后才有）
            has_session = any(values.get(k) for k in SESSION_KEYS)
            if has_session and not navigated:
                navigated = True
                print("  检测到登录，正在跳转到同事圈换取令牌…")
                try:
                    page.goto(CIRCLE_URL + "?webcid=" + webcid,
                              wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(4000)
                except Exception as exc:  # noqa: BLE001
                    print("    跳转异常：%s" % str(exc)[:60])

            if all(values.get(k) for k in REQUIRED_KEYS):
                ok, detail = probe(values, webcid)
                if ok:
                    break
            if i % 4 == 0:
                print("  %3ds 等待登录…（cookie %d 条，会话凭证 %s%s）"
                      % (i * 3, len(values),
                         "有" if has_session else "无",
                         "，%s" % detail if detail else ""))
            time.sleep(3)

        ctx.close()

    if not ok:
        print("\n未检测到可用登录态（%s）。" % (detail or "窗口可能被提前关闭"))
        print("诊断：拿到 %d 条 cookie，键 = %s" % (len(values), ",".join(values)))
        return 2

    save_cookies(values)
    st = {"first_login": _now().isoformat(timespec="seconds"),
          "last_ok": _now().isoformat(timespec="seconds"),
          "last_refresh": _now().isoformat(timespec="seconds"),
          "consecutive_failures": 0,
          "refresh_count": 1,
          "cookie_count": len(values),
          "session_keys_present": [k for k in SESSION_KEYS if values.get(k)]}
    save_state(st)
    print("\n✅ 登录成功，已保存 %d 条 cookie（会话级凭证：%s）"
          % (len(values), "/".join(st["session_keys_present"]) or "无"))
    print("   之后由 --check 每 12 小时自动续期，不需要再手动登录。")
    return 0


def refresh(webcid: str, force: bool = False) -> dict:
    """主动续期：打开页面 → 取内存态完整 cookie → 验证 → 写盘 → 记台账。"""
    st = load_state()
    values, title = open_session(webcid, headful=False)
    if not values:
        return {"ok": False, "action": "no_cookie", "detail": "浏览器未返回任何 maimai cookie"}

    missing = [k for k in SESSION_KEYS if not values.get(k)]
    good, detail = probe(values, webcid)
    if not good:
        st["consecutive_failures"] = st.get("consecutive_failures", 0) + 1
        st["last_failure"] = _now().isoformat(timespec="seconds")
        st["last_failure_detail"] = detail
        save_state(st)
        return {"ok": False, "action": "invalid", "detail": detail,
                "title": title, "session_missing": missing,
                "consecutive_failures": st["consecutive_failures"]}

    save_cookies(values)
    st.update({
        "last_ok": _now().isoformat(timespec="seconds"),
        "last_refresh": _now().isoformat(timespec="seconds"),
        "refresh_count": st.get("refresh_count", 0) + 1,
        "consecutive_failures": 0,
        "cookie_count": len(values),
        "session_keys_present": [k for k in SESSION_KEYS if values.get(k)],
    })
    save_state(st)
    return {"ok": True, "action": "refreshed", "detail": detail,
            "cookie_count": len(values), "session_missing": missing}


def cmd_check(webcid: str) -> int:
    """供定时任务调用：到点就续期，未到点只做轻量预检。"""
    st = load_state()
    # 从未跑过 --login：不要开浏览器瞎试，明确告诉调用方回退到旧机制
    if not st.get("first_login"):
        print(json.dumps({"ok": False, "action": "not_initialized",
                          "detail": "尚未完成首次登录，请先运行 --login"},
                         ensure_ascii=False))
        return 2

    hours = float(os.environ.get("MAIMAI_KEEPALIVE_HOURS", "12"))
    last = st.get("last_refresh")
    due = True
    if last and not os.environ.get("MAIMAI_FORCE_REFRESH"):
        try:
            elapsed = (_now() - dt.datetime.fromisoformat(last)).total_seconds() / 3600
            due = elapsed >= hours
        except Exception:  # noqa: BLE001
            due = True

    if not due:
        # 轻量路径：只验现有 cookie 还能不能用
        good, detail = probe(load_cookies(), webcid)
        print(json.dumps({"ok": good, "action": "probe_only", "detail": detail,
                          "next_refresh_hours": round(hours - (
                              (_now() - dt.datetime.fromisoformat(last)).total_seconds() / 3600), 1)},
                         ensure_ascii=False))
        return 0 if good else 3

    res = refresh(webcid)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 3


def cmd_status() -> int:
    st = load_state()
    vals = load_cookies()
    if not st:
        print("尚无登录台账。请先运行 --login 完成一次登录。")
        return 2
    print(json.dumps({
        "first_login": st.get("first_login"),
        "last_ok": st.get("last_ok"),
        "last_refresh": st.get("last_refresh"),
        "refresh_count": st.get("refresh_count"),
        "consecutive_failures": st.get("consecutive_failures"),
        "last_failure": st.get("last_failure"),
        "last_failure_detail": st.get("last_failure_detail"),
        "cookie_count": len(vals),
        "session_keys_present": [k for k in SESSION_KEYS if vals.get(k)],
        "profile": PROFILE,
    }, ensure_ascii=False, indent=1))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="脉脉登录态长期保持")
    ap.add_argument("--webcid", required=True, help="同事圈 id")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--login", action="store_true", help="首次：打开有头浏览器人工登录一次")
    g.add_argument("--refresh", action="store_true", help="强制续期并导出")
    g.add_argument("--check", action="store_true", help="定时任务用：到点才续期")
    g.add_argument("--status", action="store_true", help="查看健康状态")
    args = ap.parse_args()

    if args.status:
        return cmd_status()
    if args.login:
        return cmd_login(args.webcid)
    if args.refresh:
        res = refresh(args.webcid)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 3
    return cmd_check(args.webcid)


if __name__ == "__main__":
    sys.exit(main())
