# -*- coding: utf-8 -*-
"""
盲测截图校验脚本
规则：某一端的验收结果填了「通过」或「不通过」，就必须在对应的截图列放图；
「待验收」「不涉及或无此需求」「免验收」和空值不需要。

检查两类问题，按验收人汇总并 @ 到人：
1. 漏填截图：结果填了但截图列是空的
2. 疑似截图错误：
   - Mac 截图列里放了竖图（多半是手机截图），iPhone 截图列里放了横图
   - 同一张图被反复用在多行（重复粘贴）
   - 放的根本不是图片文件
   「内容完全不相关」这类需要看懂图才知道的，几何特征判断不了，见 CLAUDE.md 里的说明。

需要 GitHub Actions Secrets：
- FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI
- BEEHIVE_WEBHOOK（先用测试群验证，稳定后再换成正式群的 webhook）
"""

import requests
import os
import io
import re
import json
import time
import base64
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from blind_test_registry import month_table

from beehive_people import PERSON_BEEHIVE_ID, NAME_ALIAS, beehive_id, mention, beehive_send

from PIL import Image

BEIJING_TZ = timezone(timedelta(hours=8))

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]
BEEHIVE_WEBHOOK = os.environ.get("BEEHIVE_WEBHOOK", "")

# 当月验收表所在的 Base，2026-12 起一个月一个，运行时从索引表取（见 blind_test_registry.py）。
# 不要再写死 token；main() 里 month_table() 赋值之后，下面的调用点照常用这个名字。
BLIND_TEST_APP_TOKEN = None

# 节点更新总表：用来算"本月第几次发版"，跟 blind_test_tagging.py 一致
NODE_APP_TOKEN = "IC7ObBQ2ya2H4FsqT3ocPreYned"
NODE_TABLE_ID = "tblSDaRAkltfVtx6"
FIELD_NODE_RELEASE_DATE = "版本发布日期"

# 校验范围：round = 只校验当前这一轮发版的列（默认，刚上规则时历史欠账太多）；
#          all  = 总验收列 + 所有轮次一起校验
SCOPE = os.environ.get("SCOPE", "round").strip().lower()

# GROUPS：白名单，只校验这几个分组，逗号分隔。留空=SCOPE 范围内的全部分组。
# yml 默认「总验收」——2026-11-27 起只催总验收，各次发版一律不催。
#
# 白名单 vs 黑名单，取决于"新出现的分组默认该不该催"，没有哪个天然更好：
#   11-13：要催以后的新轮次 → 白名单会把第3次发版静默挡掉，所以用黑名单。
#   11-27：发版抽检打标已停用，不会再有新轮次 → 要表达"永远只看总验收"，
#          白名单一句话说清；黑名单得每出一轮补一次，迟早漏。
GROUPS_INPUT = os.environ.get("GROUPS", "").strip()

# EXCLUDE_GROUPS：黑名单，不催这几个分组。白名单已经收到只剩总验收，
# 这个现在默认空着，留给临时排查用（两个同时填：先白名单筛，再黑名单剔）。
EXCLUDE_GROUPS_INPUT = os.environ.get("EXCLUDE_GROUPS", "").strip()


def parse_groups(raw):
    return {g.strip() for g in raw.replace("，", ",").split(",") if g.strip()}

# DM=true（默认）：明细按人飞书私信，群里只发一条汇总。
# DM=false：回到老行为，每个分组在群里发一条完整明细。
# 蜂巢暂时没有私信能力，所以私信走飞书；群消息还是走蜂巢。
SEND_DM = os.environ.get("DM", "true").strip().lower() != "false"
def table_url(table_id):
    """直接定位到当月那张表。Base 和 table_id 都是运行时从索引表查的。
    ⚠️ 以前这里是导入时拼好的 BASE_URL 常量——Base 改成运行时取之后，
       导入那一刻 token 还是 None，链接会变成 /base/None。所以必须调用时再拼。"""
    return f"https://pcnpuds47gj5.feishu.cn/base/{BLIND_TEST_APP_TOKEN}?table={table_id}"

FIELD_OWNER = "验收人"
FIELD_CASE_ID = "目标"      # 存的是用例库主键 ID，不是描述；描述在「目标描述」列


def env_int(name, default):
    """workflow_dispatch 没填的输入会传空字符串进来，不能直接 int()"""
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


# 一个月最多几次发版（超出的列由 Webb 手动建，脚本只认已经存在的列）
MAX_ROUNDS = env_int("MAX_ROUNDS", 3)

# 结果列 → 截图列。列名在飞书里偶尔带空格（"Mac 截图"），匹配时统一去掉空白
BASE_PAIRS = [
    ("Mac验收结果", "Mac截图", "Mac"),
    ("iPhone验收结果", "iPhone截图", "iPhone"),
]
ROUND_RESULT = {"Mac": "第{n}次发版-Mac结果", "iPhone": "第{n}次发版-iPhone结果"}
ROUND_SHOT = {"Mac": "第{n}次发版-Mac截图", "iPhone": "第{n}次发版-iPhone截图"}

# 填了这两个值就必须有截图；其余（空、待验收、不涉及或无此需求、免验收）不要求。
# 这里是**白名单**，所以 2026-11-30 加「免验收」选项时这行不用动——新值天然不催图。
RESULT_NEED_SHOT = {"通过", "不通过"}

# 同一张图出现在几行以上算重复粘贴
DUP_THRESHOLD = env_int("DUP_THRESHOLD", 3)
# 单次最多下载多少张图做尺寸检查，防止跑太久/太费调用
MAX_DOWNLOAD = env_int("MAX_DOWNLOAD", 300)

# 视觉校验（百炼 qwen3-vl-8b-instruct）：判"这张图是不是产品界面截图"以及
# "看着像 macOS 还是 iOS"。几何特征判不出来的"贴了张完全不相关的图"只能靠它。
# 默认关着，要开必须同时配 DASHSCOPE_API_KEY。判定结果按 file_token 永久缓存，
# 图片不会变，所以每张图只花一次钱。
VISION = os.environ.get("VISION", "").strip().lower() == "true"
DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY", "").strip()
VISION_MODEL = os.environ.get("VISION_MODEL", "").strip() or "qwen3-vl-8b-instruct"
VISION_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
# 单次最多判多少张，第一次跑建议先填个小数验证效果，别一口气把全量跑了
MAX_VISION = env_int("MAX_VISION", 400)
# 送进模型前缩到长边这么大。512 够看清是什么界面，又把 token 压到最低
VISION_MAX_SIDE = env_int("VISION_MAX_SIDE", 512)

STATE_FILE = "screenshot_state.json"

# 加白：确认过没问题的图，以后不再报。存在 state 的 "ignored" 里，跟尺寸缓存一起
# 提交回仓库，所以加一次就永久生效。
# 手动触发时用 ignore / unignore 传图片编号（报告里每条疑似后面那个 [xxxxxxxx]），
# 逗号分隔；也可以传完整 file_token。
IGNORE_INPUT = os.environ.get("IGNORE", "").strip()
UNIGNORE_INPUT = os.environ.get("UNIGNORE", "").strip()


def short_id(file_token):
    """报告里给人看的图片编号，取 file_token 前 8 位"""
    return file_token[:8]


def resolve_tokens(raw, known_tokens):
    """把用户填的编号/完整 token 解析成真正的 file_token。
    编号是前缀，所以可能撞车或者找不到，都要说清楚，不能默默吞掉"""
    out, unknown, ambiguous = [], [], []
    for piece in (raw or "").replace("，", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        hits = [t for t in known_tokens if t == piece or t.startswith(piece)]
        if len(hits) == 1:
            out.append(hits[0])
        elif not hits:
            unknown.append(piece)
        else:
            ambiguous.append(piece)
    return out, unknown, ambiguous

DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() == "true"
FORCE_SEND = os.environ.get("FORCE_SEND", "").strip().lower() == "true"

RETRYABLE_CODES = {1254290, 1254291, 1254607, 1255001, 1255040, 99991400}


def api(method, url, token=None, params=None, body=None, timeout=20, tries=4):
    headers = {"Authorization": f"Bearer {token}"} if token else None
    delay = 2
    for attempt in range(1, tries + 1):
        reason = None
        try:
            resp = requests.request(method, url, headers=headers, params=params, json=body, timeout=timeout)
            if resp.status_code in (429, 500, 502, 503, 504):
                reason = f"HTTP {resp.status_code}"
            else:
                data = resp.json()
                code = data.get("code")
                if code == 0:
                    return data
                if code in RETRYABLE_CODES:
                    reason = f"飞书 code={code} {data.get('msg')}"
                else:
                    return data
        except requests.RequestException as e:
            reason = f"请求异常 {e}"
        if attempt == tries:
            raise RuntimeError(f"请求失败（已重试{tries}次）：{url.split('/open-apis/')[-1]} → {reason}")
        print(f"⚠️ 第{attempt}次失败（{reason}），{delay}s 后重试")
        time.sleep(delay)
        delay *= 2


def get_tenant_token():
    data = api("POST", "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
               body={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET})
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败（检查 FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI）：{data}")
    return data["tenant_access_token"]


def get_all_records(token, app_token, table_id):
    records, page_token = [], None
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    while True:
        params = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        data = api("GET", url, token=token, params=params)
        if data.get("code") != 0:
            raise RuntimeError(f"拉取记录失败：{data}")
        records.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"].get("page_token")
    return records


def get_all_tables(token, app_token):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables"
    tables, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api("GET", url, token=token, params=params)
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


def get_field_names(token, app_token, table_id):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    data = api("GET", url, token=token, params={"page_size": 100})
    if data.get("code") != 0:
        raise RuntimeError(f"拉取字段失败：{data}")
    return [f["field_name"] for f in data["data"]["items"]]


def norm(name):
    """列名匹配统一去掉空白：飞书里手建的列名经常多一个空格（"Mac 截图"）"""
    return "".join(name.split())


def resolve(field_names, wanted):
    """按去空白后的名字找真实列名，找不到返回 None"""
    target = norm(wanted)
    for name in field_names:
        if norm(name) == target:
            return name
    return None


def get_select_value(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        first = value[0]
        return first.get("text", "") if isinstance(first, dict) else str(first)
    return ""


def get_person_name(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("name", "未知")
    return "未知"


def get_person(fields, field_name):
    """返回 (姓名, 飞书 open_id)。人员字段自带 open_id，发私信不需要另外维护映射表"""
    value = fields.get(field_name)
    if isinstance(value, list) and value:
        first = value[0]
        if isinstance(first, dict):
            return first.get("name", "未知"), first.get("id") or ""
    return "未知", ""


def send_feishu_dm(token, open_id, text):
    """给单个人发飞书私聊文本消息。需要应用开通 im:message:send_as_bot 权限"""
    data = api("POST", "https://open.feishu.cn/open-apis/im/v1/messages",
               token=token, params={"receive_id_type": "open_id"},
               body={"receive_id": open_id, "msg_type": "text",
                     "content": json.dumps({"text": text}, ensure_ascii=False)})
    if data.get("code") != 0:
        return False, f"code={data.get('code')} {data.get('msg')}"
    return True, ""


def get_attachments(fields, field_name):
    value = fields.get(field_name)
    return [a for a in value if isinstance(a, dict)] if isinstance(value, list) else []


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# 图片魔数 → 格式名。Pillow 解不开的时候要先问一句"这到底是什么文件"，
# 不能一律当成"坏图"报给验收人：
#   2026-11-27 第一次把"解不开"报出去，59 处里 59 处集中在同一个人的 iPhone 列，
#   这种分布不可能是文件各自损坏，只能是某个格式我们读不了。靠猜要么冤枉人、
#   要么只能整类放过，所以这里按魔数把三种情况分开。
_IMAGE_BRANDS = {"heic", "heix", "heim", "heis", "hevc", "hevx",
                 "mif1", "msf1", "avif", "avis"}
_VIDEO_BRANDS = {"isom", "iso2", "mp41", "mp42", "qt  ", "M4V ", "M4A ", "3gp4"}

def sniff_format(raw):
    """按文件头认格式，返回 (格式名, 是不是图片)。认不出来返回 (None, None)。
    是不是图片这一位决定了责任归谁：图片=我们的解码能力不够，不是图片=人放错了。"""
    if not raw or len(raw) < 12:
        return None, None
    if raw[:8] == b"\x89PNG\r\n\x1a\n":      return "PNG", True
    if raw[:3] == b"\xff\xd8\xff":            return "JPEG", True
    if raw[:4] in (b"GIF8",):                  return "GIF", True
    if raw[:2] == b"BM":                       return "BMP", True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":          return "WEBP", True
    if raw[:4] in (b"II*\x00", b"MM\x00*"):    return "TIFF", True
    if raw[:4] == b"%PDF":                     return "PDF", False
    if raw[4:8] == b"ftyp":
        brand = raw[8:12].decode("latin-1")
        if brand in _IMAGE_BRANDS:
            return brand.upper().strip(), True      # HEIC/AVIF 这类：图片，但 Pillow 读不了
        if brand in _VIDEO_BRANDS:
            return "MP4/MOV", False                 # 改了扩展名的视频，这是真放错
        return f"ftyp:{brand.strip()}", None
    return None, None


def broken_note(platform, at, fmt, ft):
    """报告里那句话。认出格式就直说是什么，省得验收人点开看半天还以为是图裂了。"""
    if fmt:
        return f"{platform}｜{at}放的不是图片（文件其实是 {fmt}）[{short_id(ft)}]"
    return f"{platform}｜{at}附件打不开，可能是残图 [{short_id(ft)}]"


def download_image(token, file_token):
    """下载附件，返回 (宽高, 原始字节, 失败原因)。一张图只下一次，尺寸和视觉校验共用。
    失败原因：
      None                 成功
      "fetch"              网络/接口没拿到 —— 瞬时问题，调用方不要报给验收人，下轮重试
      "unsupported:<格式>"  是正经图片，但 Pillow 解不开（HEIC/AVIF 等）—— 我们的能力问题，不报
      "broken:<格式>"       拿到字节但不是图片（改名的视频、PDF 等）—— 人放错了，要报
      "broken"             连格式都认不出来 —— 大概是残图，也要报
    这几种必须分开：混在一起要么漏报坏文件，要么网络一抖、遇上个 HEIC 就冤枉人。"""
    url = f"https://open.feishu.cn/open-apis/drive/v1/medias/{file_token}/download"
    try:
        resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if resp.status_code != 200 or resp.content[:1] == b"{":
            # 网络/接口层面没拿到。瞬时问题，不能算到验收人头上
            return None, None, "fetch"
        with Image.open(io.BytesIO(resp.content)) as img:
            return img.size, resp.content, None
    except requests.RequestException as e:
        print(f"⚠️ 下载附件 {file_token} 失败（网络）：{e}")
        return None, None, "fetch"
    except Exception as e:
        # 字节拿到了但 Pillow 解不开。先按魔数认一下是什么东西再决定报不报：
        # 是图片（HEIC/AVIF）就是我们解码能力不够，报出去等于让人去改一张没问题的图；
        # 不是图片（改名的视频、PDF）或者认都认不出来，才是真要报的缺陷。
        # 2026-11-27 之前这里 return 完就被调用方 `if not size: continue` 静默吞掉了，
        # 当天改成一律报出去，又马上在 59 处里撞上这个假阳性，于是有了下面这层分流。
        fmt, is_image = sniff_format(resp.content)
        if is_image:
            print(f"⚠️ 附件 {file_token} 是 {fmt}，Pillow 读不了（不报，当没检查）：{e}")
            return None, None, f"unsupported:{fmt}"
        if fmt:
            print(f"⚠️ 附件 {file_token} 其实是 {fmt}，不是图片：{e}")
            return None, None, f"broken:{fmt}"
        print(f"⚠️ 附件 {file_token} 格式认不出来，可能是残图：{e}")
        return None, None, "broken"


VISION_PROMPT = (
    "你在检查一张软件验收截图是否放对了地方。只看图，不要推测。\n"
    "严格按这个 JSON 回答，不要加任何别的文字：\n"
    '{"is_ui": true/false, "platform": "macOS"|"iOS"|"Web"|"其他", "note": "十个字以内"}\n'
    "is_ui：这是不是电脑或手机上的软件/网页界面截图。"
    "是界面截图就 true；生活照、风景、人像、表情包、纯色块、拍屏照片、"
    "手写纸张、空白图这些都 false。\n"
    "platform：界面本身看着是 macOS 桌面应用、iOS 手机应用、还是浏览器网页。"
    "看不准就填「其他」，不要猜。"
)


def _shrink(raw, max_side):
    """缩到长边 max_side 再转 JPEG，省 token。失败就原样返回"""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img = img.convert("RGB")
            w, h = img.size
            if max(w, h) > max_side:
                scale = max_side / max(w, h)
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            return buf.getvalue()
    except Exception:
        return raw


def vision_judge(raw):
    """问百炼这张图是什么。返回 dict 或 None（失败时返回 None，调用方当"没判过"处理，
    绝不能把失败当成"有问题"报出去）"""
    data_url = "data:image/jpeg;base64," + base64.b64encode(
        _shrink(raw, VISION_MAX_SIDE)).decode()
    body = {
        "model": VISION_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": VISION_PROMPT},
        ]}],
        "temperature": 0,
        "max_tokens": 200,
    }
    headers = {"Authorization": f"Bearer {DASHSCOPE_API_KEY}",
               "Content-Type": "application/json"}
    delay = 2
    for attempt in range(1, 4):
        try:
            resp = requests.post(VISION_URL, headers=headers, json=body, timeout=60)
            if resp.status_code == 200:
                txt = resp.json()["choices"][0]["message"]["content"].strip()
                m = re.search(r"\{.*\}", txt, re.S)        # 模型偶尔会包一层 ```json
                if not m:
                    print(f"⚠️ 视觉返回解析不了：{txt[:80]}")
                    return None
                out = json.loads(m.group())
                return {"is_ui": bool(out.get("is_ui", True)),
                        "platform": str(out.get("platform", "其他")),
                        "note": str(out.get("note", ""))[:20]}
            if resp.status_code not in (429, 500, 502, 503, 504):
                print(f"⚠️ 视觉接口 HTTP {resp.status_code}：{resp.text[:120]}")
                return None
        except Exception as e:
            print(f"⚠️ 视觉接口异常：{e}")
        if attempt < 3:
            time.sleep(delay)
            delay *= 2
    return None


# 手机整屏截图的尺寸特征。要防的是"把手机整屏图贴到 Mac 列"，
# 而手机整屏截图的尺寸一定精确等于某个设备分辨率；人在 Mac 上裁出来的
# 一小块是任意尺寸，所以只认分辨率、不认"是不是竖图"，误报趋近于零。
PHONE_RESOLUTIONS = {
    (1320, 2868),   # iPhone 16 Pro Max
    (1206, 2622),   # iPhone 16 Pro
    (1179, 2556),   # iPhone 15/16 Pro、15/16
    (1290, 2796),   # iPhone 14/15/16 Plus、Pro Max
    (1170, 2532),   # iPhone 12/13/14
    (1284, 2778),   # iPhone 12/13 Pro Max
    (1125, 2436),   # iPhone X/XS/11 Pro
    (1242, 2688),   # iPhone XS Max/11 Pro Max
    (828, 1792),    # iPhone XR/11
    (750, 1334),    # iPhone SE2/SE3/7/8
    (640, 1136),    # iPhone SE1
    (1080, 2340),   # 安卓常见
    (1080, 2400),
    (1440, 3200),
}
# 有人会把截图等比缩小再传，尺寸就对不上了，所以比例也认
PHONE_RATIOS = sorted({round(h / w, 4) for w, h in PHONE_RESOLUTIONS})
RATIO_TOLERANCE = 0.01   # 1%
# 比例匹配必须卡尺寸上限，否则会冤枉 Mac 的宽窗口截图。
# 2026-11-13 踩过：4610×2126 的比例 2.168 正好落在 iPhone 比例的 1% 内被报了出来，
# 但手机整屏截图长边最大 3200（1440×3200），没有手机会输出 4610。
PHONE_MAX_LONG_SIDE = 3300


def _is_phone_shot(w, h):
    """这张图是不是一张"没动过的手机整屏截图"（含横屏和等比缩放）"""
    if (w, h) in PHONE_RESOLUTIONS or (h, w) in PHONE_RESOLUTIONS:
        return True
    # 等比缩放：比例对上且仍是整屏量级（裁出来的小块比例几乎不可能正好落在设备比例上）
    long_side, short_side = max(w, h), min(w, h)
    if short_side < 500 or long_side > PHONE_MAX_LONG_SIDE:
        return False
    ratio = round(long_side / short_side, 4)
    return any(abs(ratio - r) <= r * RATIO_TOLERANCE for r in PHONE_RATIOS)


def parse_date(ms_timestamp):
    """飞书日期字段换算成北京时间后固定停在23:00，需要再加1小时才能拿到正确日期"""
    if not ms_timestamp:
        return None
    return datetime.fromtimestamp(ms_timestamp / 1000, tz=BEIJING_TZ) + timedelta(hours=1)


def current_round(token, now):
    """当前是本月第几次发版：当月发布日期排序后，取今天所属的那一轮
    （今天还没到第一次发布就算第1轮，过了最后一次就算最后一轮）"""
    dates = sorted({d for d in (parse_date(r.get("fields", {}).get(FIELD_NODE_RELEASE_DATE))
                                for r in get_all_records(token, NODE_APP_TOKEN, NODE_TABLE_ID))
                    if d and d.year == now.year and d.month == now.month})
    if not dates:
        return None
    today = now.date()
    for i, d in enumerate(dates):
        if today <= d.date():
            return i + 1
    return len(dates)


def build_pairs(field_names, only_round=None):
    """返回 [(结果列, 截图列, 端, 分组名)]，只保留表里真实存在的列。
    only_round 不为空时，只校验那一轮的列，总验收列和其它轮次都不看"""
    pairs = []
    if only_round is None:
        for result_name, shot_name, platform in BASE_PAIRS:
            r = resolve(field_names, result_name)
            s = resolve(field_names, shot_name)
            if r and s:
                pairs.append((r, s, platform, "总验收"))
            elif r and not s:
                print(f"⚠️ 有结果列「{r}」但找不到对应的截图列「{shot_name}」，这一组跳过")
    rounds = [only_round] if only_round else range(1, MAX_ROUNDS + 1)
    for n in rounds:
        for platform in ("Mac", "iPhone"):
            r = resolve(field_names, ROUND_RESULT[platform].format(n=n))
            s = resolve(field_names, ROUND_SHOT[platform].format(n=n))
            if r and s:
                pairs.append((r, s, platform, f"第{n}次发版"))
            elif r and not s:
                print(f"⚠️ 有结果列「{r}」但找不到对应的截图列，这一组跳过")
    return pairs


def main():
    global BLIND_TEST_APP_TOKEN
    now = datetime.now(BEIJING_TZ)
    if now.weekday() not in (0, 2, 4) and not FORCE_SEND:
        print(f"今天（北京时间 {now:%Y-%m-%d}）不是周一/三/五，跳过。手动触发传 force_send=true 可强制执行")
        return

    token = get_tenant_token()
    table_name = f"M{now.month}验收表"
    BLIND_TEST_APP_TOKEN, table_id = month_table(token, now.year, now.month)
    if not table_id:
        raise RuntimeError(f"没找到 {table_name}")

    only_round = None
    if SCOPE == "round":
        only_round = current_round(token, now)
        if only_round is None:
            print("节点更新总表里本月没有填发布日期，算不出当前是第几次发版，跳过")
            return

    field_names = get_field_names(token, BLIND_TEST_APP_TOKEN, table_id)
    pairs = build_pairs(field_names, only_round)
    if not pairs:
        print(f"没有任何「结果列 + 截图列」配对（SCOPE={SCOPE}），跳过")
        return
    known = {g for *_r, g in pairs}
    if GROUPS_INPUT:
        want = parse_groups(GROUPS_INPUT)
        if want - known:
            print(f"⚠️ groups 里这些分组在表里不存在，已忽略：{'、'.join(sorted(want - known))}"
                  f"（可选的有 {'、'.join(sorted(known))}）")
        pairs = [x for x in pairs if x[3] in want]
    if EXCLUDE_GROUPS_INPUT:
        skip = parse_groups(EXCLUDE_GROUPS_INPUT)
        if skip - known:
            print(f"⚠️ exclude_groups 里这些分组在表里不存在，无所谓但提一下："
                  f"{'、'.join(sorted(skip - known))}")
        dropped = sorted({g for *_r, g in pairs} & skip)
        pairs = [x for x in pairs if x[3] not in skip]
        if dropped:
            print(f"按 exclude_groups 跳过：{'、'.join(dropped)}")
    if not pairs:
        print(f"过滤之后没有任何分组可校验（groups={GROUPS_INPUT!r} "
              f"exclude_groups={EXCLUDE_GROUPS_INPUT!r}），跳过")
        return
    scope_desc = f"只看第{only_round}次发版" if only_round else "总验收 + 全部轮次"
    if GROUPS_INPUT or EXCLUDE_GROUPS_INPUT:
        scope_desc = "、".join(dict.fromkeys(g for *_r, g in pairs))
    print(f"{table_name}：校验范围 {scope_desc}，参与的列 {len(pairs)} 组 → "
          + "、".join(f"{g}/{p}" for _r, _s, p, g in pairs))

    records = get_all_records(token, BLIND_TEST_APP_TOKEN, table_id)
    print(f"记录条数：{len(records)}")

    # 报告按分组拆成多条消息发，所以统计也要按分组分开存，不能再拼成"分组-端"字符串
    missing = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))  # 组 → 人 → 端 → 漏填数
    shot_refs = defaultdict(list)                        # file_token → [(人, 组, 端)]
    to_check = []                                        # 待下载检查的图
    filled = defaultdict(int)                            # 组 → 已填截图数
    group_order = list(dict.fromkeys(g for *_r, g in pairs))
    owner_open_id = {}                                   # 姓名 → 飞书 open_id

    for r in records:
        fields = r["fields"]
        owner, open_id = get_person(fields, FIELD_OWNER)
        if open_id:
            owner_open_id.setdefault(owner, open_id)
        # 「目标」列 2026-11-09 起存的是用例库主键 ID，报警时带上它，
        # 收到消息的人才知道去表里找哪一行（光给图片编号没法索引）
        case_id = get_select_value(fields, FIELD_CASE_ID).strip()
        for result_name, shot_name, platform, group in pairs:
            if get_select_value(fields, result_name).strip() not in RESULT_NEED_SHOT:
                continue
            shots = get_attachments(fields, shot_name)
            if not shots:
                missing[group][owner][platform] += 1
                continue
            filled[group] += 1
            for a in shots:
                ft = a.get("file_token")
                if not ft:
                    continue
                shot_refs[ft].append((owner, group, platform, case_id))
                to_check.append((ft, a.get("name", ""), a.get("type", ""),
                                 owner, group, platform, case_id))

    # ---------- 图片本身的检查 ----------
    state = load_state()
    sizes = state.get("sizes", {})
    ignored = state.get("ignored", {})
    vision_cache = state.get("vision", {})     # file_token → 模型判定，图不会变所以永久有效
    # file_token → 格式名（认不出来是空串）。放错的文件记下来，别每轮重下。
    # 2026-11-27 这里存的是"判定日期"，换成格式名之后旧值（日期字符串）会被
    # broken_note 当成格式印出来，所以那次换语义时顺手清空了一次缓存。
    broken = state.get("broken", {})
    # file_token → 格式名。我们解不了的格式（HEIC/AVIF），单独记，既不报也不重下
    unsupported = state.get("unsupported", {})

    # 本次跑之前先处理加白/取消加白的输入
    all_tokens = sorted({t for t, *_ in to_check})
    if UNIGNORE_INPUT:
        # 去重：同一个 token 可能既在 ignored 里又在本次的图里，不去重会被当成"编号撞车"
        hit, unknown, ambi = resolve_tokens(UNIGNORE_INPUT, sorted(set(ignored) | set(all_tokens)))
        for t in hit:
            ignored.pop(t, None)
            print(f"↩️ 取消加白 {short_id(t)}")
        for t in unknown:
            print(f"⚠️ 取消加白失败：找不到编号 {t}")
        for t in ambi:
            print(f"⚠️ 取消加白失败：编号 {t} 对应多张图，请填完整 file_token")
    if IGNORE_INPUT:
        hit, unknown, ambi = resolve_tokens(IGNORE_INPUT, all_tokens)
        for t in hit:
            ignored[t] = now.strftime("%Y-%m-%d")
            print(f"✅ 已加白 {short_id(t)}")
        for t in unknown:
            print(f"⚠️ 加白失败：这次的图里找不到编号 {t}（只能加白本次报告里出现过的图）")
        for t in ambi:
            print(f"⚠️ 加白失败：编号 {t} 对应多张图，请填完整 file_token")

    if VISION and not DASHSCOPE_API_KEY:
        print("⚠️ VISION=true 但没配 DASHSCOPE_API_KEY，这次跳过视觉校验")
    use_vision = VISION and bool(DASHSCOPE_API_KEY)

    wrong = defaultdict(lambda: defaultdict(list))     # 组 → 人 → [问题描述]
    vision_called = vision_hit = 0
    downloaded = 0
    from_cache = 0
    ignored_hits = 0
    broken_hits = 0        # 附件不是图片，报出去
    unsupported_hits = 0   # 格式我们读不了，不报
    fetch_failed = 0       # 网络没拿到，不报，只记日志
    budget_skipped = 0     # MAX_DOWNLOAD 用完没轮到，不报
    seen = set()
    for ft, fname, mime, owner, group, platform, case_id in to_check:
        at = f"用例 {case_id}｜" if case_id else ""
        if ft in ignored:
            ignored_hits += 1
            continue
        if mime and not mime.startswith("image/"):
            wrong[group][owner].append(f"{platform}｜{at}放的不是图片（{fname or mime}）")
            continue
        if ft in seen:
            continue
        seen.add(ft)
        # 要不要下载：尺寸没缓存，或者开了视觉但这张还没判过
        need_vision = use_vision and ft not in vision_cache and vision_called < MAX_VISION
        raw = None
        if ft in unsupported:
            # 格式我们读不了（HEIC 之类）。不是人的问题，当这张没检查过，也别重下
            unsupported_hits += 1
            continue
        if ft in broken:
            # 上次就判定过"打不开"，不用再下一遍白耗 MAX_DOWNLOAD 配额
            wrong[group][owner].append(broken_note(platform, at, broken[ft], ft))
            broken_hits += 1
            continue
        if ft not in sizes or need_vision:
            if ft not in sizes and downloaded >= MAX_DOWNLOAD:
                budget_skipped += 1
                continue
            fetched, raw, err = download_image(token, ft)
            downloaded += 1
            if fetched:
                sizes[ft] = list(fetched)
            elif err and err.startswith("unsupported:"):
                unsupported[ft] = err.split(":", 1)[1]
                unsupported_hits += 1      # 我们读不了，不算到验收人头上
                continue
            elif err and err.startswith("broken"):
                # 记下格式，缓存命中时报告措辞才能跟首次一致
                broken[ft] = err.split(":", 1)[1] if ":" in err else ""
                wrong[group][owner].append(broken_note(platform, at, broken[ft], ft))
                broken_hits += 1
                continue
            elif err == "fetch":
                fetch_failed += 1       # 瞬时问题，不报给验收人，只在日志里计数
                continue
        else:
            from_cache += 1

        if need_vision and raw:
            verdict = vision_judge(raw)
            vision_called += 1
            if verdict:
                vision_cache[ft] = verdict
            time.sleep(0.15)       # 限流 10 次/秒，留点余量

        size = sizes.get(ft)
        if not size:
            continue
        w, h = size
        phone = _is_phone_shot(w, h)
        if platform == "Mac" and phone:
            wrong[group][owner].append(f"Mac｜{at}手机整屏截图（{w}×{h}）[{short_id(ft)}]")
        elif platform == "iPhone" and not phone and w > h * 1.2 and w >= 1200:
            wrong[group][owner].append(f"iPhone｜{at}大横图（{w}×{h}，疑似电脑截图）[{short_id(ft)}]")

        # 视觉判定。只报两种高把握的情况，拿不准（platform=Web/其他）一律不报 ——
        # 后台类用例本来就在浏览器里验，Web 出现在哪一列都正常
        v = vision_cache.get(ft)
        if v:
            if not v.get("is_ui"):
                note = f"：{v['note']}" if v.get("note") else ""
                wrong[group][owner].append(f"{platform}｜{at}不像软件界面截图{note} [{short_id(ft)}]")
                vision_hit += 1
            elif platform == "Mac" and v.get("platform") == "iOS":
                wrong[group][owner].append(f"Mac｜{at}放的看着是 iOS 界面 [{short_id(ft)}]")
                vision_hit += 1
            elif platform == "iPhone" and v.get("platform") == "macOS":
                wrong[group][owner].append(f"iPhone｜{at}放的看着是 macOS 界面 [{short_id(ft)}]")
                vision_hit += 1

    for ft, refs in shot_refs.items():
        if ft in ignored:
            continue
        rows = len({(o, g, p) for o, g, p, _c in refs})
        if len(refs) >= DUP_THRESHOLD and rows >= DUP_THRESHOLD:
            owner, group, _p, _c = refs[0]
            ids = [c for *_x, c in refs if c]
            shown = "、".join(dict.fromkeys(ids[:8])) + ("…" if len(ids) > 8 else "")
            wrong[group][owner].append(
                f"同一张图被用在 {len(refs)} 处（用例 {shown}）[{short_id(ft)}]")

    state["sizes"] = sizes
    state["ignored"] = ignored
    state["vision"] = vision_cache
    state["broken"] = broken
    state["unsupported"] = unsupported
    state["last_run"] = now.strftime("%Y-%m-%d %H:%M")
    save_state(state)

    # ---------- 拼报告：一个分组发一条消息 ----------
    # 以前所有分组挤在一条里，一次几百条没人看得下去。现在按分组拆开，
    # 干净的分组不发（只打日志），全部干净才发一条汇总。
    print(f"本次下载 {downloaded} 张 + 读缓存 {from_cache} 张"
          + (f"，跳过已加白 {ignored_hits} 处" if ignored_hits else "")
          + (f"，附件打不开 {broken_hits} 处（已报出）" if broken_hits else "")
          + (f"，{unsupported_hits} 张是读不了的格式（不报，当没检查）" if unsupported_hits else "")
          + (f"，网络没取到 {fetch_failed} 张（不报，下轮重试）" if fetch_failed else ""))
    if budget_skipped:
        print(f"⚠️ MAX_DOWNLOAD={MAX_DOWNLOAD} 已用完，还有 {budget_skipped} 张没做尺寸检查。"
              f"要扫全量就手动触发并把 max_download 调大")
    if use_vision:
        print(f"视觉校验：本次判了 {vision_called} 张（累计缓存 {len(vision_cache)} 张），"
              f"报出 {vision_hit} 处"
              + ("，已达单次上限，剩下的下次再判" if vision_called >= MAX_VISION else ""))

    def build_group_message(group):
        """返回 (text, at_names)，没问题就返回 (None, [])"""
        miss = missing.get(group) or {}
        bad = wrong.get(group) or {}
        miss_total = sum(sum(v.values()) for v in miss.values())
        wrong_total = sum(len(v) for v in bad.values())
        if not miss_total and not wrong_total:
            return None, []

        lines = [f"📸 盲测截图校验｜{table_name}｜{now:%m-%d}｜{group}",
                 f"该分组已填截图 {filled.get(group, 0)} 处"]
        at_names = []

        if miss_total:
            lines.append(f"\n❌ 漏填截图 {miss_total} 处，涉及 {len(miss)} 人：")
            for owner, detail in sorted(miss.items(), key=lambda kv: -sum(kv[1].values())):
                parts = "、".join(f"{k} {v}" for k, v in sorted(detail.items(), key=lambda kv: -kv[1]))
                lines.append(f"- {mention(owner)}：{sum(detail.values())} 处（{parts}）")
                if beehive_id(owner):
                    at_names.append(owner)

        if wrong_total:
            lines.append(f"\n⚠️ 疑似截图放错 {wrong_total} 处：")
            for owner, items in sorted(bad.items(), key=lambda kv: -len(kv[1])):
                lines.append(f"- {mention(owner)}：")
                for it in items[:5]:
                    lines.append(f"    · {it}")
                if len(items) > 5:
                    lines.append(f"    · …另有 {len(items) - 5} 处")
                if beehive_id(owner):
                    at_names.append(owner)

        lines.append("\n规则：结果填了「通过」或「不通过」就要配截图；「待验收」「不涉及或无此需求」「免验收」不用。")
        lines.append(f"{table_name}：{table_url(table_id)}")
        if wrong_total:
            lines.append("截图确认没问题的，拿后面那个 [编号] 去 Actions 手动触发本流程、填进 ignore，以后不再报。")
        return "\n".join(lines), at_names

    # ---------- DM 模式：明细私信给本人，群里只发一条汇总 ----------
    if SEND_DM:
        # 把 组→人 的统计翻成 人→组，每个人只看自己那份
        per_person = defaultdict(lambda: {"miss": defaultdict(dict), "wrong": defaultdict(list)})
        for group in group_order:
            for owner, detail in (missing.get(group) or {}).items():
                per_person[owner]["miss"][group] = dict(detail)
            for owner, items in (wrong.get(group) or {}).items():
                per_person[owner]["wrong"][group] = list(items)

        def person_total(owner):
            d = per_person[owner]
            miss = sum(sum(v.values()) for v in d["miss"].values())
            bad = sum(len(v) for v in d["wrong"].values())
            return miss, bad

        def build_dm(owner):
            d = per_person[owner]
            miss_total, wrong_total = person_total(owner)
            lines = [f"📸 盲测截图校验｜{table_name}｜{now:%m-%d}",
                     f"你名下有 {miss_total} 处漏填"
                     + (f"、{wrong_total} 处疑似放错" if wrong_total else "") + "："]
            for group in group_order:
                detail = d["miss"].get(group)
                if not detail:
                    continue
                parts = "、".join(f"{k} {v} 处" for k, v in sorted(detail.items(), key=lambda kv: -kv[1]))
                lines.append(f"【{group}】{parts}")
            if wrong_total:
                lines.append("\n⚠️ 疑似放错：")
                shown = 0
                for group in group_order:
                    for it in d["wrong"].get(group, []):
                        if shown < 10:
                            lines.append(f"· {group}-{it}")
                            shown += 1
                if wrong_total > shown:
                    lines.append(f"· …另有 {wrong_total - shown} 处")
            lines.append("\n规则：结果填了「通过」或「不通过」就要配截图；"
                         "「待验收」「不涉及或无此需求」「免验收」不用。")
            lines.append(f"{table_name}：{table_url(table_id)}")
            if wrong_total:
                lines.append("截图确认没问题的，拿后面那个 [编号] 去 Actions "
                             "手动触发「盲测截图校验」、填进 ignore，以后不再报。")
            return "\n".join(lines)

        people = sorted((o for o in per_person if person_total(o)[0] or person_total(o)[1]),
                        key=lambda o: -sum(person_total(o)))
        if not people:
            text = (f"📸 盲测截图校验｜{table_name}｜{now:%m-%d}｜{scope_desc}\n"
                    f"✅ 全部通过：没有漏填，也没有发现放错的截图\n"
                    f"{table_name}：{table_url(table_id)}")
            if DRY_RUN:
                print("\n== DRY RUN ==（不发送）\n" + text)
            else:
                beehive_send(text, [])
            return

        # 先发私信。发失败的人要在群里点出来，不能让他们以为自己没事
        dm_ok, dm_fail = [], []
        for owner in people:
            text = build_dm(owner)
            open_id = owner_open_id.get(owner)
            if not open_id:
                dm_fail.append((owner, "表里拿不到 open_id"))
                continue
            if DRY_RUN:
                print(f"\n== DRY RUN ==（不发送）私信给 {owner}（{open_id}）\n{text}")
                dm_ok.append(owner)
                continue
            ok, err = send_feishu_dm(token, open_id, text)
            (dm_ok if ok else dm_fail).append(owner if ok else (owner, err))
            if not ok:
                print(f"⚠️ 私信 {owner} 失败：{err}")

        # 群里只发汇总：每人一行总数，不展开明细
        miss_all = sum(person_total(o)[0] for o in people)
        wrong_all = sum(person_total(o)[1] for o in people)
        lines = [f"📸 盲测截图校验｜{table_name}｜{now:%m-%d}｜{scope_desc}",
                 f"❌ 漏填 {miss_all} 处"
                 + (f"、疑似放错 {wrong_all} 处" if wrong_all else "")
                 + f"，涉及 {len(people)} 人。明细已飞书私信给各位，群里只放总数："]
        at_names = []
        for owner in people:
            miss, bad = person_total(owner)
            tail_txt = f"{miss} 处" + (f" + 放错 {bad} 处" if bad else "")
            lines.append(f"- {mention(owner)}：{tail_txt}")
            if beehive_id(owner):
                at_names.append(owner)
        by_group = []
        for group in group_order:
            g = sum(sum(v.values()) for v in (missing.get(group) or {}).values())
            if g:
                by_group.append(f"{group} {g}")
        if by_group:
            lines.append("\n按分组：" + "、".join(by_group))
        lines.append(f"\n{table_name}：{table_url(table_id)}")
        if dm_fail:
            lines.append("\n⚠️ 这些人私信没发出去，请手动通知："
                         + "、".join(f"{o}（{e}）" for o, e in dm_fail))
        text = "\n".join(lines)
        if DRY_RUN:
            print("\n== DRY RUN ==（不发送）群汇总\n" + text)
            print(f"待 @ 的人：{at_names}")
        else:
            beehive_send(text, at_names)
        print(f"私信成功 {len(dm_ok)} 人，失败 {len(dm_fail)} 人")
        return

    # ---------- 非 DM 模式：一个分组在群里发一条完整明细 ----------
    sent = 0
    for group in group_order:
        text, at_names = build_group_message(group)
        if text is None:
            print(f"✅ {group}：没有漏填、没有放错，不发消息")
            continue
        sent += 1
        if DRY_RUN:
            print(f"\n== DRY RUN ==（不发送）第 {sent} 条 / 分组「{group}」\n{text}")
            print(f"待 @ 的人：{at_names}")
        else:
            beehive_send(text, at_names)

    if sent == 0:
        text = (f"📸 盲测截图校验｜{table_name}｜{now:%m-%d}｜{scope_desc}\n"
                f"✅ 全部通过：没有漏填，也没有发现放错的截图")
        if DRY_RUN:
            print("\n== DRY RUN ==（不发送）\n" + text)
        else:
            beehive_send(text, [])


if __name__ == "__main__":
    main()
