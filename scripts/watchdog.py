#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看门狗：登录态或日报长时间没成功，就主动告警，杜绝静默断更。

检查三件事：
  1. login_state.json 的 last_ok（会话最近一次验证/续期成功）
  2. reports/ 里最新的日报文件时间
  3. 连续失败次数

超过阈值就推一条企业微信告警。被 run_daily.py 和 Windows 计划任务共用。

用法：python scripts/watchdog.py [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# tools/maimai/watchdog.py → 项目根 = 上两级
ROOT = os.path.dirname(HERE)
DATA = os.environ.get("MAIMAI_DATA", os.path.join(ROOT, "data"))
REPORTS = os.environ.get("MAIMAI_REPORTS", os.path.join(ROOT, "reports"))
STATE = os.path.join(DATA, "login_state.json")
PUSH = os.environ.get("MAIMAI_PUSH", os.path.join(HERE, "push_wecom.py"))
PY = sys.executable

MAX_HOURS = float(os.environ.get("MAIMAI_WATCHDOG_HOURS", "26"))


def newest_report() -> tuple:
    files = glob.glob(os.path.join(REPORTS, "daily-*.md"))
    if not files:
        return None, "没有日报文件"
    p = max(files, key=os.path.getmtime)
    return dt.datetime.fromtimestamp(os.path.getmtime(p)), os.path.basename(p)


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def send_alert(msg: str, dry: bool) -> None:
    print("告警内容：\n" + msg + "\n")
    if dry:
        print("(dry-run，未发送)")
        return
    if not os.path.isfile(PUSH):
        print("找不到推送脚本：%s" % PUSH)
        return
    r = subprocess.run([PY, "-X", "utf8", PUSH, "-", "--markdown"],
                       input=msg.encode("utf-8"), capture_output=True, timeout=120)
    print("推送结果：", (r.stdout or b"").decode("utf-8", "replace").strip())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now = dt.datetime.now()
    st = load_state()
    problems = []

    # 1) 会话健康
    last_ok = st.get("last_ok")
    if not last_ok:
        problems.append("会话管家从未成功验证过（可能还没跑 --login）")
    else:
        try:
            age = (now - dt.datetime.fromisoformat(last_ok)).total_seconds() / 3600
            if age > MAX_HOURS:
                problems.append("会话已 %.1f 小时未成功续期（阈值 %.0fh）" % (age, MAX_HOURS))
        except Exception:  # noqa: BLE001
            problems.append("last_ok 时间无法解析")

    fails = st.get("consecutive_failures", 0)
    if fails:
        problems.append("连续续期失败 %d 次（最后一次：%s）"
                        % (fails, st.get("last_failure_detail", "?")))

    # 2) 日报产出
    t, name = newest_report()
    if t is None:
        problems.append("没有任何日报文件")
    else:
        age = (now - t).total_seconds() / 3600
        if age > MAX_HOURS:
            problems.append("最新日报 %s 是 %.1f 小时前生成的" % (name, age))

    if not problems:
        print(json.dumps({"ok": True, "checked_at": now.isoformat(timespec="seconds"),
                          "last_ok": last_ok, "newest_report": name}, ensure_ascii=False))
        return 0

    msg = ("## ⚠️ 同事圈日报巡检告警\n\n"
           + "\n".join("- " + p for p in problems)
           + "\n\n**处理**：如果提示需要登录，跑一次 "
           "`python scripts/session_keeper.py --login` 扫码；"
           "其余情况检查保活任务是否在运行。\n\n"
           "（这条是巡检告警，不是日报，不代表今天有内容）")
    send_alert(msg, args.dry_run)
    print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
