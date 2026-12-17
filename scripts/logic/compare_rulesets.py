
import json, subprocess, collections, pathlib
import yaml

def curl(args, timeout=120):
    out = subprocess.run(["curl","-s","-m",str(timeout)]+args, capture_output=True, text=True).stdout
    try: return json.loads(out or "{}")
    except Exception: return {"_raw": out[:200]}

login = curl(["-X","POST","http://localhost:8000/api/v1/auth/login","-H","Content-Type: application/json",
              "-H","X-Tenant-ID: tenant_jonex_demo","-d",'{"username":"admin","password":"admin123"}'])
token = (login.get("data") or {}).get("access_token","")
H = ["-H", f"Authorization: Bearer {token}", "-H","Content-Type: application/json"]
def logic(action, data):
    return curl(["-X","POST", f"http://localhost:8000/api/v1/logic-engine/{action}"]+H+["-d", json.dumps(data)])

# 手工包
hand = yaml.safe_load(open("deploy/config/logic/domains/food_label/rules.yaml", encoding="utf-8"))
hand_rules = hand.get("rules") or []
def hand_facts(rule):
    facts = set()
    for ev in rule.get("evidence") or []:
        if isinstance(ev, str): facts.add(ev)
    chk = rule.get("check") or {}
    for arg in chk.get("args") or []:
        if isinstance(arg, dict) and arg.get("fact"): facts.add(arg["fact"])
    for sub in chk.get("checks") or []:
        for arg in (sub.get("args") or []):
            if isinstance(arg, dict) and arg.get("fact"): facts.add(arg["fact"])
    return facts

hand_paths = set().union(*[hand_facts(r) for r in hand_rules]) if hand_rules else set()

rows = [("hand food_label", len(hand_rules), collections.Counter(r.get("action") for r in hand_rules), hand_paths)]
KB = "15671cd484614820b4f20a8ae3eeefe9"
for name, tag in (("GB7718-2025 预包装食品标签通则 v3", "GB7718"), ("GB28050-2025 预包装食品营养标签通则 v2", "GB28050"), ("食品标识监督管理办法 v2", "办法")):
    regs = logic("list_logic_regulations", {"knowledge_base_id": KB}).get("data") or []
    target = next((it for it in regs if it.get("name") == name), None)
    if not target:
        print("缺失:", name); continue
    detail = logic("get_logic_regulation", {"regulation_id": target["id"]}).get("data") or {}
    rules = detail.get("rules") or []
    paths = {ev for r in rules for ev in (r.get("evidence") or []) if isinstance(ev, str)}
    rows.append((tag, len(rules), collections.Counter(r.get("action") for r in rules), paths))

print("=== 规则数与 action 分布")
for label, count, actions, paths in rows:
    print(f"{label:14s} rules={count:3d}  actions={dict(actions)}  facts={len(paths)}")

def groups(paths):
    out = collections.Counter()
    for p in paths:
        out[".".join(p.split(".")[:2])] += 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1])[:8])

print("=== 事实分组分布")
for label, count, actions, paths in rows:
    print(f"{label:14s} {groups(paths)}")

extracted_paths = set().union(*[paths for label, _, _, paths in rows[1:]])
print("=== 覆盖对照（手工 vs 抽取三份合计）")
print("  手工独有（抽取没覆盖）:", sorted(hand_paths - extracted_paths)[:12], "共", len(hand_paths - extracted_paths))
print("  抽取独有（手工没有）:", sorted(extracted_paths - hand_paths)[:12], "共", len(extracted_paths - hand_paths))
print("  交集:", len(hand_paths & extracted_paths))

loose = sum(1 for label, _, actions, _ in rows[1:] for k, v in actions.items() if k == "manual_review")
strict = sum(1 for label, _, actions, _ in rows[1:] for k, v in actions.items() if k == "reject")
print("=== 抽取三份合计: reject", strict, "| manual_review", loose)
