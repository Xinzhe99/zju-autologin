"""v1.31.0: 注销状态下 BAS 超时无法登录 (issue #3)。

门户返回的 client_ip 才是 BAS 认证使用的地址；静态 ac_id 在换楼/换 AC 后
会漂移。登录器必须按门户看到的地址签名，并在 BAS 超时后重新探测 ac_id。
"""

from __future__ import annotations

from zju_autologin import srun as S


def test_client_ip_from_challenge_rejects_unusable_values():
    assert S._client_ip_from_challenge({"client_ip": "10.9.9.9"}) == "10.9.9.9"
    assert S._client_ip_from_challenge({"online_ip": "10.9.9.8"}) == "10.9.9.8"
    assert S._client_ip_from_challenge({"client_ip": "2001:db8::1"}) == ""
    assert S._client_ip_from_challenge({"client_ip": "198.18.0.5"}) == ""
    assert S._client_ip_from_challenge({"client_ip": "127.0.0.1"}) == ""
    assert S._client_ip_from_challenge({}) == ""


def test_login_uses_portal_reported_client_ip(monkeypatch):
    """本机探测 10.1.2.3, 门户看到 10.9.9.9: 必须按后者签名并登录。"""
    client = S.SrunClient(ac_id="80")
    calls = []

    def fake_jsonp(path, params=None, **kwargs):
        params = dict(params or {})
        calls.append((path, params))
        if path.endswith("get_challenge"):
            return {"error": "ok", "challenge": f"tok{len(calls)}",
                    "client_ip": "10.9.9.9"}
        return {"error": "ok"}

    monkeypatch.setattr(client, "_jsonp", fake_jsonp)
    result = client.login("u", "p", ip="10.1.2.3")

    assert result["ok"] and result["ip"] == "10.9.9.9"
    assert result["ip_adjusted"] is True
    challenge_ips = [p["ip"] for path, p in calls if path.endswith("get_challenge")]
    assert challenge_ips == ["10.1.2.3", "10.9.9.9"]  # 用新地址重新取 token
    login_params = [p for path, p in calls if path.endswith("srun_portal")][0]
    assert login_params["ip"] == "10.9.9.9"
    assert login_params["ac_id"] == "80"


def test_bas_timeout_refreshes_drifted_ac_id_and_retries(monkeypatch):
    """换楼/换 AC 后静态 ac_id=80 超时: 探测到 81 后重试并记住结果。"""
    S._AC_ID_OVERRIDE.clear()
    client = S.SrunClient(ac_id="80")
    logins = []

    def fake_jsonp(path, params=None, **kwargs):
        params = dict(params or {})
        if path.endswith("get_challenge"):
            return {"error": "ok", "challenge": "tok", "client_ip": params["ip"]}
        logins.append(dict(params))
        if len(logins) == 1:
            return {"error": "INFO failed, BAS respond timeout."}
        return {"error": "ok"}

    monkeypatch.setattr(client, "_jsonp", fake_jsonp)
    monkeypatch.setattr(client, "_refresh_identity", lambda: ("", "81"))

    result = client.login("u", "p", ip="10.1.2.3")

    assert result["ok"] and result["ac_id"] == "81"
    assert result["adjusted"] is True
    assert [p["ac_id"] for p in logins] == ["80", "81"]
    assert S._AC_ID_OVERRIDE[("net.zju.edu.cn", "80")] == "81"
    # 同一进程里监测线程每轮新建 SrunClient: 直接复用探测结果
    assert S.SrunClient(ac_id="80").resolve_ac_id() == "81"
    S._AC_ID_OVERRIDE.clear()


def test_bas_timeout_without_identity_change_does_not_retry(monkeypatch):
    """门户真的只是临时繁忙时, 不额外重复提交一次登录。"""
    client = S.SrunClient(ac_id="80")
    logins = []

    def fake_jsonp(path, params=None, **kwargs):
        params = dict(params or {})
        if path.endswith("get_challenge"):
            return {"error": "ok", "challenge": "tok", "client_ip": params["ip"]}
        logins.append(dict(params))
        return {"error": "INFO failed, BAS respond timeout."}

    monkeypatch.setattr(client, "_jsonp", fake_jsonp)
    monkeypatch.setattr(client, "_refresh_identity", lambda: ("10.1.2.3", "80"))

    result = client.login("u", "p", ip="10.1.2.3")

    assert not result["ok"]
    assert len(logins) == 1
