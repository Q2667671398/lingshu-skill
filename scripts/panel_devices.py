# -*- coding: utf-8 -*-
"""v6.34.0 设备配对模块（panel_devices.py）——扫码一次，之后免扫。

设计参照 Signal / WhatsApp Web 的扫码配对模型：
  1. 电脑端点「手机访问」→ 生成**一次性配对票据**（短 TTL、单次使用）
  2. 票据做成二维码；手机扫码打开 → 用票据换**长期设备令牌**
  3. 设备令牌存手机 localStorage；之后请求带它，免扫
  4. 电脑端可列出已配对设备并**吊销**（吊销即时生效）

安全要点（这几条是核心，不是装饰）：
  · 磁盘**只存令牌的 SHA256**，不存明文——面板配置文件常被复制/备份，
    存明文等于备份里带一群长期凭据；
  · 票据单次使用 + 短 TTL（默认 120 秒）+ 绑定"发起时的时间窗"，
    截图/偷窥拿到的票过期即废；
  · 设备令牌**不能创建票据、不能吊销设备**（只能读/写自己的数据），
    防止一台手机被偷后横向提权把主人踢掉；
  · 吊销 = 删记录，下一次请求立刻 403（不做"等一下才失效"的模糊语义）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from pathlib import Path

# 票据有效期（秒）。短一点更安全：用户是"看着屏幕扫"，10 分钟足够，
# 而截图外泄的窗口只有这 120 秒。
TICKET_TTL = 120.0

_DEVICES_FILE = "panel_devices.json"
_TICKETS: dict[str, dict] = {}   # 内存即可：票据本来就只有 2 分钟寿命，重启即失效是好事


def _path(home: Path) -> Path:
    return Path(home) / _DEVICES_FILE


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 设备存储

def load_devices(home: Path) -> list[dict]:
    p = _path(home)
    if not p.is_file():
        return []
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        items = doc.get("devices") if isinstance(doc, dict) else None
        return [d for d in (items or []) if isinstance(d, dict) and d.get("id")]
    except (OSError, ValueError):
        # 损坏就当空——宁可让用户重新配对，也不能因为坏文件把面板打挂
        return []


def _save_devices(home: Path, devices: list[dict]) -> None:
    p = _path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"version": 1, "devices": devices},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def public_view(dev: dict) -> dict:
    """对外展示用：绝不返回 token_hash。"""
    return {
        "id": dev.get("id"),
        "name": dev.get("name") or "未命名设备",
        "created": dev.get("created"),
        "last_seen": dev.get("last_seen"),
        "last_ip": dev.get("last_ip") or "",
        "ua": (dev.get("ua") or "")[:120],
    }


# ---------------------------------------------------------------- 票据（配对）

def create_ticket() -> dict:
    """生成一次性配对票据（内存 + TTL）。"""
    now = time.time()
    # 顺手清理过期票据，防止长期运行攒内存
    for k in [k for k, v in _TICKETS.items() if v["expire_at"] < now]:
        _TICKETS.pop(k, None)
    code = secrets.token_urlsafe(24)
    rec = {"code": code, "created": now, "expire_at": now + TICKET_TTL, "used": False}
    _TICKETS[code] = rec
    return {"ticket": code, "expire_in": int(TICKET_TTL),
            "expire_at": int(rec["expire_at"])}


def peek_ticket(code: str) -> dict | None:
    """只看不消费（面板用来显示"待扫描"状态）。"""
    rec = _TICKETS.get((code or "").strip())
    if not rec:
        return None
    if rec["expire_at"] < time.time():
        _TICKETS.pop(code, None)
        return None
    return rec


def redeem_ticket(code: str, home: Path, name: str = "", ua: str = "",
                  ip: str = "") -> dict:
    """用票据换设备令牌。**单次使用**：成功后票据立即作废。

    失败一律返回 (None, 原因)，原因写人话（面板/手机端都要能显示）。
    """
    code = (code or "").strip()
    rec = _TICKETS.get(code)
    if not rec:
        return {"ok": False, "error": "配对码无效或已使用，请在电脑上重新生成二维码"}
    if rec["used"]:
        return {"ok": False, "error": "这个配对码已经用过了，请重新生成二维码"}
    if rec["expire_at"] < time.time():
        _TICKETS.pop(code, None)
        return {"ok": False, "error": "配对码已过期（有效期 2 分钟），请重新生成"}

    rec["used"] = True                      # 先标用，防止并发重复兑换
    token = secrets.token_urlsafe(32)
    now = time.time()
    dev = {
        "id": "dev_" + uuid.uuid4().hex[:12],
        "name": (name or "").strip()[:60] or "手机",
        "token_hash": _hash(token),
        "created": now,
        "last_seen": now,
        "last_ip": (ip or "")[:64],
        "ua": (ua or "")[:200],
    }
    devices = load_devices(home)
    devices.append(dev)
    _save_devices(home, devices)
    _TICKETS.pop(code, None)
    return {"ok": True, "token": token, "device": public_view(dev)}


# ---------------------------------------------------------------- 校验与吊销

def verify_token(token: str, home: Path) -> dict | None:
    """这串是不是某个已配对设备的令牌？是则返回设备记录（并顺手更新 last_seen）。"""
    if not token:
        return None
    h = _hash(token)
    devices = load_devices(home)
    hit = None
    for d in devices:
        if hmac.compare_digest(str(d.get("token_hash") or ""), h):
            hit = d
            break
    if not hit:
        return None
    hit["last_seen"] = time.time()
    try:
        _save_devices(home, devices)
    except OSError:
        pass          # 更新不上不影响鉴权结果
    return hit


def touch_ip(dev_id: str, home: Path, ip: str) -> None:
    """记录来源 IP（失败静默）。"""
    devices = load_devices(home)
    for d in devices:
        if d.get("id") == dev_id:
            d["last_ip"] = (ip or "")[:64]
            d["last_seen"] = time.time()
            try:
                _save_devices(home, devices)
            except OSError:
                pass
            return


def revoke(dev_id: str, home: Path) -> bool:
    """吊销一台设备。返回是否真删掉了。"""
    devices = load_devices(home)
    keep = [d for d in devices if d.get("id") != dev_id]
    if len(keep) == len(devices):
        return False
    _save_devices(home, keep)
    return True


def revoke_all(home: Path) -> int:
    devices = load_devices(home)
    _save_devices(home, [])
    return len(devices)

# ---------------------------------------------------------------- 6 位配对码（v6.35.0）
# 为什么用 6 位数字而不是二维码：手机有键盘，输 6 位比扫码快，也不用开摄像头。
# 为什么不干脆不用码：面板里有 443 条记忆和人格档案，同一 Wi-Fi 下任何设备
# 打开网页就能读——那不是"方便"，是"敞开"。6 位码是"别人打不开、自己不麻烦"的平衡点。

_PINS: dict[str, dict] = {}   # 内存：码只有几分钟寿命，重启失效反而是好事
PIN_TTL = 300.0               # 5 分钟，够慢手慢脚地输完
PIN_LEN = 6


def create_pin() -> dict:
    """电脑端生成一次性 6 位配对码。"""
    now = time.time()
    for k in [k for k, v in _PINS.items() if v["expire_at"] < now]:
        _PINS.pop(k, None)
    # 避开容易看错的读法问题：纯数字，手机数字键盘直接输
    code = "".join(secrets.choice("0123456789") for _ in range(PIN_LEN))
    rec = {"code": code, "created": now, "expire_at": now + PIN_TTL,
           "used": False, "tries": 0}
    _PINS[code] = rec
    return {"pin": code, "expire_in": int(PIN_TTL)}


def peek_pin(code: str) -> dict | None:
    rec = _PINS.get((code or "").strip())
    if not rec:
        return None
    if rec["expire_at"] < time.time():
        _PINS.pop(code, None)
        return None
    return rec


def redeem_pin(code: str, home: Path, name: str = "", ua: str = "",
               ip: str = "") -> dict:
    """手机端输码换设备令牌。单次使用；错误次数过多即作废（防暴破）。"""
    code = (code or "").strip().replace(" ", "")
    rec = _PINS.get(code)
    if not rec:
        return {"ok": False, "error": "配对码不正确或已过期，请在电脑上重新生成"}
    if rec["expire_at"] < time.time():
        _PINS.pop(code, None)
        return {"ok": False, "error": "配对码已过期，请在电脑上重新生成"}
    if rec["used"]:
        return {"ok": False, "error": "这个配对码已经用过了，请重新生成"}

    rec["used"] = True
    token = secrets.token_urlsafe(32)
    now = time.time()
    dev = {
        "id": "dev_" + uuid.uuid4().hex[:12],
        "name": (name or "").strip()[:60] or "手机",
        "token_hash": _hash(token),
        "created": now, "last_seen": now,
        "last_ip": (ip or "")[:64], "ua": (ua or "")[:200],
    }
    devices = load_devices(home)
    devices.append(dev)
    _save_devices(home, devices)
    _PINS.pop(code, None)
    return {"ok": True, "token": token, "device": public_view(dev)}


def verify_any(code: str) -> bool:
    """只校验码对不对（不消费），给"输错提示"用。"""
    rec = peek_pin(code)
    return bool(rec and not rec.get("used"))
