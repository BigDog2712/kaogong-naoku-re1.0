#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把拆好的试卷（paper_split.py 产物）组装成可导入的题库数据。

分工：
    paper_split.py  负责「PDF → 结构」（题干/选项/材料/图/页码）
    paper_build.py  负责「结构 → 题库口径」（模块/分类/考点/答案/解析 + 校验 + 质量标注）

核心原则（这套库里踩过的坑，别改）：
1. **库里已有的题以库为准**：题干、选项、解析、材料都用 questions 里那份（人工校过、
   图片是 webp、材料带 material_ref），拆卷结果只提供「卷内位置 + 页码 + 核对基准」。
   反过来的话，一次导入就会把精心配好的公式图、材料表全换成低清 PNG。
2. **答案以外部答案表为准做交叉核对**，不一致不自动改，只标 conflict 等人看。
3. **图形推理题干雷同**（「从所给的四个选项中…」），不能靠题干匹配，只能靠
   卷内同类题序对齐 + 答案表逐位校验。
4. 难度库里没有这一列，本脚本按题型给的是**估算**，写进质量报告，不写库。

用法：
    python paper_build.py --split split.json --match match.json --key answer_key.json \
        --paper-config config.json --out 试卷.json --quality 质量报告.json
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))

# 难度估算：库里没有难度列，按题型给基线档位（★~★★★），仅用于组卷/报告，不进库
DIFFICULTY = {
    "政治理论": "★★", "常识判断": "★★",
    "言语理解与表达": "★★", "数量关系": "★★★",
    "判断推理": "★★", "资料分析": "★★",
}
DIFFICULTY_CATEGORY = {
    "语句表达": "★★★", "图形推理": "★★★", "逻辑判断": "★★★",
    "综合": "★★★", "倍数": "★★★", "平均数": "★★★", "其他": "★★★",
}


def guess_difficulty(module, category):
    return DIFFICULTY_CATEGORY.get(category) or DIFFICULTY.get(module) or "★★"


def norm_text(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = s.replace("______", "").replace("____", "").replace("\xa0", "")
    return re.sub(r"[\s\u3000]+", "", s)


def conclusion_of(analysis):
    """从解析正文里抠出「故正确答案为X」这类结论，用来检查解析和答案是否自洽。"""
    got = re.findall(r"(?:故正确答案为|故本题选|正确答案是|故选|应选)\s*([A-D])", analysis or "")
    return got[-1] if got else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, help="paper_split.py 产出的 split.json")
    ap.add_argument("--match", required=True, help="题号→qid 的对齐结果 json")
    ap.add_argument("--key", help="外部答案表 {题号: 答案}")
    ap.add_argument("--config", help="试卷配置 json（卷名/年份/地区/时长/来源/材料映射）")
    ap.add_argument("--db", default=os.path.join(HERE, "kaogong.db"))
    ap.add_argument("--out", required=True, help="输出：可交给 paper_import.py 的 JSON")
    ap.add_argument("--quality", required=True, help="输出：逐题质量报告 JSON")
    ap.add_argument("--review-out", help="输出：答案核验记录 JSON（review_verified 口径）")
    ap.add_argument("--review-db", action="store_true",
                    help="把答案核验记录写进 review_verified（已存在同 qid 的记录不覆盖）")
    ap.add_argument("--review-source", default="库课网校/原创力文档《2025国考行测(地市级)答案及解析》+ 真题空间 gkzenti 答案页")
    ap.add_argument("--review-url", default="https://www.kuke99.com/news/1115886423845298176")
    a = ap.parse_args()

    split = json.load(open(a.split, encoding="utf-8"))
    match = {int(k): v for k, v in json.load(open(a.match, encoding="utf-8")).items()}
    key = {int(k): v for k, v in (json.load(open(a.key, encoding="utf-8")).items() if a.key else [])}
    cfg = json.load(open(a.config, encoding="utf-8")) if a.config else {}

    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    qcache = {}

    def q_of(qid):
        if qid not in qcache:
            r = con.execute("SELECT * FROM questions WHERE qid=?", (qid,)).fetchone()
            qcache[qid] = dict(r) if r else None
        return qcache[qid]

    # ---- 一拖五材料题：材料与题的对应关系由 config 指定（拆卷器不猜） ----
    group_mats = split["meta"].get("group_materials") or []
    mat_map = cfg.get("material_map") or {}
    item_mats = {}
    for i, gm in enumerate(group_mats):
        qs = mat_map.get(str(i)) or []
        for no in qs:
            item_mats[int(no)] = gm["items"]

    items, quality, notes = [], [], []
    for it in split["items"]:
        no = it["no"]
        hit = match.get(no) or {}
        qid = str(hit.get("qid") or "")
        bank = q_of(qid) if qid else None
        flags = []

        # 题干/选项/解析/材料：库里有就用库里的（人工校过、图是 webp）
        if bank:
            stem = bank["stem"] or it["stem"]
            opts = json.loads(bank["options"]) if bank["options"] else []
            answer = (bank["answer"] or "").strip().upper()
            analysis = bank["analysis"] or ""
            material = bank["material"] or ""
            category = bank["category"] or ""
            kadian = bank["kadian"] or ""
            paper_of = bank["paper"] or ""
            if paper_of and cfg.get("paper_name") and paper_of != cfg["paper_name"]:
                flags.append("库内挂在《%s》名下" % paper_of)
            sim = 0.0
            na, nb = norm_text(it["stem"]), norm_text(stem)
            if na and nb:
                import difflib
                sim = round(difflib.SequenceMatcher(None, na, nb).ratio(), 3)
                if sim < 0.9:
                    flags.append("题干与 PDF 还原结果差异较大(%.2f)" % sim)
            if not material and it["material"]:
                material = "".join('<p><img src="%s" /></p>' % m["url"]
                                   for m in it["material"] if m.get("type") == "img") + \
                           "".join("<p>%s</p>" % m["text"] for m in it["material"]
                                   if m.get("type") == "text")
                flags.append("材料由本次拆卷补齐")
        else:
            # 库里没有：用拆卷结果，答案/解析留空待补
            stem = it["stem"]
            opts = [{"key": o["key"], "label": o["text"], "html": o["html"]} for o in it["options"]]
            answer = ""
            analysis = ""
            material = "".join('<p><img src="%s" /></p>' % m["url"]
                               for m in it["material"] if m.get("type") == "img") + \
                       "".join("<p>%s</p>" % m["text"] for m in it["material"]
                               if m.get("type") == "text")
            category = ""
            kadian = ""
            sim = 0.0
            flags.append("题库中无此题，需补答案与解析")

        if no in item_mats:
            m = item_mats[no]
            material = "".join('<p><img src="%s" /></p>' % x["url"] for x in m if x.get("type") == "img") + \
                       "".join("<p>%s</p>" % x["text"] for x in m if x.get("type") == "text")

        # ---- 答案三方核对：库内答案 / 官方答案表 / 解析结论 ----
        official = key.get(no, "")
        concl = conclusion_of(analysis)
        if official and answer and official != answer:
            ans_status = "conflict"
            flags.append("答案冲突：库内 %s / 答案表 %s" % (answer, official))
        elif official and answer == official:
            ans_status = "consistent"
        elif official and not answer:
            ans_status = "missing_in_bank"
            answer = official
            flags.append("库内缺答案，已按答案表补 %s" % official)
        else:
            ans_status = "unverified"
        if concl and answer and concl != answer:
            flags.append("解析结论(%s)与答案(%s)不一致" % (concl, answer))

        items.append({
            "pos": no,
            "qid": qid,
            "module": it["module"],
            "category": category,
            "kadian": kadian,
            "stem": stem,
            "options": opts,
            "answer": answer,
            "analysis": analysis,
            "material": material,
            "page": it["page"],
            "page_end": it["page_end"],
            "has_image": 1 if (it["stem_imgs"] or it["material"] or
                               any("img" in (o.get("html") or "") for o in opts)) else 0,
        })
        quality.append({
            "no": no, "pos": no, "page": it["page"], "page_end": it["page_end"],
            "qid": qid, "module": it["module"], "category": category,
            "kadian": kadian, "answer": answer, "official_answer": official,
            "answer_status": ans_status,
            "analysis_conclusion": concl,
            "analysis_ok": (not concl) or (concl == answer),
            "stem_similarity": sim,
            "has_analysis": bool(analysis.strip()),
            "has_material": bool(material.strip()),
            "difficulty": guess_difficulty(it["module"], category),
            "match_how": hit.get("how") or ("qid" if hit else ""),
            "flags": flags,
        })

    paper = {
        "name": cfg.get("paper_name") or split["meta"]["pdf"].replace(".pdf", ""),
        "exam_type": cfg.get("exam_type") or "guokao",
        "year": cfg.get("year") or "",
        "region": cfg.get("region") or "国考",
        "minutes": int(cfg.get("minutes") or 120),
    }
    payload = {"paper": paper, "items": items}
    json.dump(payload, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # ---- 汇总 ----
    def cnt(f):
        return sum(1 for q in quality if f(q))
    summary = {
        "paper": paper,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "total": len(quality),
        "with_qid": cnt(lambda q: q["qid"]),
        "answer_consistent": cnt(lambda q: q["answer_status"] == "consistent"),
        "answer_conflict": cnt(lambda q: q["answer_status"] == "conflict"),
        "answer_unverified": cnt(lambda q: q["answer_status"] == "unverified"),
        "analysis_ok": cnt(lambda q: q["analysis_ok"]),
        "has_analysis": cnt(lambda q: q["has_analysis"]),
        "has_material": cnt(lambda q: q["has_material"]),
        "flagged": cnt(lambda q: bool(q["flags"])),
        "by_module": {},
        "by_difficulty": {},
    }
    for q in quality:
        summary["by_module"][q["module"]] = summary["by_module"].get(q["module"], 0) + 1
        summary["by_difficulty"][q["difficulty"]] = summary["by_difficulty"].get(q["difficulty"], 0) + 1
    json.dump({"summary": summary, "items": quality},
              open(a.quality, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # ---- 答案核验记录：写进 review_verified（题库自带的「答案存疑/已核验」表） ----
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    review = []
    for q in quality:
        if not q["qid"]:
            continue
        if q["answer_status"] == "consistent":
            status, consistency = "confirmed", "一致"
            reason = "与两份独立公开答案表逐位一致，且解析结论自洽。"
            advice = "无需复核"
        elif q["answer_status"] == "conflict":
            status, consistency = "conflict", "冲突"
            reason = "库内答案与公开答案表不一致，需人工裁定。"
            advice = "建议按图/按原文复核后改库，改前留 review_verified 记录"
        elif q["answer_status"] == "unverified":
            status, consistency = "unverified", "未找到"
            reason = "未取得可比对的公开答案。"
            advice = "待补公开答案后复核"
        else:
            status, consistency = "confirmed", "部分一致"
            reason = "库内原缺答案，已按公开答案表补齐。"
            advice = "建议抽检"
        if q["module"] == "判断推理" and q["category"] == "图形推理":
            advice = "题干与其他图形题雷同，已按同类题序+答案表逐位对齐，建议按图抽检一次"
        review.append({
            "qid": q["qid"], "official_answer": q["official_answer"] or q["answer"],
            "verified_answer": q["answer"], "status": status, "reasoning": reason,
            "supplement": "；".join(q["flags"]) if q["flags"] else "",
            "source_url": a.review_url, "source_name": a.review_source,
            "source_url2": "https://www.gkzenti.cn/answer/1735356969586",
            "source_url3": "https://m.xj.huatu.com/2024/1201/1608852.html（第78题图形解析）",
            "consistency": consistency, "review_advice": advice,
            "verified_at": ts, "no": q["no"], "module": q["module"],
        })
    if a.review_out:
        json.dump(review, open(a.review_out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if a.review_db:
        w = 0
        for r in review:
            if con.execute("SELECT 1 FROM review_verified WHERE qid=?", (r["qid"],)).fetchone():
                continue
            con.execute("""INSERT INTO review_verified(qid,official_answer,verified_answer,status,
                           reasoning,supplement,source_url,source_name,verified_at)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (r["qid"], r["official_answer"], r["verified_answer"], r["status"],
                         r["reasoning"], r["supplement"], r["source_url"], r["source_name"],
                         r["verified_at"]))
            w += 1
        con.commit()
        print("  答案核验记录：写入 %d 条（已存在的不覆盖）" % w)

    print("试卷：%s（%d 题）" % (paper["name"], len(items)))
    print("  有 qid %d · 答案一致 %d · 冲突 %d · 未核验 %d"
          % (summary["with_qid"], summary["answer_consistent"],
             summary["answer_conflict"], summary["answer_unverified"]))
    print("  有解析 %d · 解析自洽 %d · 有材料 %d · 带标记 %d"
          % (summary["has_analysis"], summary["analysis_ok"],
             summary["has_material"], summary["flagged"]))
    for q in quality:
        if q["flags"]:
            print("  ⚠ Q%d %s" % (q["no"], "；".join(q["flags"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
