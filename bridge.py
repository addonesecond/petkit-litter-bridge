#!/usr/bin/env python3
"""小佩猫砂盆 -> 米家 / 小爱音箱 桥接程序。

链路：
  小爱 -> 米家 -> 巴法云(cat006 开关) -> 本程序 -> 小佩云 -> 猫砂盆
  小佩云 -> 本程序 -> 巴法云(cat004 传感器) -> 米家自动化 -> 小爱播报

主题（必须严格以编号结尾，米家靠后缀识别设备类型）：
  xxxx006  开关：on=清理一次 / off=停止 / on#1..4 = 清理/倒砂/除臭/铺砂
  xxxx004  传感器：温度档上报状态（满仓/缺砂/清理中），供米家自动化触发

用法：
  python3 bridge.py --setup   # 交互式配置 + 自动发现设备 + 探测状态字段
  python3 bridge.py --check   # 只读检查登录/设备/状态
  python3 bridge.py           # 常驻运行
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from bemfa_client import BemfaClient
from petkit_client import PetkitCloud, PetkitError
from xiaomi_tts import XiaomiTTS

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"
LOG = logging.getLogger("bridge")
LOG_BUFFER: deque[str] = deque(maxlen=120)

# 小爱档位 -> 小佩动作
GEAR_ACTIONS = {
    1: ("clean", "清理"),
    2: ("dump", "倒砂"),
    3: ("deodor", "除臭"),
    4: ("level", "铺砂"),
}
# 状态码 -> 上报给米家传感器温度的档位（整数，米家自动化按"温度高于 N"判断）
STATUS_TEMP = {
    "normal": 10,
    "cleaning": 20,
    "low_sand": 30,
    "waste_full": 40,
    "error": 50,
}


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_BUFFER.append(f"{time.strftime('%H:%M:%S')} {record.levelname} {record.getMessage()}")
        except Exception:  # noqa: BLE001
            pass


def setup_logging(level: str = "INFO", log_file: str = "") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(BufferHandler())
    if log_file:
        path = Path(log_file)
        if not path.is_absolute():
            path = HERE / path
        root.addHandler(logging.FileHandler(path, encoding="utf-8"))
        root.handlers[-1].setFormatter(fmt)


def load_config(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"找不到配置 {path}，请先运行 --setup")
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_config(path: Path, config: dict) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ask(prompt: str, default: str = "", secret: bool = False) -> str:
    import getpass
    suffix = f" [{default}]" if default else ""
    value = getpass.getpass(prompt + suffix + ": ") if secret else input(prompt + suffix + ": ")
    return value.strip() or default


def make_client(cfg: dict) -> PetkitCloud:
    p = cfg["petkit"]
    return PetkitCloud(p["username"], p["password"], p.get("device_hint", ""))


def resolve_device(cloud: PetkitCloud, cfg: dict, quiet: bool = False) -> dict:
    p = cfg["petkit"]
    device = cloud.resolve(
        device_id=to_int(p.get("device_id")), device_type=p.get("device_type", ""))
    if not quiet:
        print(f"设备: {device['name']}  type={device['type']}  id={device['id']}")
    return device


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def do_setup(path: Path) -> None:
    print("=== 小佩猫砂盆 -> 米家/小爱 桥接配置 ===\n")
    print("注意：小佩账号单会话，脚本登录后手机 App 会被踢。")
    print("      强烈建议注册小号，并在小佩 App 里把设备【共享】给小号。\n")
    cfg = {
        "petkit": {
            "username": ask("小佩账号（手机号，小号）"),
            "password": ask("小佩密码", secret=True),
            "device_hint": ask("猫砂盆昵称关键词（可留空自动选）"),
            "device_id": 0,
            "device_type": "",
        },
        "bemfa": {
            "uid": ask("巴法云私钥 UID"),
            "control_topic": ask("控制主题（须以 006 结尾）", "cat006"),
            "status_topic": ask("状态主题（须以 004 结尾）", "cat004"),
        },
        "options": {
            "poll_interval": 20,
            "command_delay": 1,
            "web_port": 8766,
            "log_level": "INFO",
            "log_file": "bridge.log",
        },
    }
    for key, suffix in (("control_topic", "006"), ("status_topic", "004")):
        topic = cfg["bemfa"][key]
        if not topic.endswith(suffix):
            print(f"{key} 必须以 {suffix} 结尾，已自动补上")
            cfg["bemfa"][key] = topic + suffix

    cloud = make_client(cfg)
    print("\n登录小佩云...")
    cloud.login()
    devices = cloud.candidates()
    if not devices:
        raise SystemExit("账号下没发现猫砂盆，确认设备已绑定且账号可访问")
    print("\n发现设备：")
    for i, item in enumerate(devices, 1):
        print(f"  {i}. {item['name']}  type={item['type']}  id={item['id']}")
    choice = ask("选择序号", "1")
    try:
        device = devices[int(choice) - 1]
    except (ValueError, IndexError):
        raise SystemExit("序号无效")
    cfg["petkit"]["device_id"] = device["id"]
    cfg["petkit"]["device_type"] = device["type"]

    print("\n读取状态（探测字段映射）...")
    try:
        status = cloud.get_status(device)
        summary = cloud.summary(status)
        print("  状态摘要:", json.dumps(summary, ensure_ascii=False))
        print("  原始字段数:", len(status))
    except PetkitError as exc:
        print("  状态读取失败（不影响配置）:", exc)

    save_config(path, cfg)
    print(f"\n配置已保存到 {path}（权限 600）")
    print("下一步：在巴法云控制台创建这两个主题，再到米家『其他平台设备』同步。")


def do_check(cfg: dict) -> None:
    cloud = make_client(cfg)
    cloud.login()
    device = resolve_device(cloud, cfg)
    status = cloud.get_status(device)
    print("\n--- 状态摘要 ---")
    print(json.dumps(cloud.summary(status), ensure_ascii=False, indent=2))
    print("\n--- 原始状态（前 1500 字）---")
    print(json.dumps(status, ensure_ascii=False, indent=2)[:1500])
    print("\n检查完成，未下发任何控制指令。")


class Bridge:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cloud = make_client(cfg)
        self.device: dict = {}
        self.control = BemfaClient(
            cfg["bemfa"]["uid"], cfg["bemfa"]["control_topic"], self.on_command)
        self.status = BemfaClient(
            cfg["bemfa"]["uid"], cfg["bemfa"]["status_topic"], self.on_status_echo)
        self.last_summary: dict = {}
        self.last_publish = 0.0
        self.lock = threading.Lock()
        self._stop = threading.Event()
        # 小爱主动播报：绕开米家「其他平台设备」不能进自动化的限制
        self.tts = None
        self._tts_lock = threading.Lock()
        self.last_alert_state = ""  # 上次播报过的异常状态，避免重复喊
        self.quiet_hours = self._parse_quiet_hours(
            cfg.get("tts", {}).get("quiet_hours"))  # 夜间静音时段 (起,止) 分钟
        self._quiet_logged_state = ""  # 静音期已记过日志的异常，防止刷屏
        if self.quiet_hours:
            LOG.info("夜间静音已启用: %02d:%02d - %02d:%02d 的主动播报不出声",
                     *self._hhmm(self.quiet_hours[0]), *self._hhmm(self.quiet_hours[1]))
        self._tts_enabled = bool(cfg.get("tts", {}).get("enabled"))
        if self._tts_enabled:
            self._init_tts()

    def _init_tts(self) -> bool:
        """建立小爱客户端；失败不放弃，后续轮询会自动重试。

        启动时一次网络抖动（Connection refused）过去会令 self.tts 永久为
        None，连带语音监听线程都不启动——喊「给猫铲屎」只有小爱训练在答，
        脚本却毫无动作。这里把初始化做成可重试的。
        """
        with self._tts_lock:
            if self.tts is not None:
                return True
            try:
                cfg = self.cfg.get("tts", {})
                client = XiaomiTTS(
                    cfg.get("token_path") or str(Path.home() / ".mi.token"),
                    speaker_index=to_int(cfg.get("speaker_index", -1)),
                )
                count = len(client.device_list())  # 顺带验证 token 可用
                self.tts = client
                LOG.info("小爱播报已启用，检测到 %d 台音箱", count)
                return True
            except Exception as exc:  # noqa: BLE001
                LOG.warning("小爱客户端暂不可用（稍后自动重试）: %s", exc)
                self.tts = None
                return False

    def start(self) -> None:
        self.cloud.login()
        self.device = resolve_device(self.cloud, self.cfg, quiet=True)
        LOG.info("桥接启动：%s (%s)", self.device["name"], self.device["type"])
        self.control.start()
        self.status.start()
        threading.Thread(target=self._poll_loop, name="poll", daemon=True).start()
        # 语音监听无条件启动：即使此刻小爱客户端没建起来，线程也会在
        # 循环里持续重试，不再因为一次启动抖动就永久失聪。
        if self._tts_enabled and self.cfg.get("voice", {}).get("enabled", True):
            threading.Thread(target=self._voice_loop, name="voice", daemon=True).start()
            LOG.info("语音指令监听已启动：说「给猫铲屎」即可清理")
        self._serve_web()

    def stop(self) -> None:
        self._stop.set()
        self.control.stop()
        self.status.stop()

    def on_status_echo(self, message: str) -> None:
        LOG.debug("状态主题回显（忽略）: %s", message)

    def on_command(self, raw: str) -> None:
        message = raw.strip()
        action = ""
        note = ""
        if message == "on":
            action, note = "clean", "清理"
        elif message == "off":
            action, note = "stop", "停止"
        elif message.startswith("on#"):
            gear = to_int(message.split("#", 1)[1])
            if gear in GEAR_ACTIONS:
                action, label = GEAR_ACTIONS[gear]
                note = f"{label}（{gear} 档）"
            else:
                LOG.warning("未知档位: %s", message)
                return
        else:
            LOG.warning("未知指令: %s", message)
            return

        delay = to_int(self.cfg["options"].get("command_delay", 1))
        if delay:
            time.sleep(delay)
        with self.lock:
            try:
                # 官方库的停止动作固定传 CLEANING(0)，不是 workProcess 值
                self.cloud.control(self.device, action, work_mode=0)
                LOG.info("已执行小爱指令: %s -> %s", message, note)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("执行指令 %s 失败: %s", message, exc)
                # 会话失效时重登一次，下条指令可恢复
                try:
                    self.cloud.login()
                except Exception:  # noqa: BLE001
                    pass

    def _voice_loop(self) -> None:
        """轮询小爱云端的对话记录，识别「给猫铲屎」等口语指令。

        和 Sonos/xiaogpt 的「传话的」同理：第三方设备在米家选不上，
        但小爱云端会留下用户说的每句话，脚本读到就自己执行清理。

        两种反馈模式（voice.feedback_mode）：
          training —— 推荐。小爱训练计划已认领这句话，命中后由小爱自己
                      说「好的，正在给猫铲屎」。脚本退到幕后，静默执行，
                      不打断、不补话，避免两句撞在一起。
          script   —— 兜底。没设训练时，脚本尝试打断小爱的自主回答并
                      补一句确认。但百科式回答走独立播放通道，拦不住。
        """
        voice = self.cfg.get("voice", {})
        phrases = voice.get("phrases") or ["给猫铲屎", "铲屎", "清理猫砂", "猫砂盆清一下"]
        feedback_mode = voice.get("feedback_mode", "training")
        interval = max(1, to_int(voice.get("poll_interval", 2)))
        # 启动时把当前最新的时间戳作为基线，避免把历史指令误触发
        try:
            initial = self.tts.get_latest_asks(limit=1)
            last_time = initial[0]["time"] if initial else 0
        except Exception:  # noqa: BLE001
            last_time = int(time.time() * 1000)
        LOG.info("语音监听基线时间: %s，命中短语: %s", last_time, "/".join(phrases))
        while not self._stop.is_set():
            if self.tts is None and not self._init_tts():
                self._stop.wait(min(max(interval, 5), 30))
                continue
            try:
                for item in self.tts.get_latest_asks(limit=5):
                    if item["time"] <= last_time:
                        continue
                    last_time = max(last_time, item["time"])
                    query = item["query"]
                    if not any(p in query for p in phrases):
                        continue
                    LOG.info("识别语音指令: %s（来自第 %d 台音箱，模式=%s）",
                             query, item["speaker"], feedback_mode)

                    # ① 清理指令最优先下发，保证「说完就在铲」——
                    #    后面的打断/播报都要几秒，绝不能挡在动作前面。
                    feedback = "好的，正在给猫铲屎"
                    need_feedback = False
                    try:
                        with self.lock:
                            if self.last_summary.get("cleaning"):
                                feedback = "猫砂盆正在铲，稍等一下"
                                need_feedback = True
                                LOG.info("设备工作中，跳过重复清理")
                            elif self.last_summary.get("waste_full"):
                                # T4 满仓时硬件保护会拒绝清理，接口仍回 success。
                                # 不再下发假指令，直接告诉用户先倒垃圾。
                                feedback = "屎盆满了，先倒垃圾，再喊我铲"
                                need_feedback = True
                                LOG.info("集便仓已满，跳过清理下发并提示先倒垃圾")
                            else:
                                self.cloud.control(self.device, "clean", work_mode=0)
                                LOG.info("语音触发清理已下发")
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        if "2104" in msg or "operation" in msg.lower():
                            feedback = "猫砂盆正在铲，稍等一下"
                            need_feedback = True
                            LOG.info("设备忙(2104)，跳过重复清理")
                        else:
                            feedback = "铲屎指令没发成功，稍后再试"
                            need_feedback = True
                            LOG.warning("清理下发失败: %s", msg)
                            try:
                                self.cloud.login()
                            except Exception:  # noqa: BLE001
                                pass

                    # ② 盲打断：小爱的百科式回答延迟几秒才生成，且走独立
                    #    播放通道，is_playing 看不见、发一次 stop 又打空。
                    #    连续几秒反复 pause，无论它何时开口都会被掐掉。
                    #    training 模式下小爱已认领这句话、只说指定短句，无需打断。
                    if feedback_mode != "training":
                        try:
                            devices = self.tts.device_list()
                            idx = item["speaker"] - 1
                            if 0 <= idx < len(devices):
                                self.tts.silence(devices[idx]["deviceID"], timeout=6.0)
                                LOG.info("已连续打断小爱的抢答（6 秒）")
                        except Exception as exc:  # noqa: BLE001
                            LOG.debug("打断抢答失败: %s", exc)

                    # ③ 补播报。三种情况闭嘴，避免和小爱的回答叠在一起：
                    #    a) training 模式——确认语由小爱训练说；
                    #    b) 小爱把这句话识别成 LLM 大模型问答——它会自己
                    #       念一大段，且走独立通道掐不断，脚本再插话只会更吵；
                    #    c) 正常清理、无需提醒——不重复播报，保持安静。
                    # 只有设备忙/失败这类异常，才值得让小爱出声提示。
                    is_llm = item.get("answer_type") == "LLM"
                    if is_llm:
                        LOG.info("小爱识别为 LLM 长回答，脚本不插嘴（清理已下发）")
                    elif feedback_mode == "training" and not need_feedback:
                        LOG.info("静默模式：确认语由小爱训练说出，脚本不重复播报")
                    elif not need_feedback:
                        LOG.info("清理已执行，保持安静（不重复播报）")
                    else:
                        try:
                            self.tts.speak(feedback, index=item["speaker"])
                            LOG.info("语音反馈: %s", feedback)
                        except Exception as exc:  # noqa: BLE001
                            LOG.warning("语音反馈失败: %s", exc)
                    # 同一秒多个音箱都听到时，别重复执行
                    break
            except Exception as exc:  # noqa: BLE001
                LOG.warning("语音监听异常: %s", exc)
                # 小爱侧异常时丢弃客户端，下一轮重建；同时小佩重登一次。
                self.tts = None
                try:
                    self.cloud.login()
                except Exception:  # noqa: BLE001
                    pass
            self._stop.wait(interval)

    def _poll_loop(self) -> None:
        interval = max(5, to_int(self.cfg["options"].get("poll_interval", 20)))
        while not self._stop.is_set():
            try:
                status = self.cloud.get_status(self.device)
                summary = self.cloud.summary(status)
                with self.lock:
                    self.last_summary = summary
                self._publish_status(summary)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("轮询失败: %s", exc)
                try:
                    self.cloud.login()
                except Exception:  # noqa: BLE001
                    pass
            self._stop.wait(interval)

    def _publish_status(self, summary: dict) -> None:
        if summary["error"]:
            temp = STATUS_TEMP["error"]
        elif summary["waste_full"]:
            temp = STATUS_TEMP["waste_full"]
        elif summary["low_sand"]:
            temp = STATUS_TEMP["low_sand"]
        elif summary["cleaning"]:
            temp = STATUS_TEMP["cleaning"]
        else:
            temp = STATUS_TEMP["normal"]
        # 巴法 004 传感器：temp 用档位编码，humidity 放今日如厕次数
        msg = f'{{"temp":{temp},"humidity":{summary["today"]}}}'
        self.status.publish_state(msg)
        self.control.publish_state("on" if summary["cleaning"] else "off")
        LOG.debug("状态上报: %s", msg)
        self._maybe_announce(summary)

    def _maybe_announce(self, summary: dict) -> None:
        """状态刚进入异常时让小爱主动播报一次，恢复后重新武装。"""
        if not self._tts_enabled:
            return
        if self.tts is None and not self._init_tts():
            return
        if summary["error"]:
            state, text = "error", "猫砂盆故障，请检查"
        elif summary["waste_full"]:
            state, text = "waste_full", "猫砂盆的屎盆快满了，请及时清理"
        elif summary["low_sand"]:
            state, text = "low_sand", "猫砂盆缺砂了，请及时添加"
        else:
            # 恢复正常：重新武装，下次再异常还能播报
            if self.last_alert_state:
                LOG.info("猫砂盆状态恢复正常，播报已重新武装")
            self.last_alert_state = ""
            return
        if state == self.last_alert_state:
            return  # 同一个异常不重复播报
        # 夜间静音：不出声也不标记已播报，等静音期结束后补播一次
        if self._in_quiet_hours():
            if self._quiet_logged_state != state:
                LOG.info("夜间静音时段，暂缓播报: %s", text)
                self._quiet_logged_state = state
            return
        self._quiet_logged_state = ""
        try:
            if self.tts.speak(text):
                self.last_alert_state = state
                LOG.info("小爱已播报: %s", text)
            else:
                LOG.warning("小爱播报未成功: %s", text)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("小爱播报失败: %s", exc)

    # ---- 夜间静音时段 ----

    @staticmethod
    def _hhmm(minutes: int) -> tuple:
        return minutes // 60, minutes % 60

    @staticmethod
    def _parse_hhmm(text: str) -> int:
        parts = str(text).strip().split(":")
        if len(parts) != 2:
            raise ValueError(f"时间格式应为 HH:MM，收到: {text!r}")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"时间超出范围: {text!r}")
        return hour * 60 + minute

    def _parse_quiet_hours(self, spec) -> tuple | None:
        """解析 tts.quiet_hours：{"start":"22:00","end":"08:00"} 或 "22:00-08:00"。"""
        if not spec:
            return None
        try:
            if isinstance(spec, dict):
                start = self._parse_hhmm(spec["start"])
                end = self._parse_hhmm(spec["end"])
            else:
                start_s, end_s = str(spec).split("-")
                start, end = self._parse_hhmm(start_s), self._parse_hhmm(end_s)
        except (KeyError, ValueError) as exc:
            LOG.warning("quiet_hours 配置无效，静音时段未启用: %s", exc)
            return None
        if start == end:
            return None  # 起止相同视为未启用
        return (start, end)

    def _in_quiet_hours(self, now=None) -> bool:
        """当前时间是否处于静音时段（支持跨零点，如 22:00-08:00）。"""
        if not self.quiet_hours:
            return False
        start, end = self.quiet_hours
        now = now or datetime.now()
        cur = now.hour * 60 + now.minute
        if start < end:
            return start <= cur < end
        return cur >= start or cur < end  # 跨零点

    def _serve_web(self) -> None:
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 静音
                pass

            def do_GET(self):  # noqa: N802
                if self.path.startswith("/api/test-alert"):
                    # 本地测试：模拟状态跳变触发播报，不改真机、不改巴法上报
                    from urllib.parse import parse_qs, urlparse
                    q = parse_qs(urlparse(self.path).query)
                    state = q.get("state", ["waste_full"])[0]
                    fake = {
                        "error": 1 if state == "error" else 0,
                        "waste_full": state == "waste_full",
                        "low_sand": state == "low_sand",
                        "cleaning": False,
                        "today": 0,
                    }
                    bridge._maybe_announce(fake)
                    body = json.dumps({"tested": state, "tts": bool(bridge.tts)},
                                      ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                elif self.path == "/api/status":
                    payload = {
                        "device": bridge.device,
                        "summary": bridge.last_summary,
                        "bemfa_control": bridge.control.connected,
                        "bemfa_status": bridge.status.connected,
                        "logs": list(LOG_BUFFER)[-40:],
                    }
                    body = json.dumps(payload, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                else:
                    body = ("小佩猫砂盆桥接运行中。状态见 /api/status").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        port = to_int(self.cfg["options"].get("web_port", 8766))
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        LOG.info("状态页 http://127.0.0.1:%d", port)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="小佩猫砂盆 -> 米家/小爱 桥接")
    parser.add_argument("--setup", action="store_true", help="交互式配置")
    parser.add_argument("--check", action="store_true", help="只读检查")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()

    if args.setup:
        do_setup(args.config)
        return
    cfg = load_config(args.config)
    setup_logging(cfg["options"].get("log_level", "INFO"), cfg["options"].get("log_file", ""))
    if args.check:
        do_check(cfg)
        return

    bridge = Bridge(cfg)
    def handle_signal(signum, frame):  # noqa: ARG001
        LOG.info("收到退出信号，正在停止")
        bridge.stop()
        sys.exit(0)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    bridge.start()
    while True:
        time.sleep(1)


if __name__ == "__main__":
    main()
