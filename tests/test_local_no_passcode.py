"""本机 127.0.0.1 打开不要口令，别人从内网进来照旧要。

为什么这事要单独做：`hub.host` 在共享给同事的机器上一般是 0.0.0.0，这时
`Guard.auth_required` 按**监听地址**判会恒为 True，坐在本机前面的人也被自己家的
口令拦一次。所以本机放行只能按**请求来源**判——来源是回环、且 Host 也是回环或
localhost，才算「就在这台机器上」。

顺带要守住的边界（下面每条都有用例）：
- 内网 IP 进来依旧 401；
- 一个解析到 127.0.0.1 的外站域名（DNS rebinding）不能混成本机；
- 本机放行不放同源检查，跨站脚本还是动不了手。
"""

from __future__ import annotations

import unittest
from pathlib import Path

from autoloop.authkey import hash_token
from autoloop.security import Guard


MAIN = "main-token-32-chars-abcdefghijkl"


def _guard(bind="0.0.0.0", require_auth=True):
    """默认就是运行包的形状：监听全网段 + 开着口令开关 + 有主口令。"""
    return Guard(bind, 4200, hash_token(MAIN), require_auth=require_auth)


def _h(host="127.0.0.1:4200", **extra):
    headers = {"Host": host}
    headers.update(extra)
    return headers


class LocalBypassTest(unittest.TestCase):

    def test_loopback_request_skips_passcode(self):
        g = _guard()
        self.assertTrue(g.auth_required, "监听 0.0.0.0 时整体仍然要求口令")
        self.assertIsNone(g.check("GET", "/factory/", _h(), remote="127.0.0.1"),
                          "本机打开不该停在登录页")
        self.assertEqual(g.role_from_request(_h(), remote="127.0.0.1"), "admin")

    def test_localhost_and_ipv6_loopback_count_as_local(self):
        g = _guard()
        for host, remote in (("localhost:4200", "127.0.0.1"),
                             ("127.0.0.1:4200", "::1"),
                             ("[::1]:4200", "::1"),
                             ("127.0.0.1:4200", "::ffff:127.0.0.1")):
            with self.subTest(host=host, remote=remote):
                self.assertIsNone(g.check("GET", "/factory/", _h(host), remote=remote))
                self.assertEqual(
                    g.role_from_request(_h(host), remote=remote), "admin")

    def test_lan_client_still_needs_the_token(self):
        g = _guard()
        h = _h("192.168.1.5:4200")
        verdict = g.check("GET", "/factory/", h, remote="192.168.1.20")
        self.assertIsNotNone(verdict, "内网别人进来必须还要口令")
        self.assertEqual(verdict[0], 401)
        self.assertEqual(g.role_from_request(h, remote="192.168.1.20"), "none")
        # 带上口令才放行
        self.assertIsNone(g.check("GET", "/factory/",
                                  _h("192.168.1.5:4200",
                                     Authorization="Bearer " + MAIN),
                                  remote="192.168.1.20"))

    def test_rebinding_domain_from_loopback_is_not_local(self):
        """`evil.example.com` 解析到 127.0.0.1 时，来源是回环但 Host 不是本机。"""
        g = _guard()
        h = _h("evil.example.com:4200")
        self.assertFalse(g.is_local_client("127.0.0.1", h))
        verdict = g.check("GET", "/factory/", h, remote="127.0.0.1")
        self.assertIsNotNone(verdict, "解析到本机的外站域名不能算本机")
        self.assertNotEqual(g.role_from_request(h, remote="127.0.0.1"), "admin")

    def test_cross_site_write_from_local_still_blocked(self):
        """本机免口令不等于本机免同源：别的站点的脚本照样不能借本机身份动手。"""
        g = _guard()
        h = _h(Origin="http://evil.example.com")
        h["Sec-Fetch-Site"] = "cross-site"
        verdict = g.check("POST", "/api/config", h, remote="127.0.0.1")
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict[0], 403)

    def test_no_remote_means_no_bypass(self):
        """没传来源就当作「不知道」，不能默认放行（老调用点/脚本默认值）。"""
        g = _guard()
        self.assertFalse(g.is_local_client("", _h()))
        self.assertEqual(g.check("GET", "/factory/", _h())[0], 401)

    def test_guest_token_on_local_stays_guest(self):
        """在本机打开一张访客令牌，还是访客：不能因为是本机就升成管理员。

        本机免口令管的是「没有凭据的人」，不是「凭据可以不算数」。
        """
        from autoloop.authkey import hash_token as _hash

        guest_hash = _hash("guest-token-32-chars-abcdefghij")
        g = Guard("0.0.0.0", 4200, hash_token(MAIN), require_auth=True,
                  token_provider=lambda: [{
                      "id": "g1", "role": "guest", "holder": "张三",
                      "tokenHash": guest_hash, "tokenHint": "guest",
                      "expiresAt": "2999-01-01T00:00:00",
                  }])
        self.assertEqual(g.role_from_request(_h(), remote="127.0.0.1"), "admin")
        self.assertEqual(
            g.role_from_request(_h(Authorization="Bearer guest-token-32-chars-abcdefghij"),
                                remote="127.0.0.1"),
            "guest", "本机带访客令牌仍按访客算")


class WiringTest(unittest.TestCase):
    """webapp 必须把请求来源交给 Guard，否则上面的放行在真站点上根本不生效。"""

    def test_webapp_passes_remote_addr(self):
        src = (Path(__file__).resolve().parents[1] / "autoloop" / "webapp.py") \
            .read_text(encoding="utf-8")
        self.assertGreaterEqual(src.count("remote=request.remote_addr"),
                                1, "guard.check 要带 remote")
        self.assertIn('guard.identity(request.headers, request.args, request.remote_addr',
                      src)
        self.assertIn('guard.role_from_request(request.headers, request.args, '
                      'request.remote_addr', src)


if __name__ == "__main__":
    unittest.main()
