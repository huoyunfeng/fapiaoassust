"""云端授权发码服务（部署在公网服务器，本机客户端只持有公钥）。

启动：
    pip install fastapi uvicorn cryptography requests
    python cloud/license_server.py          # 默认 0.0.0.0:80
    uvicorn cloud.license_server:app --host 0.0.0.0 --port 80

数据文件（与脚本同目录，可用 CLOUD_DATA_DIR 覆盖）：
    orders.json    订单：{订单号: {plan, days, status, machine_code, ...}}
    devices.json   子设备绑定：{子机器码: {parent, plan, exp, order_id}}
    blacklist.json 黑名单：{机器码: {reason, at}}

安全提示：私钥不写进代码，通过环境变量 CLOUD_PRIVATE_KEY_PEM 或文件 private_key.pem
提供（可用 CLOUD_PRIVATE_KEY_FILE 指定路径）；私钥只保存在服务器本地，禁止提交仓库。
"""
import hashlib
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib import parse as urlparse
from urllib import request as urlrequest

try:                       # 云端部署已装 requests；本地只跑单元测试时退回标准库
    import requests
except ImportError:        # pragma: no cover
    requests = None
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

# ---------------------------------------------------------------- 密钥（云端绝密，不入库）
def _load_private_key() -> Ed25519PrivateKey:
    """私钥不再硬编码：优先读环境变量，其次读本地 PEM 文件。"""
    pem = os.getenv("CLOUD_PRIVATE_KEY_PEM", "").strip()
    if not pem:
        key_file = Path(os.getenv("CLOUD_PRIVATE_KEY_FILE",
                                  str(Path(__file__).parent / "private_key.pem")))
        if not key_file.exists():
            raise RuntimeError("未找到云端私钥：请设置环境变量 CLOUD_PRIVATE_KEY_PEM，"
                               f"或将私钥 PEM 保存为 {key_file}")
        pem = key_file.read_text(encoding="utf-8")
    return serialization.load_pem_private_key(pem.encode("utf-8"), None)


_KEY = _load_private_key()
_ADMIN_TOKEN = (os.getenv("CLOUD_ADMIN_TOKEN") or "").strip()
_DATA_DIR = Path(os.getenv("CLOUD_DATA_DIR", str(Path(__file__).parent)))
# 订单库并发锁：所有 orders.json 的「读-改-写」都必须在这把锁内完成，
# 否则多个客户同时支付时可能互相覆盖、甚至写坏文件。
# 注意使用不可重入的 Lock，因此禁止在持锁期间再次调用会加锁的函数。
_LOCK = threading.Lock()

# 企业版共 3 台设备 = 主设备 1 台 + 子设备 2 台（此处只填「子设备」名额）
# 注意：修改后需重新部署授权服务，仅影响新签发/续费的授权码
PLAN_DEVICES = {"basic": 0, "personal": 0, "enterprise": 2}
PLAN_DAYS = {"basic": 365, "personal": 365, "enterprise": 365}
# 永久买断码的到期哨兵（2100-01-01 UTC）：本体永久可用，维护期用 maint_exp 单独表达
LIFETIME_EXP = 4102444800

# ---------------------------------------------------------------- 支付配置（虎皮椒聚合支付）
XUNHUPAY_APPID = "201906189707"
# 商户密钥只从环境变量读取，严禁写进仓库；未配置时支付相关接口会明确报错
XUNHUPAY_APPSECRET = (os.getenv("XUNHUPAY_APPSECRET") or "").strip()
NOTIFY_URL = "https://fapiao-assist.xyz/api/payment/callback"

XUNHUPAY_CREATE_URL = "https://api.xunhupay.com/payment/do.html"     # 下单
XUNHUPAY_QUERY_URL = "https://api.xunhupay.com/payment/query.html"   # 主动查单

# 商品价格（单位：分）—— 后端写死，前端传什么都不会影响实际扣款
# kind: lifetime=买断本体（永久可用）/ maintenance=维护期续费（只延长 maint_exp）
#       / upgrade=买断升级（基础版补差价升企业版）
SKU_META = {
    "basic_lifetime": {"plan": "basic", "kind": "lifetime", "days": 365},
    "ent_lifetime": {"plan": "enterprise", "kind": "lifetime", "days": 365},
    "maintain_basic": {"plan": "basic", "kind": "maintenance", "days": 365},
    "maintain_ent": {"plan": "enterprise", "kind": "maintenance", "days": 365},
    "upgrade_basic_to_ent": {"plan": "enterprise", "kind": "upgrade", "days": 0},
}
SKU_PRICES = {
    "basic_lifetime": 19900,
    "ent_lifetime": 49900,
    "maintain_basic": 5900,
    "maintain_ent": 9900,
    "upgrade_basic_to_ent": 30000,
}
# 旧版年费订单（orders.json 里已有的历史数据）继续兼容，不再新售
LEGACY_PLAN_PRICES = {"personal": 9900, "enterprise": 49900}
PLAN_PRICES = {**SKU_PRICES, **LEGACY_PLAN_PRICES}
_LEGACY_TO_SKU = {"personal": "basic_lifetime", "enterprise": "ent_lifetime"}

# 同一机器 + 同一套餐的 pending 二维码复用时长：前端倒计时 5 分钟，此处保持一致，
# 重复点击下单直接返回旧二维码，既有真实码也避免刷单刷爆网关。
PENDING_REUSE_SECONDS = 300

# 对账兜底：pending 超过 10 分钟即视为"回调可能丢失"，每 10 分钟主动查单一次
PAYMENT_PENDING_TIMEOUT = 600
PAYMENT_RECHECK_INTERVAL = 600
# 长期未支付订单归档：7 天后仍未支付标记 expired，避免 orders.json 无限膨胀；
# 归档只改状态、不删记录，用户之后补付仍可通过回调或主动查单恢复正常
PAYMENT_ARCHIVE_AFTER = 7 * 86400
# 向网关下单失败的占位单（creating）超过 1 小时直接标记 failed
PAYMENT_CREATING_TIMEOUT = 3600
# 支付标题（展示在收银台）
PLAN_TITLES = {
    "basic_lifetime": "发票助手 基础版（永久买断）",
    "ent_lifetime": "发票助手 企业版（永久买断）",
    "maintain_basic": "发票助手 基础版维护续费（1年）",
    "maintain_ent": "发票助手 企业版维护续费（1年）",
    "upgrade_basic_to_ent": "发票助手 基础版升级企业版",
    "personal": "发票助手 个人版（1年）",
    "enterprise": "发票助手 企业版（1年）",
}


def _appsecret() -> str:
    """取商户密钥；未配置环境变量时抛出明确异常，避免用空密钥签名后静默失败。"""
    if not XUNHUPAY_APPSECRET:
        raise RuntimeError("云端未配置 XUNHUPAY_APPSECRET 环境变量，支付功能不可用")
    return XUNHUPAY_APPSECRET


def xunhupay_hash(params: dict) -> str:
    """生成虎皮椒签名：剔除空值与 hash 字段，按参数名 ASCII 升序拼成 k1=v1&k2=v2，
    末尾直接拼接 AppSecret，做 MD5 后返回小写。"""
    items = [(k, v) for k, v in params.items()
             if k != "hash" and v is not None and str(v) != ""]
    items.sort(key=lambda kv: str(kv[0]))
    raw = "&".join(f"{k}={v}" for k, v in items) + _appsecret()
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _nonce() -> str:
    return os.urandom(8).hex()


def _http_post_form(url: str, data: dict) -> dict:
    """向虎皮椒 POST 表单并解析 JSON，返回 {errcode, ...}。

    优先用 requests；未安装时退回标准库 urllib，保证云端与本地测试行为一致。
    """
    if requests is not None:
        return requests.post(url, data=data, timeout=15).json()
    body = urlparse.urlencode(data).encode("utf-8")
    req = urlrequest.Request(
        url, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlrequest.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


_PLAN_RANK = {"basic": 1, "enterprise": 2}


def _paid_orders(machine: str) -> list:
    if not machine:
        return []
    return [o for o in _load("orders.json", "orders").values()
            if o.get("status") in ("paid", "used")
            and (o.get("machine_code") or "").strip() == machine]


def _record_trial_locked(machine: str) -> dict:
    """只要客户端向云端发过一次请求，就把它标记为「免费额度已锁定」。

    攻击者要无限白嫖免费额度，必须**永远断网**（首次消耗前就断、且之后永不联网）。
    但断网时客户端硬编码只允许 3 张，想用完 50 张需要 17 次「删四源→重启→用 3 张」，
    成本高到没人会做；一旦连过网，云端永久锁住该机器码的免费额度状态。
    """
    if not machine:
        return {}
    trials = _load("trials.json", "trials")
    now = _now()
    rec = trials.get(machine) or {}
    was_locked = bool(rec.get("locked"))
    rec["locked"] = True
    rec["first_seen"] = int(rec.get("first_seen") or now)
    rec["last_seen"] = now
    trials[machine] = rec
    _save("trials.json", "trials", trials)
    return {"locked": True, "first_seen": rec["first_seen"],
            "last_seen": rec["last_seen"], "was_locked": was_locked}


def _buyout_state(machine: str) -> tuple:
    """返回本机已购 (最高买断套餐, 最晚维护到期)。历史年费订单不计入买断状态。"""
    best_plan, best_maint = None, 0
    for o in _paid_orders(machine):
        if not o.get("lifetime"):
            continue
        plan = o.get("plan") if o.get("plan") in _PLAN_RANK else "basic"
        if best_plan is None or _PLAN_RANK[plan] > _PLAN_RANK[best_plan]:
            best_plan = plan
        best_maint = max(best_maint, int(o.get("maint_exp") or 0))
    return best_plan, best_maint


def _order_revoked(machine: str) -> bool:
    """本机订单是否已全部退款：是则授权应失效（客户端同步后转只读）。

    只把「所有已成交订单都退款、且没有任何有效订单」判为失效：
    客户退掉重复下单/错误订单但仍持有有效买断时，不会误伤。
    """
    if not machine:
        return False
    orders = [o for o in _load("orders.json", "orders").values()
              if (o.get("machine_code") or "").strip() == machine
              and o.get("status") in ("paid", "used", "refunded")]
    return bool(orders) and all(o.get("status") == "refunded" for o in orders)


def _issue_license(order: dict, order_id: str) -> tuple:
    """为已支付订单签发 v2 授权码，返回 (license_key, exp)。

    叠加规则（防越权升级的关键）：
    - lifetime：只与本机「同套餐/更低套餐」的买断维护期叠加，绝不吸收更高版本；
    - maintenance：必须已持有**同套餐**买断，只延长 maint_exp，exp 永远保持永久哨兵；
    - upgrade：必须已持有基础版买断，升级为企业版且保留原维护期（不额外赠送）；
    - 历史年费订单（无 sku）：按一次性订阅签发，不与买断混算。
    金额/有效期全部来自订单自身（订单由后端按字典生成），不信任任何客户端入参。
    """
    sku = (order.get("sku") or "").strip()
    meta = SKU_META.get(sku)
    legacy = meta is None
    if legacy:
        raw_plan = order.get("plan")
        if raw_plan not in PLAN_DAYS:
            raise HTTPException(400, "订单套餐类型异常")
        plan = "basic" if raw_plan == "personal" else raw_plan
        kind = "annual"
        days = int(order.get("days") or PLAN_DAYS.get(raw_plan, 365))
    else:
        plan, kind = meta["plan"], meta["kind"]
        days = int(order.get("days") or meta["days"] or 0)

    machine = (order.get("machine_code") or "").strip()
    activated_at = int(order.get("activated_at") or 0) or _now()
    order["activated_at"] = activated_at
    best_plan, best_maint = _buyout_state(machine)

    if kind == "maintenance":
        if best_plan != plan:
            label = "基础版" if plan == "basic" else "企业版"
            raise HTTPException(403, f"本机未购买{label}，请先购买买断版再续维护费")
        maint_exp = max(best_maint, activated_at) + days * 86400
        lifetime, exp = True, LIFETIME_EXP
    elif kind == "upgrade":
        if best_plan != "basic":
            raise HTTPException(403, "仅基础版买断用户可补差价升级企业版")
        maint_exp = max(best_maint, activated_at)   # 升级保留原维护期，不额外赠送
        lifetime, exp = True, LIFETIME_EXP
    elif kind == "lifetime":
        if best_plan and _PLAN_RANK[best_plan] > _PLAN_RANK[plan]:
            raise HTTPException(403, "本机已购买更高版本，无需重复购买低版本")
        base_maint = best_maint if (best_plan and _PLAN_RANK[best_plan] <= _PLAN_RANK[plan]) else 0
        maint_exp = max(base_maint, activated_at) + days * 86400
        lifetime, exp = True, LIFETIME_EXP
    else:  # annual：历史年费订单，保持一次性订阅语义
        if best_plan:
            # 买断用户再买年费只会把授权“降级”成年费，必须走维护费续期，云端直接拦截
            raise HTTPException(403, "本机已购买买断版，请使用维护费续期，无需年费订单")
        base = activated_at
        for o in _paid_orders(machine):
            base = max(base, int(o.get("exp", 0) or 0))
        lifetime = False
        exp = base + days * 86400
        maint_exp = exp

    order.update({"plan": plan, "kind": kind, "days": days,
                  "lifetime": lifetime, "maint_exp": maint_exp})
    payload = {
        "v": 2,
        "machine_code": machine,
        "core_fp": (order.get("core_fp") or "").strip(),
        "plan": plan, "role": "master",
        "lifetime": lifetime,
        "exp": exp,
        "maint_exp": maint_exp,
        "sub_limit": PLAN_DEVICES.get(plan, 0),
        "order_id": order_id,
        "duration_days": days,
        "issued_at": _now(),
    }
    return sign_payload(payload), exp


def _b64e(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sig = _KEY.sign(raw)
    return f"{_b64e(raw)}.{_b64e(sig)}"


def verify_code(code: str) -> dict:
    data_part, sig_part = (code or "").strip().split(".", 1)
    raw = _b64d(data_part)
    _KEY.public_key().verify(_b64d(sig_part), raw)
    return json.loads(raw.decode("utf-8"))


def rebind_code(code: str, machine: str, core_fp: str = "") -> str:
    """换机后把原授权码的机器码替换为新机器码并重签，权益（买断/维护期）原样保留。

    不重签的话，客户端只能靠 24 小时软匹配放行，过期后又会判定机器码不符。
    """
    try:
        payload = json.loads(_b64d(code.split(".")[0]).decode("utf-8"))
    except Exception:
        return code
    payload["machine_code"] = machine
    if core_fp:
        payload["core_fp"] = core_fp
    payload["rebind_at"] = _now()
    return sign_payload(payload)


# ---------------------------------------------------------------- 数据文件
def _path(name: str) -> Path:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DATA_DIR / name


def _load(name: str, key: str) -> dict:
    try:
        return json.loads(_path(name).read_text(encoding="utf-8")).get(key, {})
    except Exception:
        return {}


def _save(name: str, key: str, data: dict) -> None:
    """原子写入：先写临时文件再 os.replace，避免并发/断电写坏订单库。

    调用方必须已持有 _LOCK（本模块所有 orders.json 的读改写都在锁内完成）。
    """
    path = _path(name)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({key: data}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)      # 同分区替换是原子的，读者要么看到旧文件要么看到新文件


def _now() -> int:
    return int(time.time())


def _admin_guard(token: str) -> None:
    """管理接口鉴权：未配置令牌时整个管理面关闭（失败即拒绝），
    避免公开默认令牌被用来白嫖签发解锁码、解绑他人订单或恶意拉黑设备。"""
    if not _ADMIN_TOKEN:
        raise HTTPException(503, "云端未配置 CLOUD_ADMIN_TOKEN，管理接口已禁用")
    if token != _ADMIN_TOKEN:
        raise HTTPException(401, "管理员令牌无效")


def _is_blacklisted(machine: str) -> dict:
    return _load("blacklist.json", "blacklist").get(machine) or {}


logger = logging.getLogger("fapiao.license")
_STOP = threading.Event()


@asynccontextmanager
async def _lifespan(_app):
    """启动后台对账线程：定时扫描超时未到账订单，防止回调丢失导致付款不到账。"""
    _STOP.clear()
    t = threading.Thread(target=_reconcile_loop, name="pay-reconcile", daemon=True)
    t.start()
    logger.info("支付对账线程已启动：每 %s 秒扫描一次超时未支付订单",
                PAYMENT_RECHECK_INTERVAL)
    try:
        yield
    finally:
        _STOP.set()


app = FastAPI(title="发票助手云端授权服务", version="1.3", lifespan=_lifespan)

# 换码接口简易限流：同一 IP 每分钟最多 20 次（防订单号暴力枚举）
_RATE_LIMIT = 20
_RATE_WIN = 60
_rate_hits: dict = {}
_rate_lock = threading.Lock()


def _rate_guard(ip: str) -> None:
    now = _now()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(ip, []) if now - t < _RATE_WIN]
        if len(hits) >= _RATE_LIMIT:
            _rate_hits[ip] = hits
            raise HTTPException(429, "请求过于频繁，请稍后再试")
        hits.append(now)
        _rate_hits[ip] = hits


class LicenseReq(BaseModel):
    order_id: str
    machine_code: str
    core_fp: str = ""


class BindReq(BaseModel):
    invite_code: str
    machine_code: str
    core_fp: str = ""


class StatusReq(BaseModel):
    machine_code: str
    core_fp: str = ""
    nonce: str = ""


class UnlockReq(BaseModel):
    machine_code: str
    days: int = 3


class BlacklistReq(BaseModel):
    machine_code: str
    reason: str = ""
    enabled: bool = True


class ResetOrderReq(BaseModel):
    order_id: str


LANDING_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>发票报销核对助手</title>
<style>
  :root{
    --bg:#0a1120; --panel:#111b2e; --line:rgba(255,255,255,.08);
    --text:#e9effb; --muted:#8fa2c2; --brand:#3b82f6; --cyan:#22d3ee;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    color:var(--text);min-height:100vh;padding:72px 20px 48px;
    background:
      radial-gradient(900px 520px at 50% -12%, rgba(59,130,246,.28) 0%, transparent 62%),
      radial-gradient(700px 420px at 88% 8%, rgba(34,211,238,.16) 0%, transparent 60%),
      var(--bg);
    display:flex;flex-direction:column;align-items:center;
  }
  .wrap{width:100%;max-width:1040px;display:flex;flex-direction:column;align-items:center}
  .badge{
    display:inline-flex;align-items:center;gap:8px;padding:7px 16px;border-radius:999px;
    border:1px solid var(--line);background:rgba(255,255,255,.04);
    color:var(--muted);font-size:13px;letter-spacing:.4px;
  }
  .badge i{width:7px;height:7px;border-radius:50%;background:#22c55e;box-shadow:0 0 10px #22c55e}
  h1{
    margin:26px 0 14px;font-size:clamp(30px,5vw,50px);line-height:1.2;letter-spacing:-.5px;
    text-align:center;font-weight:700;
    background:linear-gradient(120deg,#ffffff 10%,#a9c8ff 55%,#6ee7f9 95%);
    -webkit-background-clip:text;background-clip:text;color:transparent;
  }
  .subtitle{font-size:clamp(15px,2.2vw,19px);color:#c7d5ee;text-align:center}
  .subtitle-pain{
    margin-top:14px;font-size:clamp(16px,2.4vw,21px);font-weight:600;
    color:#dbe7ff;text-align:center;letter-spacing:.2px;
  }
  .desc{
    margin-top:16px;max-width:640px;text-align:center;color:var(--muted);
    font-size:14.5px;line-height:1.9;
  }
  .grid{
    margin-top:52px;width:100%;display:grid;gap:20px;
    grid-template-columns:repeat(auto-fit,minmax(240px,1fr));
  }
  .card{
    position:relative;padding:30px 26px 28px;border-radius:18px;
    border:1px solid var(--line);
    background:linear-gradient(180deg, rgba(255,255,255,.055), rgba(255,255,255,.015));
    transition:transform .25s ease, border-color .25s ease, box-shadow .25s ease;
  }
  .card:hover{transform:translateY(-5px);border-color:rgba(96,165,250,.45);
    box-shadow:0 18px 40px rgba(2,8,20,.55)}
  .ico{
    width:46px;height:46px;border-radius:13px;display:flex;align-items:center;justify-content:center;
    background:linear-gradient(135deg, rgba(59,130,246,.28), rgba(34,211,238,.18));
    border:1px solid rgba(96,165,250,.28);margin-bottom:18px;
  }
  .ico svg{width:23px;height:23px;stroke:#9ec5ff;fill:none;stroke-width:1.7;
    stroke-linecap:round;stroke-linejoin:round}
  .card h3{font-size:17.5px;margin-bottom:9px;font-weight:600;letter-spacing:.2px}
  .card p{font-size:13.8px;color:var(--muted);line-height:1.85}
  /* 备案 Footer：背景极浅灰、居中、符合工信部与公安备案展示规范 */
  .site-footer{
    margin-top:64px;width:100%;max-width:1040px;
    background:#f8f9fa;border-radius:12px;
    padding:24px 20px;text-align:center;
    font-size:13px;color:#606266;line-height:2;
  }
  .site-footer p{margin:0}
  .site-footer .contact{margin-top:2px}
  .site-footer .beian{margin-top:6px}
  .site-footer a{
    color:#606266;text-decoration:none;
    transition:color .18s ease;
  }
  .site-footer a:hover{color:#2563eb}
  .site-footer .police{
    display:inline-flex;align-items:center;gap:4px;margin-left:12px;
  }
  .site-footer .police img{width:14px;height:16px;display:block;flex:0 0 auto}
  @media (max-width:520px){
    body{padding-top:52px}
    .grid{margin-top:38px;gap:14px}
    .site-footer{margin-top:44px;padding:20px 14px}
  }
  .demo{margin-top:64px;width:100%}
  .demo-head{text-align:center;margin-bottom:20px}
  .demo-head h2{font-size:clamp(20px,3vw,28px);margin-bottom:8px;letter-spacing:.2px}
  .demo-head p{color:var(--muted);font-size:13.5px}
  .demo-hint{color:#8fa2c2;font-size:13px;margin-top:8px;line-height:1.7}
  .demo-cta{text-align:center;margin-bottom:26px}
  .btn-trial{
    display:inline-block;padding:16px 44px;border-radius:12px;
    background:linear-gradient(135deg,#2563eb,#3b82f6);color:#fff;
    font-size:17px;font-weight:700;letter-spacing:.5px;text-decoration:none;
    box-shadow:0 10px 26px rgba(37,99,235,.45);
    transition:transform .2s ease,box-shadow .2s ease;
  }
  .btn-trial:hover{transform:scale(1.05);box-shadow:0 14px 34px rgba(37,99,235,.6);color:#fff}
  .btn-trial:active{transform:scale(1.02)}
  .demo-box{position:relative;width:100%;aspect-ratio:16/9;border-radius:18px;overflow:hidden;
    border:1px solid rgba(96,165,250,.28);box-shadow:0 24px 60px rgba(2,8,20,.6);background:#0a1120}
  .demo-box iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
  @media (max-width:520px){.demo-box{aspect-ratio:4/5}}
</style>
</head>
<body>
<div class="wrap">
  <span class="badge"><i></i>本地部署 · 数据不出本机</span>
  <h1>发票报销核对助手</h1>
  <p class="subtitle">纯本地部署，保障数据绝对安全</p>
  <p class="subtitle-pain">防重复报销、揪出金额异常，让月底对账效率提升 10 倍。</p>
  <p class="desc">
    自动识别发票、智能匹配报销单，一键核对差异。全部计算在本机完成，
    不上传、不留存，让财务核对又快又安心。
  </p>

  <div class="grid">
    <div class="card">
      <div class="ico">
        <svg viewBox="0 0 24 24"><path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/>
        <path d="M9.5 12h5"/><path d="M9.5 16h5"/></svg>
      </div>
      <h3>多格式解析</h3>
      <p>支持 PDF、图片、Excel 等常见票据格式，自动提取金额、税额、发票号与开票日期等关键字段。</p>
    </div>

    <div class="card">
      <div class="ico">
        <svg viewBox="0 0 24 24"><circle cx="8" cy="8" r="3.2"/><circle cx="16.5" cy="15.5" r="3.2"/>
        <path d="M10.4 10.2l3.7 3.1"/></svg>
      </div>
      <h3>智能匹配</h3>
      <p>按金额、日期、销方等维度自动配对发票与报销单，模糊项标注待确认，异常与重复一目了然。</p>
    </div>

    <div class="card">
      <div class="ico">
        <svg viewBox="0 0 24 24"><path d="M12 3l7 3v5.5c0 4.4-2.9 7.9-7 9.5-4.1-1.6-7-5.1-7-9.5V6z"/>
        <path d="M9 12l2 2 4-4"/></svg>
      </div>
      <h3>绝对安全</h3>
      <p>全流程本地运算，数据不经过任何云端；授权离线校验，断网也能正常工作。</p>
    </div>
  </div>

  <section class="demo">
    <div class="demo-head">
      <h2>90 秒看懂怎么用</h2>
      <p>自动播放 · 无需登录 · 支持全屏</p>
      <p class="demo-hint">演示数据为虚构样例，看看系统如何帮财务揪出 3180 元的账目漏洞。</p>
    </div>
    <div class="demo-cta">
      <a class="btn-trial" href="javascript:void(0)" onclick="alert('请联系客服微信 fengyunhuo123 获取安装包')">立即免费试用（限 50 张发票）</a>
    </div>
    <div class="demo-box">
      <iframe src="/demo" title="产品功能演示" loading="lazy" allowfullscreen></iframe>
    </div>
  </section>

  <footer class="site-footer">
    <p class="copy">© 2026 发票报销核对助手 版权所有。</p>
    <p class="contact">客服微信：fengyunhuo123 | 邮箱：969262806@qq.com</p>
    <p class="beian">
      <a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener noreferrer">冀ICP备2026052474号</a><a class="police" href="https://beian.mps.gov.cn/#/query/webSearch?code=11011402058099" target="_blank" rel="noopener noreferrer"><img src="https://beian.mps.gov.cn/img/logo01.dd7ff50e.png" alt="公安备案图标" />京公网安备11011402058099号</a>
    </p>
  </footer>
</div>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def homepage():
    """官网主页：仅用于支付平台审核与品牌门面展示，不涉及任何授权/订单逻辑。"""
    return HTMLResponse(LANDING_HTML)


@app.get("/health")
def health():
    # 带上版本号：部署后可直接用公网 /health 确认新代码是否已生效
    return {"ok": True, "service": "fapiao-license",
            "version": app.version, "time": _now()}


@app.post("/api/get_license")
def get_license(req: LicenseReq, request: Request):
    """订单换授权码：一单一机，签名覆盖机器码、套餐、到期时间。"""
    _rate_guard(request.client.host if request.client else "unknown")
    order_id = (req.order_id or "").strip()
    machine = (req.machine_code or "").strip()
    if not order_id or not machine:
        raise HTTPException(400, "订单号和机器码不能为空")
    if _is_blacklisted(machine):
        raise HTTPException(403, "该设备已被列入黑名单")

    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(order_id)
        if not order:
            raise HTTPException(404, "订单号不存在或已失效")
        if order.get("status") == "refunded":
            raise HTTPException(403, "该订单已退款，无法激活")
        # 未支付/已归档（expired/failed）订单不允许换码，避免用未支付订单号白拿授权；
        # 无 status 字段的是管理员手工导入订单，保持兼容
        if order.get("status") in ("pending", "creating", "expired", "failed"):
            raise HTTPException(403, "该订单尚未支付，请完成支付后再激活")
        bound = (order.get("machine_code") or "").strip()
        if bound and bound != machine:
            # 换网卡/硬盘宽容：核心硬件（主板+CPU）未变且换机次数未用尽时自动放行，
            # 超过 2 次必须由客服后台重置，避免授权被无限复制到同型号机器
            same_core = bool(req.core_fp) and req.core_fp == (order.get("core_fp") or "")
            rebind = int(order.get("rebind_count") or 0)
            if not same_core or rebind >= 2:
                raise HTTPException(
                    409, "设备变更，请联系客服后台重置绑定次数"
                    if same_core else "该订单已绑定其他设备，请联系客服换机")
            order["rebind_count"] = rebind + 1
            order["machine_code"] = machine
            order["rebind_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if req.core_fp and not order.get("core_fp"):
            order["core_fp"] = req.core_fp
        # 幂等：已签发过的订单重复激活时直接返回原码，避免每次换码都叠加维护期
        if order.get("license_key") and int(order.get("exp") or 0) > 0:
            if bound and bound != machine:
                # 换机放行后必须用新机器码重签，否则客户端软匹配过期就会被判机器码不符
                order["license_key"] = rebind_code(
                    order["license_key"], machine,
                    req.core_fp or order.get("core_fp") or "")
            order["status"] = "used"
            orders[order_id] = order
            _save("orders.json", "orders", orders)
            return {"ok": True, "license_code": order["license_key"],
                    "plan": order.get("plan"), "exp": int(order.get("exp") or 0),
                    "lifetime": bool(order.get("lifetime")),
                    "maint_exp": int(order.get("maint_exp") or 0),
                    "message": "授权已签发，直接返回原授权码"}

        if order.get("plan") not in PLAN_DAYS and not order.get("sku"):
            raise HTTPException(400, "订单套餐类型异常")
        activated_at = int(order.get("activated_at") or 0)
        if not activated_at:
            activated_at = _now()
            order["activated_at"] = activated_at
        order.update({"status": "used", "machine_code": machine,
                      "used_at": order.get("used_at")
                      or time.strftime("%Y-%m-%d %H:%M:%S")})
        # 发码必须在锁内完成：维护费按「本机当前最晚维护期」叠加，
        # 若并发两笔续费各自读取旧状态，就会出现「付了两次只延长一次」的丢单。
        license_key, exp = _issue_license(order, order_id)
        order["license_key"], order["exp"] = license_key, exp
        orders[order_id] = order
        _save("orders.json", "orders", orders)
    return {"ok": True, "license_code": license_key,
            "plan": order.get("plan"), "exp": exp,
            "lifetime": bool(order.get("lifetime")),
            "maint_exp": int(order.get("maint_exp") or 0),
            "message": "授权签发成功"}


@app.post("/api/sub_bind")
def sub_bind(req: BindReq):
    """子设备绑定：校验主设备企业版授权 + 剩余可绑定台数，签发子授权。"""
    machine = (req.machine_code or "").strip()
    if not machine:
        raise HTTPException(400, "机器码不能为空")
    if _is_blacklisted(machine):
        raise HTTPException(403, "该设备已被列入黑名单")
    try:
        invite = verify_code(req.invite_code)
    except Exception:
        raise HTTPException(400, "企业邀请码无效或已损坏")
    if invite.get("plan") != "enterprise" or invite.get("role") == "sub":
        raise HTTPException(403, "仅企业版主设备可生成企业邀请码")
    parent = invite.get("machine_code")
    if int(invite.get("exp", 0)) < _now():
        raise HTTPException(403, "主设备授权已过期")
    if _is_blacklisted(parent):
        raise HTTPException(403, "主设备已被列入黑名单")

    with _LOCK:
        devices = _load("devices.json", "devices")
        exist = devices.get(machine) or {}
        # 仅当本机已绑定「其他主设备」且仍在有效期时才拒绝；
        # 同一主设备续期重绑、或旧绑定已过期（换机/续费后重装）必须允许覆盖，
        # 否则付费用户会在续费后永远无法重新绑定
        if (exist and int(exist.get("exp", 0) or 0) >= _now()
                and exist.get("parent") != parent):
            raise HTTPException(409, "本机已绑定其他设备授权，请先解绑")
        # 统计在效期内且归属于该主设备的子设备（本机重绑不计入，过期条目不占位）
        bound_to_parent = [m for m, d in devices.items()
                           if m != machine and d.get("parent") == parent
                           and int(d.get("exp", 0) or 0) >= _now()]
        limit = int(invite.get("sub_limit", 0) or 0)
        if len(bound_to_parent) >= limit:
            raise HTTPException(403, f"主设备可绑定子设备已达上限（{limit} 台）")
        devices[machine] = {"parent": parent, "plan": "enterprise",
                            "exp": invite.get("exp"),
                            "lifetime": bool(invite.get("lifetime")),
                            "maint_exp": int(invite.get("maint_exp") or 0),
                            "order_id": invite.get("order_id"),
                            "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _save("devices.json", "devices", devices)

    lifetime = bool(invite.get("lifetime"))
    payload = {
        "v": 2,
        "machine_code": machine, "plan": "enterprise", "role": "sub",
        "core_fp": (req.core_fp or "").strip(),
        "lifetime": lifetime,
        "exp": LIFETIME_EXP if lifetime else int(invite.get("exp")),
        "maint_exp": int(invite.get("maint_exp") or invite.get("exp") or 0),
        "sub_limit": 0,
        "order_id": invite.get("order_id", ""), "parent": parent,
        "issued_at": _now(),
    }
    return {"ok": True, "license_code": sign_payload(payload),
            "message": "子设备绑定成功"}


@app.post("/api/status")
def status(req: StatusReq):
    """客户端定期/手动同步：返回拉黑状态 + **签名**服务器时间。

    时间必须签名：明文 HTTP 下返回值可被中间人篡改，若客户端直接采信
    未签名时间，就可用伪造的未来时间跳过“本地时间回拨”检测。
    客户端回传 nonce，签名覆盖 server_time 与 nonce，可防重放。
    """
    machine = (req.machine_code or "").strip()
    hit = _is_blacklisted(machine)
    if not hit and _order_revoked(machine):
        # 订单已退款但客服还没手动拉黑：同步时直接判定授权失效，避免退款客户继续使用
        hit = {"reason": "授权订单已退款，请联系客服重新购买"}
    if not hit:
        # 子设备随主设备授权状态联动：主设备被拉黑/退款后，子设备下次同步即降级，
        # 避免「主设备已停用、子设备照样能用」的绕过口子。
        parent = (_load("devices.json", "devices").get(machine) or {}).get("parent")
        if parent:
            hit = _is_blacklisted(parent)
            if hit:
                hit = {"reason": "主设备授权已失效，请联系管理员"}
            elif _order_revoked(parent):
                hit = {"reason": "主设备授权订单已退款，请联系管理员"}
    server_time = _now()
    nonce = (req.nonce or "").strip()
    time_sig = ""
    if nonce:
        time_sig = _b64e(_KEY.sign(f"{server_time}|{nonce}".encode("utf-8")))
    # 免费额度锁：客户端第一次向云端发请求时就锁住，本地清也没用
    trial = _record_trial_locked(machine)
    return {"ok": True, "blacklisted": bool(hit),
            "reason": hit.get("reason", "") if hit else "",
            "server_time": server_time, "nonce": nonce, "time_sig": time_sig,
            "trial_locked": bool(trial.get("locked")),
            "trial_first_seen": trial.get("first_seen", 0)}


@app.post("/api/unlock_code")
def unlock_code(req: UnlockReq, x_admin_token: str = Header(default="")):
    """客服侧签发超管解锁码（短期有效，绑定机器码）。"""
    _admin_guard(x_admin_token)
    machine = (req.machine_code or "").strip()
    if not machine:
        raise HTTPException(400, "机器码不能为空")
    payload = {"type": "unlock", "machine_code": machine,
               "exp": _now() + max(1, int(req.days)) * 86400, "issued_at": _now()}
    return {"ok": True, "unlock_code": sign_payload(payload),
            "exp": payload["exp"]}


@app.post("/api/blacklist")
def set_blacklist(req: BlacklistReq, x_admin_token: str = Header(default="")):
    _admin_guard(x_admin_token)
    with _LOCK:
        data = _load("blacklist.json", "blacklist")
        if req.enabled:
            data[req.machine_code] = {"reason": req.reason,
                                      "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        else:
            data.pop(req.machine_code, None)
        _save("blacklist.json", "blacklist", data)
    return {"ok": True, "blacklisted": req.enabled}


@app.post("/api/reset_order")
def reset_order(req: ResetOrderReq, x_admin_token: str = Header(default="")):
    """客服换机：解绑订单与旧机器码，允许重新激活。"""
    _admin_guard(x_admin_token)
    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(req.order_id)
        if not order:
            raise HTTPException(404, "订单不存在")
        devices = _load("devices.json", "devices")
        parent = order.get("machine_code")
        for m in [k for k, v in devices.items() if v.get("parent") == parent]:
            devices.pop(m, None)
        _save("devices.json", "devices", devices)
        order.update({"status": "unused", "machine_code": None, "used_at": None})
        orders[req.order_id] = order
        _save("orders.json", "orders", orders)
    return {"ok": True, "message": "订单已解绑，可在新设备重新激活"}


@app.post("/api/reset_rebind")
def reset_rebind(req: ResetOrderReq, x_admin_token: str = Header(default="")):
    """客服兜底：只清零「自动换机次数」，保留当前机器码绑定不动。

    适用于客户反复换硬盘/网卡把 2 次自动重绑额度用完的情况；
    与 reset_order 的区别是不解绑设备、不动子设备。
    """
    _admin_guard(x_admin_token)
    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(req.order_id)
        if not order:
            raise HTTPException(404, "订单不存在")
        old = int(order.get("rebind_count") or 0)
        order["rebind_count"] = 0
        order["rebind_reset_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        orders[req.order_id] = order
        _save("orders.json", "orders", orders)
    return {"ok": True, "message": f"已重置换机次数（原 {old}/2）"}


# ---------------------------------------------------------------- 在线支付（虎皮椒）
class PayCreateReq(BaseModel):
    plan_type: str = ""
    machine_code: str
    sku: str = ""
    core_fp: str = ""


class PayCheckReq(BaseModel):
    trade_order_id: str


@app.post("/api/payment/create")
def payment_create(req: PayCreateReq):
    """支付下单：只认套餐代码，金额/时长/版本全部由后端字典决定。

    防越权规则（价格字典之外的硬约束）：
    - 维护费必须先持有同套餐买断，否则 59 元就能买到本体；
    - 升级必须先持有基础版买断；
    - 低版本买断不得覆盖本机更高版本。
    """
    sku = (req.sku or "").strip().lower()
    machine = (req.machine_code or "").strip()
    if not machine:
        raise HTTPException(400, "机器码不能为空")
    if _is_blacklisted(machine):
        raise HTTPException(403, "该设备已被列入黑名单")

    if sku in SKU_META:
        meta = SKU_META[sku]
        plan, kind, days = meta["plan"], meta["kind"], meta["days"]
        price = SKU_PRICES[sku]
    else:
        legacy = (req.plan_type or "").strip().lower()
        if legacy not in LEGACY_PLAN_PRICES:
            raise HTTPException(400, "套餐类型不存在")
        plan, kind = ("basic" if legacy == "personal" else legacy), "annual"
        days, price, sku = PLAN_DAYS[plan], LEGACY_PLAN_PRICES[legacy], ""

    best_plan, _best_maint = _buyout_state(machine)
    if kind == "maintenance" and best_plan != plan:
        raise HTTPException(403, "本机未购买该版本买断，无法单独购买维护费")
    if kind == "upgrade" and best_plan != "basic":
        raise HTTPException(403, "仅基础版买断用户可补差价升级企业版")
    if kind == "lifetime" and best_plan and _PLAN_RANK[best_plan] > _PLAN_RANK[plan]:
        raise HTTPException(403, "本机已购买更高版本，无需重复购买")

    total_fee = f"{price / 100:.2f}"                # 虎皮椒要求「元」字符串
    # 商户唯一订单号：FP + 时间戳 + 8 位随机数（防枚举猜测）
    trade_order_id = f"FP{_now()}{os.urandom(4).hex().upper()}"

    # 1. 先查是否有可复用的 pending 订单：有则直接返回原二维码，既防刷单也不重复扣款
    with _LOCK:
        orders = _load("orders.json", "orders")
        hit = _find_reusable_pending(orders, machine, plan, sku)
        if hit:
            old_id, old = hit
            return {"ok": True, "reused": True, "trade_order_id": old_id,
                    "url_qrcode": old.get("url_qrcode", ""),
                    "url": old.get("url", ""), "plan": plan, "sku": sku,
                    "amount": old.get("amount", price) / 100,
                    "amount_fen": int(old.get("amount", price)),
                    "expire_in": max(0, PENDING_REUSE_SECONDS - _order_age(old))}
        # 2. 先落一条 creating 占位单，防止并发请求重复向网关下单
        orders[trade_order_id] = {
            "plan": plan,
            "sku": sku,
            "kind": kind,
            "core_fp": (req.core_fp or "").strip(),
            "days": days,
            "status": "creating",
            "machine_code": machine,
            "amount": price,                        # 分，便于回调金额比对
            "trade_order_id": trade_order_id,
            "trade_no": "",
            "license_key": "",
            "url_qrcode": "",
            "url": "",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "paid_at": "",
        }
        _save("orders.json", "orders", orders)

    params = {
        "appid": XUNHUPAY_APPID,
        "version": "1.1",
        "trade_order_id": trade_order_id,
        "total_fee": total_fee,
        "title": PLAN_TITLES.get(sku, PLAN_TITLES.get(plan, f"发票助手 {plan}")),
        "time": str(_now()),
        "notify_url": NOTIFY_URL,
        "callback_url": NOTIFY_URL,
        "nonce_str": _nonce(),
        "type": "WAP",
        "wap_url": NOTIFY_URL.replace("/api/payment/callback", ""),
        "wap_name": "发票助手",
        "plugins": "fapiao",
        "attach": plan,
    }

    # 3. 请求网关（网络调用不持锁）；任何失败都要把占位单清掉，避免永久卡住
    try:
        params["hash"] = xunhupay_hash(params)
        data = _http_post_form(XUNHUPAY_CREATE_URL, params)
        if int(data.get("errcode", -1)) != 0:
            raise RuntimeError(data.get("errmsg") or str(data))
        url_qrcode = data.get("url_qrcode") or data.get("url") or ""
        if not url_qrcode:
            raise RuntimeError(f"未返回支付二维码 {data}")
    except Exception as exc:  # 网络异常 / 网关返回异常 / 密钥未配置
        with _LOCK:
            orders = _load("orders.json", "orders")
            orders.pop(trade_order_id, None)
            _save("orders.json", "orders", orders)
        raise HTTPException(502, f"下单失败：{exc}")

    # 4. 回填二维码并转为待支付（若回调已抢先到账则保留 paid，不回退状态）
    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(trade_order_id) or {}
        order["url_qrcode"] = url_qrcode
        order["url"] = data.get("url", "")
        if order.get("status") == "creating":
            order["status"] = "pending"
        orders[trade_order_id] = order
        _save("orders.json", "orders", orders)

    return {"ok": True, "reused": False, "trade_order_id": trade_order_id,
            "url_qrcode": url_qrcode, "url": data.get("url", ""),
            "plan": plan, "amount": price / 100, "amount_fen": price,
            "expire_in": PENDING_REUSE_SECONDS}


def _callback_fail(msg: str) -> PlainTextResponse:
    """回调处理失败：返回纯文本 fail，让虎皮椒稍后重试。"""
    return PlainTextResponse(f"fail: {msg}", status_code=400)


@app.post("/api/payment/callback")
async def payment_callback(request: Request):
    """支付异步回调：验签 → 校验状态与金额 → 发码 → 幂等落库，最后必须回纯文本 success。"""
    form = await request.form()
    data = {k: str(v) for k, v in form.items()}

    # 1. 验签（剔除 hash 后按同样规则重算）
    recv_hash = (data.get("hash") or "").strip().lower()
    if not recv_hash or xunhupay_hash(data) != recv_hash:
        return _callback_fail("签名校验失败")

    trade_order_id = (data.get("trade_order_id") or "").strip()
    pay_status = (data.get("status") or "").strip().upper()
    if not trade_order_id:
        return _callback_fail("缺少商户订单号")

    # 2. 只读检查（持锁时间尽量短，网络/签名等耗时操作不持锁）
    with _LOCK:
        order = _load("orders.json", "orders").get(trade_order_id)
    if not order:
        return _callback_fail("订单不存在")

    # 已处理过则直接返回 success，保证虎皮椒重复通知不会重复发码（幂等）
    if order.get("status") in ("paid", "used") and order.get("license_key"):
        return PlainTextResponse("success")

    # 3. 只处理已支付（OD）状态
    if pay_status != "OD":
        return _callback_fail(f"订单未支付（{pay_status or 'unknown'}）")

    # 4. 金额校验 + 发码 + 落库统一交给 _finalize_paid（内部自行加锁）
    try:
        _finalize_paid(trade_order_id, data)
    except HTTPException as exc:
        return _callback_fail(str(exc.detail))

    # 5. 必须返回纯文本 success，否则虎皮椒会持续重发通知
    return PlainTextResponse("success")


def _query_gateway(trade_order_id: str) -> dict:
    """向虎皮椒主动查单，返回统一结构的订单信息（失败抛 HTTPException 502）。"""
    params = {
        "appid": XUNHUPAY_APPID,
        # 注意：查单接口的商户订单号字段是 out_trade_order（下单接口才叫 trade_order_id），
        # 传错会得到 "Invalid open_order_id or out_trade_order!"
        "out_trade_order": trade_order_id,
        "time": str(_now()),
        "nonce_str": _nonce(),
    }
    params["hash"] = xunhupay_hash(params)
    try:
        raw = _http_post_form(XUNHUPAY_QUERY_URL, params)
    except Exception as exc:
        raise HTTPException(502, f"查单请求失败：{exc}")
    if int(raw.get("errcode", -1)) != 0:
        raise HTTPException(502, f"查单失败：{raw.get('errmsg') or raw}")
    # 兼容网关把结果包在 data 里的返回结构
    return raw.get("data") if isinstance(raw.get("data"), dict) else raw


def _finalize_paid(trade_order_id: str, info: dict) -> dict:
    """已确认支付的订单 → 发码 → 落库（幂等：已发过码直接返回原订单）。"""
    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(trade_order_id)
        if not order:
            raise HTTPException(404, "订单不存在")
        if order.get("status") in ("paid", "used") and order.get("license_key"):
            return order                     # 幂等：重复回调/轮询不重复发码
        try:
            paid_cents = int(round(float(info.get("total_fee") or 0) * 100))
        except (TypeError, ValueError):
            paid_cents = -1
        if paid_cents != int(order.get("amount", -1)):
            raise HTTPException(400, "支付金额与订单金额不一致")
        # expired/failed 是归档状态：用户若在归档后补付（旧二维码/延迟回调），
        # 仍必须能正常发码，否则会出现「扣了钱拿不到授权」
        if order.get("status") not in ("pending", "creating", "expired", "failed"):
            raise HTTPException(400, f"订单状态异常（{order.get('status')}）")
        license_key, exp = _issue_license(order, trade_order_id)
        order.update({
            "status": "paid", "license_key": license_key,
            "trade_no": info.get("transaction_id") or info.get("open_order_id") or "",
            "paid_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "exp": exp,
        })
        orders[trade_order_id] = order
        _save("orders.json", "orders", orders)
        return order


def _created_ts(order: dict) -> int:
    """订单创建时间戳（秒）；解析失败返回 0。"""
    try:
        return int(time.mktime(
            time.strptime(order.get("created_at", ""), "%Y-%m-%d %H:%M:%S")))
    except Exception:
        return 0


def _order_age(order: dict) -> int:
    """订单创建至今的秒数；无时间戳的脏数据视为"很老"，交给对账逻辑去查单确认。"""
    ts = _created_ts(order)
    return (_now() - ts) if ts else 10 ** 9


def _find_reusable_pending(orders: dict, machine: str, plan: str, sku: str = ""):
    """同机器 + 同商品 + 仍在有效期内的 pending 订单 → 复用其二维码（防刷单）。"""
    for oid, order in orders.items():
        if (order.get("status") == "pending"
                and (order.get("machine_code") or "").strip() == machine
                and order.get("plan") == plan
                and (order.get("sku") or "") == (sku or "")
                and order.get("url_qrcode")
                and _order_age(order) < PENDING_REUSE_SECONDS):
            return oid, order
    return None


def _reconcile_pending() -> int:
    """对账兜底：扫描超过 10 分钟仍 pending 的订单，主动查单并静默补发授权码。

    覆盖回调丢失、服务器重启等极端情况 —— 只要用户真的付了钱，最终一定能拿到授权。
    返回本次补发成功的订单数。
    """
    with _LOCK:
        orders = _load("orders.json", "orders")
    stale = [oid for oid, o in orders.items()
             if o.get("status") == "pending" and _order_age(o) >= PAYMENT_PENDING_TIMEOUT]
    issued = 0
    for oid in stale:
        try:
            info = _query_gateway(oid)
            if (info.get("status") or "").strip().upper() != "OD":
                continue
            _finalize_paid(oid, info)
            issued += 1
            logger.info("对账补发成功：%s", oid)
        except HTTPException as exc:
            logger.warning("对账查单失败 %s：%s", oid, exc.detail)
        except Exception as exc:                       # 单笔失败不影响其余订单
            logger.warning("对账异常 %s：%s", oid, exc)
    return issued


def _archive_stale_orders() -> int:
    """归档长期未支付订单：pending 满 7 天、creating 满 1 小时。

    绝不删除记录，只标记状态；若用户补付，回调或主动查单仍能正常发码。
    """
    with _LOCK:
        orders = _load("orders.json", "orders")
    stale_creating = [oid for oid, o in orders.items()
                      if o.get("status") == "creating"
                      and _order_age(o) >= PAYMENT_CREATING_TIMEOUT]
    stale_pending = [oid for oid, o in orders.items()
                     if o.get("status") == "pending"
                     and _order_age(o) >= PAYMENT_ARCHIVE_AFTER]
    if not stale_creating and not stale_pending:
        return 0
    archived = 0
    for oid in stale_pending:
        try:
            info = _query_gateway(oid)
            if (info.get("status") or "").strip().upper() == "OD":
                _finalize_paid(oid, info)
                continue
        except Exception as exc:          # 查询失败则下轮再试，不误归档
            logger.warning("归档查单失败 %s：%s", oid, exc)
            continue
        with _LOCK:
            orders = _load("orders.json", "orders")
            if orders.get(oid, {}).get("status") == "pending":
                orders[oid]["status"] = "expired"
                _save("orders.json", "orders", orders)
                archived += 1
    if stale_creating:
        with _LOCK:
            orders = _load("orders.json", "orders")
            for oid in stale_creating:
                if orders.get(oid, {}).get("status") == "creating":
                    orders[oid]["status"] = "failed"
                    archived += 1
            _save("orders.json", "orders", orders)
    return archived


def _reconcile_loop() -> None:
    while not _STOP.is_set():
        try:
            n = _reconcile_pending()
            if n:
                logger.info("本轮对账补发 %d 笔", n)
            m = _archive_stale_orders()
            if m:
                logger.info("本轮归档过期订单 %d 笔", m)
        except Exception as exc:
            logger.warning("对账线程异常：%s", exc)
        _STOP.wait(PAYMENT_RECHECK_INTERVAL)


@app.post("/api/payment/check_active")
def payment_check_active(req: PayCheckReq):
    """主动查单补偿：前端轮询用。查到已支付就立即发码，避免回调丢失导致用户付款不到账。"""
    trade_order_id = (req.trade_order_id or "").strip()
    if not trade_order_id:
        raise HTTPException(400, "商户订单号不能为空")

    with _LOCK:
        orders = _load("orders.json", "orders")
        order = orders.get(trade_order_id)
    if not order:
        raise HTTPException(404, "订单不存在")

    # 已发过码，直接返回，避免重复签名
    if order.get("status") in ("paid", "used") and order.get("license_key"):
        return {"ok": True, "status": order.get("status"),
                "license_key": order.get("license_key"), "trade_order_id": trade_order_id}

    info = _query_gateway(trade_order_id)
    if (info.get("status") or "").strip().upper() == "OD":
        order = _finalize_paid(trade_order_id, info)
        return {"ok": True, "status": order.get("status"),
                "license_key": order.get("license_key", ""),
                "trade_order_id": trade_order_id}

    # 未支付：返回当前状态供前端继续轮询
    return {"ok": True, "status": "pending", "license_key": "",
            "trade_order_id": trade_order_id}


class PayRecoverReq(BaseModel):
    order_suffix: str
    machine_code: str
    core_fp: str = ""


@app.post("/api/payment/recover")
def payment_recover(req: PayRecoverReq, request: Request):
    """自助找回：凭订单号后 6 位 + 本机机器码取回已购授权码（付款后换机/关页均可找回）。"""
    _rate_guard(request.client.host if request.client else "unknown")
    suffix = (req.order_suffix or "").strip().upper()
    machine = (req.machine_code or "").strip()
    if len(suffix) < 6:
        raise HTTPException(400, "请输入订单号后 6 位")
    if not machine:
        raise HTTPException(400, "机器码不能为空")
    if _is_blacklisted(machine):
        raise HTTPException(403, "该设备已被列入黑名单")

    with _LOCK:
        orders = _load("orders.json", "orders")
    matches = [oid for oid in orders if oid.upper().endswith(suffix)]
    if not matches:
        raise HTTPException(404, "未找到该订单，请核对订单号后 6 位")
    if len(matches) > 1:
        raise HTTPException(409, "匹配到多个订单，请输入更多位数或联系客服")

    oid = matches[0]
    order = orders[oid]
    status = (order.get("status") or "").lower()

    # 未到账订单先主动查一次（回调可能刚丢失），仍未支付则明确告知。
    # expired/failed 是归档状态，同样必须查单确认，绝不能凭订单号白送授权
    if status in ("pending", "expired", "failed"):
        try:
            info = _query_gateway(oid)
            if (info.get("status") or "").strip().upper() == "OD":
                order = _finalize_paid(oid, info)
                status = "paid"
        except HTTPException as exc:
            logger.warning("找回时查单失败 %s：%s", oid, exc.detail)
    if status not in ("paid", "used"):
        if status == "refunded":
            raise HTTPException(403, "该订单已退款，无法激活")
        raise HTTPException(403, "该订单尚未支付，请完成支付后再找回")

    with _LOCK:
        orders = _load("orders.json", "orders")
        cur = orders.get(oid) or order
        bound = (cur.get("machine_code") or "").strip()
        if bound and bound != machine:
            # 与换码接口一致的硬件宽容：核心硬件未变且换机次数未用尽时自动放行
            same_core = bool(req.core_fp) and req.core_fp == (cur.get("core_fp") or "")
            rebind = int(cur.get("rebind_count") or 0)
            if not same_core or rebind >= 2:
                raise HTTPException(409, "该订单已绑定其他设备，请联系客服换机")
            cur["rebind_count"] = rebind + 1
            cur["rebind_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            cur["machine_code"] = machine
        if req.core_fp and not cur.get("core_fp"):
            cur["core_fp"] = req.core_fp
        if cur.get("license_key") and bound and bound != machine:
            # 换机找回同样重签，保证新机器码与授权码严格匹配
            cur["license_key"] = rebind_code(
                cur["license_key"], machine, req.core_fp or cur.get("core_fp") or "")
        code = cur.get("license_key") or ""
        if not code:
            # 历史手工订单没有预存授权码，现场签发一次并回写（锁内避免并发重复签发）
            code, exp = _issue_license(cur, oid)
            cur.update({"license_key": code, "exp": exp,
                        "machine_code": cur.get("machine_code") or machine})
        orders[oid] = cur
        _save("orders.json", "orders", orders)
        order = cur
    return {"ok": True, "trade_order_id": oid, "license_key": code,
            "plan": order.get("plan"), "message": "授权已找回"}


# ---------------------------------------------------------------- 客服管理页面
_ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>客服管理后台</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f0f2f5;padding:20px}
.container{max-width:800px;margin:0 auto}
.card{background:#fff;border-radius:12px;padding:24px;margin-bottom:20px;box-shadow:0 2px 8px rgba(0,0,0,.06)}
h1{font-size:22px;margin-bottom:8px;color:#1a1a2e}
h2{font-size:16px;margin-bottom:16px;color:#333;border-left:3px solid #2563eb;padding-left:10px}
.sub{font-size:13px;color:#888;margin-bottom:20px}
.form-group{margin-bottom:14px}
label{display:block;font-size:13px;color:#555;margin-bottom:6px;font-weight:500}
input,select,textarea{width:100%;padding:10px 12px;border:1px solid #d9d9d9;border-radius:6px;font-size:14px;transition:border .2s}
input:focus,select:focus{outline:none;border-color:#2563eb;box-shadow:0 0 0 2px rgba(37,99,235,.1)}
.btn{display:inline-block;padding:10px 20px;border:none;border-radius:6px;font-size:14px;font-weight:500;cursor:pointer;transition:all .2s}
.btn-primary{background:#2563eb;color:#fff}.btn-primary:hover{background:#1d4ed8}
.btn-danger{background:#dc2626;color:#fff}.btn-danger:hover{background:#b91c1c}
.btn-success{background:#16a34a;color:#fff}.btn-success:hover{background:#15803d}
.result{margin-top:16px;padding:14px;border-radius:8px;font-size:13px;display:none;word-break:break-all}
.result.ok{display:block;background:#f0fdf4;border:1px solid #86efac;color:#166534}
.result.err{display:block;background:#fef2f2;border:1px solid #fca5a5;color:#dc2626}
.code-box{margin-top:12px;padding:14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;font-family:monospace;font-size:12px;word-break:break-all;display:none}
.code-box.show{display:block}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:12px}
th,td{padding:10px;text-align:left;border-bottom:1px solid #e5e7eb}
th{background:#f9fafb;font-weight:600;color:#374151}
tr:hover{background:#f9fafb}
.tabs{display:flex;gap:8px;margin-bottom:20px}
.tab{padding:10px 20px;border:1px solid #d9d9d9;border-radius:8px;background:#fff;cursor:pointer;font-size:14px;color:#555}
.tab.active{background:#2563eb;color:#fff;border-color:#2563eb}
.tab-content{display:none}.tab-content.active{display:block}
.login-wrap{max-width:400px;margin:100px auto}
.login-wrap .card{padding:32px}
@media(max-width:600px){.container{padding:0 10px}.tabs{flex-wrap:wrap}}
</style></head><body>
<div id="loginPage" class="login-wrap"><div class="card">
<h1>客服管理后台</h1><p class="sub">请输入管理员 Token 登录</p>
<div class="form-group"><label>管理员 Token</label><input type="password" id="tokenInput" placeholder="CLOUD_ADMIN_TOKEN"></div>
<button class="btn btn-primary" style="width:100%" onclick="doLogin()">登 录</button>
<div id="loginMsg" class="result"></div>
</div></div>

<div id="adminPage" class="container" style="display:none">
<div class="card"><h1>客服管理后台</h1><p class="sub">发票报销核对助手 · 云端授权管理</p>
<div class="tabs">
<div class="tab active" onclick="switchTab('unlock')">签发解锁码</div>
<div class="tab" onclick="switchTab('orders')">订单管理</div>
<div class="tab" onclick="switchTab('blacklist')">黑名单</div>
</div>

<div id="tab-unlock" class="tab-content active">
<h2>签发超管解锁码</h2>
<div class="form-group"><label>用户机器码</label><input id="unlockMachine" placeholder="例如：8E3F-8BBF-8148-F9BA"></div>
<div class="form-group"><label>有效期（天）</label><select id="unlockDays"><option value="1">1 天</option><option value="3">3 天</option><option value="7">7 天</option></select></div>
<button class="btn btn-primary" onclick="doUnlock()">签发解锁码</button>
<div id="unlockResult" class="result"></div>
<div id="unlockCodeBox" class="code-box"></div>
</div>

<div id="tab-orders" class="tab-content">
<h2>订单列表 <button class="btn btn-primary" style="float:right;font-size:12px;padding:6px 12px" onclick="loadOrders()">刷新</button></h2>
<div id="ordersResult" class="result"></div>
<div id="ordersTable"></div>
</div>

<div id="tab-blacklist" class="tab-content">
<h2>黑名单管理</h2>
<div class="form-group"><label>机器码</label><input id="blMachine" placeholder="机器码"></div>
<div class="form-group"><label>原因</label><input id="blReason" placeholder="拉黑原因"></div>
<button class="btn btn-danger" onclick="doBlacklist(true)">加入黑名单</button>
<button class="btn btn-success" onclick="doBlacklist(false)">解除黑名单</button>
<div id="blResult" class="result"></div>
</div>
</div></div>

<script>
let TOKEN='';
function showMsg(id,msg,ok){const el=document.getElementById(id);el.textContent=msg;el.className='result '+(ok?'ok':'err')}
function doLogin(){TOKEN=document.getElementById('tokenInput').value.trim();if(!TOKEN){showMsg('loginMsg','请输入 Token',false);return}
fetch('/api/unlock_code',{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Token':TOKEN},body:JSON.stringify({machine_code:'test',days:1})})
.then(r=>{if(r.status===401||r.status===403){showMsg('loginMsg','Token 无效',false);return}
document.getElementById('loginPage').style.display='none';document.getElementById('adminPage').style.display='block';loadOrders()})
.catch(e=>showMsg('loginMsg','连接失败：'+e.message,false))}
function switchTab(name){document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));document.querySelectorAll('.tab-content').forEach(t=>t.classList.remove('active'));event.target.classList.add('active');document.getElementById('tab-'+name).classList.add('active')}
function doUnlock(){const m=document.getElementById('unlockMachine').value.trim();const d=document.getElementById('unlockDays').value;
if(!m){showMsg('unlockResult','请输入机器码',false);return}
fetch('/api/unlock_code',{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Token':TOKEN},body:JSON.stringify({machine_code:m,days:parseInt(d)})})
.then(r=>r.json()).then(d=>{if(d.ok){showMsg('unlockResult','签发成功！有效期至 '+new Date(d.exp*1000).toLocaleString(),true);
const box=document.getElementById('unlockCodeBox');box.textContent=d.unlock_code;box.className='code-box show';
navigator.clipboard.writeText(d.unlock_code).then(()=>showMsg('unlockResult','签发成功！解锁码已复制到剪贴板。有效期至 '+new Date(d.exp*1000).toLocaleString(),true))}
else{showMsg('unlockResult',d.detail||d.message||'签发失败',false)}})
.catch(e=>showMsg('unlockResult','请求失败：'+e.message,false))}
function loadOrders(){fetch('/api/admin/orders',{headers:{'X-Admin-Token':TOKEN}})
.then(r=>r.json()).then(d=>{if(d.ok){
let html='<table><tr><th>订单号</th><th>套餐</th><th>状态</th><th>机器码</th><th>创建时间</th><th>换机次数</th><th style="width:180px">操作</th></tr>';
for(const[o,v]of Object.entries(d.orders||{})){
const rb=parseInt(v.rebind_count||0,10);
html+=`<tr><td>${o}</td><td>${v.plan||'-'}</td><td>${v.status||'-'}</td><td>${v.machine_code||'-'}</td><td>${v.created_at||'-'}</td><td>${rb}/2</td><td><button class="btn btn-danger" style="font-size:12px;padding:5px 10px" onclick="doUnbind('${o}')">解绑</button> <button class="btn" style="font-size:12px;padding:5px 10px;background:#e5e7eb" onclick="doResetRebind('${o}')">重置次数</button></td></tr>`}
html+='</table>';document.getElementById('ordersTable').innerHTML=html}
else{showMsg('ordersResult',d.detail||'加载失败',false)}})
.catch(e=>showMsg('ordersResult','请求失败：'+e.message,false))}
function adminPost(url,body,okMsg){fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Token':TOKEN},body:JSON.stringify(body)})
.then(r=>r.json().then(d=>({ok:r.ok&&d.ok,msg:d.detail||d.message||''})))
.then(x=>{showMsg('ordersResult',x.ok?okMsg:('操作失败：'+x.msg),x.ok);loadOrders()})
.catch(e=>showMsg('ordersResult','请求失败：'+e.message,false))}
function doUnbind(oid){
if(!confirm('确认解绑订单 '+oid+' ？将清空机器码，并解除该主设备名下所有子设备绑定；子设备需用新邀请码重新绑定。'))return;
adminPost('/api/reset_order',{order_id:oid},'已解绑 '+oid+'，可在新设备重新激活');}
function doResetRebind(oid){
if(!confirm('确认重置订单 '+oid+' 的换机次数？当前机器码保持不变。'))return;
adminPost('/api/reset_rebind',{order_id:oid},'已重置 '+oid+' 的换机次数');}
function doBlacklist(enable){const m=document.getElementById('blMachine').value.trim();const r=document.getElementById('blReason').value.trim();
if(!m){showMsg('blResult','请输入机器码',false);return}
fetch('/api/blacklist',{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Token':TOKEN},body:JSON.stringify({machine_code:m,reason:r,enabled:enable})})
.then(r=>r.json()).then(d=>{if(d.ok){showMsg('blResult',enable?'已拉黑 '+m:'已解除 '+m,true)}else{showMsg('blResult',d.detail||'操作失败',false)}})
.catch(e=>showMsg('blResult','请求失败：'+e.message,false))}
</script></body></html>"""


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    """客服管理后台页面（需 Token 登录）。"""
    return HTMLResponse(_ADMIN_HTML)


@app.get("/api/admin/orders")
def admin_list_orders(x_admin_token: str = Header(default="")):
    """客服查看所有订单。"""
    _admin_guard(x_admin_token)
    with _LOCK:
        orders = _load("orders.json", "orders")
    return {"ok": True, "orders": orders}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("CLOUD_PORT", "8000")))
