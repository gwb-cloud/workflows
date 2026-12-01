# -*- coding: utf-8 -*-
"""
月度盲测建表 + 分人脚本（每月1日自动执行）

2026-12 起改成「复制上月 Base」，不再建表：
1. 人员名单：上月 M{n}人员 循环左移一位 → 本月 M{n}人员（已存在就直接用）
2. 复制上月的「M{n}盲测验收表」Base（只要结构，不要数据）→ 本月 Base，登记到索引表
3. 把上月 Base 的协作者原样加到新 Base，所有者转给上月 Base 的所有者
4. 从盲测用例库读全部用例，按新顺序轮流分验收人，写进新 Base 的验收表

为什么是复制而不是建表（都是 2026-12-01 实测过的）：
  - 老 Base 附件撑到 4.57G，每人上限 10G，只能一个月一个 Base。
  - 「二级模块」是选项动态引用（选项来自同 Base 的二级模块分工表）。OpenAPI
    **只能新建**这种字段，**改不了**（改引用源、连改名都报 unsafe_operation_blocked），
    所以脚本建表永远只能建出普通单选快照。复制 Base 时引用会自动重指到副本里的分工表。
  - 复制会把所有单选的选项和颜色原样带过去——以前 inherit_result_options() 那一整套
    「继承上月 property 防颜色漂移」不再需要，已删。
  - 表结构以上月为准。哪个月手工加了列、改了选项，下个月自动跟着走。

⚠️ 这个应用（FEISHU_APP_ID_CLI）必须是上月 Base 和盲测用例库的协作者，
   而且要有「可管理」权限（要读协作者列表、复制 Base）。
⚠️ 可以重复跑：本月已登记就不再复制；表里已有的用例（按「目标」=用例 ID）不重复写。
   中途挂了直接重跑，会接着补没写进去的。
"""

import collections
import os
import re
import time
from datetime import datetime, timezone, timedelta

from blind_test_registry import (
    LIB_BASE, LIB_TABLE, ROSTER_BASE, ROSTER_TABLE, OPEN_API,
    api, api_ok, base_url, month_key, prev_month_key, read_registry, register_month,
    update_registry,
)

BEIJING_TZ = timezone(timedelta(hours=8))

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]

DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() == "true"
# 手动指定要建哪个月，格式 2027-01。主要给 dry run 用：12 月里就能把 1 月那条路走一遍，
# 不用等到 1 号（以前月底 dry run 走的是「本月已存在」，建表那段根本没执行到）。
TARGET_MONTH = os.environ.get("TARGET_MONTH", "").strip()
# 模板 Base。不填就用索引表里登记的上个月。
TEMPLATE_BASE_TOKEN = os.environ.get("TEMPLATE_BASE_TOKEN", "").strip()

FIELD_SOURCE_TARGET = "目标"
# 用例库的唯一 ID。当月表的「目标」列放这个 ID，描述放到「目标描述」列。
# 这样当月表和用例库、问题池之间才有稳定的关联键。
FIELD_SOURCE_ID = "主键"
FIELD_SOURCE_MODULE = "二级模块"

# 新 Base 里验收表必须有的列（去空白后比）。少一列就停，不往里写——
# 写一个不存在的列名，bitable/v1 会整批报错；而且说明模板被改坏了，得人看。
REQUIRED_FIELDS = ["目标", "目标描述", "二级模块", "验收人", "Mac验收结果", "iPhone验收结果"]

# 用例库里"已知的、故意不带"的值。出现这之外的值说明选项又被改过了，
# 得有人去同步 CARRY_VALUE_MAP，所以要喊出来而不是悄悄跳过。
CARRY_VALUE_MAP_KNOWN = {"通过", "不通过", "待验收"}

# ===== 从用例库继承「这个端没有这条用例」=====
# ops 后台的用例大部分人验不了、iPhone 很多功能不追齐 Mac——这两类是
# **跟版本无关的事实判断**，存在用例库里，每月建表时带过来。
# ⚠️ 事实判断的归宿是**用例库**，不是上月验收表（2026-11-30 定）。
CARRY_ENABLED = True

# 用例库的列 → 本月表的列。
CARRY_SELECT = {
    "Mac是否通过": "Mac验收结果",
    "iPhone是否通过": "iPhone验收结果",
}

# 用例库的值 → 本月表的值。**只带这里列出来的**，其他一律空着。
# 这张表不是改名表，是「哪些值可以跨月带」的白名单：
#   「通过」「不通过」= 这个版本验过了，带过来等于当月开局就算已验收，
#   没人会再点一遍，月度盲测直接失效。这两个必须留在白名单外面。
# ⚠️ 改用例库的选项名就会打断这张表，而且是静默的（11-30 差点丢 772 条）。
CARRY_VALUE_MAP = {
    "不涉及或无此需求": "不涉及或无此需求",   # 这个端没这功能
    "免验收": "免验收",                     # 有这条用例，但不要求验（ops 后台）
}

# 新 Base 等表就绪最多等多久。复制是异步的，刚返回时表列表可能是空的（实测第一次就空）。
COPY_READY_TIMEOUT = 90


def base_name(year, month):
    return f"M{month}盲测验收表"


def get_tenant_token():
    # token 在响应顶层，不在 data 里，所以不走 api_ok
    d = api("POST", f"{OPEN_API}/auth/v3/tenant_access_token/internal",
            body={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET})
    if d.get("code") != 0:
        raise RuntimeError(f"获取 token 失败（检查 FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI）：{d}")
    return d["tenant_access_token"]


def get_all_records(token, app_token, table_id):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    records, page_token = [], None
    while True:
        params = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        data = api_ok("GET", url, token, "拉取记录", params=params)
        records.extend(data.get("items") or [])
        if not data.get("has_more"):
            return records
        page_token = data.get("page_token")


def get_table_fields(token, app_token, table_id):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    items, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api_ok("GET", url, token, "拉取字段", params=params)
        items.extend(data.get("items") or [])
        if not data.get("has_more"):
            return items
        page_token = data.get("page_token")


def get_all_tables(token, app_token):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables"
    tables, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api_ok("GET", url, token, "拉取表列表", params=params)
        tables.extend(data.get("items") or [])
        if not data.get("has_more"):
            return tables
        page_token = data.get("page_token")


def create_field(token, app_token, table_id, field_name, field_type, property_=None):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    body = {"field_name": field_name, "type": field_type}
    if property_:
        body["property"] = property_
    return api_ok("POST", url, token, f"创建字段 {field_name} ", body=body)["field"]


def batch_update(token, app_token, table_id, updates, chunk_size=450):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update"
    for i in range(0, len(updates), chunk_size):
        api_ok("POST", url, token, f"批量更新（第{i}条起）",
               body={"records": updates[i:i + chunk_size]}, timeout=60)


def batch_create_records(token, app_token, table_id, rows, chunk_size=450):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i:i + chunk_size]
        api_ok("POST", url, token, f"批量写入（第{i}条起）",
               body={"records": [{"fields": r} for r in chunk]}, timeout=60)
        print(f"已写入 {min(i + chunk_size, len(rows))}/{len(rows)} 条")


def norm(name):
    """列名去空白再比。飞书里手建的列经常多一个空格（M11 就是「Mac 截图」「iPhone 截图」）。"""
    return "".join(name.split())


def get_person_name(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("name", "")
    return ""


def get_text_value(fields, field_name):
    """文本字段，兼容纯字符串 / [{"text":...}] 两种返回格式"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list) and value:
        return "".join(v.get("text", "") if isinstance(v, dict) else str(v) for v in value)
    return ""


def get_select_value(fields, field_name):
    """单选字段，str / dict / list 三种形态都认（list 那支漏掉会静默返回空串，踩过两次）。"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        first = value[0]
        return first.get("text", "") if isinstance(first, dict) else str(first)
    return ""


def compute_new_order(prev_order):
    """循环左移一位：第一位挪到最后"""
    if not prev_order:
        return []
    return prev_order[1:] + [prev_order[0]]


# ===================== 第一步：人员顺序 =====================

def resolve_roster(token, year, month):
    """返回 (new_order, name_to_field_value)。

    上月列 = **日历上的上个月**（1 月取 M12）。原来取的是「编号最大的 M{n}人员」，
    跨年就错：人员名单里预建过一列 M13人员，1 月会去 M13 再左移一位，全员错位；
    2 月建完 M1 之后最大的还是 13。上月列不存在就停，不猜。
    """
    target_field = f"M{month}人员"
    prev_field = f"M{12 if month == 1 else month - 1}人员"

    roster_fields = get_table_fields(token, ROSTER_BASE, ROSTER_TABLE)
    field_names = {f["field_name"] for f in roster_fields}
    roster_records = get_all_records(token, ROSTER_BASE, ROSTER_TABLE)

    def read_column(col):
        order, values = [], {}
        for r in roster_records:
            name = get_person_name(r["fields"], col)
            if name:
                order.append(name)
                values[name] = r["fields"].get(col)
        return order, values

    if target_field in field_names:
        order, values = read_column(target_field)
        print(f"{target_field} 已存在，直接用现有顺序：{order}")
        # ⚠️ 列名不带年份，明年 1 月这里会读到今年的 M1人员。见 CLAUDE.md 已知坑 7。
        return order, values

    if prev_field not in field_names:
        raise RuntimeError(f"人员名单里没有上月列「{prev_field}」，也没有本月列「{target_field}」，"
                           f"不知道从哪个顺序左移。现有列：{sorted(field_names)}")

    prev_order, values = read_column(prev_field)
    new_order = compute_new_order(prev_order)
    print(f"参考顺序（{prev_field}）：{prev_order}")
    print(f"生成新顺序（{target_field}）：{new_order}")
    print("⚠️ 请人工核对以上新顺序是否需要处理入职/离职调整")

    if DRY_RUN:
        print(f"[DRY RUN] 本来会在人员名单新建 {target_field} 列并写入")
        return new_order, values

    create_field(token, ROSTER_BASE, ROSTER_TABLE, target_field, field_type=11)
    updates = []
    for idx, name in enumerate(new_order):
        if idx >= len(roster_records):
            print(f"⚠️ 人员名单表行数不够，第{idx + 1}位（{name}）没有对应行可写，跳过")
            continue
        updates.append({"record_id": roster_records[idx]["record_id"],
                        "fields": {target_field: values[name]}})
    batch_update(token, ROSTER_BASE, ROSTER_TABLE, updates)
    print(f"人员名单表已新增 {target_field} 列")
    return new_order, values


# ===================== 第二步：复制 Base =====================

def copy_base(token, template, name):
    """只复制结构。返回新 Base 的 app_token。"""
    data = api_ok("POST", f"{OPEN_API}/bitable/v1/apps/{template}/copy", token, "复制 Base",
                  body={"name": name, "without_content": True, "time_zone": "Asia/Shanghai"},
                  timeout=60)
    app = data.get("app") or {}
    token_ = app.get("app_token")
    if not token_:
        raise RuntimeError(f"复制 Base 返回里没有 app_token：{data}")
    return token_


def wait_tables(token, app_token):
    """复制是异步的，刚返回时表列表可能是空的。"""
    deadline = time.time() + COPY_READY_TIMEOUT
    while True:
        try:
            tables = get_all_tables(token, app_token)
            if tables:
                return tables
        except RuntimeError as e:
            print(f"  新 Base 还没就绪：{e}")
        if time.time() > deadline:
            raise RuntimeError(f"等了 {COPY_READY_TIMEOUT}s 新 Base {app_token} 还是没有表")
        time.sleep(5)


def table_name_of(token, app_token, table_id):
    for t in get_all_tables(token, app_token):
        if t["table_id"] == table_id:
            return t["name"]
    raise RuntimeError(f"模板 Base {app_token} 里找不到登记的表 {table_id}，索引表登记错了？")


def share_like_template(token, template, new_base):
    """把模板 Base 的协作者原样加到新 Base，所有者转给模板的所有者。

    应用复制出来的 Base 所有者是应用自己，团队谁都打不开。失败不中断——
    数据比权限重要，权限可以事后手工补——但会把失败的逐条打出来。
    """
    perm_url = f"{OPEN_API}/drive/v1/permissions"
    members = api_ok("GET", f"{perm_url}/{template}/members", token, "读模板协作者",
                     params={"type": "bitable"}).get("items") or []
    added, failed, skipped = 0, [], []
    for m in members:
        mtype, mid, perm = m.get("member_type"), m.get("member_id"), m.get("perm")
        if mtype == "appid":
            skipped.append(mid)        # 文档应用只能在界面上加
            continue
        try:
            api_ok("POST", f"{perm_url}/{new_base}/members", token, "加协作者",
                   params={"type": "bitable", "need_notification": "false"},
                   body={"member_type": mtype, "member_id": mid, "perm": perm})
            added += 1
        except RuntimeError as e:
            failed.append(f"{mtype}:{mid}({perm}) → {e}")
    print(f"协作者：从模板复制 {added} 个")
    if skipped:
        print(f"  跳过 {len(skipped)} 个文档应用（只能在界面上加）：{skipped}")
    for f in failed:
        print(f"  ⚠️ 加失败：{f}")

    try:
        metas = api_ok("POST", f"{OPEN_API}/drive/v1/metas/batch_query", token, "读模板所有者",
                       body={"request_docs": [{"doc_token": template, "doc_type": "bitable"}]})
        owner = ((metas.get("metas") or [{}])[0]).get("owner_id")
        if not owner:
            raise RuntimeError(f"返回里没有 owner_id：{metas}")
        api_ok("POST", f"{perm_url}/{new_base}/members/transfer_owner", token, "转移所有者",
               params={"type": "bitable", "need_notification": "false",
                       "remove_old_owner": "false", "stay_put": "false"},
               body={"member_type": "openid", "member_id": owner})
        print(f"所有者已转给模板 Base 的所有者（{owner}），应用保留可管理权限")
    except RuntimeError as e:
        print(f"⚠️ 所有者没转成，新 Base 现在归应用所有：{e}")
        print("   团队成员如果打不开，去飞书里用有权限的账号手工转所有者")


def check_fields(token, app_token, table_id):
    """复制出来的表结构对不对。不对就停，别写进去一半再发现。"""
    fields = get_table_fields(token, app_token, table_id)
    by_norm = {norm(f["field_name"]): f for f in fields}
    missing = [n for n in REQUIRED_FIELDS if norm(n) not in by_norm]
    if missing:
        raise RuntimeError(f"验收表缺列 {missing}（去空白后比）。现有列："
                           f"{[f['field_name'] for f in fields]}。先在模板 Base 里补上再跑")

    # 列名以表里的为准（可能带空格），写入时用真名
    real = {n: by_norm[norm(n)]["field_name"] for n in REQUIRED_FIELDS}

    # 继承过来的值必须是已有选项。写不存在的选项名会新建一个、颜色飞书随便给，
    # 就成了「同一个意思两个选项」——这是用户明确说过不能出现的。
    problems = []
    for dst in CARRY_SELECT.values():
        f = by_norm[norm(dst)]
        have = {o["name"] for o in (f.get("property") or {}).get("options") or []}
        lack = [v for v in set(CARRY_VALUE_MAP.values()) if v not in have]
        if lack:
            problems.append(f"「{f['field_name']}」没有选项 {lack}")
    if problems:
        raise RuntimeError("；".join(problems) + "。在模板 Base 的这一列里加上（颜色跟用例库一致）再跑，"
                           "否则写入时飞书会自己建选项、自己配色")

    mod = by_norm[norm("二级模块")]
    prop = mod.get("property") or {}
    n_opt = len(prop.get("options") or [])
    print(f"二级模块：{n_opt} 个选项（类型 {mod.get('type')}）")
    if n_opt == 0:
        print("⚠️ 二级模块一个选项都没有——动态引用大概又指到了别的 Base。"
              "值照样能写进去，但下拉框是空的。去界面上把引用源改到本 Base 的二级模块分工表")
    return real


# ===================== 第三步：用例 → 行 =====================

def build_rows(source_records, new_order, name_to_field_value, cols):
    rows, missing_id = [], []
    carried, skipped, unknown = collections.Counter(), collections.Counter(), collections.Counter()
    for i, r in enumerate(source_records):
        fields = r["fields"]
        target = get_text_value(fields, FIELD_SOURCE_TARGET)
        case_id = get_text_value(fields, FIELD_SOURCE_ID).strip()
        if not case_id:
            missing_id.append(target[:40])
        owner = new_order[i % len(new_order)]
        row = {
            cols["目标"]: case_id,          # ID
            cols["目标描述"]: target,       # 描述原文
            cols["验收人"]: name_to_field_value[owner],
        }
        module = get_select_value(fields, FIELD_SOURCE_MODULE)
        if module:
            # 动态引用字段写不在选项列表里的值也没问题（2026-12-01 v1/v3 都验过），
            # 只是下拉框里选不到。用例库 79 个模块里有 29 个就是这样。
            row[cols["二级模块"]] = module
        if CARRY_ENABLED:
            for src_col, dst_col in CARRY_SELECT.items():
                raw = get_select_value(fields, src_col).strip()
                mapped = CARRY_VALUE_MAP.get(raw)
                if mapped:
                    row[cols[dst_col]] = mapped
                    carried[dst_col] += 1
                elif raw:
                    skipped[raw] += 1
                    if raw not in CARRY_VALUE_MAP_KNOWN:
                        unknown[raw] += 1
        rows.append((case_id, row))

    if missing_id:
        # 没 ID 的用例建出来就是断链的，宁可停下让人先去补
        raise RuntimeError(
            f"用例库有 {len(missing_id)} 条没有「{FIELD_SOURCE_ID}」，建表会产生断链的行，"
            f"先去补齐再跑。样例：{missing_id[:5]}")
    dup = [k for k, v in collections.Counter(c for c, _ in rows).items() if v > 1]
    if dup:
        raise RuntimeError(f"用例库「{FIELD_SOURCE_ID}」有重复：{dup[:10]}。按 ID 续写会漏，先去改")

    if CARRY_ENABLED:
        if carried:
            print("从用例库继承：" + "、".join(f"{k} {v} 行" for k, v in carried.items()))
        else:
            print(f"⚠️ 没有从用例库继承到任何值。{list(CARRY_SELECT)} 可能还是空的")
        if skipped:
            print("用例库里有值但没带（只带 " + "/".join(CARRY_VALUE_MAP) + "）："
                  + "、".join(f"{k} {v} 处" for k, v in skipped.most_common()))
        if unknown:
            print("⚠️ 用例库里出现了没见过的值："
                  + "、".join(f"「{k}」{v} 处" for k, v in unknown.most_common())
                  + "。确认要不要带：要带就加进 CARRY_VALUE_MAP，不带就加进 CARRY_VALUE_MAP_KNOWN")
    return rows


def preview(rows, label):
    print(f"\n== DRY RUN ==（不写入任何东西）\n本来会往 {label} 写 {len(rows)} 条，前 5 条：")
    for _, row in rows[:5]:
        print("  ", {k: (v if not isinstance(v, list) else f"[{len(v)}项]") for k, v in row.items()})


def main():
    token = get_tenant_token()

    if TARGET_MONTH:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", TARGET_MONTH)
        if not m:
            raise RuntimeError(f"TARGET_MONTH 格式应为 2027-01，收到「{TARGET_MONTH}」")
        now = datetime(int(m.group(1)), int(m.group(2)), 1, 9, tzinfo=BEIJING_TZ)
        print(f"按指定月份 {TARGET_MONTH} 执行")
    else:
        now = datetime.now(BEIJING_TZ)
    year, month = now.year, now.month
    key, prev_key = month_key(now), prev_month_key(now)
    name = base_name(year, month)
    print(f"目标：{key}「{name}」{'（DRY RUN）' if DRY_RUN else ''}")

    registry = read_registry(token)

    # 顺序有讲究：先把所有「会停下来」的检查做完（模板在不在、结构对不对），
    # 再动人员名单、再复制。否则模板坏了停下时，人员名单已经多了一列。
    entry = registry.get(key)
    if entry:
        new_base, table_id = entry["base_token"], entry["table_id"]
        print(f"{key} 已登记：{base_url(new_base, table_id)}，不再复制，只补没写进去的用例")
        cols = check_fields(token, new_base, table_id)
        template = template_table = table_label = None
    else:
        new_base = table_id = None
        template = TEMPLATE_BASE_TOKEN
        template_table = None
        if not template:
            prev = registry.get(prev_key)
            if not prev:
                raise RuntimeError(f"索引表里没有上月 {prev_key}，不知道复制哪个 Base。"
                                   f"去索引表补一行，或者手动触发时填 template_base")
            template, template_table = prev["base_token"], prev["table_id"]
        if not template_table:
            tables = get_all_tables(token, template)
            if len(tables) != 1:
                raise RuntimeError(f"模板 Base 有 {len(tables)} 张表，不知道哪张是验收表："
                                   f"{[t['name'] for t in tables]}。用索引表登记的方式指定")
            template_table = tables[0]["table_id"]
        table_label = table_name_of(token, template, template_table)
        print(f"模板：{base_url(template, template_table)}（表「{table_label}」）")
        # 副本结构跟模板一模一样，模板不对就别建出一个没用的 Base
        cols = check_fields(token, template, template_table)

    # ===== 第一步：人员顺序 =====
    new_order, name_to_field_value = resolve_roster(token, year, month)
    if not new_order:
        raise RuntimeError(f"M{month}人员 没有读到任何人员，无法继续分配")

    # ===== 第二步：复制 Base =====
    if not entry and not DRY_RUN:
        new_base = copy_base(token, template, name)
        print(f"已复制：{base_url(new_base)}")
        # 先登记再干别的：后面任何一步挂了，重跑都能找回这个 Base，不会再复制一个
        reg_id = register_month(token, key, new_base, "", name, note="脚本复制，写入中")
        tables = wait_tables(token, new_base)
        match = [t for t in tables if t["name"] == table_label]
        if len(match) != 1:
            raise RuntimeError(f"新 Base 里按名字「{table_label}」找到 {len(match)} 张表："
                               f"{[t['name'] for t in tables]}")
        table_id = match[0]["table_id"]
        update_registry(token, reg_id, {"table_id": table_id,
                                        "链接": base_url(new_base, table_id)})
        print(f"验收表：{base_url(new_base, table_id)}")
        share_like_template(token, template, new_base)
        cols = check_fields(token, new_base, table_id)   # 列名以副本为准

    # ===== 第三步：用例库 → 本月表 =====
    source_records = get_all_records(token, LIB_BASE, LIB_TABLE)
    print(f"用例库共 {len(source_records)} 条")
    rows = build_rows(source_records, new_order, name_to_field_value, cols)

    if DRY_RUN:
        if table_id:
            existing = {get_text_value(r["fields"], cols["目标"]).strip()
                        for r in get_all_records(token, new_base, table_id)}
            rows = [(c, r) for c, r in rows if c not in existing]
        preview(rows, name)
        return

    existing = {get_text_value(r["fields"], cols["目标"]).strip()
                for r in get_all_records(token, new_base, table_id)}
    todo = [row for c, row in rows if c not in existing]
    if existing:
        print(f"表里已有 {len(existing)} 条，补写 {len(todo)} 条")
    if todo:
        batch_create_records(token, new_base, table_id, todo)

    entry = read_registry(token).get(key)
    if entry:
        update_registry(token, entry["record_id"],
                        {"备注": f"脚本复制，{len(existing) + len(todo)} 条用例"})
    print(f"✅ 全部完成：{name} {base_url(new_base, table_id)}")


if __name__ == "__main__":
    main()
