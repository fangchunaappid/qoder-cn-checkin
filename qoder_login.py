#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🧭 Qoder CN 登录工具（设备授权）
------------------------------------------------------------
在浏览器里打开 Qoder 官方登录页，登录并确认授权一次，
脚本自动拿到 access token + refresh token。之后靠 refresh token 自动续期。

说明：Qoder 没有可供脚本调用的短信登录接口，验证码 / 扫码等登录动作都在官方网页里完成；
      本工具负责发起授权、轮询结果，并把凭据整理成签到脚本要的格式。

用法:
  python qoder_login.py                      # 登录，输出 QODER_TOKENS 和 QODER_DEVICE
  python qoder_login.py --note 主号          # 指定备注名（写进账号行）
  python qoder_login.py --no-verify          # 跳过登录后校验
  python qoder_login.py --device-id ID       # 指定设备标识
  python qoder_login.py --save-secret        # 登录成功后直接写进本仓库的 Secret QODER_TOKENS
  python qoder_login.py --save-secret 用户名/仓库名
  python qoder_login.py --export-device      # 不登录，只输出 QODER_DEVICE
  python qoder_login.py --save-device        # 不登录，把本机设备身份直接写进本仓库的 Secret QODER_DEVICE

输出（作为 GitHub Secret 的值）:
  QODER_TOKENS   备注|access_token|refresh_token        （多账号每行一条）
  QODER_DEVICE   machine_id|hostname|machineToken|machineCode|machineType|客户端版本|系统标识
                 —— 由本机 Qoder CN 客户端自带的组件生成，Actions 上运行签到必须有；
                    装着 Qoder CN 的电脑上跑一次即可，各账号通用。
                    最后一段（如 x86_64_win32）是导出电脑的系统，签到时请求头会沿用，
                    让 Actions 上的请求与这台电脑上的客户端保持一致。

可选环境变量:
  QODER_PROXY   形如 http://127.0.0.1:7890；直连被重置时使用。
  QODER_WEB     登录页站点，默认 https://qoder.com.cn。

仅依赖 requests。
"""
import base64
import hashlib
import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.parse
import uuid
import webbrowser

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

WEB = os.environ.get("QODER_WEB", "").strip() or "https://qoder.com.cn"
OPEN_API = "https://openapi.qoder.com.cn"
DEVICE_LOGIN_PATH = "/device/selectAccounts"
DEVICE_POLL_PATH = "/api/v1/deviceToken/poll"
CAMPAIGNS_PATH = "/sash/api/v1/me/campaigns"
MACHINE_ID_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qoder_machine_id")
POLL_TIMEOUT = 300
POLL_INTERVAL = 2
MAX_NETWORK_FAILURES = 3
DEVICE_KEYS = ("machineToken", "machineCode", "machineType")


class NetworkRequestFailure(RuntimeError):
    """一次登录请求的全部传输重试都失败。"""


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_machine_id():
    """优先复用本机 Qoder CN 客户端的机器码，让脚本与桌面端被识别为同一台设备。"""
    home = os.path.expanduser("~")
    for candidate in (os.path.join(home, ".qoder-cn", ".auth", "machine_id"),
                      os.path.join(home, ".qoder", ".auth", "machine_id"),
                      os.path.join(home, ".qoder-proxy", "machine_id")):
        try:
            with open(candidate, encoding="utf-8") as handle:
                value = handle.read().strip()
            if value and len(value) <= 256:
                return value
        except Exception:
            continue
    try:
        with open(MACHINE_ID_FILE, encoding="utf-8") as handle:
            value = handle.read().strip()
        if value:
            return value
    except Exception:
        pass
    value = uuid.uuid4().hex
    try:
        with open(MACHINE_ID_FILE, "w", encoding="utf-8") as handle:
            handle.write(value)
    except Exception:
        pass
    return value


def request(method, url, headers=None, timeout=20, retries=3):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            options = {"headers": headers or {}, "timeout": timeout, "verify": False}
            proxy = os.getenv("QODER_PROXY", "").strip()
            if proxy:
                options["proxies"] = {"http": proxy, "https": proxy}
            return session.request(method, url, **options)
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    detail = str(last)
    lowered = detail.lower()
    if "10054" in detail or "connection reset" in lowered or "connection aborted" in lowered:
        detail += "；直连可能被网络或代理重置，请设置 QODER_PROXY 后重试"
    raise NetworkRequestFailure("请求失败: %s" % detail)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def start_device_login(machine_id):
    verifier = b64url(os.urandom(32))
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    nonce = uuid.uuid4().hex
    auth_url = "%s%s?%s" % (WEB, DEVICE_LOGIN_PATH, urllib.parse.urlencode({
        "challenge": challenge,
        "challenge_method": "S256",
        "machine_id": machine_id,
        "nonce": nonce,
    }))
    poll_url = "%s%s?%s" % (OPEN_API, DEVICE_POLL_PATH, urllib.parse.urlencode({
        "nonce": nonce,
        "verifier": verifier,
        "challenge_method": "S256",
    }))
    return auth_url, poll_url


def poll_once(poll_url):
    headers = {"Cosy-Version": "1.0.1", "Cosy-ClientType": "5", "User-Agent": "qoder-local-proxy"}
    response = request("GET", poll_url, headers=headers)
    if response.status_code in (202, 404):
        return None
    payload = json_of(response)
    if response.status_code >= 400:
        message = first_text(payload.get("message"), payload.get("errorMessage"), payload.get("msg"))
        raise RuntimeError("授权轮询失败（HTTP %s）%s" % (response.status_code, message))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    token = first_text(data.get("token"), data.get("access_token"), data.get("device_token"))
    if not token:
        code = payload.get("code")
        if code not in (None, 0, "0"):
            raise RuntimeError("授权失败（code=%s）：%s" % (
                code, first_text(payload.get("msg"), payload.get("message"))))
        return None
    return {
        "access_token": token,
        "refresh_token": first_text(data.get("refresh_token"), data.get("refreshToken")),
        "user_id": first_text(data.get("user_id"), data.get("userId")),
    }


def verify(access_token):
    log("🔎 校验 token ...")
    headers = {
        "authorization": "Bearer %s" % access_token,
        "cosy-clienttype": "10",
        "accept": "application/json",
        "accept-language": "zh-CN",
        "user-agent": "Qoder",
    }
    try:
        response = request("GET", OPEN_API + CAMPAIGNS_PATH + "?forceRefresh=true", headers=headers)
        payload = json_of(response)
        if response.status_code == 200 and payload.get("campaigns") is not None:
            log("✅ token 可用（已读到活动列表）")
            return True
        if response.status_code in (401, 403):
            log("⚠️ token 未被接受，请确认登录的是 Qoder 中国版账号")
        else:
            log("⚠️ 校验返回 HTTP %s" % response.status_code)
    except Exception as error:
        log("⚠️ 校验异常：%s" % error)
    return False


# ---------- 设备身份导出（Actions 上运行签到要用） ----------

def find_umid_component():
    """找本机 Qoder CN 客户端自带的 runtime-info（设备身份生成组件）。"""
    roots = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(os.path.join(local, "Programs", "Qoder CN"))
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


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return {}


def device_values():
    """设备身份三件套：优先调用官方组件现场生成，调不到时退回客户端缓存的值。"""
    component = find_umid_component()
    if component:
        args = [component, "0"]
        payload = None
        if sys.platform.startswith("win") or sys.platform == "darwin":
            args.append("--account-stdin")
            payload = b'{"account":""}\n'
        try:
            proc = subprocess.run(args, input=payload, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=25)
            output = proc.stdout or b""
            line = output.decode("utf-8", "replace").splitlines()[0].strip() if output else ""
            data = json.loads(line) if line else {}
        except Exception as error:
            log("⚠️ 设备身份组件调用失败：%s" % error)
            data = {}
        if isinstance(data, dict) and all(isinstance(data.get(key), str) and data[key].strip()
                                          for key in DEVICE_KEYS):
            return {key: data[key].strip() for key in DEVICE_KEYS}
    cache = read_json(os.path.join(os.path.expanduser("~"), ".qoder-cn", "umid-cache.json"))
    info = cache.get("info") if isinstance(cache, dict) else None
    if isinstance(info, dict) and all(isinstance(info.get(key), str) and info[key].strip()
                                      for key in DEVICE_KEYS):
        return {key: info[key].strip() for key in DEVICE_KEYS}
    return None


def local_client_version():
    local = os.environ.get("LOCALAPPDATA")
    manifest = read_json(os.path.join(local, "Programs", "Qoder CN", "resources",
                                      "build-manifest.json")) if local else {}
    version = manifest.get("productVersion")
    return version.strip() if isinstance(version, str) and version.strip() else ""


def local_machine_os():
    """与官方客户端相同的算法：<架构>_<系统>，例如 x86_64_win32。"""
    arch = platform.machine().lower()
    arch = "aarch64" if arch in ("arm64", "aarch64") else ("x86_64" if arch in ("x64", "amd64", "x86_64") else arch)
    return "%s_%s" % (arch, sys.platform)


def export_device():
    """生成 QODER_DEVICE 这一行；本机取不到设备身份时返回 None。"""
    values = device_values()
    if not values:
        print("ℹ️ 本机没有装 Qoder CN 客户端，生成不了 QODER_DEVICE。"
              "GitHub Actions 上运行签到需要它：请换一台装着 Qoder CN 的电脑执行 "
              "python qoder_login.py --export-device", file=sys.stderr)
        return None
    hostname = (os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME")
                or socket.gethostname() or "").strip()
    return "|".join([load_machine_id(), hostname, values["machineToken"],
                     values["machineCode"], values["machineType"],
                     local_client_version() or "0.6.9", local_machine_os()])


def print_device(device_line):
    print("-" * 50)
    print("✅ 将下面这行填进 GitHub Secret「QODER_DEVICE」（Actions 必填；各账号通用，不用改）")
    print("-" * 50)
    print(device_line)
    print("-" * 50)


def save_device(target=""):
    """把本机设备身份直接写进仓库 Secret QODER_DEVICE（各账号通用，整体替换）。返回是否已写入。"""
    device_line = export_device()
    if not device_line:
        return False
    import save_secret
    return save_secret.save_or_print("QODER_DEVICE", device_line, target, append=False)


def option_value(args, name):
    """取命令行选项 --name 的值；没给值时返回空串。"""
    if name in args:
        try:
            value = args[args.index(name) + 1].strip()
            if value and not value.startswith("--"):
                return value
        except Exception:
            pass
    return ""


def main():
    args = sys.argv[1:]
    if "--export-device" in args:
        device_line = export_device()
        if not device_line:
            return 1
        if "--save-secret" in args:
            # 不在屏幕上显示设备身份，直接写进仓库 Secret QODER_DEVICE（各账号通用，整体替换）
            import save_secret
            return 0 if save_secret.save_or_print(
                "QODER_DEVICE", device_line, option_value(args, "--save-secret"), append=False) else 1
        print_device(device_line)
        return 0
    if "--save-device" in args:
        return 0 if save_device(option_value(args, "--save-device")) else 1
    do_verify = "--no-verify" not in args
    note = ""
    if "--note" in args:
        try:
            note = args[args.index("--note") + 1]
        except Exception:
            note = ""
    device_id = ""
    if "--device-id" in args:
        try:
            device_id = args[args.index("--device-id") + 1].strip()
        except Exception:
            device_id = ""

    print("╔══════════════════════════════════════════╗")
    print("║ 🧭 Qoder CN 登录（设备授权）              ║")
    print("╚══════════════════════════════════════════╝")

    machine_id = device_id or load_machine_id()
    auth_url, poll_url = start_device_login(machine_id)
    print("👉 请在浏览器打开下面的地址，登录 Qoder 中国版账号并确认授权：")
    print(auth_url)
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass
    print("⏳ 等待授权（最长 %d 秒）..." % POLL_TIMEOUT)

    deadline = time.time() + POLL_TIMEOUT
    credentials = None
    network_failures = 0
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        try:
            credentials = poll_once(poll_url)
        except NetworkRequestFailure as error:
            network_failures += 1
            log("⚠️ %s" % error)
            if network_failures >= MAX_NETWORK_FAILURES:
                print("❌ 连续 %d 次网络请求失败，已停止轮询。" % network_failures)
                return 1
            continue
        except Exception as error:
            network_failures = 0
            log("⚠️ %s" % error)
            continue
        network_failures = 0
        if credentials:
            break
    if not credentials:
        print("❌ 授权超时或未完成，请重新运行")
        return 1

    log("✅ 授权成功  user_id=%s" % (credentials["user_id"] or "?"))
    if do_verify:
        verify(credentials["access_token"])

    env_line = "|".join([note or "QoderCN", credentials["access_token"],
                         credentials["refresh_token"] or "-"])
    if "--save-secret" in args:
        # 直接写进仓库 Secret，不在终端显示凭据；写不进去时会打印账号行
        import save_secret
        saved = save_secret.save_or_print("QODER_TOKENS", env_line, option_value(args, "--save-secret"),
                                          default_note="QoderCN")
        device_line = export_device()
        if device_line:
            # QODER_DEVICE 各账号通用；仓库里还没有时顺手写入，已经有了就不动
            saved = save_secret.save_or_print(
                "QODER_DEVICE", device_line, option_value(args, "--save-secret"),
                append=False) and saved
        return 0 if saved else 1
    print("\n" + "-" * 50)
    print("✅ 将下面这行作为 GitHub Secret「QODER_TOKENS」的值（多账号每行一条）")
    print("-" * 50)
    print(env_line)
    print("-" * 50)
    if not credentials["refresh_token"]:
        print("ℹ️ 上游没有返回 refresh_token，token 过期后需要重新登录")
    print()
    export_device()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
    except Exception as error:
        print("❌ %s" % error)
        sys.exit(1)
