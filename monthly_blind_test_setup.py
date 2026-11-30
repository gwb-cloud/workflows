# -*- coding: utf-8 -*-
"""
月度盲测建表 + 分人脚本
每月1日自动执行：
1. 从人员名单表读取上个月的人员顺序，循环左移一位得到本月新顺序，写回人员名单表新增一列
2. 新建本月验收表
3. 从原始目标表读取全部用例，按新顺序循环分配验收人，批量写入本月验收表

⚠️ 这个脚本需要"建表+写记录"的完整权限，要用新申请的高权限 CLI 应用，
   并且要确认这个应用已经被加入到目标多维表格文档的协作者列表，否则会报权限错误。

⚠️ 首次运行强烈建议先用 workflow_dispatch 手动触发 + 观察日志，
   Feishu 建表/建字段接口的字段类型编号如果和实际不符会直接报错，属于正常调试过程，
   不用担心第一次没跑通。
"""

import requests
import os
import re
import collections
from datetime import datetime, timezone, timedelta

BEIJING_TZ = timezone(timedelta(hours=8))

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]

BASE_APP_TOKEN = "FnFab3FDKa0JU6sqa19cDVpHnM7"
ROSTER_TABLE_ID = "tblbuVpl9xK3E0Rc"      # 人员名单
SOURCE_TABLE_ID = "tbl46z8GYP5HN1MJ"      # 原始目标表（盲测用例库）

FIELD_SOURCE_TARGET = "目标"
# 用例库的唯一 ID。当月表的「目标」列放这个 ID，描述放到「目标描述」列。
# 这样当月表和用例库、问题池之间才有稳定的关联键 —— 以前只有描述文本，
# 文本一改链条就断，而且没法从问题池指回某条用例。
FIELD_SOURCE_ID = "主键"
FIELD_SOURCE_MODULE = "二级模块"

# 新建月度验收表的字段结构。type 编号是飞书官方定义：
# 1=文本 3=单选 4=多选 11=人员 17=附件 1002=修改时间
# 如果建表报错提示字段类型不对，多半是这几个编号需要按报错信息调整
# "二级模块"的具体选项列表是运行时从原始目标表动态读取的，见 build_new_table_fields()

# 当月表结果列的选项。「免验收」= 有这条用例、但不要求这个月验（主要是 ops 后台，
# 大部分人没权限验不了）。跟「不涉及或无此需求」是两件事：后者是这个端没这功能。
# 颜色 Purple/Lighter，跟用例库里那两列保持一致（2026-11-30 在用例库也加了这个选项）。
RESULT_OPTIONS = [{"name": "待验收"}, {"name": "通过"}, {"name": "不通过"},
                  {"name": "不涉及或无此需求"}, {"name": "免验收"}]

# 建表时必须存在的选项名。上月表里没有的（比如 M11 就没有「免验收」）
# 要补进去，否则继承值写进去时飞书会自己新建选项、自己配色。
REQUIRED_OPTION_NAMES = [o["name"] for o in RESULT_OPTIONS]

# 用例库里"已知的、故意不带"的值。出现这之外的值说明选项又被改过了，
# 得有人去同步 CARRY_VALUE_MAP，所以要喊出来而不是悄悄跳过。
CARRY_VALUE_MAP_KNOWN = {"通过", "不通过", "待验收"}

# ===== 从用例库继承「这个端没有这条用例」=====
# 每月重建表，有两类格子重填一遍纯属浪费：
#   1. ops 后台的用例：大部分人没有后台权限，根本验不了。
#   2. iPhone 的「无此需求」：很多功能 iPhone 端本来就不会追齐 Mac，天然没这条用例。
# 这两类都是**跟版本无关的事实判断**，下个月也不会变，所以存在用例库里，
# 每月建表时带过来，不用每个月重新填一遍。
#
# ⚠️ 事实判断的归宿是**用例库**，不是上月验收表（2026-11-30 定）。
#    验收表是"这个月验得怎么样"，一个月一张、会被归档；用例库是"这条用例长什么样"，
#    只有一份、长期有效。从上月表链式继承的话，错一次会一路传下去，
#    而且每年 1 月还要跨年去找上一年的 M12。
#    回填用例库那一步是人工用 CLI 做的，不在这个脚本里。
CARRY_ENABLED = True

# 用例库的列 → 本月表的列。两边的叫法不一样，这里是唯一的对应关系。
CARRY_SELECT = {
    "Mac是否通过": "Mac验收结果",
    "iPhone是否通过": "iPhone验收结果",
}

# 用例库的值 → 本月表的值。**只带这里列出来的**，其他一律空着。
#
# 2026-11-30 用例库的选项被手工改成跟验收表同一套词了
# （是→通过、否→不通过、无此需求→不涉及或无此需求，未上线删掉），
# 所以现在左右两边同名。**但这张表不能因此省掉**——它的作用不是改名，
# 是「哪些值可以跨月带」的白名单：
#   「通过」「不通过」= 这个版本验过了，带过来等于当月开局就算已验收，
#   没人会再点一遍，月度盲测直接失效。这两个必须留在白名单外面。
#
# ⚠️ 改用例库的选项名就会打断这张表。改完**一定要同步这里的键**，
#    否则建表时静默少带一批值、不报错——11-30 那次改名就正好踩中：
#    键还写着「无此需求」，而用例库里已经没有这个选项，772 条「不涉及」差点全丢。
CARRY_VALUE_MAP = {
    "不涉及或无此需求": "不涉及或无此需求",   # 这个端没这功能
    "免验收": "免验收",                     # 有这条用例，但不要求验（ops 后台）
}

DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() == "true"

# 一个月预建几次发版的列。超出的由 Webb 手动建，三个脚本都只认已经存在的列
# （blind_test_tagging.py / blind_test_progress_check.py / blind_test_screenshot_check.py）
PREBUILD_ROUNDS = 3

# 列名模板要跟上面三个脚本保持一致，改名得一起改，并同步飞书表里已有的列
ROUND_MAC_FIELD = "第{n}次发版-Mac结果"
ROUND_IPHONE_FIELD = "第{n}次发版-iPhone结果"
ROUND_MAC_SHOT = "第{n}次发版-Mac截图"
ROUND_IPHONE_SHOT = "第{n}次发版-iPhone截图"


def build_new_table_fields(module_options, result_options=None):
    result_options = result_options or RESULT_OPTIONS
    fields = [
        {"field_name": "目标", "type": 1},          # 存用例库主键 ID，不是描述
        {"field_name": "目标描述", "type": 1},      # 描述原文
        {"field_name": "二级模块", "type": 3, "property": {"options": module_options}},
        {"field_name": "是否主流程", "type": 3, "property": {"options": [
            {"name": "是"}, {"name": "否"}
        ]}},
        {"field_name": "验收人", "type": 11},
        {"field_name": "iPhone验收结果", "type": 3, "property": {"options": result_options}},
        {"field_name": "Mac验收结果", "type": 3, "property": {"options": result_options}},
        # 结果填了通过/不通过就必须配截图，校验见 blind_test_screenshot_check.py
        {"field_name": "iPhone截图", "type": 17},
        {"field_name": "Mac截图", "type": 17},
        {"field_name": "iPhone验收时间", "type": 1002},   # 修改时间，自动填，不用人维护
        {"field_name": "Mac验收时间", "type": 1002},
        {"field_name": "本次抽检版本号", "type": 4},  # 多选，支持一条用例同时被多个发布日期标记
    ]
    for n in range(1, PREBUILD_ROUNDS + 1):
        fields += [
            {"field_name": ROUND_MAC_FIELD.format(n=n), "type": 3, "property": {"options": result_options}},
            {"field_name": ROUND_MAC_SHOT.format(n=n), "type": 17},
            {"field_name": ROUND_IPHONE_FIELD.format(n=n), "type": 3, "property": {"options": result_options}},
            {"field_name": ROUND_IPHONE_SHOT.format(n=n), "type": 17},
        ]
    return fields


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


def get_all_records(token, table_id, app_token=BASE_APP_TOKEN):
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


def get_table_fields(token, table_id, app_token=BASE_APP_TOKEN):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    resp = requests.get(url, headers=headers, timeout=10)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"拉取字段失败：{data}")
    return data["data"]["items"]


def norm(name):
    """列名去空白再比。飞书里手建的列经常多一个空格（M11 就是「Mac 截图」「iPhone 截图」），
    硬按字面匹配会以为列不存在，然后静默少带一批值。"""
    return "".join(name.split())


def prev_table_name(now):
    """上个月的验收表名。1 月要回到上一年的 M12。"""
    return f"M{12 if now.month == 1 else now.month - 1}验收表"


def source_option_colors(token):
    """从用例库的 Mac是否通过/iPhone是否通过 里读出选项名 → color。

    为什么要读：上月表里没有的选项（比如「免验收」，M11 就没有）如果只传名字，
    飞书会自己配色，当月表和用例库就成了两种颜色。用例库 2026-11-30 加「免验收」时
    定的是 Purple/Lighter，这里把那个 color 原样取过来，两边就一致了。
    走的是跟建表同一套 bitable/v1 接口，color 的编码方式天生对得上——
    不要去 base/v3 读 hue/lightness 再自己换算，两套编码不通。
    """
    colors = {}
    try:
        for f in get_table_fields(token, SOURCE_TABLE_ID):
            if f["field_name"] not in CARRY_SELECT:
                continue
            for o in f.get("property", {}).get("options") or []:
                if "color" in o:
                    colors.setdefault(o["name"], o["color"])
    except Exception as e:
        print(f"⚠️ 读用例库选项颜色失败，补上的选项让飞书自己配色：{e}")
    return colors


def inherit_result_options(token, now):
    """把上月表「Mac验收结果」的选项定义整份拿过来（连颜色一起），给本月表用。

    ⚠️ 不要只传选项名让飞书自己配色。2026-11-30 对比过 M10 和 M11：
         M10  不通过 Wathet / 待验收 Blue  · iPhone 不涉及 Orange
         M11  不通过 Red    / 待验收 Gray  · iPhone 不涉及 Yellow
       每张表颜色都不一样，看着就不像同一套表。更坑的是 M11 的 Mac 列里有**两个
       「不通过」**（Red 和 Wathet），多半就是颜色漂移之后又被手工补了一个。
       所以这里原封不动复制上月的 property，颜色不可能再漂。

    同名的只留第一个：上月表要是已经有重复选项，别再传下去。
    读不到就退回 RESULT_OPTIONS（只有名字，颜色交给飞书）——第一次建表没有上月表可参考。
    """
    name = prev_table_name(now)
    table_id = find_table_by_name(token, name)
    if not table_id:
        print(f"⚠️ 找不到上月表「{name}」，选项颜色交给飞书自己定")
        return RESULT_OPTIONS
    for f in get_table_fields(token, table_id):
        if f["field_name"] != "Mac验收结果":
            continue
        options = f.get("property", {}).get("options") or []
        seen, kept, dup = set(), [], []
        for o in options:
            if o["name"] in seen:
                dup.append(o["name"])
                continue
            seen.add(o["name"])
            kept.append({k: v for k, v in o.items() if k != "id"})   # id 不能跨表带
        if dup:
            print(f"⚠️ 上月表「{name}」的 Mac验收结果 有重复选项 {dup}，本月只保留第一个")
        # 上月表里没有的选项要补上。M11 就没有「免验收」（2026-11-30 才加的），
        # 不补的话继承值写进去时飞书会自己建选项、自己配色，又回到颜色漂移的老路。
        have = {o["name"] for o in kept}
        added = [dict(o) for o in RESULT_OPTIONS if o["name"] not in have]
        if added:
            # 用例库里有同名选项的，把颜色一起带过来，别让飞书自己配
            src_colors = source_option_colors(token)
            for o in added:
                mapped = CARRY_VALUE_MAP.get(o["name"], o["name"])
                for key in (o["name"], mapped):
                    # 用例库那边叫「免验收」，映射后在当月表也叫「免验收」，两边都查一下
                    if key in src_colors:
                        o["color"] = src_colors[key]
                        break
                else:
                    # 反向找：当月表的「不涉及或无此需求」在用例库里叫「无此需求」
                    for src_name, dst_name in CARRY_VALUE_MAP.items():
                        if dst_name == o["name"] and src_name in src_colors:
                            o["color"] = src_colors[src_name]
                            break
            got = [f"{o['name']}{'(沿用用例库配色)' if 'color' in o else '(飞书自配)'}"
                   for o in added]
            print(f"上月表「{name}」没有这些选项，补上：{got}")
            kept += added
        if kept:
            print(f"沿用「{name}」的选项定义（含颜色）：{[o['name'] for o in kept]}")
            return kept
    print(f"⚠️ 上月表「{name}」里没读到 Mac验收结果 的选项，退回默认")
    return RESULT_OPTIONS


def get_person_name(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("name", "")
    return ""


def get_text_value(fields, field_name):
    """多行文本字段，兼容纯字符串 / [{"text":...}] 两种返回格式"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        parts = []
        for v in value:
            if isinstance(v, dict):
                parts.append(v.get("text", ""))
            else:
                parts.append(str(v))
        return "".join(parts)
    return ""


def get_select_value(fields, field_name):
    """单选字段，str / dict / list 三种形态都认。
    ⚠️ 原来只认 str 和 dict。生产环境飞书返回纯字符串所以一直没事，但 lark-cli 导出的
    ndjson 给的是 `["通过"]`，少了 list 这一支会**静默返回空串**、一条都不报错。
    同样的坑 2026-11-20 在 blind_test_progress_check.py 上踩过（把所有人算成 0%），
    CLAUDE.md 当时就写了"其它脚本里同名的复制版本也该顺手检查"，这份是漏掉的那个：
    2026-11-30 加继承逻辑时离线跑真实数据，iPhone 结果一条都没带过来才发现。
    """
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


def get_all_tables(token, app_token=BASE_APP_TOKEN):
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


def find_table_by_name(token, table_name, app_token=BASE_APP_TOKEN):
    for t in get_all_tables(token, app_token):
        if t["name"] == table_name:
            return t["table_id"]
    return None


def create_field(token, table_id, field_name, field_type, app_token=BASE_APP_TOKEN, property_=None):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    body = {"field_name": field_name, "type": field_type}
    if property_:
        body["property"] = property_
    resp = requests.post(url, headers=headers, json=body, timeout=10)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"创建字段失败 {field_name}：{data}")
    return data["data"]["field"]


def update_record(token, table_id, record_id, fields, app_token=BASE_APP_TOKEN):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}"
    resp = requests.put(url, headers=headers, json={"fields": fields}, timeout=10)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"更新记录失败：{data}")


def create_table(token, table_name, fields, app_token=BASE_APP_TOKEN):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables"
    body = {"table": {"name": table_name, "fields": fields}}
    resp = requests.post(url, headers=headers, json=body, timeout=10)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"建表失败：{data}")
    return data["data"]["table_id"]


def batch_create_records(token, table_id, records, app_token=BASE_APP_TOKEN, chunk_size=500):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"
    for i in range(0, len(records), chunk_size):
        chunk = records[i:i + chunk_size]
        resp = requests.post(url, headers=headers,
                             json={"records": [{"fields": r} for r in chunk]}, timeout=30)
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"批量写入失败（第{i}条起）：{data}")
        print(f"已写入 {min(i + chunk_size, len(records))}/{len(records)} 条")

def main():
    token = get_tenant_token()

    now = datetime.now(BEIJING_TZ)
    current_month = now.month
    target_field_name = f"M{current_month}人员"
    target_table_name = f"M{current_month}验收表"

    # ===== 第一步：确定本月人员顺序 =====
    roster_fields = get_table_fields(token, ROSTER_TABLE_ID)
    field_names = [f["field_name"] for f in roster_fields]
    roster_records = get_all_records(token, ROSTER_TABLE_ID)

    if target_field_name in field_names:
        # 本月的列已经存在（提前手工/批量建好过），直接复用，不重新计算、不覆盖
        print(f"{target_field_name} 已存在，直接复用现有顺序，不重新计算")
        new_order = []
        name_to_field_value = {}
        for r in roster_records:
            fields = r["fields"]
            name = get_person_name(fields, target_field_name)
            if name:
                new_order.append(name)
                name_to_field_value[name] = fields.get(target_field_name)
    else:
        # 本月的列不存在，从最近一个存在的月份列循环左移一位，生成新列
        existing_months = []
        for name in field_names:
            m = re.match(r"M(\d+)人员", name)
            if m:
                existing_months.append(int(m.group(1)))
        if not existing_months:
            raise RuntimeError("没有找到任何 M#人员 历史列，无法计算新顺序，请检查人员名单表结构")
        prev_field_name = f"M{max(existing_months)}人员"

        prev_order = []
        name_to_field_value = {}
        for r in roster_records:
            fields = r["fields"]
            name = get_person_name(fields, prev_field_name)
            if name:
                prev_order.append(name)
                name_to_field_value[name] = fields.get(prev_field_name)

        new_order = compute_new_order(prev_order)
        print(f"参考顺序（{prev_field_name}）：{prev_order}")
        print(f"生成新顺序（{target_field_name}）：{new_order}")
        print("⚠️ 请人工核对以上新顺序是否需要处理入职/离职调整")

        create_field(token, ROSTER_TABLE_ID, target_field_name, field_type=11)
        for idx, name in enumerate(new_order):
            if idx >= len(roster_records):
                print(f"⚠️ 人员名单表行数不够，第{idx + 1}位（{name}）没有对应行可写，跳过")
                continue
            record_id = roster_records[idx]["record_id"]
            update_record(token, ROSTER_TABLE_ID, record_id, {target_field_name: name_to_field_value[name]})
        print(f"人员名单表已新增 {target_field_name} 列")

    if not new_order:
        raise RuntimeError(f"{target_field_name} 没有读到任何人员，无法继续分配")

    # ===== 第二步：找本月验收表，没有就建 =====
    new_table_id = find_table_by_name(token, target_table_name)
    if new_table_id:
        print(f"找到已存在的表：{target_table_name}（table_id: {new_table_id}），将直接写入")
    else:
        # 读取原始目标表"二级模块"字段的选项，作为新表同字段的快照（不是实时引用，源表以后加选项不会自动同步）
        source_fields = get_table_fields(token, SOURCE_TABLE_ID)
        module_options = []
        for f in source_fields:
            if f["field_name"] == FIELD_SOURCE_MODULE:
                module_options = f.get("property", {}).get("options", [])
                break
        module_options = [{"name": o["name"]} for o in module_options]
        print(f"读取到二级模块选项快照 {len(module_options)} 个")

        # 选项颜色继承只是"好看"，建表才是刚需。这段 2026-12-01 是第一次真实执行
        # （11-30 的 dry run 走的是"M11 已存在"那条路，没碰到建表），所以**不能让它
        # 把建表带崩**：读失败就退回只传名字，建表带着继承选项失败就再试一次默认选项。
        # 建表一个月只能跑一次，宁可颜色不一致，也不能 12 月没有表。
        try:
            result_options = inherit_result_options(token, now)
        except Exception as e:
            print(f"⚠️ 读上月选项失败，退回默认（颜色交给飞书）：{e}")
            result_options = RESULT_OPTIONS
        try:
            new_table_id = create_table(token, target_table_name,
                                        build_new_table_fields(module_options, result_options))
        except Exception as e:
            if result_options is RESULT_OPTIONS:
                raise
            print(f"⚠️ 带继承选项建表失败：{e}")
            print("   退回默认选项重试一次（颜色会跟上月不一致，建完手工调一下）")
            result_options = RESULT_OPTIONS
            new_table_id = create_table(token, target_table_name,
                                        build_new_table_fields(module_options, result_options))
        print(f"已创建新表：{target_table_name}（table_id: {new_table_id}）")

    # ===== 第三步：读取用例库，按顺序循环分配，批量写入 =====
    source_records = get_all_records(token, SOURCE_TABLE_ID)
    print(f"用例库共 {len(source_records)} 条")

    records_to_insert = []
    missing_id = []
    carried_stat = collections.Counter()
    skipped_stat = collections.Counter()   # 用例库里有值但故意不带的（主要是「通过」）
    unknown_values = collections.Counter() # 既不在白名单、也不在"已知故意不带"里的值
    for i, r in enumerate(source_records):
        fields = r["fields"]
        target = get_text_value(fields, FIELD_SOURCE_TARGET)
        case_id = get_text_value(fields, FIELD_SOURCE_ID)
        if not case_id:
            missing_id.append(target[:40])
        module = get_select_value(fields, FIELD_SOURCE_MODULE)
        owner_name = new_order[i % len(new_order)]
        row = {
            "目标": case_id,        # ID
            "目标描述": target,     # 描述原文
            "二级模块": module,
            "验收人": name_to_field_value[owner_name],
        }
        # 用例库里记着的事实判断跟着用例走。用例库的记录本来就在手上，
        # 不用再发一次请求，也不用建完表再 update 一遍。
        if CARRY_ENABLED:
            for src_col, dst_col in CARRY_SELECT.items():
                raw = get_select_value(fields, src_col).strip()
                mapped = CARRY_VALUE_MAP.get(raw)
                if mapped:
                    row[dst_col] = mapped
                    carried_stat[dst_col] += 1
                elif raw:
                    skipped_stat[raw] += 1
                    if raw not in CARRY_VALUE_MAP_KNOWN:
                        unknown_values[raw] += 1
        records_to_insert.append(row)
    if missing_id:
        # 没 ID 的用例建出来就是断链的，宁可停下让人先去补，也不要默默写进去
        raise RuntimeError(
            f"用例库有 {len(missing_id)} 条没有「{FIELD_SOURCE_ID}」，建表会产生断链的行，"
            f"先去补齐再跑。样例：{missing_id[:5]}")

    if CARRY_ENABLED:
        if carried_stat:
            print("从用例库继承：" + "、".join(f"{k} {v} 行" for k, v in carried_stat.items()))
        else:
            print("⚠️ 没有从用例库继承到任何值。用例库的 "
                  f"{list(CARRY_SELECT)} 可能还是空的——回填那一步是人工做的，先确认做过了")
        if skipped_stat:
            print("用例库里有值但没带（只带 " + "/".join(CARRY_VALUE_MAP) + "）："
                  + "、".join(f"{k} {v} 处" for k, v in skipped_stat.most_common()))
        if unknown_values:
            print("⚠️ 用例库里出现了没见过的值："
                  + "、".join(f"「{k}」{v} 处" for k, v in unknown_values.most_common())
                  + "。选项大概又被改过了，确认要不要带：要带就加进 CARRY_VALUE_MAP，"
                    "不带就加进 CARRY_VALUE_MAP_KNOWN，别留着每月刷这行")

    if DRY_RUN:
        print("\n== DRY RUN ==（不写入任何记录）")
        print(f"本来会往 {target_table_name} 写 {len(records_to_insert)} 条")
        for row in records_to_insert[:5]:
            print("  ", {k: (f"[{len(v)}个附件]" if isinstance(v, list) and v
                             and isinstance(v[0], dict) and "file_token" in v[0] else v)
                         for k, v in row.items()})
        return

    batch_create_records(token, new_table_id, records_to_insert)
    print(f"{target_table_name} 已写入 {len(records_to_insert)} 条用例")
    print(f"✅ 全部完成：{target_table_name}（table_id: {new_table_id}）")


if __name__ == "__main__":
    main()