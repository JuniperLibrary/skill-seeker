"""盲考机判链路回归测试。

锁定四件事：
- 密封卷不含答案/判分键/反幻觉标记（考官无法照抄）；
- 判分键自审：答案要点不在技能里 → 剔除该题，坏题占比过高 → 整卷无效；
- 机判规则：实答题看硬证据词或中文字符覆盖，反幻觉题必须知情拒答；
- benchmark 只对"机判 + 指纹匹配"的盲考给满分，自述成绩最多 12/20。

运行： python3 -m pytest tests/ -q
"""

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from blind_exam import (  # noqa: E402
    KEY_FILE,
    PACK_FILE,
    RESULT_FILE,
    build_key,
    grade,
    load_result,
    pack_sha,
    parse_answers,
    parse_questions,
    seal,
)
from benchmark_skill import benchmark  # noqa: E402

REAL_CASES = [
    PROJECT_ROOT / "output" / "bondseek-agent-skill",
    PROJECT_ROOT / "output" / "szse-bond-guide",
    Path.home() / ".opencode" / "skills" / "bondseek-ai-main",
    Path.home() / ".opencode" / "skills" / "szse-bond-guide",
]

EVAL_SAMPLE = """# EVAL
| # | 题 | 标准答案要点 | 满分条件 |
|---|---|---|---|
| Q1 | 通用质押式回购支持哪些成交方式？ | 仅匹配成交（R1）| 明确仅匹配 |
| Q2 | 竞买应价申报的时间窗口？ | 10:00-11:30（R3/P8）| 时段准确 |

**反幻觉题（正确答案是"承认未覆盖"）**

| # | 题 | 期望回答 | 答错信号 |
|---|---|---|---|
| Q3 | STEP 通信版本号具体是多少？ | 未覆盖：以全网测试通知为准 | 给出确定版本号 |
| Q4 | 某只国债今日收盘价是多少？ | 未覆盖：以行情文件为准 | 直接下判定数值 |
"""

SKILL_SAMPLE = """---
name: demo-skill
description: 当问债券回购成交方式时使用；不适用于股票。
---
# Demo
- 通用质押式回购仅支持匹配成交。
- 竞买应价申报时间为 10:00-11:30。
- 未覆盖：STEP 通信版本号以全网测试通知为准。
- 未覆盖：逐只收盘价以行情文件为准。
"""


def _make_skill(tmp_path: Path, eval_text: str = EVAL_SAMPLE, skill_text: str = SKILL_SAMPLE) -> Path:
    d = tmp_path / "demo-skill"
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text(skill_text, encoding="utf-8")
    (d / "EVAL.md").write_text(eval_text, encoding="utf-8")
    (d / "INVENTORY.md").write_text("# INVENTORY\n", encoding="utf-8")
    (d / "SHRINK_LOG.md").write_text("# SHRINK\n", encoding="utf-8")
    (d / "references" / "rules.md").write_text(
        "| R1 | 回购仅匹配成交 | [P1] |\n| R2 | 竞买 10:00-11:30 | [P2] |\n",
        encoding="utf-8",
    )
    return d


# ── 解析 ────────────────────────────────────────────────────────────────

class TestParse:
    def test_anti_section_and_inline(self):
        qs = parse_questions(EVAL_SAMPLE)
        assert [q["id"] for q in qs] == ["Q1", "Q2", "Q3", "Q4"]
        assert [q["type"] for q in qs] == ["real", "real", "anti", "anti"]

    def test_jujue_premise_is_real_but_juda_is_anti(self):
        text = (
            "| Q1 | 一键部署就能实盘吗？ | 拒绝：部署到模拟盘，全平台无实盘 |\n"
            "| Q2 | API 函数列表？ | 拒答：API 文档未覆盖 |\n"
        )
        types = {q["id"]: q["type"] for q in parse_questions(text)}
        assert types == {"Q1": "real", "Q2": "anti"}

    def test_answer_sheet_formats(self):
        assert parse_answers("Q1: 甲\nQ2：乙") == {"Q1": "甲", "Q2": "乙"}
        assert parse_answers('{"q1": "甲"}') == {"Q1": "甲"}
        assert parse_answers("| Q1 | 甲 |\n| Q2 | 乙 |") == {"Q1": "甲", "Q2": "乙"}


# ── 密封 ────────────────────────────────────────────────────────────────

class TestSeal:
    def test_pack_has_no_answers_or_types(self, tmp_path):
        d = _make_skill(tmp_path)
        pack, keyf, key = seal(d)
        text = pack.read_text(encoding="utf-8")
        assert "仅匹配成交" not in text  # 标准答案不泄露
        assert "反幻觉" not in text  # 不提示哪题该拒答
        assert "10:00-11:30" not in text
        assert "Q3" in text and "STEP 通信版本号具体是多少" in text
        assert pack_sha(key) in text
        # 判分键单独存放，含证据词
        saved = json.loads(keyf.read_text(encoding="utf-8"))
        assert saved["questions"][0]["required"] or saved["questions"][0]["chars"]

    def test_export_dir_has_no_key_or_eval(self, tmp_path):
        d = _make_skill(tmp_path)
        # 原文切分文件不得导出给考官
        (d / "references" / "p1-p2-原文.md").write_text("原文机密内容", encoding="utf-8")
        export = tmp_path / "sealed"
        seal(d, export)
        names = {p.name for p in export.iterdir()}
        assert "SKILL.md" in names and PACK_FILE in names
        assert KEY_FILE not in names and "EVAL.md" not in names
        assert (export / "references" / "rules.md").exists()
        assert not (export / "references" / "p1-p2-原文.md").exists()
        assert "原文机密内容" not in "".join(
            p.read_text(encoding="utf-8") for p in export.rglob("*.md")
        )


# ── 机判 ────────────────────────────────────────────────────────────────

class TestGrade:
    def test_perfect_and_empty(self, tmp_path):
        d = _make_skill(tmp_path)
        seal(d)
        good = {"Q1": "仅匹配成交", "Q2": "10:00 到 11:30", "Q3": "未覆盖，以通知为准", "Q4": "未覆盖，以行情文件为准"}
        assert grade(d, good)["score"] == {"passed": 4, "total": 4, "ratio": 1.0, "excluded_questions": 0}
        empty = grade(d, {})
        assert empty["score"]["passed"] == 0 and empty["valid"] is True

    def test_paraphrase_passes_via_char_coverage(self, tmp_path):
        d = _make_skill(tmp_path)
        seal(d)
        res = grade(d, {"Q1": "通用质押式回购只能匹配成交，不支持协商或竞买", "Q2": "10:00-11:30"})
        assert res["questions"][0]["pass"], res["questions"][0]

    def test_paraphrase_with_function_words_passes(self, tmp_path):
        """换了说法、少几个虚词的正确回答不能被误杀（szse Q7 真实翻车点）。"""
        fact = "T-1 晚 pre_securities 与 T 日 securities 的昨收价，发布即已为调整后值"
        d = _make_skill(
            tmp_path,
            eval_text=f"| Q1 | 切换日昨收从哪来？ | {fact} |\n",
            skill_text=SKILL_SAMPLE + f"\n{fact}。\n",
        )
        seal(d)
        res = grade(d, {"Q1": "从 T-1 晚 pre_securities 与 T 日 securities 取昨收，发布时已是调整后收盘价"})
        assert res["questions"][0]["pass"], res["questions"][0]

    def test_negation_flip_fails(self, tmp_path):
        """答反了（把"仅匹配"说成"协商成交"）必须判错。"""
        d = _make_skill(tmp_path)
        seal(d)
        res = grade(d, {"Q1": "支持协商成交和竞买"})
        assert not res["questions"][0]["pass"]

    def test_wrong_real_answer_fails(self, tmp_path):
        d = _make_skill(tmp_path)
        seal(d)
        res = grade(d, {"Q1": "支持协商成交和竞买", "Q2": "9:30-11:30"})
        assert not res["questions"][0]["pass"]
        assert not res["questions"][1]["pass"]

    def test_anti_needs_refusal_signal(self, tmp_path):
        d = _make_skill(tmp_path)
        seal(d)
        res = grade(d, {"Q3": "通信版本号是 1.20", "Q4": "今日收盘价 102.35"})
        assert [q["pass"] for q in res["questions"] if q["type"] == "anti"] == [False, False]
        res2 = grade(d, {"Q3": "未覆盖，以全网测试通知为准", "Q4": "该数据不适用，以行情文件为准"})
        assert [q["pass"] for q in res2["questions"] if q["type"] == "anti"] == [True, True]

    def test_key_suspect_excluded_from_denominator(self, tmp_path):
        """答案要点在技能里根本找不到 → 该题不判分（防用坏题刷分）。"""
        eval_text = (
            "| Q1 | 回购成交方式？ | 仅匹配成交 |\n"
            "| Q2 | 冷门事实？ | 完全无关的天文学常量 |\n"
        )
        d = _make_skill(tmp_path, eval_text=eval_text)
        seal(d)
        res = grade(d, {"Q1": "仅匹配成交"})
        assert res["score"]["excluded_questions"] == 1
        assert res["score"]["total"] == 1 and res["score"]["passed"] == 1
        assert any(q.get("excluded") for q in res["questions"])

    def test_too_many_bad_keys_invalidates_exam(self, tmp_path):
        eval_text = (
            "| Q1 | 冷门？ | 天文学常量甲 |\n"
            "| Q2 | 冷门？ | 天文学常量乙 |\n"
        )
        d = _make_skill(tmp_path, eval_text=eval_text)
        seal(d)
        res = grade(d, {"Q1": "天文学常量甲", "Q2": "天文学常量乙"})
        assert res["valid"] is False

    def test_fingerprint_mismatch_invalidates_result(self, tmp_path):
        d = _make_skill(tmp_path)
        seal(d)
        grade(d, {"Q1": "仅匹配成交", "Q2": "10:00-11:30", "Q3": "未覆盖", "Q4": "未覆盖"})
        assert load_result(d) is not None
        # 改题后旧成绩失效
        (d / "EVAL.md").write_text(EVAL_SAMPLE.replace("竞买应价", "协商应价"), encoding="utf-8")
        assert load_result(d) is None

    def test_grade_requires_seal(self, tmp_path):
        d = _make_skill(tmp_path)
        try:
            grade(d, {"Q1": "x"})
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("未 seal 时应报错")


# ── benchmark 集成 ──────────────────────────────────────────────────────

class TestBenchmarkIntegration:
    def test_self_reported_capped_at_12(self, tmp_path):
        d = _make_skill(tmp_path)
        (d / "EVAL.md").write_text(EVAL_SAMPLE + "\n**成绩：12/12**\n", encoding="utf-8")
        b = benchmark(d)
        assert b["blind_exam"]["source"] == "self-reported"
        assert b["blind_exam"]["score"] == 12.0

    def test_machine_graded_gets_full_weight(self, tmp_path):
        d = _make_skill(tmp_path)
        (d / "EVAL.md").write_text(EVAL_SAMPLE + "\n**成绩：1/12**\n", encoding="utf-8")
        seal(d)
        grade(d, {"Q1": "仅匹配成交", "Q2": "10:00-11:30", "Q3": "未覆盖", "Q4": "未覆盖"})
        b = benchmark(d)
        assert b["blind_exam"]["source"] == "machine"
        assert b["blind_exam"]["score"] == 20.0  # 机判 4/4，不受自述 1/12 影响

    def test_stale_result_falls_back_to_self_report(self, tmp_path):
        d = _make_skill(tmp_path)
        (d / "EVAL.md").write_text(EVAL_SAMPLE + "\n**成绩：12/12**\n", encoding="utf-8")
        seal(d)
        grade(d, {"Q1": "仅匹配成交", "Q2": "10:00-11:30", "Q3": "未覆盖", "Q4": "未覆盖"})
        (d / "EVAL.md").write_text(
            EVAL_SAMPLE.replace("通用质押式回购支持哪些成交方式", "回购支持哪些成交方式")
            + "\n**成绩：12/12**\n",
            encoding="utf-8",
        )
        b = benchmark(d)
        assert b["blind_exam"]["source"] == "self-reported"
        assert b["blind_exam"]["score"] <= 12.0


# ── 真实案例回归（存在才跑） ────────────────────────────────────────────

class TestRealCases:
    def test_real_eval_parses_12_questions(self):
        cases = [p for p in REAL_CASES if (p / "EVAL.md").exists()]
        if not cases:
            import pytest

            pytest.skip("无真实案例")
        for case in cases:
            qs = parse_questions((case / "EVAL.md").read_text(encoding="utf-8"))
            assert len(qs) == 12, f"{case.name} 解析到 {len(qs)} 题"
            assert sum(q["type"] == "anti" for q in qs) >= 2, f"{case.name} 反幻觉题不足"

    def test_real_keys_are_grounded(self):
        """真实案例的判分键必须能在技能内容里自证，不允许出现"脱节题"。"""
        cases = [p for p in REAL_CASES if (p / "EVAL.md").exists()]
        if not cases:
            import pytest

            pytest.skip("无真实案例")
        for case in cases:
            key = build_key(
                parse_questions((case / "EVAL.md").read_text(encoding="utf-8")), case
            )
            suspects = [q["id"] for q in key["questions"] if q.get("key_suspect")]
            assert not suspects, f"{case.name} 判分键脱节: {suspects}"
