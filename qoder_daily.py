#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🧭 Qoder CN 每日签到 · GitHub Actions 单文件脚本
------------------------------------------------------------
Qoder 的「每日签到」是活动领取制（每天北京时间 10:00 刷新，发放每日 Credits）：
  1. GET  /sash/api/v1/me/campaigns                     拉取活动列表
  2. 从中识别「每日 Credits」活动（排除限定模型 / Sonus / SOTA 等其它活动）
  3. POST /sash/api/v1/me/campaigns/{campaignId}/claim   领取
  4. GET  /api/v2/quota/usage                           领取前后读取剩余额度，核对是否真的到账

设备身份：
  活动只下发给带官方设备身份（Cosy-MachineToken / MachineCode / MachineType）的请求。
  这三件套由官方客户端自带的 UMID 组件按机器生成（同一台电脑上各账号相同），脚本会：
    ① 用 QODER_DEVICE（Actions 上必填；由 qoder_login.py --export-device 生成）
    ② 或用 QODER_MACHINE_TOKEN / _CODE / _TYPE 三件套（三者需同时提供）
    ③ 或调用本机 Qoder CN 客户端自带的 runtime-info 组件现场生成（本机运行时）

🔑 环境变量
  QODER_TOKENS            【必填】多账号用换行或 & 分隔，每条：
      备注|access_token|refresh_token
      access_token|refresh_token
      access_token
    access_token 形如 dt-xxxx，refresh_token 形如 drt-xxxx（配了才能自动续期）。
  QODER_DEVICE            【Actions 必填】machine_id|hostname|machineToken|machineCode|machineType|客户端版本|系统标识
  QODER_MACHINE_TOKEN     设备身份三件套的另一种写法（三者需同时提供，优先级高于 QODER_DEVICE 里的三件套）
  QODER_MACHINE_CODE
  QODER_MACHINE_TYPE
  QODER_MACHINE_ID        【可选】设备标识；不填用 QODER_DEVICE 里的，再没有就读本机客户端的
  QODER_MACHINE_HOSTNAME  【可选】设备主机名；不填用 QODER_DEVICE 里的，再没有用本机计算机名
  QODER_CLIENT_VERSION    【可选】客户端版本号（Cosy-Version）；不填读本机客户端，读不到用 0.6.9
  QODER_FORCE_PUSH        【可选】=1 时即使全部「今日已领」也推送（手动自测用）
  QODER_WINDOW_RETRY      【可选】10:00-12:00 内活动尚未下发时等待重试，默认开
  QODER_WINDOW_RETRY_MAX  【可选】最多重试次数，默认 6（上限 30）
  QODER_WINDOW_RETRY_GAP  【可选】重试间隔秒数，默认 600

  推送通道（均可选）：FEISHU_WEBHOOK / PUSHPLUS_TOKEN / BARK_URL /
                     WECOM_WEBHOOK / DINGTALK_WEBHOOK / DINGTALK_SECRET

⌨️ 命令
  python qoder_daily.py                   正常签到
  python qoder_daily.py --refresh-only    只续期并保存
  python qoder_daily.py --only 2          只跑第 2 个账号
  python qoder_daily.py --no-notify       不推送

📄 依赖：requests
"""
import base64
import datetime
import hashlib
import hmac
import json
import math
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import uuid

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OPEN_API = "https://openapi.qoder.com.cn"
CAMPAIGNS_PATH = "/sash/api/v1/me/campaigns"
QUOTA_USAGE_PATH = "/api/v2/quota/usage"
DEVICE_REFRESH_PATH = "/api/v1/deviceToken/refresh"
JOB_REFRESH_PATH = "/api/v1/jobToken/refresh"
SASH_CLIENT_TYPE = "10"
SASH_USER_AGENT = "Qoder"
STORE_FILE = os.path.join(SCRIPT_DIR, "qoder_tokens.json")
MACHINE_ID_FILE = os.path.join(SCRIPT_DIR, "qoder_machine_id")
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
ONE_DAY_MS = 24 * 60 * 60 * 1000
DEFAULT_CLIENT_VERSION = "0.6.9"
DEVICE_PROFILE = {}

CLAIM_FAILURE_TEXT = {
    "REDEMPTION_CODE_OUT_OF_STOCK": "今日名额已发完",
    "SAME_PERSON_ALREADY_CLAIMED": "同一设备身份下已有其他账号领取",
    "CAMPAIGN_NOT_ACTIVE": "活动尚未开放或已结束",
    "ACHIEVEMENT_NOT_COMPLETED": "活动条件尚未完成",
    "RISK_BLOCKED": "设备风控未通过",
    "RISK_DEPENDENCY_UNAVAILABLE": "设备风控依赖暂不可用",
}
# 额度类 403 不代表登录失效：112 = 额度耗尽；110 = 每日计费次数上限
QUOTA_COOLDOWN_112 = "额度已耗尽（code 112）"
QUOTA_COOLDOWN_110 = "每日计费次数已达上限（code 110）"
# Qoder CN 自 2026-11-19 起不再向免费版账号发放每日积分；这些套餐类型没有每日积分活动是正常的
PLAN_TYPE_PATH = "/sash/api/v2/me/usage"
FREE_PLAN_TYPES = ("personal_standard",)

ONLY = None
REFRESH_ONLY = False
NO_NOTIFY = False


def log(msg):
    print("%s %s" % (datetime.datetime.now(CN_TZ).strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def split_accounts(raw):
    out = []
    for chunk in (raw or "").replace("&", "\n").splitlines():
        chunk = chunk.strip().strip('"\'')
        if chunk and not chunk.startswith("#"):
            out.append(chunk)
    return out


def strip_bearer(token):
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        return token[7:].strip()
    return token


def looks_like_token(value):
    value = (value or "").strip()
    return (value.lower().startswith(("dt-", "drt-", "jrt-", "bearer "))
            or value.count(".") >= 2 or len(value) > 60)


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def _env(name):
    return os.environ.get(name, "").strip()


def load_device_profile():
    """解析 QODER_DEVICE：machine_id|hostname|machineToken|machineCode|machineType|客户端版本|系统标识。"""
    global DEVICE_PROFILE
    raw = _env("QODER_DEVICE")
    if not raw:
        return
    parts = [part.strip() for part in raw.strip("\"'").split("|")]
    if len(parts) < 5 or not all(parts[:5]):
        raise RuntimeError(
            "QODER_DEVICE 格式不对。应为 machine_id|hostname|machineToken|machineCode|machineType|客户端版本|系统标识，"
            "可在装着 Qoder CN 的电脑上运行 python qoder_login.py --export-device 生成")
    DEVICE_PROFILE = {
        "machine_id": parts[0],
        "hostname": parts[1],
        "machineToken": parts[2],
        "machineCode": parts[3],
        "machineType": parts[4],
        "client_version": parts[5] if len(parts) > 5 else "",
        "machine_os": parts[6] if len(parts) > 6 else "",
    }


def amount_of(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def fmt_num(value):
    """积分展示：整数不带小数点，小数最多保留 2 位；None / 负数视为未知。"""
    if value is None or value < 0:
        return "未知"
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return ("%.2f" % value).rstrip("0").rstrip(".")


def request(method, url, headers=None, body=None, timeout=20, retries=3, form=None):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            return session.request(
                method, url,
                headers=headers or {},
                json=body if body is not None and form is None else None,
                data=form,
                timeout=timeout, verify=False,
            )
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def response_text(response):
    try:
        text = response.text
    except Exception:
        text = ""
    return str(text)[:2000] if text else ""


# ---------- token 本地存储（续期会轮换 token，必须落盘才能二次运行） ----------

def token_fp(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def load_store():
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_store(store):
    directory = os.path.dirname(os.path.abspath(STORE_FILE))
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".qoder-store-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STORE_FILE)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def store_keys(account):
    """账号在状态文件里登记过的全部指纹：原始 Secret 值 + 当前轮换值。"""
    keys = []
    for token in (account.get("seed_refresh"), account.get("seed_access"),
                  account.get("refresh"), account.get("access")):
        if token:
            key = token_fp(token)
            if key not in keys:
                keys.append(key)
    return keys


def apply_store(account):
    store = load_store()
    for key in store_keys(account):
        saved = store.get(key)
        if isinstance(saved, dict) and saved.get("access"):
            account["access"] = saved["access"]
            account["refresh"] = saved.get("refresh") or account.get("refresh", "")
            return True
    return False


def persist(account):
    store = load_store()
    value = {"access": account["access"], "refresh": account.get("refresh", ""),
             "note": account.get("note", ""), "at": int(time.time())}
    for key in store_keys(account):
        store[key] = value
    save_store(store)


def refresh_account(account):
    """用 refresh_token 换新 access token；Qoder 会同时轮换 refresh_token。"""
    refresh = account.get("refresh", "")
    if not refresh:
        raise RuntimeError("账号没有 refresh_token，无法续期")
    path = JOB_REFRESH_PATH if refresh.startswith("jrt-") else DEVICE_REFRESH_PATH
    json_headers = {"User-Agent": "qoder-local-proxy", "Accept": "application/json",
                    "Content-Type": "application/json"}
    response = request("POST", OPEN_API + path, headers=json_headers, body={"refresh_token": refresh})
    if refresh.startswith("drt-") and media_type_rejected(response):
        response = request(
            "POST", OPEN_API + path,
            headers={"User-Agent": "qoder-local-proxy", "Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"},
            form={"refresh_token": refresh},
        )
    if response.status_code in (401, 403):
        raise RuntimeError("refresh_token 已失效，请重新运行 qoder_login.py 登录并更新 QODER_TOKENS")
    if response.status_code >= 400:
        raise RuntimeError("续期失败: HTTP %s %s" % (response.status_code, response_text(response)[:160]))
    payload = json_of(response)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    token = first_text(data.get("device_token"), data.get("deviceToken"),
                       data.get("token"), data.get("access_token"))
    if not token:
        raise RuntimeError("续期响应缺少 access token（HTTP %s）" % response.status_code)
    new_refresh = first_text(data.get("refresh_token"), data.get("refreshToken")) or refresh
    old_access, old_refresh = account.get("access", ""), refresh
    account["access"], account["refresh"] = token, new_refresh
    try:
        persist(account)
    except Exception as error:
        account["access"], account["refresh"] = old_access, old_refresh
        raise RuntimeError("token 已续期但状态写入失败: %s" % error)
    log("   🔄 token 已续期并保存")
    return True


def media_type_rejected(response):
    if response.status_code == 415:
        return True
    if response.status_code != 400:
        return False
    text = response_text(response).lower().replace(" ", "")
    return "unsupportedmediatype" in text and ('"code":415' in text or '"code":"415"' in text)


# ---------- 设备身份 ----------

def machine_id(account=None):
    """设备标识：环境变量 > QODER_DEVICE > 本机客户端的机器码 > 本脚本目录下生成并保存。"""
    explicit = _env("QODER_MACHINE_ID")
    if explicit:
        return explicit
    if DEVICE_PROFILE.get("machine_id"):
        return DEVICE_PROFILE["machine_id"]
    home = os.path.expanduser("~")
    for candidate in (os.path.join(home, ".qoder-cn", ".auth", "machine_id"),
                      os.path.join(home, ".qoder", ".auth", "machine_id")):
        try:
            with open(candidate, encoding="utf-8") as handle:
                saved = handle.read().strip()
            if saved:
                return saved
        except Exception:
            pass
    try:
        with open(MACHINE_ID_FILE, encoding="utf-8") as handle:
            saved = handle.read().strip()
        if saved:
            return saved
    except Exception:
        pass
    value = uuid.uuid4().hex
    try:
        with open(MACHINE_ID_FILE, "w", encoding="utf-8") as handle:
            handle.write(value)
    except Exception:
        pass
    return value


def machine_os():
    # 优先沿用 QODER_DEVICE 里导出电脑的系统（如 x86_64_win32），与设备身份保持一致；
    # 没有这一段时按当前运行环境判断（本机运行）。算法与官方客户端相同。
    if DEVICE_PROFILE.get("machine_os"):
        return DEVICE_PROFILE["machine_os"]
    arch = platform.machine().lower()
    arch = "x86_64" if arch in ("amd64", "x86_64") else (
        "aarch64" if arch in ("arm64", "aarch64") else "unknown")
    if sys.platform.startswith("win"):
        system = "win32"
    elif sys.platform == "darwin":
        system = "darwin"
    else:
        system = "linux"
    return "%s_%s" % (arch, system)


def machine_hostname():
    raw = (_env("QODER_MACHINE_HOSTNAME") or DEVICE_PROFILE.get("hostname")
           or os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "").strip()
    if not raw:
        return ""
    return "".join(ch if 0x21 <= ord(ch) <= 0x7e else "-" for ch in raw)[:96]


def find_umid_component():
    """找本机 Qoder CN 客户端自带的 runtime-info（设备身份生成组件）。"""
    local = os.environ.get("LOCALAPPDATA")
    roots = [os.path.join(local, "Programs", "Qoder CN")] if local else []
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            roots.append(os.path.join(base, "Qoder CN"))
    exe = "runtime-info.exe" if sys.platform.startswith("win") else "runtime-info"
    for root in roots:
        path = os.path.join(root, "resources", "umid", exe)
        if os.path.isfile(path):
            return path
    return None


def run_umid_component(path, uid):
    args = [path, "0"]
    payload = None
    if sys.platform.startswith("win") or sys.platform == "darwin":
        args.append("--account-stdin")
        payload = (json.dumps({"account": uid or ""}) + "\n").encode("utf-8")
    proc = subprocess.run(args, input=payload, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=25)
    output = proc.stdout or b""
    line = output.decode("utf-8", "replace").splitlines()[0].strip() if output else ""
    data = json.loads(line) if line else {}
    values = {}
    for key in ("machineToken", "machineCode", "machineType"):
        value = data.get(key) if isinstance(data, dict) else None
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise RuntimeError("组件输出缺少 %s" % key)
        values[key] = value.strip()
    return values


RISK_CACHE = {}


def risk_identity(account, uid):
    """返回 (设备身份三件套, 错误说明)；取不到时三件套为 None。"""
    key = str(uid or "")
    cached = RISK_CACHE.get(key)
    if cached and time.time() - cached[0] < 50 * 60:
        return cached[1], None
    values = None
    env_values = [_env(name) for name in ("QODER_MACHINE_TOKEN", "QODER_MACHINE_CODE", "QODER_MACHINE_TYPE")]
    if any(env_values):
        if not all(env_values):
            return None, "设备身份环境变量不完整（QODER_MACHINE_TOKEN / _CODE / _TYPE 需同时配置）"
        values = {"machineToken": env_values[0], "machineCode": env_values[1],
                  "machineType": env_values[2]}
    elif DEVICE_PROFILE.get("machineToken"):
        values = {name: DEVICE_PROFILE[name] for name in ("machineToken", "machineCode", "machineType")}
    if values:
        RISK_CACHE[key] = (time.time(), values)
        return values, None

    # 本机运行：调用官方客户端自带的组件，按机器生成
    component = find_umid_component()
    if component is None:
        return None, ("取不到设备身份：未配置 QODER_DEVICE，本机也没有 Qoder CN 客户端的 runtime-info 组件。"
                      "请在装着 Qoder CN 的电脑上运行 python qoder_login.py --export-device，"
                      "把输出填进 Secret QODER_DEVICE")
    try:
        values = run_umid_component(component, uid)
    except Exception as error:
        return None, "设备身份生成失败：%s" % error
    RISK_CACHE[key] = (time.time(), values)
    return values, None


def sash_headers(token):
    return {
        "authorization": "Bearer %s" % token,
        "cosy-clienttype": SASH_CLIENT_TYPE,
        "accept": "application/json",
        "accept-language": "zh-CN",
        "user-agent": SASH_USER_AGENT,
    }


def minimal_sash_headers(token):
    """中国版领取与「空表复取」使用的最小鉴权头。"""
    headers = sash_headers(token)
    headers["content-type"] = "application/json"
    return headers


def client_version():
    local = os.environ.get("LOCALAPPDATA")
    manifest = os.path.join(local, "Programs", "Qoder CN", "resources", "build-manifest.json") if local else ""
    try:
        with open(manifest, encoding="utf-8") as handle:
            value = json.load(handle).get("productVersion")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except Exception:
        pass
    return (_env("QODER_CLIENT_VERSION") or DEVICE_PROFILE.get("client_version")
            or DEFAULT_CLIENT_VERSION)


def risky_sash_headers(account, uid=""):
    headers = sash_headers(account["access"])
    headers["Cosy-Version"] = client_version()
    headers["Cosy-MachineOS"] = machine_os()
    headers["Cosy-MachineId"] = machine_id()
    hostname = machine_hostname()
    if hostname:
        headers["Cosy-MachineHostname"] = hostname
    risk, note = risk_identity(account, uid)
    if risk:
        headers["Cosy-MachineToken"] = risk["machineToken"]
        headers["Cosy-MachineCode"] = risk["machineCode"]
        headers["Cosy-MachineType"] = risk["machineType"]
    return headers, note


# ---------- 上游协议 ----------

def campaign_response_is_empty(response):
    if response.status_code != 200 or auth_dead_response(response):
        return False
    payload = json_of(response)
    if not isinstance(payload, dict):
        return False
    bodies = [payload]
    if isinstance(payload.get("data"), dict):
        bodies.append(payload["data"])
    for body in bodies:
        campaigns = body.get("campaigns")
        if isinstance(campaigns, list):
            return not campaigns
        if campaigns is None and body.get("showCampaign") is False:
            return True
    return False


def campaign_uid_from_payload(payload):
    if not isinstance(payload, dict):
        return ""
    bodies = [payload]
    if isinstance(payload.get("data"), dict):
        bodies.append(payload["data"])
    for body in bodies:
        uid = first_text(body.get("uid"), body.get("userId"), body.get("user_id"))
        if uid:
            return uid
    return ""


def quota_cooldown(response):
    """额度类 403 的 (原因, 冷却秒数)；不是额度问题返回 ("", 0)。"""
    payload = json_of(response)
    text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else ""
    text = (text + " " + str(getattr(response, "text", "") or "")).replace("\\", "")
    if "pricingUrl" in text or re.search(r'"code"\s*:\s*"?112\b', text):
        return "exhausted", 30 * 60
    if "Billing daily count exceeded" in text or re.search(r'"code"\s*:\s*"?110\b', text):
        return "daily", 6 * 60 * 60
    return "", 0


def auth_dead_response(response):
    """HTTP 401/403（非额度类）或业务码 105 / 10019901001：会话失效，需要续期。"""
    if response.status_code in (401, 403):
        return quota_cooldown(response)[0] == ""
    payload = json_of(response)
    if not isinstance(payload, dict):
        return False
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    codes = (first_text(payload.get("code"), payload.get("Code")),
             first_text(data.get("code"), data.get("Code")))
    return any(code in ("105", "10019901001") for code in codes)


def fetch_campaigns(account):
    """中国版：先带完整设备头拉活动列表；成功但为空时用最小鉴权头复取一次。"""
    headers, risk_note = risky_sash_headers(account, account.get("uid", ""))
    response = request("GET", OPEN_API + CAMPAIGNS_PATH, headers=headers)
    if campaign_response_is_empty(response):
        fallback = request("GET", OPEN_API + CAMPAIGNS_PATH,
                           headers=minimal_sash_headers(account["access"]), retries=1)
        if not campaign_response_is_empty(fallback):
            response = fallback
    if auth_dead_response(response) and account.get("refresh"):
        refresh_account(account)
        headers, risk_note = risky_sash_headers(account, account.get("uid", ""))
        response = request("GET", OPEN_API + CAMPAIGNS_PATH, headers=headers)
    uid = campaign_uid_from_payload(json_of(response)) or account.get("uid", "")
    if uid:
        account["uid"] = uid
    return response, risk_note


def campaign_rows_from_payload(payload):
    if not isinstance(payload, dict):
        return []
    direct = payload.get("campaigns")
    if isinstance(direct, list):
        return direct
    data = payload.get("data")
    rows = data.get("campaigns") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def campaign_id_of(row):
    return first_text(row.get("campaignId"), row.get("id"))


def campaign_title(row):
    parts = []
    placements = row.get("placements") if isinstance(row, dict) else None
    for locale in ("zh", "en"):
        text = ""
        if isinstance(placements, list):
            for kind in ("POPUP", "USAGE"):
                for item in placements:
                    if not isinstance(item, dict) or item.get("type") != kind:
                        continue
                    content = item.get("content")
                    localized = content.get(locale) if isinstance(content, dict) else None
                    value = localized.get("title") if isinstance(localized, dict) else None
                    if isinstance(value, str) and value.strip():
                        text = value.strip()
                        break
                if text:
                    break
        parts.append(text or first_text(row.get("title") if isinstance(row, dict) else ""))
    return " ".join(parts).lower()


def campaign_time_ms(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            try:
                parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=CN_TZ)
            return int(parsed.timestamp() * 1000)
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number * 1000) if number < 100_000_000_000 else int(number)


def campaign_scope_is_limited(row):
    benefit = row.get("benefit") if isinstance(row, dict) else None
    scope = benefit.get("modelScope") if isinstance(benefit, dict) else None
    series = scope.get("modelSeries") if isinstance(scope, dict) else None
    if isinstance(series, dict) and series.get("key") == "ALL_MODELS":
        return False
    if scope is None:
        return False
    if isinstance(scope, dict) and not scope:
        return False
    return True


def campaign_is_daily(row):
    """识别「每日 Credits」活动；限定模型 / Sonus / SOTA 活动不算。"""
    if not isinstance(row, dict):
        return False
    benefit = row.get("benefit")
    campaign_id = row.get("campaignId")
    if not (row.get("actionType") == "CLAIM_BENEFIT" and isinstance(benefit, dict)
            and benefit.get("kind") == "CREDITS" and isinstance(campaign_id, str)
            and campaign_id.strip()):
        return False
    title = campaign_title(row)
    if campaign_scope_is_limited(row) or "sonus" in title or "sota" in title:
        return False
    if any(word in title for word in ("每日", "每天", "daily", "every day")):
        return True
    start = campaign_time_ms(row.get("startAt"))
    end = campaign_time_ms(row.get("endAt"))
    validity = benefit.get("validity")
    return (start is not None and end is not None and start < end <= start + ONE_DAY_MS
            and amount_of(benefit.get("amount")) == 100.0
            and isinstance(validity, dict) and amount_of(validity.get("days")) == 30.0)


def campaign_is_active(row, now=None):
    current = time.time() * 1000 if now is None else float(now)
    start = campaign_time_ms(row.get("startAt")) if isinstance(row, dict) else None
    end = campaign_time_ms(row.get("endAt")) if isinstance(row, dict) else None
    if start is not None and start > current:
        return False
    if end is not None and end <= current:
        return False
    return True


def pick_daily_campaign(rows):
    """返回 (目标活动, 是否仅有「已领取」行)。"""
    target = claimed_target = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not campaign_is_daily(row) or not campaign_is_active(row):
            continue
        status = first_text(row.get("claimStatus")).upper()
        if status == "CLAIMABLE" and target is None:
            target = row
        elif status == "CLAIMED" and claimed_target is None:
            claimed_target = row
    if target is not None:
        return target, False
    # campaignId 可能跨多日复用：旧 CLAIMED 行不能直接判定今日已领，
    # 保留该行并重发一次幂等 claim，由服务端的 replayed 字段裁决。
    return claimed_target, claimed_target is not None


def claim_campaign(account, campaign_id):
    # 中国版领取用最小鉴权头 + 空 body：完整设备头容易触发 503 风控
    url = "%s%s/%s/claim" % (OPEN_API, CAMPAIGNS_PATH, campaign_id)
    return request("POST", url, headers=minimal_sash_headers(account["access"]), body=None)


def claim_response_verdict(response):
    """把领取响应归一为 claimed / already / blocked / error。"""
    payload = json_of(response)
    body = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        body = {}
    status = first_text(body.get("status"), payload.get("status")).upper()
    failure = first_text(body.get("failureCode"), payload.get("failureCode"),
                         body.get("errorCode"), payload.get("errorCode")).upper()
    result = first_text(body.get("result"), payload.get("result")).upper()
    message = first_text(body.get("message"), body.get("msg"),
                         payload.get("message"), payload.get("msg"))
    replayed = body.get("replayed") is True or payload.get("replayed") is True
    if "ALREADY" in result or "REPLAYED" in result:
        return "already", "活动已领取"
    if response.status_code == 409:
        if "ALREADY" in failure or "REPLAYED" in failure or replayed:
            return "already", "活动已领取"
        return "error", message or ("HTTP 409 %s" % (failure or "领取冲突"))
    if status in ("CLAIMED", "GRANTED", "SUCCESS"):
        if replayed:
            return "already", "活动已领取"
        return "claimed", message or "领取成功"
    # 只有「同一设备身份当天已有账号领过」算设备限领；其余 BLOCKED（名额发完、风控等）是普通失败
    if failure == "SAME_PERSON_ALREADY_CLAIMED" or (status == "BLOCKED" and not failure):
        return "blocked", CLAIM_FAILURE_TEXT.get(failure) or message or "同一设备身份下已有账号领取"
    if failure in CLAIM_FAILURE_TEXT:
        return "error", CLAIM_FAILURE_TEXT[failure]
    if status == "BLOCKED":
        return "error", message or "领取被阻塞"
    if 200 <= response.status_code < 300:
        return "error", message or "上游未确认成功"
    return "error", message or ("HTTP %s" % response.status_code)


def quota_total_remaining(account):
    """读取账户总剩余额度（各额度池之和），用于领取前后核对真实增量。"""
    headers, _note = risky_sash_headers(account, account.get("uid", ""))
    response = request("GET", OPEN_API + QUOTA_USAGE_PATH, headers=headers, retries=1)
    if response.status_code != 200:
        return None
    payload = json_of(response)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None
    total, seen = 0.0, False
    for key in ("userQuota", "addOnQuota"):
        pool = data.get(key)
        if isinstance(pool, dict) and pool.get("remaining") is not None:
            total += amount_of(pool.get("remaining"))
            seen = True
    for pool in data.get("dedicatedResourcePackages") or []:
        if isinstance(pool, dict) and pool.get("remaining") is not None:
            total += amount_of(pool.get("remaining"))
            seen = True
    org = data.get("orgResourcePackage")
    if isinstance(org, dict) and org.get("remaining") is not None:
        total += amount_of(org.get("remaining"))
        seen = True
    return total if seen else None


def daily_before_reset():
    """今日的 Qoder 奖励实例 10:00（北京时间）才刷新。"""
    return datetime.datetime.now(CN_TZ).hour < 10


def daily_window_active():
    # 覆盖 10:00–12:00：cron-job 10:05 主跑，GitHub 10:35 / 11:10 兜底，
    # 11:10 的补跑也要能等待晚下发的活动
    return datetime.datetime.now(CN_TZ).hour in (10, 11)


def daily_window_retry_enabled():
    raw = _env("QODER_WINDOW_RETRY")
    return (not raw) or raw.lower() not in ("0", "false", "no", "off")


def _int_env(name, default):
    try:
        return int(_env(name))
    except ValueError:
        return default


def fetch_campaign_rows(account):
    response, risk_note = fetch_campaigns(account)
    if quota_cooldown(response)[0]:
        kind, _seconds = quota_cooldown(response)
        return [], risk_note, QUOTA_COOLDOWN_112 if kind == "exhausted" else QUOTA_COOLDOWN_110
    if response.status_code in (401, 403):
        return [], risk_note, "活动查询失败（HTTP %s），登录态可能已失效" % response.status_code
    if auth_dead_response(response):
        return [], risk_note, "活动查询失败（会话失效，续期后仍无效），请重新登录"
    if response.status_code == 429:
        return [], risk_note, "活动查询失败（HTTP 429 请求过于频繁），请稍后重试"
    if response.status_code != 200:
        return [], risk_note, "活动列表返回 HTTP %s" % response.status_code
    return campaign_rows_from_payload(json_of(response)), risk_note, ""


def account_plan_type(account):
    """账号套餐类型（如 personal_professional_trial / personal_standard）；读不到返回空串。"""
    headers = {"accept": "application/json", "authorization": "Bearer %s" % account["access"],
               "cosy-clienttype": "10", "user-agent": "Qoder"}
    try:
        response = request("GET", OPEN_API + PLAN_TYPE_PATH, headers=headers, retries=1)
    except Exception:
        return ""
    if response.status_code != 200:
        return ""
    payload = json_of(response)
    usage = payload.get("qoderUsage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return ""
    return first_text(usage.get("userType"), usage.get("user_type")).lower()


def do_checkin(account):
    """返回 (是否本次新领取, 是否无异常, 说明文字)。"""
    if daily_before_reset():
        return False, True, "今日奖励 10:00（北京时间）才刷新，本次不领取"
    rows, risk_note, error = fetch_campaign_rows(account)
    if error:
        return False, False, error
    target, claimed = pick_daily_campaign(rows)

    # 10:00-12:00 内活动尚未下发时，等待后重试。
    # 免费版账号本来就没有每日积分活动，等再久也不会出现，先确认套餐类型再决定要不要等，
    # 否则每轮运行都要白等十几分钟才报告「免费版无需领取」。
    if (target is None and not claimed and daily_window_retry_enabled()
            and daily_window_active() and account_plan_type(account) not in FREE_PLAN_TYPES):
        max_attempts = min(30, max(1, _int_env("QODER_WINDOW_RETRY_MAX", 6)))
        gap = max(1, _int_env("QODER_WINDOW_RETRY_GAP", 600))
        for _attempt in range(max_attempts):
            if not daily_window_active():
                break
            log("   ⏳ 活动尚未下发，%d 秒后重试" % gap)
            time.sleep(gap)
            rows, risk_note, error = fetch_campaign_rows(account)
            if error:
                return False, False, error
            target, claimed = pick_daily_campaign(rows)
            if target is not None or claimed:
                break

    if target is None:
        if claimed:
            return False, True, "今日已领取"
        if risk_note:
            return False, False, "未领取：%s" % risk_note
        # 没有每日积分活动时先看套餐：免费版账号本来就没有每日积分，属于正常情况，不算故障
        plan_type = account_plan_type(account)
        if plan_type in FREE_PLAN_TYPES:
            return False, True, "免费版账号没有每日积分活动（Qoder CN 自 2026-11-19 起仅向试用、付费个人版和会员卡发放），无需领取"
        return False, False, ("上游暂未给该账号下发每日积分活动（每天 10:00 开启；"
                              "若已在客户端领过，活动行会消失）")

    campaign_id = campaign_id_of(target)
    if not campaign_id:
        return False, False, "活动数据里没有 campaignId，无法领取"

    try:
        before = quota_total_remaining(account)
    except Exception:
        before = None
    verdict, verdict_message = claim_response_verdict(claim_campaign(account, campaign_id))
    if verdict == "already":
        return False, True, "今日已领取"
    if verdict != "claimed":
        # blocked = 服务端按设备限领（同一设备身份当天已有账号领过），每天都会这样，需要告知
        return False, False, "%s：%s" % ("未领取" if verdict == "blocked" else "领取失败", verdict_message)

    time.sleep(2)
    try:
        after = quota_total_remaining(account)
    except Exception:
        after = None
    delta = None if (before is None or after is None) else after - before
    if delta is not None and delta > 0:
        return True, True, "签到成功，剩余额度 %s → %s（+%s）" % (
            fmt_num(before), fmt_num(after), fmt_num(delta))
    if delta is not None:
        return True, True, "签到已受理，额度到账稍有延迟（%s → %s）" % (fmt_num(before), fmt_num(after))
    return True, True, "签到已受理（活动面值 %s credits），额度到账待确认" % fmt_num(
        amount_of((target.get("benefit") or {}).get("amount")))


# ---------- 推送 ----------

def post_json(url, payload, timeout=20):
    session = requests.Session()
    session.trust_env = False
    return session.post(url, json=payload, timeout=timeout, verify=False)


def notify_feishu(title, content):
    webhook = _env("FEISHU_WEBHOOK")
    if not webhook:
        return False
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": "%s\n%s" % (title, content)}}).encode("utf-8")
        session = requests.Session()
        session.trust_env = False
        answer = session.post(webhook, data=payload, timeout=15, verify=False,
                              headers={"Content-Type": "application/json"})
        return answer.status_code == 200 and json_of(answer).get("code") == 0
    except Exception:
        return False


def notify_pushplus(title, content):
    token = _env("PUSHPLUS_TOKEN")
    if not token:
        return False
    try:
        text = (content[:18000] + "\n...(已截断)") if len(content) > 18000 else content
        answer = post_json("https://www.pushplus.plus/send",
                           {"token": token, "title": title, "content": text, "template": "txt"})
        return str(json_of(answer).get("code")) == "200"
    except Exception:
        return False


def notify_bark(title, content):
    endpoint = _env("BARK_URL").rstrip("/")
    if not endpoint:
        return False
    try:
        answer = post_json(endpoint, {"title": title, "body": content, "group": "Qoder"})
        return json_of(answer).get("code") == 200
    except Exception:
        return False


def notify_wecom(title, content):
    hook = _env("WECOM_WEBHOOK")
    if not hook:
        return False
    if not hook.startswith("http"):
        hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + hook
    try:
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": ("%s\n%s" % (title, content))[:2000]}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_dingtalk(title, content):
    hook = _env("DINGTALK_WEBHOOK")
    if not hook:
        return False
    try:
        secret = _env("DINGTALK_SECRET")
        if secret:
            stamp = str(int(time.time() * 1000))
            digest = hmac.new(secret.encode(), ("%s\n%s" % (stamp, secret)).encode(),
                              hashlib.sha256).digest()
            hook += ("&" if "?" in hook else "?") + "timestamp=%s&sign=%s" % (
                stamp, requests.utils.quote(base64.b64encode(digest)))
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": "%s\n%s" % (title, content)}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_all(title, content):
    """逐个渠道推送，并把结果写进日志：推送失败时让人看得见，而不是显示成「未配置」。"""
    handlers = (("飞书", notify_feishu), ("PushPlus", notify_pushplus), ("Bark", notify_bark),
                ("企业微信", notify_wecom), ("钉钉", notify_dingtalk))
    attempted, delivered = [], []
    for name, handler in handlers:
        try:
            if handler(title, content):
                delivered.append(name)
                continue
            # 没有配置该渠道时 handler 直接返回 False；配置了但发送失败也返回 False，
            # 用渠道自己的配置变量把两者区分开
            if _push_channel_configured(name):
                attempted.append(name)
        except Exception as error:
            log("⚠️ %s推送异常：%s" % (name, error))
            attempted.append(name)
    if delivered:
        log("📣 已推送：%s" % "、".join(delivered))
    if attempted:
        log("⚠️ 推送失败：%s（签到结果见上方日志）" % "、".join(attempted))
    if not delivered and not attempted:
        log("（未配置推送渠道，本次只记录日志）")


def _push_channel_configured(name):
    variable = {"飞书": "FEISHU_WEBHOOK", "PushPlus": "PUSHPLUS_TOKEN", "Bark": "BARK_URL",
                "企业微信": "WECOM_WEBHOOK", "钉钉": "DINGTALK_WEBHOOK"}.get(name, "")
    return bool(variable and _env(variable))


# ---------- 账号解析与主流程 ----------

def parse_accounts(raw):
    accounts = []
    for index, line in enumerate(split_accounts(raw), 1):
        parts = [strip_bearer(part) for part in line.split("|")]
        note = "账号%d" % index
        access = refresh = ""
        if len(parts) >= 3:
            note, access, refresh = parts[0], parts[1], parts[2]
        elif len(parts) == 2 and parts[1].lower() in ("-", "none"):
            access = parts[0]
        elif len(parts) == 2:
            first, second = parts
            if looks_like_token(first) and looks_like_token(second):
                access, refresh = first, second
            elif looks_like_token(second):
                note, access = first, second
            else:
                access, refresh = first, second
        else:
            access = parts[0]
        if refresh.lower() in ("-", "none"):
            refresh = ""
        if access:
            accounts.append({"note": note, "access": access, "refresh": refresh,
                             "seed_access": access, "seed_refresh": refresh, "uid": ""})
    return accounts


def main():
    global ONLY, REFRESH_ONLY, NO_NOTIFY
    args = sys.argv[1:]
    if "--refresh-only" in args:
        REFRESH_ONLY = True
    if "--no-notify" in args:
        NO_NOTIFY = True
    if "--only" in args:
        try:
            ONLY = int(args[args.index("--only") + 1])
        except Exception:
            ONLY = None

    accounts = parse_accounts(os.environ.get("QODER_TOKENS", ""))
    if not accounts:
        log("❌ 未配置 QODER_TOKENS（多条用换行或 & 分隔；每条: 备注|access_token|refresh_token）")
        return 1
    try:
        load_device_profile()
    except Exception as error:
        log("❌ %s" % error)
        return 1

    log("╔════════════════════════════════════╗")
    log("║ 🧭 Qoder CN 每日签到                ║")
    log("╚════════════════════════════════════╝")
    log("👥 账号数: %d  设备: %s  客户端版本: %s" % (
        len(accounts), DEVICE_PROFILE.get("hostname") or "本机", client_version()))

    force_push = _env("QODER_FORCE_PUSH").lower() in ("1", "true", "yes")
    lines, all_ok, any_new, any_account = [], True, False, False
    for index, account in enumerate(accounts, 1):
        if ONLY and index != ONLY:
            continue
        any_account = True
        apply_store(account)
        name = "账号%d %s" % (index, account["note"])
        log("👤 [%d] %s  token=%s" % (index, account["note"], mask(account["access"])))
        if REFRESH_ONLY:
            try:
                refresh_account(account)
                lines.append("✅ %s：token 续期成功" % name)
            except Exception as error:
                lines.append("❌ %s：token 续期失败：%s" % (name, error))
                all_ok = False
            continue
        try:
            new, ok, message = do_checkin(account)
            mark = "✅" if new else ("☑️" if ok else "❌")
            log("   %s %s" % (mark, message))
            lines.append("%s %s：%s" % (mark, name, message))
            all_ok = all_ok and ok
            any_new = any_new or new
        except Exception as error:
            log("   ❌ 异常: %s" % error)
            lines.append("❌ %s：签到异常：%s" % (name, error))
            all_ok = False
        time.sleep(1.5)

    summary_title = "🧭 Qoder CN 每日签到报告"
    summary = "\n".join(lines)
    log("%s\n%s" % (summary_title, summary))
    # 防重复：本次运行没有任何新领取、也没有异常时，不推送
    # （首个触发源已推送过；本运行只是定时兜底的重复触发）
    if not NO_NOTIFY and not REFRESH_ONLY and any_account:
        if any_new or not all_ok or force_push:
            body = "%s\n🗓 %s\n——————————————\n%s" % (
                summary_title, datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %A"), summary)
            if not all_ok:
                body += "\n⚠️ 存在异常账号，请关注"
            log("---- 推送内容 ----\n%s\n------------------" % body)
            notify_all(summary_title, body)
        else:
            log("所有账号今日均已领取（或还不到领取时间），跳过推送（避免重复）")
    if not all_ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
