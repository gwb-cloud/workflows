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

RESULT_OPTIONS = [{"name": "待验收"}, {"name": "通过"}, {"name": "不通过"},
                  {"name": "不涉及或无此需求"}]

# ===== 上月已有值的继承 =====
# 每月重建表的时候，有两类格子重填一遍纯属浪费：
#   1. ops 后台的用例：大部分人没有后台权限，根本验不了。能验的人上个月已经截过图，
#      让图跟着走，省得这个月又卡在权限上。
#   2. iPhone 的「不涉及或无此需求」：很多功能 iPhone 端本来就不会追齐 Mac，
#      天然没有这条用例，这个判断下个月也不会变。
# 所以建表时从上月验收表按用例 ID 把这两列带过来。
#
# ⚠️ 带过来的源是**上月验收表**，不是用例库。2026-11-30 查过：用例库
#    （tbl46z8GYP5HN1MJ）的「Mac是否通过」「iPhone是否通过」2000 行全空，
#    「Mac 截图」只有 9 行有图，从那儿带等于什么都没带。有值的一直是当月验收表。
CARRY_ENABLED = True

# 上月表的列 → 本月表的列。列名两边都要去空格匹配（见 norm()）
CARRY_ATTACHMENT = {"Mac截图": "Mac截图"}        # 附件：只带 Mac 截图
CARRY_SELECT = {"iPhone验收结果": "iPhone验收结果"}   # 单选：只带 iPhone 结果

# iPhone 结果里只有这些值才带过来。
# ⚠️ 这里**故意不带「通过」**：把上月的「通过」抄过来，等于这个月 751 条
#    iPhone 用例开局就是已验收，没人会再去点一遍，月度盲测对 iPhone 就失效了。
#    「不涉及或无此需求」不一样——那是"这个端没这功能"的事实判断，下个月也不会变。
#    要连「通过」一起带，把集合改成 None（表示不过滤），但先想清楚上面这句。
CARRY_SELECT_VALUES = {"不涉及或无此需求"}

DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() == "true"

# 一个月预建几次发版的列。超出的由 Webb 手动建，三个脚本都只认已经存在的列
# （blind_test_tagging.py / blind_test_progress_check.py / blind_test_screenshot_check.py）
PREBUILD_ROUNDS = 3

# 列名模板要跟上面三个脚本保持一致，改名得一起改，并同步飞书表里已有的列
ROUND_MAC_FIELD = "第{n}次发版-Mac结果"
ROUND_IPHONE_FIELD = "第{n}次发版-iPhone结果"
ROUND_MAC_SHOT = "第{n}次发版-Mac截图"
ROUND_IPHONE_SHOT = "第{n}次发版-iPhone截图"


def build_new_table_fields(module_options):
    fields = [
        {"field_name": "目标", "type": 1},          # 存用例库主键 ID，不是描述
        {"field_name": "目标描述", "type": 1},      # 描述原文
        {"field_name": "二级模块", "type": 3, "property": {"options": module_options}},
        {"field_name": "是否主流程", "type": 3, "property": {"options": [
            {"name": "是"}, {"name": "否"}
        ]}},
        {"field_name": "验收人", "type": 11},
        {"field_name": "iPhone验收结果", "type": 3, "property": {"options": RESULT_OPTIONS}},
        {"field_name": "Mac验收结果", "type": 3, "property": {"options": RESULT_OPTIONS}},
        # 结果填了通过/不通过就必须配截图，校验见 blind_test_screenshot_check.py
        {"field_name": "iPhone截图", "type": 17},
        {"field_name": "Mac截图", "type": 17},
        {"field_name": "iPhone验收时间", "type": 1002},   # 修改时间，自动填，不用人维护
        {"field_name": "Mac验收时间", "type": 1002},
        {"field_name": "本次抽检版本号", "type": 4},  # 多选，支持一条用例同时被多个发布日期标记
    ]
    for n in range(1, PREBUILD_ROUNDS + 1):
        fields += [
            {"field_name": ROUND_MAC_FIELD.format(n=n), "type": 3, "property": {"options": RESULT_OPTIONS}},
            {"field_name": ROUND_MAC_SHOT.format(n=n), "type": 17},
            {"field_name": ROUND_IPHONE_FIELD.format(n=n), "type": 3, "property": {"options": RESULT_OPTIONS}},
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


def build_carry_index(token, now):
    """读上月验收表，按用例 ID（「目标」列）建索引：id → 要带过来的字段。
    对不上的（这个月新增的用例、上月被删的行）自然就带不到，不用特殊处理。"""
    name = prev_table_name(now)
    table_id = find_table_by_name(token, name)
    if not table_id:
        print(f"⚠️ 找不到上月表「{name}」，本月不继承任何值（不影响建表）")
        return {}, name

    records = get_all_records(token, table_id)
    index, no_id = {}, 0
    for r in records:
        f = r["fields"]
        nf = {norm(k): v for k, v in f.items()}
        case_id = get_text_value(f, FIELD_SOURCE_TARGET).strip()
        if not case_id:
            no_id += 1          # 上月表里没填 ID 的行，对不上，只能跳过
            continue
        carried = {}
        for src, dst in CARRY_ATTACHMENT.items():
            atts = nf.get(norm(src)) or []
            tokens = [{"file_token": a["file_token"]} for a in atts
                      if isinstance(a, dict) and a.get("file_token")]
            if tokens:
                carried[dst] = tokens
        for src, dst in CARRY_SELECT.items():
            val = get_select_value(nf, norm(src)).strip()
            if val and (CARRY_SELECT_VALUES is None or val in CARRY_SELECT_VALUES):
                carried[dst] = val
        if carried:
            index[case_id] = carried
    print(f"上月表「{name}」读到 {len(records)} 行，其中 {len(index)} 行有值可继承"
          + (f"（{no_id} 行没填「{FIELD_SOURCE_TARGET}」，对不上，跳过）" if no_id else ""))
    return index, name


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


def strip_attachments(chunk):
    """把附件字段摘掉，用于继承失败时的降级重试。"""
    out = []
    for r in chunk:
        out.append({k: v for k, v in r.items() if k not in CARRY_ATTACHMENT.values()})
    return out


def batch_create_records(token, table_id, records, app_token=BASE_APP_TOKEN, chunk_size=500):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"
    dropped = 0
    for i in range(0, len(records), chunk_size):
        chunk = records[i:i + chunk_size]
        resp = requests.post(url, headers=headers,
                             json={"records": [{"fields": r} for r in chunk]}, timeout=30)
        data = resp.json()
        if data.get("code") != 0:
            # 最可能的原因是跨表复用 file_token 不被接受。
            # 建表这件事一个月只能干一次，绝不能因为"截图没带过来"就整个失败、
            # 留下一张半成品表，所以这里降级重试一次：把附件摘掉，用例照样建全。
            print(f"⚠️ 带附件写入失败（第{i}条起）：{data}")
            print("   降级重试：这一批不带附件")
            resp = requests.post(url, headers=headers,
                                 json={"records": [{"fields": r} for r in strip_attachments(chunk)]},
                                 timeout=30)
            data = resp.json()
            if data.get("code") != 0:
                raise RuntimeError(f"批量写入失败（第{i}条起，已去掉附件仍失败）：{data}")
            dropped += len(chunk)
        print(f"已写入 {min(i + chunk_size, len(records))}/{len(records)} 条")
    if dropped:
        print(f"⚠️ 其中 {dropped} 条是去掉附件后才写进去的，Mac 截图没能继承。"
              f"跨表复用 file_token 这条路走不通，要带图就得改成下载再上传")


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

        new_table_id = create_table(token, target_table_name, build_new_table_fields(module_options))
        print(f"已创建新表：{target_table_name}（table_id: {new_table_id}）")

    # ===== 第三步：读取用例库，按顺序循环分配，批量写入 =====
    source_records = get_all_records(token, SOURCE_TABLE_ID)
    print(f"用例库共 {len(source_records)} 条")

    carry_index, carry_from = ({}, None)
    if CARRY_ENABLED:
        carry_index, carry_from = build_carry_index(token, now)

    records_to_insert = []
    missing_id = []
    carried_stat = collections.Counter()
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
        # 上月已有的值跟着用例 ID 走。建表时一次写进去，不用建完再 update 一遍
        for dst, val in carry_index.get(case_id.strip(), {}).items():
            row[dst] = val
            carried_stat[dst] += 1
        records_to_insert.append(row)
    if missing_id:
        # 没 ID 的用例建出来就是断链的，宁可停下让人先去补，也不要默默写进去
        raise RuntimeError(
            f"用例库有 {len(missing_id)} 条没有「{FIELD_SOURCE_ID}」，建表会产生断链的行，"
            f"先去补齐再跑。样例：{missing_id[:5]}")

    if CARRY_ENABLED:
        if carried_stat:
            print("从上月表继承：" + "、".join(f"{k} {v} 行" for k, v in carried_stat.items()))
        else:
            print(f"⚠️ 没有继承到任何值（源：{carry_from}）。"
                  f"要么列名对不上，要么 ID 对不上，建表前先看一眼")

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