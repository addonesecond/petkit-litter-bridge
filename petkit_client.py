"""小佩（PETKIT）云客户端 —— 标准库实现，零 pip 依赖。

协议来源：Jezza34000/py-petkit-api（MIT），按中国区 api.petkit.cn/6/ 重写。
- 登录：POST user/login，password=MD5 明文密码，client=设备信息 JSON 字符串
- 会话：响应 result.session.id，后续请求头 F-Session / X-Session
- 设备：GET group/family/list + discovery/device_roster_v2
- 状态：GET {type}/deviceData?id={id}
- 控制：POST {type}/controlDevice，id / kv(JSON) / type

猫砂盆动作（LBCommand，整数）：
  start_action: 0=清理 1=倒砂 2=除臭 4=铺砂 9=维护模式
  stop_action / continue_action / end_action: 传当前 work_mode
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

LOG = logging.getLogger("petkit")

CHINA_BASE = "https://api.petkit.cn/6/"
API_VERSION = "13.2.1"
CLIENT_NFO = {
    "locale": "en-US",
    "name": "23127PN0CG",
    "osVersion": "16.1",
    "phoneBrand": "Xiaomi",
    "platform": "android",
    "source": "app.petkit-android",
    "version": API_VERSION,
}
# 库里在登录前补这两个字段，服务端会校验
CLIENT_TZ = {
    "timezoneId": "Asia/Shanghai",
    "timezone": "8.0",
}

LITTER_TYPES = ("t3", "t4", "t5", "t6", "t7", "cozy")

ACTION_CODES = {
    "clean": 0,
    "dump": 1,
    "deodor": 2,
    "level": 4,
    "maintenance": 9,
}


class PetkitError(RuntimeError):
    pass


def md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        return int(float(value))
    except (TypeError, ValueError):
        return default


class PetkitCloud:
    def __init__(self, username: str, password: str, device_hint: str = ""):
        self.username = username.strip()
        self.password = password.strip()
        self.device_hint = device_hint.strip()
        self._session_id = ""
        self._session_at = 0.0
        self._context = ssl.create_default_context()
        self._context.check_hostname = False
        self._context.verify_mode = ssl.CERT_NONE

    # ---------- HTTP ----------

    def _request(self, method: str, path: str, params: dict | None = None,
                 data: dict | None = None, auth: bool = True,
                 retry: int = 2) -> Any:
        base = path if path.startswith("http") else CHINA_BASE + path.lstrip("/")
        if params:
            base += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data else None
        headers = {
            "Accept": "*/*",
            "Accept-Language": "en-US;q=1, it-US;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "okhttp/3.14.9",
            "X-Img-Version": "1",
            "X-Locale": "en-US",
            "X-Client": "android(16.1;23127PN0CG)",
            "X-Hour": "24",
            "X-TimezoneId": "Asia/Shanghai",
            "X-Timezone": "8.0",
            "X-Api-Version": API_VERSION,
        }
        if auth and self._session_id:
            headers["F-Session"] = self._session_id
            headers["X-Session"] = self._session_id
        req = urllib.request.Request(base, data=body, headers=headers, method=method)
        last: Exception | None = None
        for attempt in range(retry + 1):
            try:
                with urllib.request.urlopen(req, timeout=25, context=self._context) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8", "replace"))
                return self._unwrap(payload)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = PetkitError(f"HTTP {exc.code}: {detail}")
                if exc.code in (401, 403):
                    self._session_id = ""
            except Exception as exc:  # noqa: BLE001
                last = exc
            if attempt < retry:
                time.sleep(1.5 * (attempt + 1))
        raise PetkitError(f"请求 {path} 失败: {last}")

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        if not isinstance(payload, dict):
            return payload
        if payload.get("error") not in (None, 0, ""):
            raise PetkitError(f"小佩接口报错: {payload.get('error')}")
        if "result" in payload:
            return payload["result"]
        return payload

    # ---------- 会话 ----------

    def login(self) -> None:
        # 服务端校验 client 字符串，必须和官方 App 一致（str(dict)，不是 JSON）
        client_nfo = dict(CLIENT_NFO)
        client_nfo.update(CLIENT_TZ)
        data = {
            "oldVersion": API_VERSION,
            "client": str(client_nfo),
            "encrypt": "1",
            "region": "cn",
            "username": self.username,
            "password": md5(self.password),
        }
        result = self._request("POST", "user/login", data=data, auth=False)
        session = (result or {}).get("session") or {}
        sid = session.get("id") or session.get("sessionId")
        if not sid:
            raise PetkitError(f"登录没拿到 session：{str(result)[:200]}")
        self._session_id = str(sid)
        self._session_at = time.time()
        LOG.info("小佩登录成功，设备端请勿同时登录该账号（单会话）")

    def ensure_session(self) -> None:
        if not self._session_id:
            self.login()

    # ---------- 设备 ----------

    def candidates(self) -> list[dict]:
        self.ensure_session()
        found: dict[int, dict] = {}
        for path in ("group/family/list", "discovery/device_roster_v2"):
            try:
                result = self._request("GET", path)
            except PetkitError as exc:
                LOG.debug("%s 获取失败: %s", path, exc)
                continue
            for item in self._walk_devices(result):
                did = to_int(item.get("deviceId") or item.get("id"))
                # 真机返回里 type 是数字分类码（15），型号在 deviceType（T4）
                dtype = str(item.get("deviceType") or item.get("type") or "").lower()
                if not did or not dtype:
                    continue
                name = item.get("name") or item.get("deviceName") or f"{dtype}-{did}"
                found.setdefault(did, {"id": did, "type": dtype, "name": str(name)})
        devices = [d for d in found.values() if d["type"] in LITTER_TYPES]
        if self.device_hint:
            hint = self.device_hint.lower()
            devices.sort(key=lambda d: hint in (d["name"] + d["type"]).lower(), reverse=True)
        LOG.info("发现猫砂盆 %d 台", len(devices))
        return devices

    @staticmethod
    def _walk_devices(node: Any) -> list[dict]:
        out: list[dict] = []
        if isinstance(node, list):
            for item in node:
                out.extend(PetkitCloud._walk_devices(item))
        elif isinstance(node, dict):
            if any(k in node for k in ("deviceType", "type")) and any(
                    k in node for k in ("id", "deviceId")) and any(
                    k in node for k in ("name", "deviceName")):
                out.append(node)
            for key in ("devices", "deviceList", "list", "deviceRoster", "groups", "familyList"):
                if key in node:
                    out.extend(PetkitCloud._walk_devices(node[key]))
        return out

    def resolve(self, device_id: int = 0, device_type: str = "") -> dict:
        devices = self.candidates()
        if not devices:
            raise PetkitError("账号下没有发现猫砂盆，请确认小佩 App 里能看到设备")
        if device_id:
            for item in devices:
                if item["id"] == int(device_id):
                    return item
            raise PetkitError(f"找不到 device_id={device_id} 的猫砂盆")
        if device_type:
            for item in devices:
                if item["type"] == device_type.lower():
                    return item
        return devices[0]

    # ---------- 状态 ----------

    def get_status(self, device: dict) -> dict:
        self.ensure_session()
        # 官方 App 用 POST + query 参数，端点是 device_detail（不是 deviceData）
        result = self._request(
            "POST", f"{device['type']}/device_detail", params={"id": device["id"]})
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _find(node: Any, keys: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            for key in keys:
                if key in node and node[key] not in (None, ""):
                    return node[key]
            for value in node.values():
                found = PetkitCloud._find(value, keys)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = PetkitCloud._find(value, keys)
                if found is not None:
                    return found
        return None

    def summary(self, status: dict) -> dict:
        """把小佩原始状态整理成稳定字段，供米家上报。"""
        work = self._find(status, ("workState", "work_state", "workProcess", "work_mode"))
        mode = 0
        if isinstance(work, dict):
            # T4 真机：空闲时没有 workState；清理中出现 workProcess=10
            mode = to_int(work.get("workProcess") or work.get("workMode") or
                          work.get("work_mode") or work.get("mode") or 0)
        else:
            mode = to_int(work)
        # T4 真机字段：state.boxFull / state.sandLack / state.petError / inTimes
        full = self._find(status, ("boxFull", "litterFull", "wasteFull", "isFull",
                                   "full", "wasteBinFull", "trashFull"))
        low_sand = self._find(status, ("sandLack", "lackSand", "lowSand", "sandLow",
                                       "lack_sand"))
        # T4 真机：state.petError=False 是布尔占位，若放在最前面会被 _find
        # 命中，吞掉后面的 errorCode=full，导致满仓故障被误判成 error=0。
        # 满仓/缺砂有 waste_full / low_sand 单独表达，不算"故障"，否则
        # "屎盆满了"会被笼统的"故障"提示盖掉。
        error_code = self._find(status, ("errorCode", "error_code", "errCode", "fault"))
        # 注意：petError 在 T4 上是「猫在盆里/传感器瞬时状态」，清理过程中
        # 常为 True，不代表设备故障。只有明确的 errorCode 才算故障。
        known_states = ("", "normal", "ok", "full", "lacksand", "lowsand")

        def _is_fault(value: Any) -> bool:
            if value in (None, "", False, 0, "0"):
                return False
            return str(value).strip().lower() not in known_states

        error = to_int(error_code, 1) or 1 if _is_fault(error_code) else 0
        online = self._find(status, ("online", "isOnline", "onlineStatus"))
        today = self._find(status, ("inTimes", "todayTimes", "todayCount",
                                    "toiletTimes", "useTimes", "usedTimes",
                                    "todayToiletCount"))
        return {
            "mode": mode,
            "cleaning": work is not None and mode != 0,
            "waste_full": bool(full) and str(full).lower() not in ("false", "0", "none"),
            "low_sand": bool(low_sand) and str(low_sand).lower() not in ("false", "0", "none"),
            "error": to_int(error, 0) if error else 0,
            "online": True if online is None else str(online).lower() in ("true", "1", "online"),
            "today": to_int(today),
        }

    # ---------- 控制 ----------

    def control(self, device: dict, action: str, value: int = 0,
                work_mode: int = 0) -> bool:
        """向猫砂盆下发动作。action 见 ACTION_CODES，或 stop/continue/end/power。"""
        self.ensure_session()
        if action in ACTION_CODES:
            payload = {f"start_action": ACTION_CODES[action]}
            kind = "start"
        elif action in ("stop", "continue", "end"):
            payload = {f"{action}_action": work_mode}
            kind = action
        elif action == "power":
            payload = {"power_action": value}
            kind = "power"
        else:
            raise PetkitError(f"不支持的动作: {action}")
        self._request(
            "POST", f"{device['type']}/controlDevice",
            data={
                "id": device["id"],
                "kv": json.dumps(payload),
                "type": kind,
            },
        )
        LOG.info("已下发动作 %s -> %s", action, payload)
        return True
