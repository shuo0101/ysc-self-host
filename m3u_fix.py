# -*- coding: utf-8 -*-
"""
m3u 渲染：修复 tvg-id 匹配 EPG + 按分组加回看(catchup) + 源可用性分组
改动点（相对旧版）：
  1. epg_id() 从 EPG xml 反查真实 channel id，解决"央视没节目单"
  2. _catchup() 只对 catchup.groups 里列出的分组加参数，其余源 URL 保持原样
  3. 支持 source group 标记，跨网不可达的源默认禁用但保留在配置里
"""
import re
import os
import glob

# ---------------------------------------------------------------- EPG 映射

_EPG_MAP = None


def _parse_epg_channels(path):
    """从 XMLTV 抽出 {display-name: channel id}，一个 id 多个 name 都登记"""
    out = {}
    try:
        txt = open(path, encoding='utf-8', errors='ignore').read()
    except Exception:
        return out
    # <channel id="134"><display-name lang="zh">山东生活</display-name></channel>
    for blk in re.finditer(r'<channel\b([^>]*)>(.*?)</channel>', txt, re.S):
        idm = re.search(r'\bid="([^"]*)"', blk.group(1))
        if not idm:
            continue
        cid = idm.group(1)
        names = re.findall(r'<display-name[^>]*>([^<]*)</display-name>', blk.group(2))
        for n in names:
            n = n.strip()
            if n:
                out.setdefault(n, cid)
        out.setdefault(cid, cid)          # id 本身也可作 key
    return out


def _parse_epg_channels_str(txt):
    """从 XMLTV 文本抽 {display-name: channel id}"""
    out = {}
    for blk in re.finditer(r'<channel\b([^>]*)>(.*?)</channel>', txt, re.S):
        idm = re.search(r'\bid="([^"]*)"', blk.group(1))
        if not idm:
            continue
        cid = idm.group(1)
        names = re.findall(r'<display-name[^>]*>([^<]*)</display-name>', blk.group(2))
        for n in names:
            n = n.strip()
            if n:
                out.setdefault(n, cid)
        out.setdefault(cid, cid)
    return out


def load_epg_map():
    """
    扫描本地 EPG 建立 频道名 -> channel id 映射，进程内只做一次。
    支持 .xml 与 .xml.gz；先扫到的目录优先，不被后面覆盖。
    """
    global _EPG_MAP
    if _EPG_MAP is not None:
        return _EPG_MAP
    import gzip
    pats = ('epg/*.xml', 'epg/*.xml.gz',
            'data/*.xml', 'data/*.xml.gz',
            'epg_cache/*.xml', 'epg_cache/*.xml.gz',
            '*.xml', '*.xml.gz')
    seen = set()
    m = {}
    for pat in pats:
        for f in sorted(glob.glob(pat)):
            if f in seen:
                continue
            seen.add(f)
            try:
                if f.endswith('.gz'):
                    with gzip.open(f, 'rt', encoding='utf-8', errors='ignore') as fh:
                        got = _parse_epg_channels_str(fh.read())
                else:
                    got = _parse_epg_channels(f)
            except Exception as ex:
                print(f'[epg] {f} 读取失败：{ex}')
                continue
            for k, v in got.items():
                m.setdefault(k, v)
            print(f'[epg] {f}: {len(got)} 条')
    _EPG_MAP = m
    print(f'[epg] 合计 {len(m)} 条频道映射')
    return m


# 央视简称 -> EPG display-name 的真实写法（按你 EPG 实际内容补齐）
EPG_ALIAS = {
    'CCTV1': 'CCTV-1', 'CCTV2': 'CCTV-2', 'CCTV3': 'CCTV-3',
    'CCTV4': 'CCTV-4', 'CCTV5': 'CCTV-5', 'CCTV5+': 'CCTV-5+',
    'CCTV6': 'CCTV-6', 'CCTV7': 'CCTV-7', 'CCTV8': 'CCTV-8',
    'CCTV9': 'CCTV-9', 'CCTV10': 'CCTV-10', 'CCTV11': 'CCTV-11',
    'CCTV12': 'CCTV-12', 'CCTV13': 'CCTV-13', 'CCTV14': 'CCTV-14',
    'CCTV15': 'CCTV-15', 'CCTV16': 'CCTV-16', 'CCTV17': 'CCTV-17',
}


def _norm(s):
    return re.sub(r'[\s\-_·、,，]+', '', s or '')


def epg_id(name, tvg_id=None):
    """频道名 -> EPG 数字 id；对不上时退回原名（不比现在差）"""
    m = load_epg_map()
    for cand in (name, tvg_id):
        if not cand:
            continue
        cand = EPG_ALIAS.get(cand, cand)
        if cand in m:
            return m[cand]
    # 归一化后再试（"CCTV-1 综合" vs "CCTV1综合"）
    target = _norm(EPG_ALIAS.get(name, name))
    if target:
        for k, v in m.items():
            if _norm(k) == target:
                return v
    return tvg_id or name


# ---------------------------------------------------------------- 回看

def _catchup(group, cfg):
    """只对白名单分组输出 catchup 属性；其余返回空串（URL 绝不被污染）"""
    if not cfg or not cfg.get('enabled'):
        return ''
    gs = cfg.get('groups') or []
    if gs and group not in gs:
        return ''
    src = cfg.get('source', '?timeshift=${offset}')
    days = cfg.get('days', 7)
    typ = cfg.get('type', 'append')
    return f' catchup="{typ}" catchup-source="{src}" catchup-days="{days}"'


# ---------------------------------------------------------------- 渲染

def _esc(s):
    return (s or '').replace('"', '').replace(',', ' ').strip()


def render(channels, cfg=None, catchup_cfg=None):
    """
    channels: 可迭代的模板对象，需有 .name / .group / .url / .logo / .tvg_id / .meta
    """
    cfg = cfg or {}
    out = ['#EXTM3U']
    for tpl in channels:
        name = _esc(tpl.name)
        group = _esc(getattr(tpl, 'group', '')) or '其他'
        if not name or not getattr(tpl, 'url', ''):
            continue
        eid = epg_id(name, getattr(tpl, 'tvg_id', None))

        attrs = [f'tvg-name="{name}"', f'group-title="{group}"', f'tvg-id="{_esc(eid)}"']
        logo = getattr(tpl, 'logo', '') or ''
        if logo:
            attrs.append(f'tvg-logo="{_esc(logo)}"')

        cu = _catchup(group, catchup_cfg)
        out.append(f"#EXTINF:-1 {' '.join(attrs)}{cu},{name}")
        out.append(tpl.url)
    return '\n'.join(out) + '\n'
