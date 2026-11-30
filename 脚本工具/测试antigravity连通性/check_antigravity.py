import json
import sys
import urllib.error
import urllib.request

# 受限地区代码（Google AI / Antigravity 不支持的常见地区）
RESTRICTED_COUNTRIES = {"CN", "HK", "MO", "RU", "BY", "CU", "IR", "KP", "SY"}

# Antigravity 核心后端域名列表
ENDPOINTS = [
    ("Antigravity 主服务 (cloudaicompanion)", "https://cloudaicompanion.googleapis.com/v1/projects"),
    ("Antigravity 节点调度 (cloudcode-pa)", "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"),
    ("Gemini 底层推理接口 (generativelanguage)", "https://generativelanguage.googleapis.com/v1beta/models"),
]


def build_opener(proxy_url=None):
    if proxy_url:
        proxy_handler = urllib.request.ProxyHandler({
            "http": proxy_url,
            "https": proxy_url,
        })
        return urllib.request.build_opener(proxy_handler)
    return urllib.request.build_opener()


def check_exit_ip(opener):
    print("1️⃣  正在检测当前出口 IP 与归属地...")
    try:
        req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "curl/8.0"})
        with opener.open(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ip = data.get("ip", "未知")
            country = data.get("country", "未知")
            org = data.get("org", "未知")
            print(f"   • 出口 IP: {ip}")
            print(f"   • 归属国家/地区: {country} ({data.get('city', '')})")
            print(f"   • 运营商/ASN: {org}")
            if country in RESTRICTED_COUNTRIES:
                print(f"   ❌ [不合规] 你的出口 IP 位于受限地区 ({country})，请求未经过有效节点或节点地区不支持！")
                return False
            print(f"   ✅ [通过] 出口 IP 所在国家/地区 ({country}) 在支持范围内。")
            return True
    except Exception as e:
        print(f"   ⚠️  无法获取出口 IP 信息: {e}")
        return False


def check_google_trace(opener):
    print("\n2️⃣  正在检测 Google 边缘节点实际识别的地区（排查“送中”IP）...")
    try:
        req = urllib.request.Request("https://www.google.com/generate_204", headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=8) as resp:
            print(f"   • Google 连通性: HTTP {resp.status} (正常)")
        # 检查 Google 搜索页底部的国家/地区头信息或重定向
        req_gl = urllib.request.Request("https://www.google.com/", headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req_gl, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            if "Hong Kong" in html or "香港" in html:
                print("   ❌ [警告] Google 判定当前 IP 归属为【香港】，即使 IP 库显示为其他国家，也会被拒绝服务！")
                return False
            print("   ✅ [通过] Google 未将当前线路识别为香港或受限地区。")
            return True
    except Exception as e:
        print(f"   ❌ Google 连通失败（说明虚拟网卡或代理未生效）: {e}")
        return False


def check_antigravity_endpoints(opener):
    print("\n3️⃣  正在探测 Antigravity 核心接口地区合规性...")
    all_passed = True
    for name, url in ENDPOINTS:
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Content-Type": "application/json", "User-Agent": "Antigravity-Check/1.0"},
            method="POST" if "loadCodeAssist" in url else "GET",
        )
        try:
            with opener.open(req, timeout=10) as resp:
                print(f"   ✅ {name}: HTTP {resp.status} (已放行)")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            if "User location is not supported" in body or "UNSUPPORTED_LOCATION" in body:
                print(f"   ❌ {name}: 触发地区封锁！(HTTP {e.code} - User location is not supported)")
                all_passed = False
            elif e.code in (401, 403, 404):
                # 401/403（非地区原因）说明请求已经成功穿过 Google 地区防火墙，到达了身份校验层
                print(f"   ✅ {name}: 地区检测通过！(返回 HTTP {e.code} 身份校验提示，证明当前线路合规)")
            else:
                print(f"   ⚠️  {name}: 返回异常状态 HTTP {e.code}: {body[:120]}")
                all_passed = False
        except Exception as e:
            print(f"   ❌ {name}: 请求超时或连接失败 ({e})")
            all_passed = False
    return all_passed


if __name__ == "__main__":
    # 支持传入代理端口测试，例如: python check_antigravity.py http://127.0.0.1:7890
    proxy = sys.argv[1] if len(sys.argv) > 1 else None
    mode_desc = f"指定代理 ({proxy})" if proxy else "系统直连 / 虚拟网卡 (TUN)"
    print(f"=== Antigravity 流量合规性检测 ({mode_desc}) ===\n")

    opener = build_opener(proxy)
    ip_ok = check_exit_ip(opener)
    google_ok = check_google_trace(opener)
    api_ok = check_antigravity_endpoints(opener)

    print("\n=== 最终诊断结论 ===")
    if ip_ok and google_ok and api_ok:
        print("🎉 完美！当前网络流量完全符合 Antigravity 地区要求。如果应用内仍报错，请彻底重启应用或检查应用内部是否写死了旧的代理端口。")
    else:
        print("🚫 当前网络环境不合规，Antigravity 请求会被 Google 拦截。请根据上方 ❌ 提示切换节点或检查 FlClash 虚拟网卡权限。")