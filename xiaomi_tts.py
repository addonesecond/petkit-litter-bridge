#!/usr/bin/env python3
"""小爱音箱 TTS 播报（零依赖，标准库实现）。

复用 Sonos 项目留下的 ~/.mi.token，走小米 MiNA 云接口 api2.mina.mi.com，
绕开「米家自动化里选不上其他平台设备」的限制——脚本直接让小爱说话。

用法：
    python3 xiaomi_tts.py --list                    # 列出账号下的小爱音箱
    python3 xiaomi_tts.py --asks                    # 列出最近的用户语音指令
    python3 xiaomi_tts.py "猫砂盆的屎盆快满了，请及时清理"  # 向所有音箱播报
    python3 xiaomi_tts.py "猫砂盆的屎盆快满了，请及时清理" --index 1  # 只向第 1 台播报

作为库：
    from xiaomi_tts import XiaomiTTS
    tts = XiaomiTTS()
    tts.speak("猫砂盆的屎盆快满了，请及时清理")
    tts.get_latest_asks()   # 读小爱听见的话，[{time, query}, ...]
"""
import argparse
import base64
import hashlib
import json
import random
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOKEN_PATH = Path.home() / ".mi.token"
MINA_BASE = "https://api2.mina.mi.com"
CONVERSATION_API = (
    "https://userprofile.mina.mi.com/device_profile/v2/conversation"
    "?source=dialogu&hardware={hardware}&timestamp={timestamp}&limit={limit}"
)
ACCOUNT_BASE = "https://account.xiaomi.com/pass/"
UA_MINA = (
    "MiHome/6.0.103 (com.xiaomi.mihome; build:6.0.103.1; iOS 14.4.0) "
    "Alamofire/6.0.103 MICO/iOSApp/appStore/6.0.103"
)
UA_LOGIN = (
    "APP/com.xiaomi.mihome APPV/11.3.203 iosPassportSDK/4.2.50 "
    "iOS/26.3.1 MK/aVBob25lMTcsMg== DEVT/aVBob25l DEVS/aU9T "
    "BRA/QXBwbGU= L/zh_CN"
)
SID = "micoapi"


def random_str(length=30):
    chars = string.ascii_letters + string.digits
    return "".join(random.choice(chars) for _ in range(length))


class XiaomiTTS:
    def __init__(self, token_path=TOKEN_PATH, speaker_index=-1):
        self.token_path = Path(str(token_path).replace("~", str(Path.home()), 1))
        self.speaker_index = speaker_index
        self.data = json.loads(self.token_path.read_text())
        self.user_id = str(self.data["userId"])
        self.service_token = self.data[SID][1]
        self._devices = None

    def refresh_token(self):
        """用长期 passToken 免密换新 serviceToken（serviceToken 有时效，会过期）。"""
        cookies = {
            "sdkVersion": "3.9",
            "deviceId": self.data["deviceId"],
            "userId": str(self.data["userId"]),
            "passToken": self.data["passToken"],
        }
        headers = {
            "User-Agent": UA_LOGIN,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        }
        url = ACCOUNT_BASE + f"serviceLogin?sid={SID}&_json=true"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", "replace")
        if raw.startswith("&&&START&&&"):
            raw = raw[len("&&&START&&&"):]
        resp = json.loads(raw)
        if resp.get("code") != 0:
            raise RuntimeError(f"小米免密换票失败: {resp.get('description', resp.get('code'))}")
        nsec = f"nonce={resp['nonce']}&{resp['ssecurity']}"
        sign = base64.b64encode(hashlib.sha1(nsec.encode()).digest()).decode()
        loc = resp["location"] + "&clientSign=" + urllib.parse.quote(sign)
        req = urllib.request.Request(loc, headers={"User-Agent": UA_LOGIN})
        with urllib.request.urlopen(req, timeout=20) as r:
            new = r.headers.get("serviceToken") or r.headers.get("Set-Cookie", "")
        new = str(new)
        if "serviceToken=" in new:
            new = new.split(";")[0].split("serviceToken=", 1)[1]
        if len(new) < 100:
            raise RuntimeError("换到的 serviceToken 长度异常")
        self.data[SID] = [resp["ssecurity"], new]
        self.service_token = new
        self.token_path.write_text(json.dumps(self.data, indent=2))
        self.token_path.chmod(0o600)

    def request(self, uri, payload=None, _retry=True):
        req_id = "app_ios_" + random_str(30)
        if payload is None:
            url = MINA_BASE + uri + "&requestId=" + req_id
            body = None
        else:
            url = MINA_BASE + uri
            payload = dict(payload)
            payload["requestId"] = req_id
            body = json.dumps(payload).encode()
        headers = {"User-Agent": UA_MINA}
        cookies = f"userId={self.user_id}; serviceToken={self.service_token}"
        headers["Cookie"] = cookies
        if body is not None:
            # MiNA 接口用 form-urlencoded 提交字段
            body = urllib.parse.urlencode(payload).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=headers,
                                     method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            # token 过期（401）自动刷新一次再重试
            if e.code == 401 and _retry:
                self.refresh_token()
                self._devices = None
                return self.request(uri, payload, _retry=False)
            raise RuntimeError(f"MiNA {e.code}: {detail}") from e

    def device_list(self):
        if self._devices is None:
            result = self.request("/admin/v2/device_list?master=0")
            if result.get("code") != 0:
                raise RuntimeError(f"设备列表失败: {result}")
            self._devices = result.get("data") or []
        return self._devices

    def ubus(self, device_id, method, path, message):
        result = self.request("/remote/ubus", {
            "deviceId": device_id,
            "message": json.dumps(message),
            "method": method,
            "path": path,
        })
        return result.get("code") == 0, result

    def is_playing(self, device_id):
        """判断音箱是否正在播音（小爱的抢答 TTS 也算）。"""
        ok, resp = self.ubus(device_id, "player_get_play_status", "mediaplayer",
                             {"media": "app_ios"})
        if not ok:
            return False
        try:
            data = resp.get("data") or {}
            info = data.get("info") or "{}"
            status = json.loads(info).get("status", -1) if isinstance(info, str) else -1
            return status == 1
        except (ValueError, TypeError, AttributeError):
            return False

    def stop(self, device_id):
        """停止当前播放。"""
        ok, _ = self.ubus(device_id, "player_play_operation", "mediaplayer",
                          {"action": "stop", "media": "app_ios"})
        return ok

    def pause(self, device_id):
        """暂停当前播放（实测能掐掉小爱 mibrain 通道的 TTS）。"""
        ok, _ = self.ubus(device_id, "player_play_operation", "mediaplayer",
                          {"action": "pause", "media": "app_ios"})
        return ok

    def silence(self, device_id, timeout=3.0):
        """连续 pause 一段时间，掐掉小爱随时可能开始的抢答。

        云端对话记录比音箱开口早好几秒，且百科式回答走独立播放通道，
        is_playing 根本看不见。唯一稳妥的办法是「盲打」——在识别后的
        几秒内每隔 0.3 秒发一次 pause，无论它什么时候开口都会被掐掉。
        pause 对空闲音箱无副作用（实测返回 code 0 且不产生声音）。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pause(device_id)
            time.sleep(0.3)

    def get_latest_asks(self, limit=5, speaker_index=-1):
        """读小爱听见的语音指令。

        返回按时间倒序的 [{time, query, answers}, ...]，time 是毫秒时间戳。
        speaker_index=-1 读所有支持对话记录的音箱（合并去重）。
        这就是 Sonos/xiaogpt 那套「传话的」原理：小爱云端留着你说的每句话。
        """
        devices = self.device_list()
        out = []
        for i, dev in enumerate(devices, 1):
            if speaker_index not in (-1, i):
                continue
            hardware = dev.get("hardware", "")
            did = dev["deviceID"]
            url = CONVERSATION_API.format(
                hardware=hardware,
                timestamp=int(time.time() * 1000),
                limit=limit,
            )
            cookie = (f"deviceId={did}; serviceToken={self.service_token}; "
                      f"userId={self.user_id}")
            req = urllib.request.Request(url, headers={
                "User-Agent": UA_MINA, "Cookie": cookie})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    result = json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    self.refresh_token()
                    self._devices = None
                    return self.get_latest_asks(limit, speaker_index)
                continue
            except Exception:  # noqa: BLE001
                continue
            if result.get("code") != 0 or not result.get("data"):
                continue
            try:
                records = json.loads(result["data"]).get("records", [])
            except (ValueError, TypeError):
                continue
            for rec in records:
                answers = rec.get("answers") or []
                text = ""
                answer_type = ""
                if answers and isinstance(answers[0], dict):
                    first = answers[0]
                    answer_type = first.get("type", "")
                    text = (first.get("tts") or {}).get("text", "")
                    # 大模型问答（type=LLM）没有 tts 字段，文案在 llm.text
                    if not text and answer_type == "LLM":
                        text = (first.get("llm") or {}).get("text", "")
                out.append({
                    "time": int(rec.get("time", 0)),
                    "query": rec.get("query", ""),
                    "answer": text,
                    "answer_type": answer_type,
                    "speaker": i,
                })
        out.sort(key=lambda x: x["time"], reverse=True)
        return out

    def speak(self, text, index=-1):
        """向指定音箱（1-based）播报，index=-1 表示所有支持云端 TTS 的音箱。"""
        devices = self.device_list()
        if not devices:
            raise RuntimeError("账号下没有小爱音箱")
        ok_any = False
        for i, dev in enumerate(devices, 1):
            caps = dev.get("capabilities") or {}
            if index == -1 and not caps.get("yunduantts"):
                continue
            if index not in (-1, i):
                continue
            did = dev["deviceID"]
            ok, resp = self.ubus(did, "text_to_speech", "mibrain", {"text": text})
            print(f"  [{i}] {dev.get('name', did)} -> {'成功' if ok else resp}")
            ok_any = ok_any or ok
            if index != -1:
                break
        return ok_any


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="?", help="要播报的文字")
    ap.add_argument("--list", action="store_true", help="列出小爱音箱")
    ap.add_argument("--asks", action="store_true", help="列出最近的用户语音指令")
    ap.add_argument("--index", type=int, default=-1, help="只向第 N 台播报（从 1 开始）")
    args = ap.parse_args()
    tts = XiaomiTTS()
    if args.list or (not args.text and not args.asks):
        for i, d in enumerate(tts.device_list(), 1):
            caps = d.get("capabilities") or {}
            print(f"[{i}] {d.get('name')} hardware={d.get('hardware')} "
                  f"deviceID={d.get('deviceID')} TTS={'支持' if caps.get('yunduantts') else '不支持'}")
        return
    if args.asks:
        for item in tts.get_latest_asks():
            print(f"[{item['speaker']}] {item['time']} 你说: {item['query']}  "
                  f"/ 小爱答: {item['answer']}")
        return
    print(f"播报: {args.text}")
    if not tts.speak(args.text, args.index):
        sys.exit(1)


if __name__ == "__main__":
    main()
