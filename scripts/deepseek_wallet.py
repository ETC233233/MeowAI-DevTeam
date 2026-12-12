"""Confirm a wallet observation locally. Use --revoke to withdraw the statement."""
import argparse
import getpass
import http.client
import json
import warnings


def main():
    parser = argparse.ArgumentParser(description="确认本次 DeepSeek 钱包，不能授权派单")
    parser.add_argument("--revoke", action="store_true", help="撤销确认")
    args = parser.parse_args()
    warnings.simplefilter("error", getpass.GetPassWarning)
    token = getpass.getpass("本机 Hub Owner 令牌（非 DeepSeek Key）: ").strip()
    if not token or not token.isascii() or not token.isprintable():
        raise SystemExit("令牌格式错误")

    def request(method, body=None):
        # Fixed loopback, no environment proxy or redirect handling.
        conn = http.client.HTTPConnection("127.0.0.1", 8770, timeout=5)
        try:
            conn.request(method, "/api/v1/engine/settings/deepseek-quota/confirmation",
                         json.dumps(body) if body else None,
                         {"Origin": "http://127.0.0.1:8770", "Authorization": "Bearer " + token,
                          "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise SystemExit(f"操作失败（{response.status}），请检查 Owner 权限及钱包时效")
            return json.loads(response.read())
        finally:
            conn.close()

    if args.revoke:
        request("DELETE")
        print("已撤销钱包确认")
        return
    data = request("GET")
    print(f"查询密钥 {data['masked_key']}，余额 ¥{data['wallet']['balance_cny']:.2f}")
    print("请在 Harness 和开发平台核对账户。确认仅对当前余额记录有效，换号请立即用 --revoke 撤销。")
    if input("确认属于同一账户？输入 YES 确认，回车取消 ").strip() == "YES":
        request("POST", {"challenge": data["challenge"]})
        print("已记录声明。执行身份仍待核验，派单权限未改变。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, http.client.HTTPException, ValueError, getpass.GetPassWarning):
        raise SystemExit("请检查本机终端和 8770 Hub 状态") from None
