#!/usr/bin/env python3
"""测试提醒语音：模拟猫砂盆满仓/缺砂状态，触发米家自动化让小爱播报。

用法：
    python3 test_alert.py full      # 模拟集便仓满（温度 40）
    python3 test_alert.py sand      # 模拟缺砂（温度 30）
    python3 test_alert.py error     # 模拟故障（温度 50）
    python3 test_alert.py normal    # 恢复正常（温度 10）

注意：桥接主程序每 20 秒会把状态刷回真实值，所以本脚本会持续推送 15 秒，
让米家云端有足够时间收到并触发自动化。测试完记得确认状态已恢复。
"""
import sys
import time
import urllib.parse
import urllib.request

# 从 config.json 读 UID，避免硬编码
import json
from pathlib import Path

CFG = Path(__file__).with_name("config.json")
UID = json.loads(CFG.read_text())["bemfa"]["uid"]
TOPIC = "cat004"

LEVELS = {
    "normal": 10,
    "cleaning": 20,
    "sand": 30,
    "full": 40,
    "error": 50,
}
HUMIDITY = 2  # 今日如厕次数，测试用固定值

DURATION = 15
INTERVAL = 2


def push(temp: int) -> str:
    msg = json.dumps({"temp": temp, "humidity": HUMIDITY}, separators=(",", ":"))
    url = (
        f"https://apis.bemfa.com/va/sendMessage?uid={UID}"
        f"&topic={TOPIC}&type=3&msg=" + urllib.parse.quote(msg)
    )
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.read().decode().strip()


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in LEVELS:
        print("用法: python3 test_alert.py <normal|cleaning|sand|full|error>")
        sys.exit(1)
    level = sys.argv[1]
    temp = LEVELS[level]
    print(f"模拟状态: {level} (温度 {temp})，持续 {DURATION} 秒")
    print("请留意小爱音箱的播报。按 Ctrl+C 可提前停止。")
    end = time.time() + DURATION
    count = 0
    try:
        while time.time() < end:
            print(f"  [{count+1}] {push(temp)}")
            count += 1
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        pass
    print(f"推送结束，共 {count} 次。桥接主程序会在下个轮询周期恢复真实状态。")


if __name__ == "__main__":
    main()
