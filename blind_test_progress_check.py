# -*- coding: utf-8 -*-
"""
盲测完成情况校验脚本
读取当月验收表，检查：
1. 整体覆盖进度（谁的还没做完，快到月底时会加重语气提醒）
2. 每个被打标的发布日期，对应用例的抽检完成度

需要 GitHub Actions Secrets：
- FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI
- BEEHIVE_WEBHOOK_MANGCE   （验收群的【盲测】机器人，跟截图校验同一个）
"""

import requests
import os
import json
from collections import defaultdict
from beehive_people import mention, beehive_id, beehive_send
from datetime import datetime, timezone, timedelta
import calendar
from blind_test_registry import month_table

BEIJING_TZ = timezone(timedelta(hours=8))

STATE_FILE = "blind_test_state.json"


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

# 周六周日不发进度提醒（.yml 的 cron 已经限定周一到周五，这里再兜一层，
# 防止 GitHub Actions 延迟跨天把周五的任务拖到周六才跑）。手动触发时传 FORCE_SEND=true 可强制发送
FORCE_SEND = os.environ.get("FORCE_SEND", "").strip().lower() == "true"
LATE_FRIDAY_CUTOFF_HOUR = 18

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]
BEEHIVE_WEBHOOK = os.environ["BEEHIVE_WEBHOOK_MANGCE"]
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() == "true"

# 当月验收表所在的 Base，2026-12 起一个月一个，运行时从索引表取（见 blind_test_registry.py）。
# 不要再写死 token；main() 里 month_table() 赋值之后，下面的调用点照常用这个名字。
BLIND_TEST_APP_TOKEN = None

# 节点更新总表：用来把发布日期换算成"本月第几次发版"
NODE_APP_TOKEN = "IC7ObBQ2ya2H4FsqT3ocPreYned"
NODE_TABLE_ID = "tblSDaRAkltfVtx6"
FIELD_NODE_VERSION = "版本号"
FIELD_NODE_RELEASE_DATE = "版本发布日期"

# 每次发版的抽检结果列（跟 blind_test_tagging.py 保持一致，改名要两边一起改）
ROUND_MAC_FIELD = "第{n}次发版-Mac结果"
ROUND_IPHONE_FIELD = "第{n}次发版-iPhone结果"

# 抽检轮次的结果回填到基础结果列（基础列为空时才写），避免验收人同一条填两遍
BACKFILL = os.environ.get("BACKFILL", "true").strip().lower() != "false"

FIELD_OWNER = "验收人"
FIELD_IPHONE_RESULT = "iPhone验收结果"
FIELD_MAC_RESULT = "Mac验收结果"
FIELD_TAG = "本次抽检版本号"

# 「有值即有效」：两端进度/结论常常不一致，值不可能全是通过/不通过，
# 所以只要结果字段非空就算这一端已验收，只有空值和"待验收"算没做
RESULT_PENDING_VALUES = {"", "待验收"}

# 不用验的格子：**既不算完成，也不算进应验总数**（分子分母都剔掉）。
# 这两个值月初建表时就从用例库带过来了，没人动过手。原来算"已完成"，
# 2026-12-03 一开局 iPhone 就 35%，9 个一条没验的人全被报成"达到预期进度"。
RESULT_NOT_APPLICABLE = "不涉及或无此需求"
RESULT_EXEMPT = "免验收"
RESULT_SKIP_VALUES = {RESULT_NOT_APPLICABLE, RESULT_EXEMPT}


def get_tenant_token():
    resp = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        timeout=10,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败：{data}")
    return data["tenant_access_token"]


def get_all_tables(token, app_token):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables"
    tables = []
    page_token = None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        resp = requests.get(url, headers=headers, params=params, timeout=10)
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"拉取表列表失败：{data}")
        tables.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"].get("page_token")
    return tables


def find_table_by_name(token, app_token, table_name):
    for t in get_all_tables(token, app_token):
        if t["name"] == table_name:
            return t["table_id"]
    return None


def get_all_records(token, app_token, table_id):
    records = []
    page_token = None
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        resp = requests.get(url, headers=headers, params=params, timeout=10)
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"拉取记录失败：{data}")
        records.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"].get("page_token")
    return records


def parse_date(ms_timestamp):
    """飞书日期字段换算成北京时间后固定停在23:00，需要再加1小时才能拿到正确日期"""
    if not ms_timestamp:
        return None
    return datetime.fromtimestamp(ms_timestamp / 1000, tz=BEIJING_TZ) + timedelta(hours=1)


def get_month_releases(token, year, month):
    """当月的发布：返回 [(轮次, 版本号文案, 发布日期), ...]，按日期排序"""
    by_date = defaultdict(list)
    for r in get_all_records(token, NODE_APP_TOKEN, NODE_TABLE_ID):
        fields = r["fields"]
        d = parse_date(fields.get(FIELD_NODE_RELEASE_DATE))
        if not d or d.year != year or d.month != month:
            continue
        version = fields.get(FIELD_NODE_VERSION)
        version = str(version) if isinstance(version, (int, float)) else get_text_value(fields, FIELD_NODE_VERSION)
        if version:
            by_date[d.date()].append(version)
    return [(i + 1, "/".join(by_date[d]), d) for i, d in enumerate(sorted(by_date))]


def get_table_field_names(token, app_token, table_id):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    resp = requests.get(url, headers=headers, params={"page_size": 100}, timeout=15)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"拉取字段失败：{data}")
    return {f["field_name"] for f in data["data"]["items"]}


def batch_update(token, app_token, table_id, updates, chunk_size=450):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update"
    headers = {"Authorization": f"Bearer {token}"}
    done = 0
    for i in range(0, len(updates), chunk_size):
        chunk = updates[i:i + chunk_size]
        resp = requests.post(url, headers=headers, json={"records": chunk}, timeout=30)
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"回填失败（已写 {done} 条）：{data}")
        done += len(chunk)
    return done


def get_person_name(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("name", "未知")
    return "未知"


def get_select_value(fields, field_name):
    """单选取值。飞书不同接口/不同导出方式有时给 "通过"、有时给 ["通过"]、
    有时给 [{"text": "通过"}]，三种都要兼容 —— 这份原来不认 list，
    真遇到 list 形态会把每个人算成 0%，而且不报错（2026-11-20 发现）"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        first = value[0]
        return first.get("text", "") if isinstance(first, dict) else str(first)
    return ""


def get_text_value(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        parts = []
        for v in value:
            parts.append(v.get("text", "") if isinstance(v, dict) else str(v))
        return "".join(parts)
    return ""


def is_result_done(fields, field_name):
    """这一端是否已验收：结果字段有值（且不是"待验收"）就算"""
    return get_select_value(fields, field_name).strip() not in RESULT_PENDING_VALUES


def needs_check(fields, field_name):
    """这一端要不要人验：不涉及、免验收的不用"""
    return get_select_value(fields, field_name).strip() not in RESULT_SKIP_VALUES


def is_case_done(fields):
    """iPhone和Mac两端都填了结果，才算这条用例整体完成"""
    return is_result_done(fields, FIELD_IPHONE_RESULT) and is_result_done(fields, FIELD_MAC_RESULT)


def has_issue(fields):
    """任意一端结果是"不通过"，就算这条用例发现了问题"""
    iphone = get_select_value(fields, FIELD_IPHONE_RESULT)
    mac = get_select_value(fields, FIELD_MAC_RESULT)
    return iphone == "不通过" or mac == "不通过"


def send_to_beehive(text):
    resp = requests.post(
        BEEHIVE_WEBHOOK,
        json={"msg_type": "text", "content": {"text": text}},
        timeout=10,
    )
    print(f"发送结果: {resp.status_code} {resp.text}")


def main():
    global BLIND_TEST_APP_TOKEN
    now = datetime.now(BEIJING_TZ)
    # GitHub 定时任务经常晚跑 5~17 小时：周五 19 点的任务拖到周六凌晨/上午才跑，
    # 以前一律按"周六"跳过，等于每周五的提醒都丢了（2026-12-12、12-19 都是这样）。
    # 周六 18 点前跑到的，当成周五那次迟到的提醒照发。
    late_friday = now.weekday() == 5 and now.hour < LATE_FRIDAY_CUTOFF_HOUR
    if late_friday:
        print(f"北京时间 {now:%Y-%m-%d %H:%M} 才跑到，按周五那次迟到的提醒处理")
        now -= timedelta(days=1)   # 月份、本月第几天都按周五算；否则 1 月 1 日周六会去读 1 月的表
    if now.weekday() >= 5 and not late_friday and not FORCE_SEND:
        print(f"今天是{'周六' if now.weekday() == 5 else '周日'}（北京时间 {now:%Y-%m-%d %H:%M}），跳过进度提醒。"
              f"需要强制发送时，手动触发并把 force_send 设为 true")
        return

    token = get_tenant_token()
    table_name = f"M{now.month}验收表"

    BLIND_TEST_APP_TOKEN, table_id = month_table(token, now.year, now.month)
    if not table_id:
        raise RuntimeError(f"没找到 {table_name}：月度验收表索引里没登记 {now:%Y-%m}，老 Base 里也没有")

    records = get_all_records(token, BLIND_TEST_APP_TOKEN, table_id)

    # ===== 时间进度基准线：今天是本月第几天 / 本月共几天 =====
    last_day = calendar.monthrange(now.year, now.month)[1]
    elapsed_days = now.day
    expected_pct = elapsed_days / last_day * 100

    # ===== 按人、按端统计完成情况 =====
    # 个人进度按两端分别算：一条用例最多算2个待办（Mac一个、iPhone一个），
    # 两端进度不一致时不会被慢的那端拖死。不用验的格子不算待办。
    side_done = defaultdict(int)
    side_total = defaultdict(int)
    owner_done = defaultdict(int)
    owner_total = defaultdict(int)

    for r in records:
        fields = r["fields"]
        owner = get_person_name(fields, FIELD_OWNER)
        for col in (FIELD_MAC_RESULT, FIELD_IPHONE_RESULT):
            if not needs_check(fields, col):
                continue
            side_total[col] += 1
            owner_total[owner] += 1
            if is_result_done(fields, col):
                side_done[col] += 1
                owner_done[owner] += 1
    mac_done_count = side_done[FIELD_MAC_RESULT]
    iphone_done_count = side_done[FIELD_IPHONE_RESULT]

    issue_count = sum(1 for r in records if is_case_done(r["fields"]) and has_issue(r["fields"]))

    # 每日快照，用于整体进度的"今日新增"
    today_str = now.strftime("%Y-%m-%d")
    state = load_state()
    prev = state.get(table_name)
    # 快照键用 *_checked，跟旧口径的 mac_done / iphone_done 分开：
    # 混着减会得出负的"今日新增"。只有旧键时这次不显示新增。
    has_prev = bool(prev) and "mac_checked" in prev
    mac_delta = mac_done_count - prev["mac_checked"] if has_prev else None
    iphone_delta = iphone_done_count - prev["iphone_checked"] if has_prev else None

    state[table_name] = {
        "date": today_str,
        "mac_checked": mac_done_count,
        "iphone_checked": iphone_done_count,
    }
    save_state(state)

    lines = [f"📋 {table_name} 进度检查（本月第 {elapsed_days}/{last_day} 天，预期进度 {expected_pct:.1f}%）"]

    lines.append("【整体进度】")
    for name, col in [("Mac", FIELD_MAC_RESULT), ("iPhone", FIELD_IPHONE_RESULT)]:
        done, todo = side_done[col], side_total[col]
        actual_pct = done / todo * 100 if todo else 100
        delta = mac_delta if name == "Mac" else iphone_delta
        delta_text = f"，今日新增{delta}" if delta is not None else ""
        flag = f" 🚨落后预期{expected_pct - actual_pct:.1f}pt" if actual_pct < expected_pct else " ✅达标"
        lines.append(f"- {name}：完成 {done}/{todo}（{actual_pct:.1f}%{delta_text}）{flag}")

    # 不用验的单独一行，两端分开写，免得悄悄变成永久豁免没人知道
    def count(col, value):
        return sum(1 for r in records if get_select_value(r["fields"], col).strip() == value)
    lines.append("🪪 不用验、未计入上面的进度："
                 + "；".join(f"{v} Mac {count(FIELD_MAC_RESULT, v)} 处、iPhone {count(FIELD_IPHONE_RESULT, v)} 处"
                            for v in (RESULT_NOT_APPLICABLE, RESULT_EXEMPT)))

    lines.append(f"🐞 已验证中发现问题：{issue_count} 条")

    # ===== 未达标人员 =====
    # 零进度单独拎出来并 @ 人。混在"落后 X%"里看不出区别：慢一点和一条没动
    # 是两回事，后者到月底基本不可能补完，得当面点。
    behind_owners, zero_owners = [], []
    for owner, assigned in owner_total.items():
        done = owner_done.get(owner, 0)
        actual_pct = done / assigned * 100 if assigned else 0
        if done == 0 and assigned:
            zero_owners.append((owner, assigned))
        elif actual_pct < expected_pct:
            behind_owners.append((owner, done, assigned, actual_pct))

    at_names = []
    if zero_owners:
        zero_owners.sort(key=lambda x: -x[1])
        who = "".join(mention(o) for o, _ in zero_owners)
        at_names += [o for o, _ in zero_owners if beehive_id(o)]
        detail = "、".join(f"{o} {n} 处" for o, n in zero_owners)
        lines.append(f"❗ 本月零进度（一条都没验）：{who}")
        lines.append(f"   本月已过 {elapsed_days}/{last_day} 天，{detail} 全部待验")

    if behind_owners:
        behind_owners.sort(key=lambda x: x[3])  # 完成度最低的排前面
        lines.append(f"🚨 完成度低于预期进度（{expected_pct:.1f}%）的人员：")
        for owner, _, _, actual_pct in behind_owners:
            lines.append(f"- {owner}：进度 {actual_pct:.0f}%")
    elif not zero_owners:
        lines.append("✅ 所有人完成度均达到预期进度")

    # ===== 检查二：把各轮发版的抽检结果回填基础列 =====
    # 2026-11-26 去掉了「本月各次发版抽检完成度」那段播报——没人看。
    # 但这段扫描不能删：回填才是它真正干的活，把"第N次发版"列里验过的结果
    # 写回基础的 Mac/iPhone 验收结果列，省得同一条用例填两遍，
    # 也让上面的总验收完成度能把抽检的成果算进去。只播报没了，写表照旧。
    backfill_updates = []
    if BACKFILL:
        field_names = get_table_field_names(token, BLIND_TEST_APP_TOKEN, table_id)
        rounds = get_month_releases(token, now.year, now.month)
        for round_no, _version_text, _release_date in rounds:
            mac_field = ROUND_MAC_FIELD.format(n=round_no)
            iphone_field = ROUND_IPHONE_FIELD.format(n=round_no)
            if mac_field not in field_names and iphone_field not in field_names:
                continue   # 这一轮还没开始打标

            for r in records:
                fields = r["fields"]
                mac = get_select_value(fields, mac_field).strip()
                iphone = get_select_value(fields, iphone_field).strip()
                if not mac and not iphone:
                    continue   # 不在本轮抽检范围
                write = {}
                if mac not in RESULT_PENDING_VALUES and not is_result_done(fields, FIELD_MAC_RESULT):
                    write[FIELD_MAC_RESULT] = mac
                if iphone not in RESULT_PENDING_VALUES and not is_result_done(fields, FIELD_IPHONE_RESULT):
                    write[FIELD_IPHONE_RESULT] = iphone
                if write:
                    backfill_updates.append({"record_id": r["record_id"], "fields": write})

    # 一条用例可能同时落在多轮抽检里（主流程用例每轮都抽），上面会给它攒出多条更新。
    # 同一个 record_id 在一个 batch 里出现两次是未定义行为，这里按"后面的轮次覆盖前面的"
    # 合并掉——跟原先靠飞书顺序执行得到的结果一致，但不再依赖那个隐含假设。
    if backfill_updates:
        merged = {}
        for u in backfill_updates:
            merged.setdefault(u["record_id"], {}).update(u["fields"])
        backfill_updates = [{"record_id": rid, "fields": f} for rid, f in merged.items()]

    # 回填写表失败不能挡住播报：2026-12-15~17 应用对 M12 只有「可阅读」权限，
    # 写表报 91403 Forbidden，异常一抛整条提醒就没发，连续几天群里没消息也没人发现。
    if backfill_updates and DRY_RUN:
        print(f"== DRY RUN == 有 {len(backfill_updates)} 条抽检结果待回填，不写表")
    elif backfill_updates:
        try:
            written = batch_update(token, BLIND_TEST_APP_TOKEN, table_id, backfill_updates)
            print(f"已把 {written} 条抽检结果回填到基础验收结果列")
        except RuntimeError as e:
            print(f"⚠️ 回填失败，提醒照发：{e}")
            hint = "（飞书应用对当月表没有编辑权限）" if "91403" in str(e) else ""
            lines.append(f"\n⚠️ 有 {len(backfill_updates)} 条各轮发版的结果没能回填到总验收列{hint}，"
                         f"上面的进度可能偏低")

    text = "\n".join(lines)
    # 有要 @ 的人就走 beehive_people 那套（它负责把正文的 @ 和 atUsersInfo 对齐）；
    # 没有就还用原来的纯文本发送
    if DRY_RUN:
        print("== DRY RUN ==（不发送）\n" + text)
        print(f"待 @ 的人：{at_names}")
        return
    if at_names:
        beehive_send(text, at_names, webhook=BEEHIVE_WEBHOOK)
    else:
        send_to_beehive(text)
    print(text)


if __name__ == "__main__":
    main()