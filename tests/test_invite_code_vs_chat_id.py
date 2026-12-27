"""`?c=` 既是邀请码又是会话 id，两者必须分得开。

来由：拿 `?c=<会话id>` 分享一段对话时，人被丢到「需要口令」页，提示
「这个邀请链接已失效或已经用过」——因为邀请码也走 `c`，短 id 被当成坏码。
邀请码是 token_urlsafe(24)（32 位），会话 id 十几位，按长度分就够了。
"""

from __future__ import annotations

import unittest

from autoloop.webapp import _INVITE_CODE_MIN, invite_code_of


class InviteCodeTest(unittest.TestCase):

    def test_chat_id_is_not_an_invite_code(self):
        self.assertEqual(invite_code_of({"c": "c4733d00f0d82"}), "")
        self.assertEqual(invite_code_of({"c": "c081171db1bf0"}), "")

    def test_invite_code_is_kept(self):
        code = "x" * 32
        self.assertEqual(invite_code_of({"c": code}), code)

    def test_blank_and_missing(self):
        self.assertEqual(invite_code_of({"c": ""}), "")
        self.assertEqual(invite_code_of({"c": "   "}), "")
        self.assertEqual(invite_code_of({}), "")

    def test_threshold_matches_real_code_length(self):
        import secrets
        # 真码固定 32 位；阈值比它短才认得出，也不能短到把会话 id 收进来
        self.assertLessEqual(_INVITE_CODE_MIN, 32)
        self.assertGreater(_INVITE_CODE_MIN, 16)
        self.assertGreaterEqual(len(secrets.token_urlsafe(24)), _INVITE_CODE_MIN)


if __name__ == "__main__":
    unittest.main()
