"""F11 單人 AI 模擬法庭核心引擎（不依賴 FastAPI，可單獨測試）。

每一回合的流程：
  使用者發言 → 規則檢查（F13 簡易版）→ AI 回應（mock 或 LLM）
  → 檢查 AI 輸出是否合規 → 判斷是否進入下一階段
"""
import json
import re
import uuid
from pathlib import Path

from .stages import STAGES

CASES_DIR = Path(__file__).parent / "cases"

_FULLWIDTH = str.maketrans("０１２３４５６７８９", "0123456789")
_CN_DIGIT = {c: i + 1 for i, c in enumerate("一二三四五六七八九十")}
_EVIDENCE_RE = re.compile(r"(原證|被證)\s*([0-9０-９]+|[一二三四五六七八九十])")


def load_case(case_id: str) -> dict:
    for p in CASES_DIR.glob("*.json"):
        data = json.loads(p.read_text(encoding="utf-8"))
        if data["case_id"] == case_id:
            return data
    raise KeyError(case_id)


def list_cases() -> list:
    out = []
    for p in sorted(CASES_DIR.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        out.append({"case_id": d["case_id"], "title": d["title"], "court": d["court"]})
    return out


def find_evidence_ids(text: str) -> list:
    """把「原證３」「原證三」「原證 3」都轉成「原證3」。"""
    ids = []
    for prefix, num in _EVIDENCE_RE.findall(text):
        n = _CN_DIGIT.get(num) or int(num.translate(_FULLWIDTH))
        eid = f"{prefix}{n}"
        if eid not in ids:
            ids.append(eid)
    return ids


class CourtSession:
    def __init__(self, case: dict, provider):
        self.id = uuid.uuid4().hex[:12]
        self.case = case
        self.provider = provider          # callable(session, user_text) -> dict
        self.stage_idx = 0
        self.stage_turns = 0
        self.transcript = []              # 完整發言紀錄，之後可接 F14 筆錄、F17 回饋
        self.presented = []               # 已提出的證物編號
        self.witness_sworn = False
        self.violations = 0
        self.advice_count = 0             # 給過幾次建議（之後 F17 回饋報告可用）
        self.scratch = {}                 # 給 mock 記錄狀態用
        self.finished = False
        self.evidence_ids = {e["id"] for e in case["evidence"]}
        self.evidence = {e["id"]: e for e in case["evidence"]}
        self.plaintiff_ids = [e["id"] for e in case["evidence"] if e["owner"] == "plaintiff"]
        self.owned = []                   # 原告開庭前說要提出、或從「證物補充」加入的證物

    # ---------- 基本屬性 ----------
    @property
    def stage(self):
        return STAGES[self.stage_idx]

    def label(self, role: str) -> str:
        c = self.case
        return {
            "judge": "審判長",
            "clerk": "書記官",
            "defendant": f"被告 {c['defendant']['name']}",
            "witness": f"證人 {c['witness']['name']}",
            "plaintiff": f"原告 {c['plaintiff']['name']}（你）",
            "system": "系統",
        }.get(role, role)

    def _say(self, role, text, kind="speech"):
        msg = {"role": role, "speaker": self.label(role), "text": text,
               "kind": kind, "stage": self.stage.key}
        self.transcript.append(msg)
        return msg

    # ---------- 對外介面 ----------
    def start(self) -> list:
        return self._enter_stage()

    def turn(self, text: str) -> list:
        text = (text or "").strip()
        if self.finished:
            return [self._say("system", "本次模擬開庭已結束，可以重新開始一場。", "system")]
        if not text:
            return []
        out = [self._say("plaintiff", text)]

        # 0) 開庭前準備：由程式比對使用者提到的證物，不交給 AI
        if self.stage.key == "PREP":
            out += self._handle_prep(text)
            self.stage_idx += 1
            self.stage_turns = 0
            out += self._enter_stage()
            return out

        # 1) 規則檢查：違規就由審判長提醒，不呼叫 AI、不算回合
        rule_violation = self._check_rules(text)
        if rule_violation:
            msg, advice = rule_violation
            self.violations += 1
            out.append(self._say("judge", msg, "violation"))
            out.append(self._say("judge", advice, "advice"))
            self.advice_count += 1
            return out

        # 2) 呼叫 AI
        self.stage_turns += 1
        try:
            result = self._sanitize(self.provider(self, text))
        except Exception as e:  # LLM 連線或格式錯誤
            self.stage_turns -= 1
            out.append(self._say("system", f"AI 回應失敗，請再說一次。（{e}）", "system"))
            return out

        if result["notice"]:
            out.append(self._say("system", result["notice"], "system"))
        if result["violation"]:
            self.violations += 1
            out.append(self._say("judge", result["violation"], "violation"))
        advice = result["advice"]
        if result["violation"] and not advice:
            advice = self._default_advice()        # 有糾正就一定附建議
        if advice:
            self.advice_count += 1
        if result["witness_sworn"]:
            self.witness_sworn = True
        for r in result["replies"]:
            out.append(self._say(r["role"], r["text"]))
        if advice:
            out.append(self._say("judge", advice, "advice"))

        if self.stage.key == "EVIDENCE":
            for eid in find_evidence_ids(text):
                if eid in self.evidence_ids and eid not in self.presented:
                    self.presented.append(eid)

        # 3) 是否進入下一階段（AI 建議 + 回合上限）
        done = result["stage_done"]
        if not done and self.stage_turns >= self.stage.max_turns:
            out.append(self._say("system", "（教學簡化）本階段已達回合上限，進入下一個程序。", "system"))
            done = True
        if done:
            self.stage_idx += 1
            self.stage_turns = 0
            out += self._enter_stage()
        return out

    def add_evidence(self, eid: str) -> list:
        """從「證物補充」把證物加入自己的證物清單。"""
        e = self.evidence.get(eid)
        if not e or e["owner"] != "plaintiff":
            return [self._say("system", f"找不到可以加入的證物「{eid}」。", "system")]
        if eid in self.owned:
            return []
        self.owned.append(eid)
        return [self._say("system", f"已將{eid}{e['name']}加入你的證物清單，開庭時可以提出。", "system")]

    def state(self) -> dict:
        return {
            "session_id": self.id,
            "case": {"case_id": self.case["case_id"], "title": self.case["title"],
                     "case_no": self.case["case_no"], "court": self.case["court"],
                     "plaintiff": self.case["plaintiff"]["name"],
                     "defendant": self.case["defendant"]["name"],
                     "teaching_notes": self.case.get("teaching_notes", [])},
            "stage": {"key": self.stage.key, "name": self.stage.name,
                      "hint": self.stage.user_hint, "index": self.stage_idx},
            "stages": [{"key": s.key, "name": s.name} for s in STAGES],
            "evidence": [{"id": e["id"], "name": e["name"], "owner": e["owner"],
                          "presented": e["id"] in self.presented,
                          "owned": e["owner"] == "defendant" or e["id"] in self.owned,
                          "why": e.get("why", "")}
                         for e in self.case["evidence"]],
            "prep_done": self.stage.key != "PREP",
            "witness": self.case["witness"]["name"],
            "witness_sworn": self.witness_sworn,
            "violations": self.violations,
            "advice_count": self.advice_count,
            "finished": self.finished,
        }

    # ---------- 內部 ----------
    def _enter_stage(self) -> list:
        msgs = [self._say(self.stage.speaker, self.stage.opening(self.case))]
        if self.stage.key == "CLOSED":
            self.finished = True
            msgs.append(self._say("system",
                                  "本平台為教育用途，不提供個案法律意見。若真的遇到租屋糾紛，"
                                  "可洽法律扶助基金會、各地方法院訴訟輔導科或鄉鎮市區公所調解委員會。",
                                  "system"))
        return msgs

    def _check_rules(self, text: str):
        """F13 簡易版：用規則抓得到的錯誤，就不交給 AI 判斷。"""
        for eid in find_evidence_ids(text):
            if eid not in self.evidence_ids:
                mine = "、".join(self.owned) or "（目前沒有）"
                return (f"原告，卷內沒有「{eid}」這項證物。開庭時只能引用已經提出到法院的證據，"
                        f"不能提出不存在的證物。",
                        f"你目前可以提出的證物是：{mine}。可以直接點右邊「我的證物」帶入，"
                        f"或這樣說：「提出原證3入住照片，證明紗窗在入住前就破了。」")
            if eid in self.plaintiff_ids and eid not in self.owned:
                e = self.evidence[eid]
                return (f"原告，你在開庭前沒有說要提出「{eid}{e['name']}」。",
                        f"先到右邊「證物補充」按「加入證物清單」，再說一次「提出{eid}{e['name']}」。"
                        f"提證物時順便說它要證明什麼，例如：{e.get('why', '')}")
        return None

    def _default_advice(self) -> str:
        ex = self.stage.example
        tip = f"現在是「{self.stage.name}」：{self.stage.user_hint}"
        return tip + (f" 可以這樣說：「{ex}」" if ex else "")

    GENERIC_EVIDENCE = ["錄音", "錄影", "影片", "發票", "診斷書", "存證信函", "估價單"]

    def _handle_prep(self, text: str) -> list:
        """開庭前準備：比對使用者提到哪些證物，其餘放進「證物補充」。"""
        found = [eid for eid in find_evidence_ids(text) if eid in self.plaintiff_ids]
        for eid in self.plaintiff_ids:
            e = self.evidence[eid]
            if eid not in found and any(k in text for k in e.get("keywords", [])):
                found.append(eid)
        for eid in found:
            if eid not in self.owned:
                self.owned.append(eid)
        missing = [eid for eid in self.plaintiff_ids if eid not in self.owned]
        unknown = [w for w in self.GENERIC_EVIDENCE if w in text]

        parts = []
        if found:
            names = "、".join(f"{eid}{self.evidence[eid]['name']}" for eid in found)
            parts.append(f"好的，已登記你要提出的證物：{names}。")
        else:
            parts.append("目前沒有對應到本案卷內的證物。")
        if unknown:
            parts.append(f"你提到的{'、'.join(unknown)}不在本案的案件資料裡，教學模擬只能使用案件中的證據。")
        if missing:
            parts.append(f"另外整理了 {len(missing)} 項你沒提到、但可能用得到的證物，放在右邊「證物補充」，"
                         f"點「加入」就能在開庭時使用。")
        return [self._say("clerk", "".join(parts))]

    def _sanitize(self, result) -> dict:
        """AI 輸出只保留目前階段允許的角色，避免跳脫程序。"""
        if not isinstance(result, dict):
            raise ValueError("AI 輸出格式錯誤")
        allowed = set(self.stage.ai_roles)
        sworn_now = bool(result.get("witness_sworn")) or self.witness_sworn
        replies = []
        for r in result.get("replies") or []:
            role = r.get("role") or r.get("speaker")
            text = str(r.get("text", "")).strip()[:600]
            if not text or role not in allowed:
                continue
            if role == "witness" and not sworn_now:
                continue  # 證人未具結前不能作證
            replies.append({"role": role, "text": text})
        violation = result.get("violation") or None
        if not replies and not violation:
            replies = [{"role": "judge", "text": "請原告繼續陳述。"}]
        advice = str(result.get("advice") or "").strip()[:400] or None
        return {"replies": replies, "stage_done": bool(result.get("stage_done")),
                "violation": violation, "witness_sworn": bool(result.get("witness_sworn")),
                "notice": result.get("notice"), "advice": advice}
