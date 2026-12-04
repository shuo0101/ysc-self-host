#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日 EPG 同步：SD-EPG 主 + zsdc/baoer 补缺 + 历史累积 + 4K 映射
修正点（相对旧版）：
  1. attr_ch 提前定义，历史文件不再崩溃
  2. 兜底补缺按「规范化频道名」比较，主/兜底同一台不同 ID 不会重复建频道
  3. 4K 映射的频道同时补 <channel> 声明
  4. 节目按 (频道, 开始时间) 排序、按频道分组输出
  5. start/stop 兼容带 T 和时区（20261205T103000+0800）的写法
  6. epg-full.json 的 title 取标签正文
  7. 4K 映射模板优先选同一节目单源里的频道，跨源 ID 不混用
"""
import urllib.request, ssl, gzip, re, json, sys, os, io
from datetime import datetime, timedelta, timezone

TZ8 = timezone(timedelta(hours=8))
now = datetime.now(TZ8)
STALE_HOURS = 6          # 源最新节目落后超过这么久 → 判定过期，不用它覆盖历史
MIN_PROG = 20           # 少于这么多条节目视为抓取失败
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

# ── 卫视4K → 同名卫视（同播，节目单一致）────────────────────
FOURK_FIX = {"CCTV-4K": "CCTV-1", "CCTV4K": "CCTV-1", "CCTV-8K": "CCTV-1", "CCTV8K": "CCTV-1"}

RE_CH  = re.compile(r'<channel\b([^>]*)>(.*?)</channel>', re.S)
RE_PRG = re.compile(r'<programme\b([^>]*)>(.*?)</programme>', re.S)
RE_DN  = re.compile(r'<display-name[^>]*>([^<]*)</display-name>', re.S)


def attr(a, k):
    m = re.search(k + r'="\s*([^"]*)"', a, re.I)
    return m.group(1).strip() if m else ""


def attr_ch(block):
    """【修正1】提前定义：从 channel 块取 id"""
    m = RE_CH.match(block)
    return attr(m.group(1), "id") if m else ""


def norm_name(s):
    """【修正2】频道名规范化：去空白/大小写/括号里的画质字样，用于跨源判断“是不是同一个台”"""
    if not s:
        return ""
    s = re.sub(r'<[^>]+>', '', s)                       # 去内嵌标签
    s = re.sub(r'[\(（\[]\s*[48]K|高清|超清|UHD\s*[\)）\]]', '', s, flags=re.I)
    s = re.sub(r'\s*(?:[48]K|8K|超高清|高清|UHD)\s*$', '', s, flags=re.I)
    s = ALIAS.get(s.strip(), s)                             # 【新增】先套别名
    s = re.sub(r'[・·•\-—_+,，.。/\\|]', '', s)
    return re.sub(r'\s+', '', s).lower()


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


def load(text, tag):
    names, ch_blocks, progs = {}, {}, {}
    for m in RE_CH.finditer(text):
        cid = attr(m.group(1), "id")
        if not cid:
            continue
        _dn = RE_DN.search(m.group(2))
        names[cid] = _dn.group(1).strip() if _dn else cid
        ch_blocks[cid] = m.group(0)
    n_dup = 0
    for m in RE_PRG.finditer(text):
        cid, st = attr(m.group(1), "channel"), attr(m.group(1), "start")
        if not cid or not st:
            continue
        k = f"{cid}|{re.sub(r'\D','',st)[:14]}"
        if k in progs:
            n_dup += 1
        progs[k] = m.group(0)          # 同一频道同一时刻：后面的覆盖前面的
    print(f" [{tag}] {len(names)} 频道 / {len(progs)} 条节目（重复 {n_dup}）")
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
p_names, p_ch, p_prg = load(p_text, "主源SD-EPG") if p_text else ({}, {}, {})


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
    s_names, s_ch, s_prg = load(s_text, "补缺zsdc")
    merge_missing(s_names, s_ch, s_prg, "zsdc")
    f_text, f_url = get_text(FALLBACK, "兜底baoer", min_prog=2)
    if f_text:
        f_names, f_ch, f_prg = load(f_text, "兜底baoer")
        merge_missing(f_names, f_ch, f_prg, "baoer")
elif p_text:
    print("⚠️ SD-EPG 失败，zsdc 也失败 → 仅用 SD-EPG")
else:
    f_text, f_url = get_text(FALLBACK, "兜底baoer", min_prog=2)
    if f_text:
        print("⚠️ SD-EPG/zsdc 全失败，baoer 接管为主源")
        p_names, p_ch, p_prg = load(f_text, "baoer主源")

names, ch, prg = p_names, p_ch, p_prg
SRC_PRG = prg
if not prg:
    print("⚠️ 两个源都没拿到节目 → 保留昨天的文件，不更新")
    sys.exit(0)

# ── 3. 卫视4K → 同名卫视节目单 ─────────────────────────────
alias = json.load(open(MAP_JSON, encoding="utf-8")) if os.path.exists(MAP_JSON) else {}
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
    print(f"⚠️ 源最新节目 {latest} 落后 {lag:.1f}h → 判定过期，本次只用历史 {len(hist)} 条")
    merged = dict(hist)
else:
    merged = {**hist, **prg}
    print(f"📊 合并: 历史 {len(hist)} + 本次 {len(prg)}（新增 {len(fresh)}） = {len(merged)} 条")


# ── 5. 写文件 ──────────────────────────────────────────────
def prog_key(kv):
    """【修正4】按 (频道, 开始时间) 排序，同一台的节目连在一起"""
    cid, st = kv[0].split("|")
    return (cid, st)


NAME2ID = {}
used_ids = set()

def channel_id_for(cid, nm):
    """channel id / tvg-id 都用规范化频道名（与直播源对齐），重名则退回数字 ID"""
    base = norm_name(nm) or str(cid)
    tid = base
    if tid in used_ids and NAME2ID.get(tid) != cid:
        tid = str(cid)          # 名字撞车：保留数字 ID，不张冠李戴
    used_ids.add(tid)
    NAME2ID[cid] = tid
    return tid

def rewrite_prg(block):
    m = RE_PRG.match(block)
    if not m:
        return block.rstrip("\n")
    a = m.group(1)
    cid = attr(a, "channel")
    if cid and cid in NAME2ID:
        a = re.sub(r'(channel=")[^"]*(")', lambda mm: mm.group(1) + NAME2ID[cid] + mm.group(2), a, count=1, flags=re.I)
    return f"<programme{a}>{m.group(2)}</programme>"

def dump(path, tv_open):
    NAME2ID.clear(); used_ids.clear()
    items = sorted(merged.items(), key=prog_key)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(tv_open)
        for cid in sorted(ch):
            nm = names.get(cid, cid)
            _id = channel_id_for(cid, nm)
            _extra = f' tvg-id="{_id}"'
            fh.write(f' <channel id="{_id}"{_extra}><display-name lang="zh">{nm}</display-name></channel>\n')
        for _, b in items:
            fh.write(rewrite_prg(b) + "\n")
        fh.write("</tv>\n")
    return items


items = dump(EPG_XML, '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n<tv generator-info-name="SD-EPG+zsdc+baoer">\n')
dump(HIST_XML, '<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n')

progs_json = []
for k, b in items:
    cid, st = k.split("|")
    a = RE_PRG.match(b).group(1)
    body = RE_PRG.match(b).group(2)
    t = re.search(r'<title[^>]*>([^<]*)</title>', body, re.I)   # 【修正6】title 是标签正文
    progs_json.append({"channel": cid, "start": attr(a, "start"), "stop": attr(a, "stop"),
                       "title": t.group(1).strip() if t else ""})
json.dump({"channels": names, "programmes": progs_json}, open(EPG_JSON, "w", encoding="utf-8"),
          ensure_ascii=False, separators=(",", ":"))

span = f"{items[0][0].split('|')[1]} ~ {items[-1][0].split('|')[1]}" if items else "空"
print(f"✅ epg.xml / epg-full.json / epg-history.xml: {len(ch)} 频道 / {len(items)} 节目 {span}")
if items:
    past = sum(1 for k, _ in items if k.split("|")[1] < now.strftime("%Y%m%d%H%M%S"))
    print(f" 其中已播（供回看）{past} 条，未来 {len(items) - past} 条")
