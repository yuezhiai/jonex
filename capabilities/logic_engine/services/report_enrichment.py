"""审查报告读侧补全：规则出处、来源定位、文档分类、warnings。

只做读时拼装，不改 run 的 summary_json（账本原样）：
- decisions 补 rule_title / rule_content / rule_source_quote / rule_source_locator /
  regulation_name / regulation_file_name / source_locator / source_quote
- documents 补 classification（codes + names）/ warnings（skipped、证据不合格、低置信度、取值冲突）
"""
from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import text

LOW_CONFIDENCE = 0.9


def _line_number(content: str, quote: str) -> Optional[int]:
    if not content or not quote:
        return None
    index = content.find(quote)
    if index < 0:
        return None
    return content.count("\n", 0, index) + 1


def _rule_content(rule: dict) -> str:
    check = rule.get("check") if isinstance(rule.get("check"), dict) else {}
    predicate = str(check.get("predicate") or "").strip()
    args: list[str] = []
    for arg in check.get("args") or []:
        if not isinstance(arg, dict):
            continue
        if "fact" in arg:
            args.append(str(arg.get("fact")))
        elif "ref" in arg:
            args.append("ref:" + str(arg.get("ref")))
        elif "literal" in arg:
            args.append(json.dumps(arg.get("literal"), ensure_ascii=False))
    if predicate in ("all", "any", "not") and check.get("checks"):
        parts = [_rule_content({"check": item}) for item in check.get("checks") or []]
        return f"{predicate}(" + ", ".join(parts) + ")"
    return f"{predicate}({', '.join(args)})" if args else predicate


def _build_warnings(skipped: Any, observations: list[dict]) -> list[dict]:
    warnings: list[dict] = []
    for entry in skipped or []:
        if isinstance(entry, dict):
            path = str(entry.get("path") or "")
            message = str(entry.get("reason") or entry.get("message") or json.dumps(entry, ensure_ascii=False))
            warnings.append({
                "kind": "skipped_value",
                "path": path,
                "message": f"{path}: {message}" if path else message,
            })
        else:
            warnings.append({"kind": "skipped_value", "path": "", "message": str(entry)})
    values_by_path: dict[str, set[str]] = {}
    for entry in observations:
        path = entry["fact_path"]
        eligibility = entry.get("eligibility") or ""
        if eligibility and eligibility != "qualified":
            warnings.append({
                "kind": "unqualified",
                "path": path,
                "message": f"证据不合格：{path}（{entry.get('eligibility_reason') or eligibility}）",
            })
        confidence = entry.get("confidence")
        if isinstance(confidence, (int, float)) and confidence < LOW_CONFIDENCE:
            warnings.append({
                "kind": "low_confidence",
                "path": path,
                "message": f"低置信度：{path}（{float(confidence):.2f}）",
            })
        value = entry.get("value")
        if isinstance(value, (str, int, float, bool)) and str(value).strip():
            values_by_path.setdefault(path, set()).add(str(value))
    for path, values in values_by_path.items():
        if len(values) > 1:
            warnings.append({
                "kind": "conflict",
                "path": path,
                "message": f"事实取值冲突：{path} → " + " / ".join(sorted(values)),
            })
    return warnings


async def enrich_report(tenant_id: str, report: dict, *, session_cm) -> dict:
    summary = report.get("summary")
    if not isinstance(summary, dict):
        return report
    documents = summary.get("documents")
    if not isinstance(documents, list) or not documents:
        return report

    snapshot_id = str(report.get("snapshot_id") or "")
    batch_id = str(report.get("batch_id") or "")
    stats = summary.get("stats") if isinstance(summary.get("stats"), dict) else {}
    ruleset_hash = str(stats.get("ruleset_hash") or "")

    rules_by_id: dict[str, dict] = {}
    regulation_by_rule: dict[str, dict] = {}
    classification_by_doc: dict[str, dict] = {}
    observations_by_doc: dict[str, list[dict]] = {}
    parsed_texts: dict[str, str] = {}

    async with session_cm() as session:
        batch_row = (await session.execute(
            text("SELECT knowledge_base_id, scope FROM logic_engine.logic_batches "
                 " WHERE id = :bid AND tenant_id = :t"),
            {"bid": batch_id, "t": tenant_id},
        )).first()
        kb_id = str(batch_row[0]) if batch_row else ""
        scope = str(batch_row[1]) if batch_row else ""

        if kb_id and ruleset_hash:
            release = (await session.execute(
                text("SELECT ruleset_payload, source_manifest "
                     "  FROM logic_engine.logic_resolved_ruleset_releases "
                     " WHERE tenant_id = :t AND knowledge_base_id = :kb AND ruleset_hash = :h "
                     " LIMIT 1"),
                {"t": tenant_id, "kb": kb_id, "h": ruleset_hash},
            )).first()
            if release:
                payload = release[0] if isinstance(release[0], dict) else {}
                manifest = release[1] if isinstance(release[1], list) else []
                for rule in payload.get("rules") or []:
                    if isinstance(rule, dict) and rule.get("id"):
                        rules_by_id[str(rule["id"])] = rule
                regulation_ids = [
                    str(item.get("regulation_id")) for item in manifest
                    if isinstance(item, dict) and item.get("regulation_id")
                ]
                release_ids = [
                    str(item.get("release_id")) for item in manifest
                    if isinstance(item, dict) and item.get("release_id")
                ]
                regulations: dict[str, dict] = {}
                if regulation_ids:
                    rows = (await session.execute(
                        text("SELECT id, name, file_name FROM logic_engine.logic_regulations "
                             " WHERE id = ANY(:ids)"),
                        {"ids": regulation_ids},
                    )).all()
                    regulations = {
                        str(row[0]): {"id": str(row[0]), "name": str(row[1] or ""), "file_name": str(row[2] or "")}
                        for row in rows
                    }
                if release_ids:
                    rows = (await session.execute(
                        text("SELECT regulation_id, ruleset_payload FROM logic_engine.logic_regulation_releases "
                             " WHERE tenant_id = :t AND id = ANY(:ids)"),
                        {"t": tenant_id, "ids": release_ids},
                    )).all()
                    for row in rows:
                        regulation = regulations.get(str(row[0]))
                        if not regulation:
                            continue
                        release_payload = row[1] if isinstance(row[1], dict) else {}
                        for rule in release_payload.get("rules") or []:
                            if isinstance(rule, dict) and rule.get("id"):
                                regulation_by_rule[str(rule["id"])] = regulation

        if kb_id:
            rows = (await session.execute(
                text("SELECT document_id, category_codes, status "
                     "  FROM logic_engine.logic_document_classifications "
                     " WHERE tenant_id = :t AND knowledge_base_id = :kb AND scope = :s"),
                {"t": tenant_id, "kb": kb_id, "s": scope},
            )).all()
            if rows:
                name_rows = (await session.execute(
                    text("SELECT code, name FROM logic_engine.logic_document_categories "
                         " WHERE tenant_id = :t AND knowledge_base_id = :kb AND scope = :s"),
                    {"t": tenant_id, "kb": kb_id, "s": scope},
                )).all()
                category_names = {str(r[0]): str(r[1] or r[0]) for r in name_rows}
                for doc_id, codes, status in rows:
                    code_list = [str(code) for code in (codes or [])]
                    classification_by_doc[str(doc_id)] = {
                        "status": str(status or ""),
                        "codes": code_list,
                        "names": [category_names.get(code, code) for code in code_list],
                    }

        if snapshot_id:
            rows = (await session.execute(
                text("SELECT i.document_id, o.fact_path, o.normalized_value, o.confidence, "
                     "       o.eligibility, o.eligibility_reason, o.evidence_json, o.reader_profile_hash "
                     "  FROM logic_engine.logic_fact_observations o "
                     "  JOIN logic_engine.logic_review_inputs i ON i.id = o.document_input_id "
                     " WHERE o.snapshot_id = :sid"),
                {"sid": snapshot_id},
            )).all()
            for row in rows:
                evidence = row[6]
                if isinstance(evidence, str):
                    try:
                        evidence = json.loads(evidence)
                    except ValueError:
                        evidence = {}
                observations_by_doc.setdefault(str(row[0] or ""), []).append({
                    "fact_path": str(row[1] or ""),
                    "value": row[2],
                    "confidence": row[3],
                    "eligibility": str(row[4] or ""),
                    "eligibility_reason": str(row[5] or ""),
                    "evidence": evidence if isinstance(evidence, dict) else {},
                    "reader": str(row[7] or ""),
                })

        document_ids = [str(doc.get("document_id")) for doc in documents if isinstance(doc, dict) and doc.get("document_id")]
        if document_ids:
            rows = (await session.execute(
                text("SELECT id, parsed_text FROM logic_engine.knowledge_documents WHERE id = ANY(:ids)"),
                {"ids": document_ids},
            )).all()
            parsed_texts = {str(row[0]): str(row[1] or "") for row in rows}

    enriched_docs: list[dict] = []
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        item = dict(doc)
        document_id = str(item.get("document_id") or "")
        observations = observations_by_doc.get(document_id) or []
        parsed_text = parsed_texts.get(document_id) or ""

        classification = classification_by_doc.get(document_id) or {"status": "missing", "codes": [], "names": []}
        item["classification"] = classification
        item["category_codes"] = list(classification.get("codes") or [])
        item["category_names"] = list(classification.get("names") or [])
        item["warnings"] = _build_warnings(item.get("skipped_values"), observations)

        observation_by_path: dict[str, dict] = {}
        for entry in observations:
            observation_by_path.setdefault(entry["fact_path"], entry)

        decisions: list[dict] = []
        for decision in item.get("decisions") or []:
            if not isinstance(decision, dict):
                continue
            entry = dict(decision)
            rule_id = str(entry.get("rule_id") or "")
            rule = rules_by_id.get(rule_id)
            if rule:
                entry["rule_title"] = str(rule.get("title") or rule_id)
                entry["rule_content"] = _rule_content(rule)
                source = rule.get("rule_source") if isinstance(rule.get("rule_source"), dict) else {}
                entry["rule_source_quote"] = str(source.get("quote") or "")
                entry["rule_source_locator"] = str(source.get("locator") or "")
            regulation = regulation_by_rule.get(rule_id)
            if regulation:
                entry["regulation_id"] = regulation["id"]
                entry["regulation_name"] = regulation["name"]
                entry["regulation_file_name"] = regulation["file_name"]
            for path in entry.get("used_facts") or []:
                observation = observation_by_path.get(str(path))
                if not observation:
                    continue
                locator = observation.get("evidence", {}).get("locator") or {}
                span = locator.get("text_span") if isinstance(locator, dict) else None
                quote = str((span or {}).get("quote") or "")
                if not quote:
                    continue
                entry["source_quote"] = quote
                line = _line_number(parsed_text, quote)
                entry["source_locator"] = f"第 {line} 行" if line else ""
                break
            decisions.append(entry)
        item["decisions"] = decisions
        enriched_docs.append(item)

    return {**report, "summary": {**summary, "documents": enriched_docs}}
