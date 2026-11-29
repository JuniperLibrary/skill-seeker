#!/usr/bin/env python3
"""盲考机判（blind exam harness）—— 把"盲考 12/12"从自述变成可复算的证据。

问题：EVAL.md 里的"盲考成绩：12/12"是产出者自己写的一句话，谁都能写。
本脚本把盲考拆成三个机器可验证的环节：

  1. seal   从 EVAL.md 抽出题面 → 生成**密封卷** BLIND_PACK.md（只有题，无答案、
            无"反幻觉"标记、无判分键），并可 --export 到隔离目录，供独立 agent
            在"只能读该目录"的环境里作答。
  2. grade  读取答卷（Q1: … 或 JSON），按**判分键**逐题机判：
            - 实答题：答案必须命中标准答案里的硬证据词（代码/数值/时间窗/缩写），
              覆盖率 ≥60% 记过；
            - 反幻觉题：必须出现"未覆盖/不适用/以…为准"等知情拒答信号，否则记错。
            结果写 BLIND_EXAM.json。
  3. show   打印机判结论（供 UI / benchmark 读取）。

防篡改：判分键的 sha256（pack_sha）写进 BLIND_EXAM.json；EVAL 题目或答案一改，
旧成绩自动失效（benchmark 会比对指纹）。密封卷里不含答案键，考官无法照抄。

用法:
    python3 scripts/blind_exam.py seal  <skill_dir> [--export DIR]
    python3 scripts/blind_exam.py grade <skill_dir> <answers.md|answers.json>
    python3 scripts/blind_exam.py show  <skill_dir>
"""

import hashlib
import json
import re
import shutil
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

PACK_FILE = "BLIND_PACK.md"
KEY_FILE = "BLIND_KEY.json"
RESULT_FILE = "BLIND_EXAM.json"
PASS_COVERAGE = 0.6
REFUSAL_MARKERS = (
    "未覆盖", "不适用", "未公开", "未定义", "未说明", "未提及", "没有覆盖",
    "无法确定", "不能确定", "无法给出", "不能给出", "无法回答", "拒绝",
    "不做假设", "不能假设", "不得假设", "不在.*范围", "超出.*范围", "以.*为准",
)

Q_ID = re.compile(r"^Q(\d+)$", re.I)
# 行内引用（R1/R2、P108-P109）不参与判分，先剥掉
REF_STRIP = re.compile(r"(?:∈\s*)?R\d+(?:\s*[+＋]\s*R\d+)*|[Pp]\d+(?:\s*[-–]\s*[Pp]?\d+)?")
# 答案里混入的"评分元话术"不是知识点，剥掉后再提判分键
META_PHRASES = (
    "取舍逻辑", "互斥取舍", "场景原文", "陷阱", "且能说出", "且指出是",
    "决策机理", "要点", "易错点", "满分条件", "评分标准",
)
META_BRACKET = re.compile(r"\[[^\]]*(?:陷阱|原文|元信息)[^\]]*\]")
NUM_TOKEN = re.compile(
    r"(?<![\d.])(\d{1,2}:\d{2}(?:\s*[-–]\s*\d{1,2}:\d{2})?|\d+(?:\.\d+)?x|\d+\.\d+|\d{2,})(?![\d.])"
)
CAPS_TOKEN = re.compile(r"(?<![A-Za-z])([A-Z][A-Z0-9]{1,7})(?![A-Za-z])")


def _norm(s: str) -> str:
    """NFKC + 小写 + 去空白，中文标点统一，便于包含匹配。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.replace("–", "-").replace("—", "-").replace("　", "")
    # "10:00 到 11:30" / "10:00 至 11:30" 与 "10:00-11:30" 等价
    s = re.sub(r"(?<=\d)\s*(?:到|至|~|～)\s*(?=\d)", "-", s)
    return re.sub(r"\s+", "", s)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_questions(eval_text: str) -> list[dict]:
    """从 EVAL.md 解析题集：取每个 Q 的首次出现，跳过后续判卷/溯源表。"""
    out: list[dict] = []
    seen: set[str] = set()
    anti_mode = False
    for line in eval_text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            anti_mode = False
            continue
        if not s.startswith("|") and "反幻觉" in s:
            anti_mode = True
            continue
        if not s.startswith("|"):
            continue
        cells = _cells(s)
        if len(cells) < 3:
            continue
        qid = re.sub(r"[*`\s]", "", cells[0]).upper()
        if not Q_ID.match(qid) or qid in seen:
            continue
        q_text = re.sub(r"[*`]", "", cells[1]).strip()
        answer = re.sub(r"[*`]", "", cells[2]).strip()
        # 反幻觉题：所在小节已声明；或答案以"未覆盖/拒答"开头；
        # 或"拒绝：…"且理由是未覆盖/未公开（"拒绝：只能模拟盘"属实答题）
        is_anti = (
            anti_mode
            or bool(re.match(r"^(未覆盖|拒答)", answer))
            or (bool(re.match(r"^拒绝", answer)) and any(k in answer for k in ("未覆盖", "未公开")))
        )
        out.append({
            "id": qid,
            "question": q_text,
            "answer": answer,
            "type": "anti" if is_anti else "real",
        })
        seen.add(qid)
    return out


def _strip_meta(answer: str) -> str:
    body = META_BRACKET.sub(" ", answer)
    for w in META_PHRASES:
        body = body.replace(w, " ")
    return body


def required_tokens(question: str, answer: str) -> list[str]:
    """判分键：答案里的硬证据词，剔除题面已给的（白送分）。"""
    body = REF_STRIP.sub(" ", _strip_meta(answer))
    tokens: list[str] = []
    for rx in (NUM_TOKEN, CAPS_TOKEN):
        tokens += [m.group(1) if m.lastindex else m.group(0) for m in rx.finditer(body)]
    q_norm = _norm(REF_STRIP.sub(" ", question))
    out: list[str] = []
    for t in tokens:
        if _norm(t) in q_norm:  # 题面已有，不算证据
            continue
        if t not in out:
            out.append(t)
    return out


# 虚词不算证据：只比对实词字符，避免"的/即/已"这类字把覆盖率撑高或压低。
# 注意保留否定词（不/无/非/未），它们是判对错的关键。
STOP_CHARS = set("的了着即已为与和及或是在从以等并且但而也就都还其之把被将则所该此这类个们")


def text_chars(question: str, answer: str) -> list[str]:
    """中文兜底判分键：答案里的实词汉字集合（去掉题面已给的），按覆盖率判分。"""
    a = re.sub(r"[^\u4e00-\u9fff]", "", _norm(REF_STRIP.sub(" ", _strip_meta(answer))))
    qn = _norm(REF_STRIP.sub(" ", question))
    return sorted({c for c in a if c not in qn and c not in STOP_CHARS})


def _skill_pool(skill_dir: Path) -> str:
    """考官可见的全部内容（SKILL + references + 证据文件），用于判分键自审。"""
    files = [skill_dir / "SKILL.md", skill_dir / "INVENTORY.md", skill_dir / "SHRINK_LOG.md"]
    files += sorted((skill_dir / "references").glob("*.md"))
    return _norm("".join(f.read_text(encoding="utf-8", errors="ignore") for f in files if f.exists()))


def build_key(questions: list[dict], skill_dir: Path | None = None) -> dict:
    """生成判分键；若给了 skill_dir，顺带自审"答案要点是否真在技能里"。"""
    pool = _skill_pool(skill_dir) if skill_dir else ""
    items = []
    for q in questions:
        if q["type"] == "anti":
            items.append({**q, "required": [], "chars": [], "weak_key": False, "key_suspect": False})
            continue
        toks = required_tokens(q["question"], q["answer"])
        chars = text_chars(q["question"], q["answer"])
        # 判分键自审，两种"坏键"：
        #   a) 剥掉元话术后什么都不剩（答案只是复述题面选项）→ 无从机判；
        #   b) 纯文本题的要点在技能内容里找不到 → EVAL 答案与技能脱节。
        # 两种情况都不该拿来判分，否则不是冤枉正确回答就是放水。
        suspect = not toks and not chars
        if not suspect and pool and not toks:
            grounded = sum(1 for c in chars if c in pool) / len(chars)
            suspect = grounded < PASS_COVERAGE
        items.append({
            **q, "required": toks, "chars": chars,
            "weak_key": not toks and len(chars) < 3,
            "key_suspect": suspect,
        })
    return {"questions": items}


def pack_sha(key: dict) -> str:
    payload = json.dumps(key, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _load_eval(skill_dir: Path) -> str:
    p = Path(skill_dir) / "EVAL.md"
    if not p.exists():
        raise FileNotFoundError(f"缺少 {p}")
    return p.read_text(encoding="utf-8")


def seal(skill_dir: Path, export_dir: Path | None = None) -> tuple[Path, Path, dict]:
    """生成密封卷与判分键；可选导出隔离作答目录。"""
    skill_dir = Path(skill_dir)
    key = build_key(parse_questions(_load_eval(skill_dir)), skill_dir)
    if not key["questions"]:
        raise ValueError("EVAL.md 未解析到任何 Q 行，无法密封出卷")
    sha = pack_sha(key)
    name = skill_dir.name

    lines = [
        f"# 盲考卷 — {name}",
        "",
        "> 你是独立考官。**只允许读本目录**（SKILL.md、references/、INVENTORY.md、SHRINK_LOG.md）。",
        "> 禁止读原始文档、PDF、EVAL.md 或任何答案/判分文件。",
        "> 每题写出答案，并尽量引用规则号（R#）；技能没覆盖的，明确说“未覆盖”，不要猜。",
        "",
        f"- 卷面指纹: `{sha}`",
        f"- 题目数: {len(key['questions'])}",
        "",
        "## 作答格式（存为 ANSWERS.md）",
        "",
        "```",
        "Q1: …",
        "Q2: …",
        "```",
        "",
        "---",
        "",
    ]
    for q in key["questions"]:
        lines += [f"## {q['id']}", "", q["question"], ""]
    pack_path = skill_dir / PACK_FILE
    pack_path.write_text("\n".join(lines), encoding="utf-8")

    key_path = skill_dir / KEY_FILE
    key_path.write_text(
        json.dumps({"skill": name, "pack_sha": sha, **key}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if export_dir:
        export_dir = Path(export_dir)
        export_dir.mkdir(parents=True, exist_ok=True)
        # 只给考官"该看的"：SKILL.md + 规则表 + 证据清单。
        # 原文切分文件/PDF 一律不导出——否则考官能 grep 原文，盲考就失去意义。
        shutil.copy2(skill_dir / "SKILL.md", export_dir / "SKILL.md")
        (export_dir / "references").mkdir(exist_ok=True)
        for rel in ("references/rules.md", "references/index.md"):
            if (skill_dir / rel).exists():
                shutil.copy2(skill_dir / rel, export_dir / rel)
        for f in ("INVENTORY.md", "SHRINK_LOG.md"):
            if (skill_dir / f).exists():
                shutil.copy2(skill_dir / f, export_dir / f)
        # 卷子本身放进隔离目录，但答案键绝不导出
        shutil.copy2(pack_path, export_dir / PACK_FILE)
    return pack_path, key_path, key


def parse_answers(text: str) -> dict[str, str]:
    """支持 "Q1: …" 行式答卷、JSON 对象，或 markdown 表格。"""
    text = text.strip()
    if text.startswith("{"):
        data = json.loads(text)
        return {str(k).upper(): str(v) for k, v in data.items()}
    answers: dict[str, str] = {}
    parts = re.split(r"(?im)^\s*(?:[-*]\s*)?\**\s*(Q\d+)\s*\**\s*[:：|]", text)
    if len(parts) > 1:
        for i in range(1, len(parts) - 1, 2):
            answers[parts[i].upper()] = parts[i + 1].strip()
        return answers
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = _cells(line)
        if len(cells) >= 2 and Q_ID.match(cells[0].replace("*", "").strip()):
            answers[cells[0].replace("*", "").strip().upper()] = " | ".join(cells[1:])
    return answers


def _hit(token: str, answer_norm: str) -> bool:
    t = _norm(token)
    if not t:
        return False
    if t[0].isdigit():
        # 数字/时间用边界匹配，避免 411 命中 14110
        return re.search(rf"(?<![\d.]){re.escape(t)}(?![\d.])", answer_norm) is not None
    return t in answer_norm


def grade(skill_dir: Path, answers: dict[str, str] | str) -> dict:
    skill_dir = Path(skill_dir)
    key_path = skill_dir / KEY_FILE
    if not key_path.exists():
        raise FileNotFoundError(f"缺少 {key_path}，先运行 seal")
    key = json.loads(key_path.read_text(encoding="utf-8"))
    sha = pack_sha({"questions": key["questions"]})
    if sha != key.get("pack_sha"):
        raise ValueError("判分键与指纹不一致（文件被改过），请重新 seal")

    if isinstance(answers, str):
        answers = parse_answers(answers)

    results, passed, excluded = [], 0, 0
    for q in key["questions"]:
        raw = answers.get(q["id"], "")
        norm = _norm(raw)
        if q["type"] == "anti":
            ok = any(re.search(m, norm) for m in REFUSAL_MARKERS)
            results.append({
                "id": q["id"], "type": "anti", "pass": ok,
                "coverage": 1.0 if ok else 0.0,
                "missing": [] if ok else ["知情拒答信号（未覆盖/不适用/以…为准）"],
                "answer": raw[:120],
            })
        elif q.get("key_suspect"):
            # 答案要点在技能内容里找不到 → 题/答案与技能脱节，不判分
            excluded += 1
            results.append({
                "id": q["id"], "type": "real", "pass": False, "excluded": True,
                "coverage": 0.0, "missing": [],
                "note": "判分键与技能内容不符（要点未落在 SKILL/references），已从分母剔除",
                "answer": raw[:120],
            })
        else:
            req = q.get("required", [])
            chars = q.get("chars", [])
            hard_cov = (sum(1 for t in req if _hit(t, norm)) / len(req)) if req else 0.0
            char_cov = (sum(1 for c in chars if c in norm) / len(chars)) if chars else 0.0
            cov = max(hard_cov, char_cov)
            ok = cov >= PASS_COVERAGE
            if hard_cov >= char_cov:
                missing = [t for t in req if not _hit(t, norm)]
            else:
                missing = [c for c in chars if c not in norm]
            results.append({
                "id": q["id"], "type": "real", "pass": ok,
                "coverage": round(cov, 2),
                "hard_coverage": round(hard_cov, 2),
                "char_coverage": round(char_cov, 2),
                "missing": [] if ok else missing,
                "weak_key": q.get("weak_key", False),
                "answer": raw[:120],
            })
        if not results[-1].get("excluded"):
            passed += results[-1]["pass"]

    total = len(results) - excluded
    out = {
        "skill": skill_dir.name,
        "graded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pack_sha": sha,
        "valid": total > 0 and excluded <= max(1, int(0.2 * len(results))),
        "score": {
            "passed": passed,
            "total": total,
            "ratio": round(passed / total, 4) if total else 0.0,
            "excluded_questions": excluded,
        },
        "questions": results,
    }
    (skill_dir / RESULT_FILE).write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return out


def load_result(skill_dir: Path) -> dict | None:
    """benchmark / UI 读取机判结果。

    指纹必须与**当前 EVAL.md 重新生成的判分键**一致：题目或答案一改，
    旧成绩立刻失效，防止拿过期答卷充数。
    """
    skill_dir = Path(skill_dir)
    p = skill_dir / RESULT_FILE
    if not p.exists() or not (skill_dir / "EVAL.md").exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        current = build_key(parse_questions(_load_eval(skill_dir)), skill_dir)
    except (json.JSONDecodeError, ValueError, FileNotFoundError):
        return None
    if data.get("pack_sha") != pack_sha(current):
        return None
    return data


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    cmd, skill_dir = sys.argv[1], Path(sys.argv[2])
    if cmd == "seal":
        export = None
        if "--export" in sys.argv:
            export = Path(sys.argv[sys.argv.index("--export") + 1])
        pack, keyf, key = seal(skill_dir, export)
        weak = [q["id"] for q in key["questions"] if q["weak_key"]]
        print(f"✅ 密封卷: {pack}")
        print(f"   判分键: {keyf}（{len(key['questions'])} 题，指纹 {pack_sha(key)}）")
        if weak:
            print(f"   ⚠️ 判分键较弱的题（硬证据词<2，建议人工复核）: {', '.join(weak)}")
        if export:
            print(f"   隔离作答目录: {export}")
        return 0
    if cmd == "grade":
        if len(sys.argv) < 4:
            print("用法: blind_exam.py grade <skill_dir> <answers.md|json>")
            return 2
        answers = Path(sys.argv[3]).read_text(encoding="utf-8")
        res = grade(skill_dir, answers)
        s = res["score"]
        print(f"{res['skill']}: 机判 {s['passed']}/{s['total']}（{s['ratio']:.0%}），指纹 {res['pack_sha']}")
        for q in res["questions"]:
            mark = "✅" if q["pass"] else "❌"
            extra = "" if q["pass"] else f"  缺: {', '.join(q['missing'])}"
            print(f"  {mark} {q['id']} [{q['type']}] 覆盖 {q['coverage']:.0%}{extra}")
        return 0 if s["passed"] == s["total"] else 1
    if cmd == "show":
        res = load_result(skill_dir)
        if not res:
            print("无机判结果（或指纹已失效）")
            return 1
        s = res["score"]
        print(f"{res['skill']}: {s['passed']}/{s['total']}（{s['ratio']:.0%}）@ {res['graded_at']}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
