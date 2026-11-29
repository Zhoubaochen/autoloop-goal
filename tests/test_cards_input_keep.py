"""待拍板输入框「打字被打断」与轮询范围的回归测试。

真实缺陷（0.5.8 现网）：
  1. 页面上每 10 秒无条件调 `/api/state` + `/api/dashboard` + `loadCards()`，
     `loadCards()` 直接重写 `#cardsBox` 的 innerHTML —— 正在输入的 input 节点被换掉，
     文字和光标一起没了；
  2. 人不在「概览」「待拍板」页时也在刷这两个接口，白费请求。

这些是前端行为，纯 Python 测不了点击，但能把「结构上的护栏」钉住：
数据没变不重画、草稿按卡片 id 回填、焦点/光标恢复、轮询只刷当前页、后台不刷。
真正的端到端验证在 Windows 实例上用浏览器做过（输入后等两个轮询周期，文字仍在）。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from ui_source import ui
HTML = ui()


def _fn(name: str) -> str:
    """截出某个 functionName(...){...} 的函数体（够用即可，不做完整 JS 解析）。"""
    start = HTML.index("function " + name)
    nxt = re.search(r"\n(?:async )?function ", HTML[start + 10:])
    end = start + 10 + nxt.start() if nxt else len(HTML)
    return HTML[start:end]


class CardsInputKeepTest(unittest.TestCase):
    def test_no_rerender_when_cards_unchanged(self):
        body = _fn("loadCards")
        self.assertIn("CARD_RENDER_KEY", body)
        self.assertIn("if(key === CARD_RENDER_KEY) return;", body,
                      "卡片数据没变时不能重画，否则输入框会被换掉")

    def test_draft_survives_rerender(self):
        body = _fn("loadCards")
        self.assertIn("CARD_DRAFTS[el.id.slice(4)] = el.value", body,
                      "重画前要把页面上已有的输入收进草稿")
        self.assertIn("cardAnswerBlock(c, 'ans_', '')", body,
                      "待拍板页的输入框走共用控件，草稿才有地方回填")
        controls = _fn("cardAnswerBlock")
        self.assertIn('value="\'+val+\'"', controls, "重画后要把草稿填回输入框")
        self.assertIn("oninput=\"'+", controls, "输入框要挂 oninput")
        self.assertIn("cardDraft(this", controls, "输入时就更新草稿")

    def test_focus_and_caret_restored(self):
        body = _fn("loadCards")
        self.assertIn("setSelectionRange(caret, caret)", body,
                      "重画后光标要回到原来位置，否则接着打字会跳到最后")

    def test_answer_clears_draft(self):
        body = _fn("answerCard")
        self.assertIn("delete CARD_DRAFTS[cardId]", body,
                      "回复成功后清掉草稿，别把这张卡的文字留到下一张")

    def test_poll_only_active_panel(self):
        body = _fn("pollTick")
        self.assertIn("if(p === 'overview')", body)
        self.assertIn("if(p === 'cards')", body)
        # 概览之外不能再拉 dashboard；卡片页之外不能再拉 cards
        self.assertEqual(body.count("loadDashboard()"), 1, body)
        self.assertEqual(body.count("loadCards()"), 1, body)

    def test_old_unconditional_interval_gone(self):
        self.assertNotIn("setInterval(function(){ loadDashboard(); loadState(); loadCards(); }",
                         HTML, "旧的「无条件刷三个接口」定时器必须删掉")
        self.assertIn("setInterval(pollTick, 10000)", HTML)

    def test_background_tab_not_polled(self):
        self.assertIn("if(document.hidden) return;", _fn("pollTick"),
                      "标签页在后台/窗口最小化时不该继续打接口")

    def test_load_cards_reuses_one_state_call(self):
        body = _fn("loadCards")
        self.assertEqual(body.count("api('/api/state')"), 1,
                         "loadCards 自己拉一次 state 就够，别再加一次 loadState")
        self.assertNotIn("loadState()", body,
                         "卡片页每次轮询不该再单独打一次 /api/state")


if __name__ == "__main__":
    unittest.main()
