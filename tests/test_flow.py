"""用 mock AI 從頭到尾跑一場模擬開庭。執行：python -m unittest -v"""
import unittest

from app.engine import CourtSession, find_evidence_ids, load_case
from app.llm import build_system_prompt, build_user_prompt
from app.mock_llm import mock_respond


PREP_ANSWER = "我有匯款紀錄、入住時拍的照片，還有跟房東的 LINE 對話。"


def new_session(provider=mock_respond, prep=True):
    s = CourtSession(load_case("rent_deposit_01"), provider)
    s.start()
    if prep:
        s.turn(PREP_ANSWER)   # 開庭前準備：說出手上的證據
    return s


class TestF11(unittest.TestCase):
    def test_evidence_id_parsing(self):
        self.assertEqual(find_evidence_ids("提出原證３和原證 一，還有被證1"), ["原證3", "原證1", "被證1"])

    def test_prep_registers_evidence(self):
        s = new_session(prep=False)
        self.assertEqual(s.stage.key, "PREP")
        out = s.turn(PREP_ANSWER)
        self.assertEqual(s.owned, ["原證2", "原證3", "原證4"])
        self.assertEqual(out[1]["role"], "clerk")
        self.assertIn("證物補充", out[1]["text"])
        self.assertEqual(s.stage.key, "IDENTITY")
        st = s.state()
        self.assertEqual([e["id"] for e in st["evidence"] if not e["owned"]], ["原證1"])

    def test_prep_unknown_evidence(self):
        s = new_session(prep=False)
        out = s.turn("我只有一段錄音")
        self.assertEqual(s.owned, [])
        self.assertIn("錄音", out[1]["text"])
        self.assertIn("不在本案", out[1]["text"])

    def test_supplement_add_and_block(self):
        s = new_session()
        for t in ["我是林小安", "請求被告返還押金3萬元", "沒有意見"]:
            s.turn(t)
        self.assertEqual(s.stage.key, "EVIDENCE")
        out = s.turn("提出原證1租約")                   # 沒準備的證物 → 糾正＋建議去證物補充
        self.assertEqual(out[-2]["kind"], "violation")
        self.assertEqual(out[-1]["kind"], "advice")
        self.assertIn("證物補充", out[-1]["text"])
        s.add_evidence("原證1")
        self.assertIn("原證1", s.owned)
        out = s.turn("提出原證1租約")
        self.assertNotEqual(out[-1]["kind"], "violation")
        self.assertIn("原證1", s.presented)

    def test_full_hearing(self):
        s = new_session()
        self.assertEqual(s.stage.key, "IDENTITY")

        s.turn("我是林小安，民國93年5月1日生，住新北市淡水區。")
        self.assertEqual(s.stage.key, "CLAIMS")

        s.turn("我覺得房東很過分")             # 沒講訴之聲明 → 留在本階段
        self.assertEqual(s.stage.key, "CLAIMS")
        s.turn("請求被告給付原告新臺幣3萬元押金。")
        self.assertEqual(s.stage.key, "ISSUES")

        s.turn("沒有意見。")
        self.assertEqual(s.stage.key, "EVIDENCE")

        out = s.turn("提出原證9")                # 不存在的證物 → 糾正＋建議，不算回合
        self.assertEqual(out[-2]["kind"], "violation")
        self.assertEqual(out[-1]["kind"], "advice")
        self.assertIn("原證3", out[-1]["text"])
        self.assertEqual(s.stage_turns, 0)

        s.turn("提出原證3入住照片和原證4 LINE 對話。")
        self.assertEqual(s.presented, ["原證3", "原證4"])
        s.turn("聲請傳喚證人王小美。")
        self.assertTrue(s.witness_sworn)
        out = s.turn("請問證人，入住那天紗窗是什麼狀況？")
        self.assertEqual(out[-1]["role"], "witness")
        self.assertIn("破洞", out[-1]["text"])
        s.turn("沒有其他證據要調查。")
        self.assertEqual(s.stage.key, "ARGUMENT")

        out = s.turn("牆面泛黃是正常使用的損耗。")
        self.assertEqual(out[1]["role"], "defendant")
        s.turn("沒有補充。")
        self.assertEqual(s.stage.key, "CLOSED")
        self.assertTrue(s.finished)
        self.assertEqual(s.violations, 1)

    def test_bad_answer_gets_advice(self):
        """亂回答時，審判長除了糾正，還會給建議和範例說法。"""
        s = new_session()
        s.turn("我是林小安")
        out = s.turn("我覺得房東很過分啦")
        self.assertEqual(s.stage.key, "CLAIMS")
        self.assertEqual(out[-1]["kind"], "advice")
        self.assertIn("可以這樣說", out[-1]["text"])
        self.assertEqual(s.advice_count, 1)

    def test_llm_violation_without_advice_gets_default(self):
        """AI 只糾正沒給建議時，系統自動補上該階段的範例說法。"""
        fake = lambda s, t: {"replies": [{"role": "judge", "text": "請回到程序。"}],
                             "stage_done": False, "violation": "原告，現在不是辯論的時候。"}
        s = new_session(fake)
        out = s.turn("房東是壞人！")
        self.assertEqual([m["kind"] for m in out[1:]], ["violation", "speech", "advice"])
        self.assertIn("林小安", out[-1]["text"])

    def test_llm_advice_passes_through(self):
        fake = lambda s, t: {"replies": [{"role": "judge", "text": "請說明。"}], "stage_done": False,
                             "violation": "原告，請說清楚。", "advice": "可以這樣說：『我是林小安。』"}
        s = new_session(fake)
        out = s.turn("嗯嗯")
        self.assertEqual(out[-1]["text"], "可以這樣說：『我是林小安。』")

    def test_stage_turn_limit(self):
        s = new_session()
        for _ in range(3):
            s.turn("嗯")
        self.assertEqual(s.stage.key, "CLAIMS")   # 卡關也會往下走

    def test_sanitize_blocks_wrong_roles(self):
        """LLM 若在核對身分階段讓證人或被告發言，系統會擋掉。"""
        fake = lambda s, t: {"replies": [{"role": "witness", "text": "我作證"},
                                         {"role": "defendant", "text": "我反對"},
                                         {"role": "judge", "text": "好"}], "stage_done": False}
        s = new_session(fake)
        out = s.turn("林小安")
        self.assertEqual([m["role"] for m in out], ["plaintiff", "judge"])

    def test_llm_error_is_handled(self):
        def boom(s, t):
            raise TimeoutError("timeout")
        s = new_session(boom)
        out = s.turn("林小安")
        self.assertEqual(out[-1]["kind"], "system")
        self.assertEqual(s.stage_turns, 0)

    def test_prompts_build(self):
        s = new_session()
        s.turn("我是林小安")
        sp = build_system_prompt(s)
        self.assertIn("陳述訴之聲明與答辯", sp)
        self.assertIn('"role":"judge"', sp)
        self.assertIn("原告本回合發言", build_user_prompt(s, "請求返還押金"))


if __name__ == "__main__":
    unittest.main()
