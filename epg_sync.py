#!/usr/bin/env python3
# -*- coding: utf-8 -*-
""" 每日 EPG 同步：SD-EPG 主 + zsdc/baoer 补缺 + 历史累积 + 4K 映射 修正点（相对旧版）： 1. attr_ch 提前定义，历史文件不再崩溃 2. 兜底补缺按「规范化频道名」比较，主/兜底同一台不同 ID 不会重复建频道 3. 4K 映射的频道同时补 <channel> 声明 4. 节目按 (频道, 开始时间) 排序、按频道分组输出 5. start/stop 兼容带 T 和时区（20261205T103000+0800）的写法 6. epg-full.json 的 title 取标签正文 7. 4K 映射模板优先选同一节目单源里的频道，跨源 ID 不混用 8. 保留窗口：回看 4 天 + 未来 3 天；历史累计最长 15 天，超出按天整体清理 9. 输出兼容多种写法：start/stop 缺位、日期无时间、带 T/带时区、倒装、单引号、大小写混写 """
import html as _html
import urllib.request, ssl, gzip, re, json, sys, os, io, unicodedata
from datetime import datetime, timedelta, timezone

TZ8 = timezone(timedelta(hours=8))
now = datetime.now(TZ8)
STALE_HOURS = 30         # 源最新节目落后超过这么久 → 判定过期，不用它覆盖历史（原 6，源排到当天深夜时易误判）
MIN_PROG = 20           # 少于这么多条节目视为抓取失败
KEEP_PAST_DAYS = 4      # 回看：保留过去 4 天（含今天）
KEEP_FUTURE_DAYS = 3    # 保留未来 3 天
HIST_MAX_DAYS = 15      # 累计历史最长 15 天，超过按天从最旧整批清除
_today = now.strftime("%Y%m%d")
LO_HOURS = KEEP_PAST_DAYS * 24                                   # 窗口起点：4 天前此刻
HI_YYYYMMDD = (now + timedelta(days=KEEP_FUTURE_DAYS)).strftime("%Y%m%d")
HIST_LO_YYYYMMDD = (now - timedelta(days=HIST_MAX_DAYS - 1)).strftime("%Y%m%d")
NUM2MON = {f"{i:02d}": m for i, m in enumerate(
    ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"], 1)}
HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
OUT = os.path.join(os.getcwd(), "output")
os.makedirs(OUT, exist_ok=True)
EPG_XML  = os.path.join(OUT, "epg.xml")
EPG_JSON = os.path.join(OUT, "epg-full.json")
HIST_XML = os.path.join(OUT, "epg-history.xml")
MAP_JSON = os.path.join(OUT, "epg-4k-map.json")

# 【新增】SD-EPG（山东移动同套命名，含央卫+山东各级台+4K，带剧情简介）
SD_EPG = [
    "https://gh-proxy.org/https://github.com/sggc/SD-EPG/raw/main/EPG/sggc-desc.xml.gz",
    "https://gh-proxy.com/https://github.com/sggc/SD-EPG/raw/main/EPG/sggc-desc.xml.gz",
    "https://cdn.jsdelivr.net/gh/sggc/SD-EPG@main/EPG/sggc-desc.xml.gz",
    "https://raw.githubusercontent.com/sggc/SD-EPG/main/EPG/sggc-desc.xml.gz",
]
PRIMARY = ["https://epg.zsdc.eu.org/t.xml.gz", "https://epg.zsdc.eu.org/t.xml"]
FALLBACK = ["https://baoer.org.cn/e.xml.gz", "https://baoer.org.cn/e.xml", "https://baoer.org.cn/zsdc"]

# 【新增】别名表：SD-EPG 与本地源命名不一致的台（仓库根目录 epg-alias.json，可选）
ALIAS_PATH = os.path.join(OUT, "..", "epg-alias.json")
try:
    ALIAS = json.load(open(ALIAS_PATH, encoding="utf-8"))
    print(f"🔤 别名表：{len(ALIAS)} 条")
except Exception:
    ALIAS = {}

# 同义写法归一表（顺序敏感：长词在前）
SYN = [
    ("中央电视台", "cctv"), ("中央电视", "cctv"), ("中央台", "cctv"),
    ("央视", "cctv"), ("中央", "cctv"), ("chincctv", "cctv"),
    ("湖南衛視", "hunantv"), ("湖南卫视", "hunantv"), ("湖南台", "hunantv"),
    ("浙江衛視", "zjtv"), ("浙江卫视", "zjtv"),
    ("江苏衛視", "jstv"), ("江苏卫视", "jstv"),
    ("东方衛視", "smg"), ("东方卫视", "smg"),
    ("北京衛視", "btv"), ("北京卫视", "btv"),
    ("山东衛視", "sdtv"), ("山东卫视", "sdtv"),
    ("广东衛視", "gd"), ("广东卫视", "gd"),
    # 注意：这里【不】把“卫视→tv”，否则 湖南卫视/湖北卫视/河北卫视 会被误并成一个台。
    # 繁体“衞視”统一成简体“卫视”即可（全域繁体转换在 norm_name 里做）。
    ("衞視", "卫视"), ("衛視", "卫视"), ("衞", "卫"),
    ("超高清", "hd"), ("高清", "hd"), ("超清", "hd"), ("蓝光", "hd"),
    ("体育赛事", "体育"), ("电视剧频道", "电视剧"),
]
CN_NUM = {"零": "0", "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
          "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}

# “一套/二套…十一套/第一财经”等中文序数 → 数字（只在“套/台”前替换，避免误伤）
def _cn2num(m):
    t = m.group(1)
    if t == "十":
        return "10"
    if t.startswith("十"):
        return "1" + CN_NUM.get(t[1], "")
    if t.endswith("十"):
        return CN_NUM.get(t[0], "") + "0"
    if "十" in t:
        a_, b_ = t.split("十")
        return CN_NUM.get(a_, "") + CN_NUM.get(b_, "")
    return CN_NUM.get(t, t)

RE_CN_ORD = re.compile(r"([零一二三四五六七八九十]{1,3})(?=套|台)")

# ── 卫视4K → 同名卫视（同播，节目单一致）────────────────────
FOURK_FIX = {"CCTV-4K": "CCTV-1", "CCTV4K": "CCTV-1", "CCTV-8K": "CCTV-1", "CCTV8K": "CCTV-1"}

RE_CH  = re.compile(r'<channel\b([^>]*)>(.*?)</channel>', re.S | re.I)
RE_PRG = re.compile(r'<programme\b([^>]*)>(.*?)</programme>', re.S | re.I)
RE_DN  = re.compile(r'<display-name[^>]*>([^<]*)</display-name>', re.S | re.I)
# 【新增】容错：单引号属性、斜杠自闭合 </programme />、尾部多余空格
RE_ANY_ATTR  = re.compile(r"""([A-Za-z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
RE_PRG_LOOSE = re.compile(r'<programme\b([^>]*?)(?:/>\s*>?|>(.*?)</programme\s*>)', re.S | re.I)

EPG_START = now - timedelta(hours=LO_HOURS)          # 窗口下界（4 天前此刻）
EPG_END   = now + timedelta(days=KEEP_FUTURE_DAYS)   # 窗口上界（3 天后此刻，含当天）


def time_key(s):
    """【新增】把各种时间写法统一成 14 位东八区 'YYYYMMDDHHMMSS'，识别不了返回 '' 兼容：20261205103000 / 2026-12-05T10:30:00 / 20261205T103000+0800 / 20261205103000 +0800 / 2026-12-05 10:30:00 / 20261205（只有日期）/ 05 Dec 2026 10:30:00 / 20261205T1030（缺秒）/ 2026510（日期缺前导零） """
    if not s:
        return ""
    t = s.strip()
    if t.endswith(("Z", "z")):                                    # UTC
        t = t[:-1] + "+0000"
    m = re.search(r'([+-])(\d{1,2}):?(\d{2})\s*$', t)          # 末尾时区偏移
    off = 0
    if m:
        off = (1 if m.group(1) == "+" else -1) * (int(m.group(2)) * 60 + int(m.group(3)))
        t = t[:m.start()].strip()
    d = re.sub(r'\D', '', t)                                     # 只留数字
    dt = None
    try:
        if len(d) >= 14:
            dt = datetime.strptime(d[:14], "%Y%m%d%H%M%S")
        elif len(d) == 12:                                        # 缺秒
            dt = datetime.strptime(d, "%Y%m%d%H%M")
        elif len(d) == 8:                                         # 只有日期 → 当天 00:00
            dt = datetime.strptime(d, "%Y%m%d")
        elif 5 <= len(d) <= 7 or re.search(r'[A-Za-z]{3}', s):    # 缺前导零 2026510 / 英文月名
            if re.search(r'[A-Za-z]{3}', s):
                raise ValueError("month name")
            dt = datetime.strptime(d.zfill(8), "%Y%m%d")
        else:                                                     # 倒装：05 Dec 2026 10:30
            mm = re.search(r'(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})(?:\s+(\d{1,2}):(\d{2}))?', s)
            if mm and mm.group(2).title() in NUM2MON.values():
                dt = datetime(int(mm.group(3)), NUM2MON[mm.group(2).title()], int(mm.group(1)),
                              int(mm.group(4) or 0), int(mm.group(5) or 0))
    except Exception:
        dt = None
    if dt is None:
        return ""
    return (dt - timedelta(minutes=off)).strftime("%Y%m%d%H%M%S")  # 统一换算到东八区


def attr(a, k):
    """取属性：兼容单/双引号与大小写混写"""
    for _k, v, v2 in RE_ANY_ATTR.findall(a):
        if _k.lower() == k.lower():
            return (v or v2).strip()
    return ""


def attr_ch(block):
    """【修正1】提前定义：从 channel 块取 id"""
    m = RE_CH.match(block)
    return attr(m.group(1), "id") if m else ""


T2S = str.maketrans({
    "衛": "卫", "視": "视", "東": "东", "廣": "广", "蘇": "苏", "浙": "浙", "寧": "宁",
    "遼": "辽", "慶": "庆", "貴": "贵", "蘭": "兰", "陽": "阳", "灣": "湾", "國": "国",
    "際": "际", "電": "电", "臺": "台", "盤": "盘", "劇": "剧", "場": "场", "體": "体",
    "頻": "频", "學": "学", "兒": "儿", "馬": "马", "魚": "鱼", "鳥": "鸟", "戰": "战",
    "紀": "纪", "錄": "录", "華": "华", "語": "语", "線": "线", "網": "网", "動": "动",
})


def norm_name(s):
    """频道名规范化：让各种写法都指向同一个台 大小写/全半角/空格/分隔符/画质后缀一律忽略；中英文数字统一为半角； 常见同义写法（央视/中央台/CCTV、卫视/衛視、高清/HD…）归一。 → CCTV1 / cctv1 / CCTV-1 / CCTV_1 / CCTV 1 / 央视1 / 中央1套 / CCTV1综合 都得到同一个 key "cctv1" """
    if not s:
        return ""
    s = re.sub(r'<[^>]+>', '', s)                       # 去内嵌标签
    s = unicodedata.normalize("NFKC", s)                # 全角→半角、兼容字符
    s = s.replace("\u3000", " ")
    s = ALIAS.get(s.strip(), s) or s                    # 先套用户别名表
    s = s.strip()
    # 纯 "CCTV4K/CCTV8K" 是独立频道（不是 CCTV-1 的画质变体），先占位保护
    _keep4k = ""
    m48 = re.fullmatch(r"cctv[\s\-_]*([48])k", s, re.I)
    if m48:                          # CCTV4K / CCTV8K 各自独立，不并入 CCTV-1
        _keep4k = "cctv" + m48.group(1) + "k"
        s = "cctv"
    # 反复去掉尾部画质/来源标记：(4K) 4K 超高清 高清 HD UHD FHD SDR HDR 超清 蓝光 等
    for _ in range(4):
        n = re.sub(r'[\(（\[【]\s*(?:[48]K|8K|HD|UHD|FHD|SDR|HDR|超高清|高清|超清|蓝光|标清|回放|时移|测试)\s*[\)）\]】]',
                   '', s, flags=re.I)
        n = re.sub(r'\s*(?:[48]K\s*超高清|[48]K|8K|UHD|FHD|超高清|高清|超清|蓝光|标清)(?=\s*$)', '', n, flags=re.I)
        n = re.sub(r'[\(（\[【][^\)）\]】]{0,12}(?:频道|卫视|台|HD|高清)[^\)）\]】]{0,6}[\)）\]】]$', '', n)
        n = n.strip()
        if n == s:
            break
        s = n
    s = s.translate(T2S)
    s = s.lower()
    if _keep4k:                      # 还原成统一的 "cctv4k" / "cctv8k"
        s = _keep4k
    # 中文序数 → 数字：一套→1套、十一套→11套
    s = RE_CN_ORD.sub(_cn2num, s)
    # 同义写法归一（长词在前，避免 "中央" 先命中）
    for a, b in SYN:
        s = s.replace(a, b)
    # CCTV5+ / CCTV+ 这类“+”是台号一部分，先占位保护
    s = s.replace("+", "\uf000")
    # 分隔符、空白、标点全部去掉
    s = re.sub(r'[\s\-—_+,，.。、:：;；/\\|~～·・•\'"\x60()（）\[\]【】{}]+', '', s)
    s = s.replace("\uf000", "+")
    # 注意：这里【不】删尾部“台/频道”，也不单独去空格，
    # 否则 "足球"/"足球频道"、"TVB PLUS"/"tvbplus" 会被误判为同一个台。
    # 空格已在上面的分隔符清理中去掉，CCTV 1 / CCTV-1 / CCTV_1 都能对上。
    return s


def name_key(name):
    """给 tvg-name 用的严格 key：只去大小写/空格/分隔符/画质后缀，不做同义归一"""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name).lower()
    s = re.sub(r'[\(（\[]\s*[48]k\s*[\)）\]]', '', s)
    s = re.sub(r'\s*(?:[48]k|超高清|高清|uhd)\s*$', '', s)
    return re.sub(r'[\s\-_+,，.。:：/\\|·・•]+', '', s)


def base4k(name):
    """湖南卫视4K超高清→湖南卫视 / 广东卫视(4K)→广东卫视；非4K返回None"""
    if not name:
        return None
    n = re.sub(r'[\(（\[]\s*[48]K\s*[\)）\]]', '', name.strip(), flags=re.I)
    n = re.sub(r'\s*(?:[48]K|超高清|UHD)\s*$', '', n, flags=re.I).strip()
    return n if n and n != name.strip() else None


def parse_dt(s):
    """【修正5】兼容 20261205T103000+0800 / 20261205103000 / 带空格等各种写法"""
    d = re.sub(r'\D', '', (s or ""))[:14].ljust(14, "0")
    try:
        return datetime.strptime(d, "%Y%m%d%H%M%S").replace(tzinfo=TZ8)
    except Exception:
        return None


def fetch(url, timeout=90):
    """边收边存：连接中途断开也保留已收到的部分"""
    raw = bytearray()
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=HDR), timeout=timeout)
        while True:
            b = r.read(65536)
            if not b:
                break
            raw += b
    except Exception as e:
        print(f" ⚠️ 中断/失败，保留已收到的 {len(raw)} 字节: {e}")
    return bytes(raw)


def to_text(raw, url):
    if not raw:
        return ""
    if raw[:4].lower() == b"\x1f\x8b" or url.lower().endswith(".gz"):
        for how in ("full", "partial"):
            try:
                if how == "full":
                    return gzip.decompress(raw).decode("utf-8", "ignore")
                return gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb").read().decode("utf-8", "ignore")
            except Exception as e:
                if how == "full":
                    print(f" ↻ 完整解压失败，尝试抢救已收到部分: {e}")
        return ""
    return raw.decode("utf-8", "ignore")


def load(text, tag, drop_expired=False, keep_days=0):
    """解析 XMLTV。drop_expired=True 时丢弃超出保留窗口的节目；keep_days>0 时只统计最近 keep_days 天的日期分布"""
    names, ch_blocks, progs = {}, {}, {}
    for m in RE_CH.finditer(text):
        cid = attr(m.group(1), "id")
        if not cid:
            continue
        _dn = RE_DN.search(m.group(2))
        names[cid] = _dn.group(1).strip() if _dn else cid
        ch_blocks[cid] = m.group(0)
    n_dup = n_bad = n_old = 0
    days = {}
    for m in RE_PRG_LOOSE.finditer(text):
        a = m.group(1)
        cid, st = attr(a, "channel"), time_key(attr(a, "start"))
        en = time_key(attr(a, "stop"))
        if not cid or not st:
            n_bad += 1                   # 缺 channel / start 无法识别 → 跳过
            continue
        if drop_expired and (st < EPG_START.strftime("%Y%m%d%H%M%S")
                             or (en and en > EPG_END.strftime("%Y%m%d%H%M%S"))):
            n_old += 1
            continue
        if keep_days:
            days[st[:8]] = days.get(st[:8], 0) + 1
        k = f"{cid}|{st}"
        if k in progs:
            n_dup += 1
        progs[k] = m.group(0)          # 同一频道同一时刻：后面的覆盖前面的
    msg = f" [{tag}] {len(names)} 频道 / {len(progs)} 条节目（重复 {n_dup}"
    if n_bad:
        msg += f"，写法异常已跳过 {n_bad}"
    if n_old:
        msg += f"，超出窗口丢弃 {n_old}"
    print(msg + "）")
    if keep_days:
        print(" 日期分布：" + " ".join(f"{d}:{c}" for d, c in sorted(days.items())[-keep_days:]))
    return names, ch_blocks, progs


def get_text(urls, tag, min_prog=MIN_PROG):
    for u in urls:
        print(f"📥 {tag}: {u}")
        t = to_text(fetch(u), u)
        n = len(re.findall(r'<programme\b', t))
        if n >= min_prog:
            return t, u
        print(f" ✗ 只有 {n} 条（需≥{min_prog}），换下一个")
    return "", None


# ── 1. 主源 SD-EPG ────────────────────────────────────────
p_text, p_url = get_text(SD_EPG, "主源SD-EPG")
p_names, p_ch, p_prg = load(p_text, "主源SD-EPG", drop_expired=True, keep_days=HIST_MAX_DAYS) if p_text else ({}, {}, {})


# 【新增】把 src 里主源没有的频道补进来（只补缺，不覆盖）
def merge_missing(src_names, src_ch, src_prg, tag):
    if not src_names:
        return
    p_key = {norm_name(nm): c for c, nm in p_names.items()}
    only = [c for c, nm in src_names.items() if norm_name(nm) not in p_key]
    add = sum(1 for k in src_prg if k.split("|")[0] in only)
    for c in only:
        p_names[c], p_ch[c] = src_names[c], src_ch[c]
    for k, v in src_prg.items():
        if k.split("|")[0] in only:
            p_prg.setdefault(k, v)
    print(f"🔀 {tag}只补缺：{len(only)} 个频道 / {add} 条节目；共有频道以主源为准")


# ── 2. 补缺源 zsdc → baoer：只补主源没有的台 ────────────────
s_text, s_url = get_text(PRIMARY, "补缺zsdc", min_prog=2)   # 补缺源节目少也照收
if s_text:
    s_names, s_ch, s_prg = load(s_text, "补缺zsdc", drop_expired=True)
    merge_missing(s_names, s_ch, s_prg, "zsdc")
    f_text, f_url = get_text(FALLBACK, "兜底baoer", min_prog=2)
    if f_text:
        f_names, f_ch, f_prg = load(f_text, "兜底baoer", drop_expired=True)
        merge_missing(f_names, f_ch, f_prg, "baoer")
elif p_text:
    print("⚠️ SD-EPG 失败，zsdc 也失败 → 仅用 SD-EPG")
else:
    f_text, f_url = get_text(FALLBACK, "兜底baoer", min_prog=2)
    if f_text:
        print("⚠️ SD-EPG/zsdc 全失败，baoer 接管为主源")
        p_names, p_ch, p_prg = load(f_text, "baoer主源", drop_expired=True, keep_days=HIST_MAX_DAYS)

names, ch, prg = p_names, p_ch, p_prg
SRC_PRG = prg
if not prg:
    print("⚠️ 两个源都没拿到节目 → 保留昨天的文件，不更新")
    sys.exit(0)

# ── 3. 卫视4K → 同名卫视节目单 ─────────────────────────────
alias = {}
try:
    if os.path.exists(MAP_JSON) and os.path.getsize(MAP_JSON) > 2:
        alias = json.load(open(MAP_JSON, encoding="utf-8"))
except Exception as _e:
    print(f"⚠️ 读取 {os.path.basename(MAP_JSON)} 失败：{_e}")
name2ids = {}
for cid, nm in names.items():
    name2ids.setdefault(nm, []).append(cid)
# 【修正7】按规范化名建立索引，优先用同一源（同一 src 前缀）里的频道当模板
key2ids = {}
for cid, nm in names.items():
    key2ids.setdefault(norm_name(nm), []).append(cid)
src_of = {c: k.split("|")[0] for k, v in SRC_PRG.items() for c in [k.split("|")[0]]}
src_prg_cids = {k.split("|")[0] for k in SRC_PRG}

plan = {}
for cid, nm in names.items():
    tgt = FOURK_FIX.get(nm) or base4k(nm)
    if not tgt:
        continue
    srcs = name2ids.get(tgt, []) or key2ids.get(norm_name(tgt), [])
    # 优先选本源里有节目的同台
    same = [s for s in srcs if s in src_prg_cids]
    if same:
        srcs = same
    if cid not in srcs:
        plan[cid] = srcs

added, new_ch = 0, []
for cid, srcs in plan.items():
    for k, v in list(SRC_PRG.items()):
        if k.split("|")[0] in srcs:
            nk = f"{cid}|{k.split('|')[1]}"
            if nk not in prg and nk not in SRC_PRG:
                prg[nk] = re.sub(r'(channel=")[^"]*(")', r'\g<1>' + cid + r'\g<2>', v, count=1)
                added += 1
    # 【修正3】4K 频道补 <channel> 声明，否则部分播放器不显示它的节目单
    if cid not in ch:
        ch[cid] = f'<channel id="{cid}"><display-name>{names.get(cid, cid)}</display-name></channel>'
        new_ch.append(cid)

if plan:
    print(f"📺 4K映射: " + ", ".join(f"{names[c]}→{FOURK_FIX.get(names[c]) or base4k(names[c])}" for c in plan)
          + f" / 补入 {added} 条 / 补 channel 声明 {len(new_ch)} 个")
    json.dump({names[c]: (FOURK_FIX.get(names[c]) or base4k(names[c])) for c in plan},
              open(MAP_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for c in plan:
        names.setdefault(c, c)

# ── 4. 历史合并：旧节目全部保留，不删 ───────────────────────
prg = dict(prg)   # 新 dict，后续历史合并不污染 SRC_PRG

hist = {}
if os.path.exists(HIST_XML):
    try:
        _, h_ch, h_prg = load(open(HIST_XML, encoding="utf-8").read(), "历史")
        # 累计历史只受 15 天上限约束：窗口外的旧节目照样留存，天数够了自然补齐回看
        h_prg = {k: v for k, v in h_prg.items()
                 if k.split("|")[1][:8] >= HIST_LO_YYYYMMDD}
        _hd = sorted({k.split("|")[1][:8] for k in h_prg})
        print(f"🧹 历史保留 {len(_hd)} 天（{_hd[0] if _hd else '-'} ~ {_hd[-1] if _hd else '-'}，"
              f"上限 {HIST_MAX_DAYS} 天）→ {len(h_prg)} 条")
        hist = h_prg
        for c, b in h_ch.items():
            ch.setdefault(c, b)
            names.setdefault(c, attr_ch(b))     # 【修正1】现在 attr_ch 已定义
        print(f" 历史 channel 声明并入 {len(h_ch)} 个")
    except Exception as e:
        print(f"⚠️ 历史读取失败，本次重建: {e}")
        hist = {}

latest = max((k.split("|")[1] for k in prg), default="")
lag = (now - parse_dt(latest)).total_seconds() / 3600 if latest else 999
fresh = [k for k in prg if k not in hist]
if hist and lag > STALE_HOURS:
    print(f"⚠️ 源最新节目 {latest} 落后 {lag:.1f}h（>{STALE_HOURS}h）："
          f"仍合并本次数据，历史 {len(hist)} 条不会被覆盖清空")
    merged = {**hist, **prg}
else:
    merged = {**hist, **prg}
    print(f"📊 合并: 历史 {len(hist)} + 本次 {len(prg)}（新增 {len(fresh)}） = {len(merged)} 条")

# 【新增】输出窗口：回看 4 天 + 未来 3 天；历史与本次都按同一窗口裁
_lo, _hi = EPG_START.strftime("%Y%m%d%H%M%S"), EPG_END.strftime("%Y%m%d%H%M%S")
_before = len(merged)
# 历史文件落盘的是全量（含窗口外，供累积）；out 文件才裁到回看+未来窗口
hist_all = dict(merged)
merged = {k: v for k, v in merged.items() if _lo <= k.split("|")[1] <= _hi}
_new_ch = {k.split("|")[0] for k in merged}
ch = {c: b for c, b in ch.items() if c in _new_ch}
names = {c: n for c, n in names.items() if c in _new_ch}
print(f"✂️ 保留窗口 {EPG_START:%m-%d %H:%M} ~ {EPG_END:%m-%d %H:%M}"
      f"（回看 {KEEP_PAST_DAYS} 天 + 未来 {KEEP_FUTURE_DAYS} 天）：{_before} → {len(merged)} 条，频道 {len(ch)} 个")


# ── 5. 写文件 ──────────────────────────────────────────────
def prog_key(kv):
    """【修正4】按 (频道, 开始时间) 排序，同一台的节目连在一起"""
    cid, st = kv[0].split("|")
    return (cid, st)


NAME2ID = {}
used_ids = set()

def channel_id_for(cid, nm, unify=None):
    """channel id / tvg-id 用规范化频道名（与直播源对齐）；unify 指定该组统一使用的源 ID"""
    tid = str(unify) if unify else (norm_name(nm) or str(cid))
    NAME2ID[cid] = tid
    return tid


def variant_names(nm):
    """由频道名派生常见写法：CCTV1/cctv1/CCTV-1/CCTV_1/央视1/CCTV ONE…（只拆末尾编号，避免 CCTV4K→cctvk）"""
    out = set()
    m = re.fullmatch(r'([A-Za-z]+?)[-\s_]*(\d+[A-Za-z]*)', (nm or "").strip())
    if m:
        letters, num = m.group(1), m.group(2)
        digits = re.match(r'\d+', num).group(0)
        tail = num[len(digits):]
        for base in {letters, letters.upper(), letters.lower()}:
            for sep in ("", "-", "_", " "):
                out.add(f"{base}{sep}{num}")
        cn = NUM_CN.get(int(digits))
        if cn and not tail:
            out |= {f"央视{num}", f"央视{cn}套", f"中央{num}套", f"CCTV{cn}套", f"cctv{cn}套", f"CCTV-{cn}套"}
        if letters.upper() == "CCTV" and not tail and digits == "4":
            out -= {"CCTV4欧洲", "CCTV4美洲"}          # 这两个是独立频道，不能当 CCTV4 的别名
    return out


NUM_CN = {1:"一",2:"二",3:"三",4:"四",5:"五",6:"六",7:"七",8:"八",9:"九",10:"十",11:"十一",12:"十二",
          13:"十三",14:"十四",15:"十五",16:"十六",17:"十七"}


ALIAS_X = {}
try:
    for _p in (ALIAS_PATH, os.path.join(os.path.dirname(os.path.abspath(__file__)), "epg-alias.json")):
        if os.path.exists(_p):
            _d = json.load(open(_p, encoding="utf-8"))
            if isinstance(_d, dict):
                for _k, _v in _d.items():
                    for _x in (_v if isinstance(_v, list) else [_v]):
                        if isinstance(_x, str):
                            ALIAS_X.setdefault(str(_k), []).append(_x)
            print(f"🔤 附加显示名：{len(ALIAS_X)} 条（{os.path.basename(_p)}）")
            break
except Exception as _e:
    print(f"⚠️ 读取 epg-alias.json 失败：{_e}")

def escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))

def rewrite_prg(block):
    m = RE_PRG.match(block)
    if not m:
        return block.rstrip("\n")
    a = m.group(1)
    cid = attr(a, "channel")
    if cid and cid in NAME2ID:
        a = re.sub(r'(channel=")[^"]*(")', lambda mm: mm.group(1) + NAME2ID[cid] + mm.group(2), a, count=1, flags=re.I)
    return f"<programme{a}>{m.group(2)}</programme>"

def dump(path, tv_open, data=None, win=None):
    """data=None 用 merged（输出窗口）；win=(lo,hi) 时再按时间裁一次，写历史时传全量 data"""
    NAME2ID.clear(); used_ids.clear()
    if data is None:
        data = merged
    if win:
        lo, hi = win
        data = {k: v for k, v in data.items() if lo <= k.split("|")[1] <= hi}
    items = sorted(data.items(), key=prog_key)
    # 同一规范化名的多个 channel 合并成一个 id，别名（大小写/分隔符/画质后缀写法）全部保留为 display-name
    groups = {}
    for cid in sorted(ch, key=lambda c: (0 if names.get(c, c) == c else 1, str(c))):
        nm = names.get(cid, cid)
        groups.setdefault(norm_name(nm) or str(cid), []).append((cid, nm))
    for cid in sorted(ch):                       # 映射所有源 ID（含被合并的）→ 统一 ID
        nm = names.get(cid, cid)
        channel_id_for(cid, nm, groups[norm_name(nm) or str(cid)][0][0])
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(tv_open)
        for key, members in sorted(groups.items()):
            _id, _nm = members[0][0], names.get(members[0][0], members[0][0])
            seen, dns = set(), []
            for _c, _n in members:
                for _v in (_n, _c, key):        # 原始名 → 源 ID → 规范化名
                    if _v and _v not in seen:
                        seen.add(_v); dns.append(_v)
                for _v in variant_names(_n):    # 自动派生 CCTV-1 / CCTV_1 / 央视1 等写法
                    if _v not in seen:
                        seen.add(_v); dns.append(_v)
                for _v in (ALIAS.get(_n) or ALIAS.get(_c) or ()):  # epg-alias.json 手工别名（单值或列表）
                    if _v not in seen:
                        seen.add(_v); dns.append(_v)
            dns.sort(key=len, reverse=True)
            _extra = f' tvg-id="{_id}"'
            _body = "".join(f'<display-name lang="zh">{escape(v)}</display-name>' for v in dns)
            fh.write(f' <channel id="{escape(_id)}"{_extra}>{_body}</channel>\n')
        for _, b in items:
            fh.write(rewrite_prg(b) + "\n")
        fh.write("</tv>\n")
    return items


items = dump(EPG_XML, '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n<tv generator-info-name="SD-EPG+zsdc+baoer">\n')
_hlo = (now - timedelta(days=HIST_MAX_DAYS - 1)).strftime("%Y%m%d%H%M%S")
_hhi = (now + timedelta(days=KEEP_FUTURE_DAYS)).strftime("%Y%m%d") + "235959"
dump(HIST_XML, '<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n',
     data=hist_all, win=(_hlo, _hhi))

progs_json = []
for k, b in items:
    cid, st = k.split("|")
    a = RE_PRG.match(b).group(1)
    body = RE_PRG.match(b).group(2)
    t = re.search(r'<title[^>]*>([^<]*)</title>', body, re.I)   # 【修正6】title 是标签正文
    progs_json.append({"channel": cid, "start": attr(a, "start"), "stop": attr(a, "stop"),
                       "title": t.group(1).strip() if t else ""})
_chans_out = {}
for _k, _v in names.items():
    _cid = channel_id_for(_k, _v, _k)
    _chans_out.setdefault(_cid, _v)
for _key, _members in groups.items():        # 所有被合并的写法（名或源 ID）→ 标准 id
    _std = _members[0][0]
    for _c, _n in _members:
        for _v in (_n, _c, _key):
            if _v and _v not in _chans_out:
                _chans_out[_v] = _std
json.dump({"channels": _chans_out, "programmes": progs_json}, open(EPG_JSON, "w", encoding="utf-8"),
          ensure_ascii=False, separators=(",", ":"))

span = f"{items[0][0].split('|')[1]} ~ {items[-1][0].split('|')[1]}" if items else "空"
print(f"✅ epg.xml / epg-full.json / epg-history.xml: {len(ch)} 频道 / {len(items)} 节目 {span}")
if items:
    _now = now.strftime("%Y%m%d%H%M%S")
    past = sum(1 for k, _ in items if k.split("|")[1] < _now)
    print(f" 其中已播（供回看）{past} 条，未来 {len(items) - past} 条")
    _d = {}
    for k, _ in items:
        _d[k.split("|")[1][:8]] = _d.get(k.split("|")[1][:8], 0) + 1
    print(" 📅 输出天数：" + " ".join(f"{d}:{c}" for d, c in sorted(_d.items())))
