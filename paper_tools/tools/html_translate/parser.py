"""解析 ar5iv (LaTeXML) 生成的 arxiv HTML 论文，提取结构化内容。

ar5iv HTML 使用一套稳定的语义 class，例如：
  - ltx_title_document : 论文标题
  - ltx_title_abstract : 摘要标题
  - ltx_section / ltx_subsection / ltx_subsubsection : 章节/子章节
  - ltx_title_section / ltx_title_subsection ... : 各级标题
  - ltx_para > ltx_p : 段落
  - ltx_equation : 行间公式
  - ltx_Math (inline) : 行内公式
  - ltx_figure / ltx_table : 图表
  - ltx_itemize / ltx_enumerate > ltx_item : 列表

公式以 LaTeX 形式保存在 <annotation encoding="application/x-tex"> 中。
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString, PageElement

from ...config import get_settings
from ...logging_setup import get_logger

logger = get_logger()

# ============ 引用搜索引擎 ============
# 默认 Bing 国内可直连；Google/Bing/DuckDuckGo/Semantic Scholar/arXiv 全部可切换。
# 通过环境变量 PAPER_TOOLS_CITE_SEARCH 设置，main.py 里也可以覆盖。
_CITE_SEARCH_URL_TEMPLATES: dict[str, str] = {
    # 国际版 Bing（国内可访问，自动跳转 cn.bing.com）
    "bing": "https://www.bing.com/search?q={query}",
    "google": "https://scholar.google.com/scholar?q={query}",
    "duckduckgo": "https://duckduckgo.com/?q={query}",
    "semantic_scholar": "https://www.semanticscholar.org/search?q={query}",
    "arxiv": "https://arxiv.org/?query={query}",
}


def _cite_search_url(query: str, engine: str | None = None) -> str | None:
    """根据配置的搜索引擎构造引用查询 URL。

    engine 为 "none"/"off"/"plain" 时返回 None —— 表示不挂搜索引擎外链，引用退化为
    纯文本（有些读者更希望引用只是 "Author (Year)"，而不是一条搜索链接）。
    """
    if engine is None:
        engine = get_settings().cite_search_engine
    if (engine or "").strip().lower() in ("none", "off", "plain", "no"):
        return None
    template = _CITE_SEARCH_URL_TEMPLATES.get(engine, _CITE_SEARCH_URL_TEMPLATES["bing"])
    return template.format(query=quote(query))


# ar5iv 正文引用 <cite><a href="#bib...">作者 年份</a></cite> 的 <a title> 通常为空，
# 论文题目其实保存在文末 bibliography 区块（#bib.xxx 对应的 <li class="ltx_bibitem">）。
# 正文引用解析时从这里取论文名与外链，才能生成"可点击直达文献"的引用，
# 否则引用只能退化成无链接的纯文字（再经翻译后彻底丢失）。
# 该映射在 parse_arxiv_html 开头按当前 soup 重建，避免跨文件调用串味。
_BIB_MAP: dict[str, dict] = {}

# 裸 arXiv 编号（"2307.15043" / "2307.15043v2" / 旧式 "hep-th/9901001"）。
# LaTeXML 有时只输出编号而不给 <a>，需要据此补出文献页 URL。
_ARXIV_ID_RE = re.compile(
    r"^(?:arXiv:)?(\d{4}\.\d{4,5}|[a-z][a-z-]*(?:\.[A-Z]{2})?/\d{7})(v\d+)?$",
    re.IGNORECASE,
)


def _arxiv_url(ident: str) -> str | None:
    """把裸 arXiv 编号补成文献页 URL；不是编号时返回 None（不猜测）。"""
    match = _ARXIV_ID_RE.match((ident or "").strip())
    if not match:
        return None
    return f"https://arxiv.org/abs/{match.group(1)}{match.group(2) or ''}"


# 文档中真实存在的 id 集合，以及被 <a href="#..."> 内部链接引用的 id 集合。
# 用于：① 给标题/图表等块补 <a id="...">，让内部引用可跳转；② 引用目标不存在时
# 把链接退化为纯文本，避免 markdown 里留下死链（2026-10 审计）。
_EXISTING_IDS: set[str] = set()
_REFERENCED_ANCHORS: set[str] = set()

# 全文脚注定义（标记 -> 正文）。正文里以 [^n] 标记，文末集中输出 [^n]: 定义，
# 由 parse_arxiv_html 收集（此前脚注正文被整体丢弃，只剩悬空的裸标记）。
_FOOTNOTE_DEFS: list[tuple[str, str]] = []


def _build_bib_map(soup: "BeautifulSoup") -> dict[str, dict]:
    """解析 bibliography，建立 #bib.xxx -> {"title":..., "url":...} 映射。

    <li class="ltx_bibitem" id="bib.bibN"> 内通常含多个 <span class="ltx_bibblock">：
      ① ltx_tag（[2] 自锚点）② 作者 ③ 标题 ④ 期刊/预印本 ⑤ External Links
      ⑥ Cited by: §A.1 , §2（反向索引，内部 href 全是 # 片段）

    取标题必须排除 ⑤（含 http）与 ⑥（cited-by）；否则会把 "Cited by: §..." 当标题，
    引用链接的搜索词就成了反向索引文本（Mar 2026 审计发现）。
    取外链只认 http(s) 绝对链接并取 DOM 顺序**最后一个**：LaTeXML 先输出
    Document(DOI) 再输出 Link，而本页存在双重编码的坏 DOI
    （https://dx.doi.org/https%3A//doi.org/...），取末尾的 Link 正好绕过。
    无外链时在条目文本里正则捞裸 URL（如 Note: https://...）。
    """
    bib_map: dict[str, dict] = {}
    for item in soup.find_all("li", class_="ltx_bibitem"):
        bid = item.get("id")
        if not isinstance(bid, str) or not bid.startswith("bib."):
            continue
        blocks = [b.get_text(" ", strip=True) for b in item.find_all(class_="ltx_bibblock")]
        # 标题候选：排除链接块、Cited by 反向索引块与 External Links/ISBN/DOI 等元数据块
        meta_prefixes = ("cited by", "external links", "isbn", "doi:", "url:", "note:")
        cand = [b for b in blocks
                if b and "http" not in b.lower()
                and not b.lower().startswith(meta_prefixes)]
        title = ""
        # LaTeXML 惯例：bibblock[0]=作者，[1]=标题（仅当 [1] 不含年份时采信）
        if len(cand) >= 2 and not re.search(r"\b(?:19|20)\d{2}\b", cand[1]):
            title = cand[1].rstrip(". ").strip()
        else:
            # 兜底：从后往前取第一个不含年份的块（排除元数据块后的最后一个）
            for b in reversed(cand):
                if not re.search(r"\b(?:19|20)\d{2}\b", b):
                    title = b.rstrip(". ").strip()
                    break
        if not title and cand:
            title = cand[-1].rstrip(". ").strip()
        # 外部直链：http(s) 绝对链接，取最后一个（Link 优先于 Document）
        urls = [a["href"] for a in item.find_all("a", href=True)
                if isinstance(a.get("href"), str)
                and a["href"].startswith(("http://", "https://"))]
        url = urls[-1] if urls else None
        if not url:
            m = re.search(r"https?://\S+", item.get_text(" ", strip=True))
            if m:
                url = m.group(0).rstrip(".,;)]")
        if not url:
            # 部分条目只给出 arXiv 编号（"External Links: 2307.15043"），没有 <a>。
            # 此时补成文献页 URL，否则正文引用只能退化成搜索引擎查询链接
            # （2026-10 审计：12 处引用指向 bing.com 而非原论文）。
            m = re.search(r"external links?\s*[:：]?\s*([\w./-]+)",
                          item.get_text(" ", strip=True), re.IGNORECASE)
            if m:
                url = _arxiv_url(m.group(1))
        bib_map["#" + bid] = {"title": title, "url": url}
    return bib_map


@dataclass
class Block:
    """一个内容块，对应 markdown 中的一段可翻译单元。"""
    kind: str  # "heading" | "paragraph" | "equation" | "figure" | "table" | "list_item" | "title"
    level: int = 0          # heading 的 markdown 级别
    text: str = ""          # 需要翻译的纯英文文本
    raw: str = ""           # 已含 markdown 标记（公式/链接保留）的文本
    meta: dict = field(default_factory=dict)


# 导言区专用命令：LaTeXML 解析不了时会把它们包成 <span class="ltx_ERROR undefined">，
# 并把整段参数原样当正文输出。这些是排版配置，不是论文内容。
_PREAMBLE_CMD_RE = re.compile(
    r"\\(?:"
    r"usepackage|RequirePackage|documentclass|"
    r"newcommand|renewcommand|providecommand|DeclareMathOperator|"
    r"def|gdef|edef|xdef|let|"
    r"lstset|lstnewenvironment|lstdefinelanguage|lstinputlisting|"
    r"geometry|hypersetup|graphicspath|captionsetup|"
    r"definecolor|colorlet|"
    r"newenvironment|renewenvironment|"
    r"setlength|addtolength|setcounter|"
    r"bibliographystyle|bibliography|"
    r"pagestyle|thispagestyle|linespread|"
    r"newtheorem|theoremstyle|crefname|Crefname"
    r")\b")


def _strip_preamble_leaks(soup: "BeautifulSoup") -> None:
    """删除 LaTeXML 没能解析、被当成正文塞进文档的导言区命令段落。

    ar5iv 对 ``\\lstset`` / ``\\lstnewenvironment`` 这类**导言区配置**不做处理，
    会把整段参数当作普通段落挂在文档开头：

        <p class="ltx_p">2024 <span class="ltx_ERROR undefined">\\lstset</span>
        escapeinside=(**), numbers=left, xleftmargin=5.0ex, …</p>

    这段配置对读者毫无意义，还会被翻译器当成正文翻译（2026-10 定位：
    2502.11054 的 lSTlisting 配置整段出现在 Abstract 之前）。只在段落里出现
    **导言区命令**时才整段丢弃，正文里偶发的单个未定义命令保持原样。
    """
    for para in soup.find_all(class_="ltx_p"):
        errors = para.find_all(class_="ltx_ERROR")
        if not errors:
            continue
        if any(_PREAMBLE_CMD_RE.search(err.get_text()) for err in errors):
            para.decompose()


def _assign_html_ids(soup: "BeautifulSoup") -> None:
    """给每个可翻译文本容器打 data-zh-id。

    翻译完成后，pipeline 会按 id 找到对应 tag 并替换其文本，
    从而生成保留原 HTML 结构（表格合并/颜色/图片）的 .zh.html。
    """
    _counter = {"n": 0}
    # 需要打标的容器：段落、标题、列表项、表格（整张表一个 id）、
    # 图（figure 容器一个 id，caption 文本会被一起替换）。
    targets = soup.find_all(
        ["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "table", "figure", "blockquote"]
    )
    for tag in targets:
        # 跳过已属于某个带 id 父标签的子标签（避免重复打标）
        if tag.find_parent(attrs={"data-zh-id": True}) is not None:
            continue
        _counter["n"] += 1
        tag["data-zh-id"] = f"zh-{_counter['n']}"


def _html_id_of(tag: Optional["Tag"]) -> str | None:
    """取 tag 自身的 data-zh-id；若无则向上找最近的带 id 祖先。"""
    if tag is None:
        return None
    own = tag.get("data-zh-id")
    if isinstance(own, str) and own:
        return own
    parent = tag.find_parent(attrs={"data-zh-id": True})
    if parent is not None:
        pid = parent.get("data-zh-id")
        if isinstance(pid, str):
            return pid
    return None


def _as_str(v: object) -> str | None:
    """BeautifulSoup get() 返回值可能是 list，收窄为 str。"""
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)) and v and isinstance(v[0], str):
        return v[0]
    return None


def _build_anchor_sets(soup: "BeautifulSoup") -> tuple[set[str], set[str]]:
    """收集文档中「真实存在的 id」与「被内部链接引用的 id」。"""
    existing: set[str] = set()
    for tag in soup.find_all(id=True):
        tid = _as_str(tag.get("id"))
        if tid:
            existing.add(tid)
    referenced: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = _as_str(a.get("href")) or ""
        if not (href.startswith("#") and len(href) > 1):
            continue
        # 只统计「会出现在正文输出里的」内部链接：
        #  · ltx_cite 内的锚点会被替换成文献外链/搜索引擎链接 → 排除；
        #  · 参考文献条目的 cited-by、页面导航/目录（不进入正文提取）→ 排除。
        # 否则会为大量无人引用的目标产出 <a id> 噪声。
        if a.find_parent(class_="ltx_cite") is not None:
            continue
        if a.find_parent(class_=re.compile(r"ltx_bibitem|ltx_page_navbar|ltx_TOC")):
            continue
        referenced.add(href[1:])
    return existing, referenced


def _find_referenced_anchor(tag: Optional["Tag"]) -> str | None:
    """从 tag 自身向上找第一个「被内部链接引用」的 id，供输出 <a id> 使用。

    例如正文引用 #S4，而 S4 是 <section id="S4">，章节标题 <h2> 自身没有该 id，
    这里沿祖先链找到它，使标题块能输出锚点。
    """
    cur: Optional[Tag] = tag
    while cur is not None:
        tid = _as_str(cur.get("id"))
        if tid and tid in _REFERENCED_ANCHORS:
            return tid
        parent = cur.parent
        cur = parent if isinstance(parent, Tag) else None
    return None


def _find_referenced_anchor_in_subtree(tag: Optional["Tag"]) -> str | None:
    """在 tag 的后代中找第一个「被内部链接引用」的 id。

    用于 id 挂在内部元素上的情形：如 equationgroup 的 id 在内层 <tbody> 上，
    标题/公式本身没有该 id。
    """
    if tag is None:
        return None
    for el in tag.find_all(id=True):
        tid = _as_str(el.get("id"))
        if tid and tid in _REFERENCED_ANCHORS:
            return tid
    return None


def _note_content_text(note: "Tag") -> str:
    """提取 ltx_note_content 的正文文本。

    * 剔除上标标记（sup.ltx_note_mark）与编号标签（.ltx_tag_note），否则会得到
      "1 1 https://..." 这种带重复编号的串；
    * 链接（<a href>）优先取真实 href —— LaTeXML 会把 URL 里的 "~" 渲染成 NBSP，
      直接取可见文本会得到不可用的坏 URL；
    * 清理 U+02DC（˜）残留与 "thanks:" / "note:" 前缀。
    """
    content = note.find(class_="ltx_note_content")
    if content is None:
        return ""
    parts: list[str] = []

    def walk(node: PageElement) -> None:
        if isinstance(node, NavigableString):
            parts.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        cls = node.get("class") or []
        if any(c in cls for c in ("ltx_note_mark", "ltx_tag_note", "ltx_note_type")):
            return
        if node.name == "a":
            href = _as_str(node.get("href")) or ""
            if href.startswith(("http://", "https://")):
                parts.append(href)
                return
        for c in node.children:
            if isinstance(c, (Tag, NavigableString)):
                walk(c)

    for c in content.children:
        if isinstance(c, (Tag, NavigableString)):
            walk(c)
    text = "".join(parts).replace("\u00a0", " ").replace("\u02dc", "")
    text = re.sub(r"^\s*\^?\s*(?:thanks|note)\s*:\s*", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _img_size(tag: "Tag", base_width: int = 600) -> tuple[int, int] | None:
    """从 img/object 标签提取 width/height，返回 (宽, 高) 像素元组；都没有时返回 None。

    之所以返回像素元组而非 markdown 后缀字符串，是因为只有少数 markdown 渲染器
    （如部分主题的 Typora）才支持 `![alt](src =WxH)` 语法，且语法细节差异大；
    跨渲染器通用的方案是直接输出 HTML `<img width=... height=...>` 标签。
    """
    w = _as_str(tag.get("width"))
    h = _as_str(tag.get("height"))
    if not w and not h:
        style = _as_str(tag.get("style")) or ""
        m = re.search(r"aspect-ratio\s*:\s*(\d+)\s*/\s*(\d+)", style)
        if m:
            try:
                aw, ah = int(m.group(1)), int(m.group(2))
                if aw > 0 and ah > 0:
                    h_i = max(1, round(base_width * ah / aw))
                    return base_width, h_i
            except ValueError:
                pass
            return None
    if not (w and h):
        return None
    try:
        w_i, h_i = int(w), int(h)
    except (TypeError, ValueError):
        return None
    if w_i <= 0 or h_i <= 0:
        return None
    return w_i, h_i


def _figure_label(fig: "Tag | None") -> str:
    """取图/表的编号标签（"Figure 2" / "Table 4" / "(a)"），用作 <img alt>。

    此前所有图片的 alt 都硬编码成 "figure"，既不能帮助读屏软件，也无法在图片
    加载失败时提示读者这是哪张图。ar5iv 的 caption 里始终带有
    <span class="ltx_tag ltx_tag_figure">Figure 2: </span>，直接复用即可。
    """
    if fig is None:
        return ""
    for cls in ("ltx_tag_figure", "ltx_tag_table"):
        tag = fig.find(class_=cls)
        if tag is not None:
            text = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip(" :：")
            if text:
                return text
    return ""


def _figure_alt(node: "Tag", default: str = "figure") -> str:
    """node（img/object）所属图/表的编号标签；找不到时退回 default。"""
    own = set(node.get("class") or [])
    fig = node if own & {"ltx_figure", "ltx_table"} else node.find_parent(["figure", "table"])
    return _figure_label(fig) or default


def _html_escape_attr(s: str) -> str:
    """HTML 属性值转义，最小覆盖 & " < >。"""
    return s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _html_img(alt: str, src: str, size: tuple[int, int] | None) -> str:
    """构造 HTML <img> 标签，跨所有 markdown 渲染器（Typora、VS Code、Obsidian 等）通用。

    直接用 width/height 属性约束显示尺寸，避免图片被撑满容器或被错误地按
    ` =WxH` 标题解析为图片 caption。
    """
    alt_esc = _html_escape_attr(alt)
    src_esc = _html_escape_attr(src)
    if size:
        w, h = size
        return f'<img src="{src_esc}" alt="{alt_esc}" width="{w}" height="{h}">'
    return f'<img src="{src_esc}" alt="{alt_esc}">'


def _strip_displaystyle(tex: str) -> str:
    """去掉 LaTeXML 给每个 math 注释添加的 '\\displaystyle' 前缀。

    KaTeX 在 $$ 块中默认就是 display 模式，\\displaystyle 是冗余且在行内/aligned 中非法。
    """
    return re.sub(r"^\s*\\displaystyle\s*", "", tex)


def _read_balanced_group(s: str, i: int) -> tuple[str, int]:
    """从位置 i 读取一个 {...} 平衡 group，返回 (内部文本, 结束位置)。

    内部嵌套 group 保留原样。失败（未以 { 开头或不闭合）返回 ("", -1)。
    """
    if i >= len(s) or s[i] != "{":
        return "", -1
    depth = 1
    j = i + 1
    start = j
    while j < len(s) and depth > 0:
        c = s[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    if depth != 0:
        return "", -1
    return s[start:j], j + 1


def _normalize_tex_for_katex(tex: str) -> str:
    """把 LaTeXML/ar5iv 输出的 tex 后处理为 KaTeX 兼容形式。

    背景：ar5iv（LaTeXML）导出的 HTML 公式里常出现 KaTeX 不支持的控制序列。
    只要一段公式里包含任意一个 KaTeX "Undefined control sequence"，KaTeX 就会
    把整块公式渲染失败（而不是仅跳过该命令），在最终文档里表现为一大段红色
    报错文本。因此这里需要在交给 KaTeX 之前，把这类命令"就地"改写或剥离。

    ┌─────────────────────────────────────────────────────────────────────┐
    │  维护者必读（防止回归）：                                              │
    │  下面每一个分支处理一类「KaTeX 不支持、但 ar5iv 常见」的命令。          │
    │  它们曾经因为缺乏注释而被误删，导致公式渲染再次报错——请勿随意删除！     │
    │  若新增一种 KaTeX 不支持的命令，请在此函数追加对应分支并更新下方清单。   │
    └─────────────────────────────────────────────────────────────────────┘

    已处理命令清单（KaTeX 均不支持，需在交给 KaTeX 前改写/剥离）：
      1. \\mathopen{} / \\mathclose{}
            ar5iv 为修正间距注入的补丁，对原文语义无贡献；且偶尔与 \\left/
            \\right 配对时会干扰 KaTeX 解析。→ 直接删除这两个空命令。
      2. \\nicefrac{a}{b}
            KaTeX 无此命令。→ 改写为 \\frac{a}{b}（语义等价，仅排版略不同）。
      3. \\textsc{...}
            小型大写字母（small caps）。KaTeX 不支持 \\textsc。→ 改写为 \\text{...}
            保留括号内文字内容（语义需要，不能丢字），仅去掉"小型大写"样式。
      4. \\vskip<dimen>
            ar5iv 在 aligned/math 环境中插入的垂直间距（如 \\vskip-5.69054pt）。
            KaTeX 不支持该 TeX 原语。→ 直接删除，不影响公式语义。
      5. \\mathbbm{X} / \\mathbbm X
            bbm 宏包的黑板粗体（常见于指示函数 \\mathbbm{1}）。KaTeX 只支持
            \\mathbb。→ 改写为 \\mathbb{X}（需保证 \\mathbbm 后不是字母，
            避免误伤 \\mathbbmtt 等同包变体）。

    注意：本函数只处理 KaTeX 明确不支持的「安全改写」项。遇到未知命令时一律
    原样保留（见循环末尾的 out.append），以保证原文信息不丢失——宁可让 KaTeX
    报单个命令的错，也不要误删内容。
    """
    out: list[str] = []
    i = 0
    n = len(tex)
    while i < n:
        # —— 清单项 1：剥离 ar5iv 注入的间距补丁 \mathopen{} / \mathclose{} ——
        # （对语义无贡献，且可能与 \left/\right 配对冲突，必须删除）
        if tex.startswith(r"\mathopen{}", i):
            i += len(r"\mathopen{}")   # 11 字符
            continue
        if tex.startswith(r"\mathclose{}", i):
            i += len(r"\mathclose{}")   # 12 字符
            continue
        # —— 清单项 2：\nicefrac{arg1}{arg2} → \frac{arg1}{arg2} ——
        # KaTeX 不支持 \nicefrac；改写后语义等价。
        if tex.startswith(r"\nicefrac", i):
            j = i + len(r"\nicefrac")
            a1, j = _read_balanced_group(tex, j)
            if j >= 0:
                a2, j = _read_balanced_group(tex, j)
            else:
                a2 = ""
            if j < 0:
                # 不平衡 group：跳过本次匹配，原样复制当前字符，保持原文完整
                out.append(tex[i])
                i += 1
                continue
            out.append(r"\frac{" + a1 + "}{" + a2 + "}")
            i = j
            continue
        # —— 清单项 3：\textsc{...} → \text{...} ——
        # KaTeX 不支持小型大写 \textsc。保留文字内容，仅去掉样式。
        # 注意：必须让 j 跳过 "\textsc" 全部字符后，再指向 '{' 由
        # _read_balanced_group 读取内容；若误写成 len(r"\textsc{") 会多吞一个
        # 字符导致读不到 '{'，从而整条规则失效（这一 bug 曾导致本问题复发）。
        # —— 清单项 5：\mathbbm{X} → \mathbb{X} ——
        # bbm 宏包的黑板粗体（常见于指示函数 𝟙，如 \mathbbm{1}），KaTeX 只支持
        # \mathbb。注意 \mathbbmtt 等变体也存在于 bbm 包，需保证 \mathbbm 后
        # 不是字母才应用本规则，避免误匹配。
        if tex.startswith(r"\mathbbm", i):
            j = i + len(r"\mathbbm")
            if j >= n or not tex[j].isalpha():
                while j < n and tex[j] == " ":
                    j += 1
                if j < n and tex[j] == "{":
                    inner, k = _read_balanced_group(tex, j)
                    if k > 0:
                        out.append(r"\mathbb{" + inner + "}")
                        i = k
                        continue
                elif j < n:
                    # 无花括号的裸参数形式（\mathbbm 1）
                    out.append(r"\mathbb{" + tex[j] + "}")
                    i = j + 1
                    continue
        # —— 清单项 4：剥离 aligned/math 中的 \vskip<dimen> ——
        # ar5iv 会在公式行内注入垂直间距（如 \vskip-5.69054pt），KaTeX 不支持。
        if tex.startswith(r"\vskip", i):
            m = re.match(r"\\vskip\s*[-+]?\d+(?:\.\d+)?[a-zA-Z]{1,3}\b", tex[i:])
            if m:
                i += len(m.group(0))
                continue
        if tex.startswith(r"\textsc{", i):
            j = i + len(r"\textsc")  # 指向紧随其后的 '{'
            inner, j = _read_balanced_group(tex, j)
            if j < 0:
                # 不平衡 group：避免误吞，原样复制当前字符
                out.append(tex[i])
                i += 1
                continue
            out.append(r"\text{" + inner + "}")
            i = j
            continue
        out.append(tex[i])
        i += 1
    return "".join(out)


def _tex_of(math_tag: Tag) -> str:
    """从 math 标签中提取 LaTeX 源码。

    LaTeXML 在每个 annotation 前面加 '\\displaystyle' 前缀。KaTeX 在行内 $..$ 中
    不支持该命令，因此默认去除；display 场景下也冗余且在 aligned 等环境中非法。

    随后统一交给 _normalize_tex_for_katex 做 KaTeX 兼容性后处理：
      它将 \\nicefrac → \\frac、\\textsc → \\text，并剥离 ar5iv 注入的
      \\mathopen{} / \\mathclose{} 空间距补丁，避免公式中触发 KaTeX
      "Undefined control sequence" 整段报错。

    ⚠️ 注意：所有「KaTeX 不支持命令」的改写逻辑都集中在 _normalize_tex_for_katex，
    此处不做零散处理；若发现新的 KaTeX 报错命令，请去那一个函数里维护命令清单，
    不要在这里分开处理，以免再次遗忘/回归。
    """
    ann = math_tag.find("annotation", attrs={"encoding": "application/x-tex"})
    ann_text = ann.string if ann else None
    if ann_text:
        return _normalize_tex_for_katex(_strip_displaystyle(ann_text.strip()))
    alt = _as_str(math_tag.get("alttext"))
    return _normalize_tex_for_katex(_strip_displaystyle(alt.strip())) if alt else ""


def _looks_like_inline_math(tex: str) -> bool:
    """启发式：公式内容是否看起来像行内公式（而非行间公式）。

    ar5iv 偶尔会把短变量（y, x, d, l, s, v, \\mathbf{d} 等）标为
    display="block"，导致 parser 输出 $$y$$ 而非 $y$。这些 $$ 块未配对时会
    打断 protect_math 的正则匹配链，使英文原文泄露进 LLM 输入。

    判定逻辑：内容 ≤ 25 字符且不含显示环境标记 → 行内。
    """
    stripped = tex.strip()
    if len(stripped) > 25:
        return False
    # 含这些命令的公式大概率是真正的行间公式
    return not re.search(
        r"\\(?:begin|aligned|sum|int|frac|prod|lim|displaystyle|choose|binom|cases|matrix)",
        stripped,
    )


_MATH_SPAN_RE = re.compile(r"\$([^$\n]+)\$")

# 只由一个二元运算符构成的公式：这类行内数学是在当"连字符/乘号"用
# （Mixtral-8$\times$7B、10$\pm$2），前后不该补空格。
_BARE_OP_RE = re.compile(
    r"^(?:\\(?:times|cdot|div|pm|mp|ast|star|circ|approx|sim|leq?|geq?|neq?)|[+\-*/=<>×·±÷])$"
)


def _fix_math_spacing(text: str) -> str:
    """统一行内公式与相邻文字的间距，且**不改动公式内部**。

    旧实现用两条不区分开/闭定界符的正则全局替换，会把空格插进公式内部，
    产出 ``$ \\Delta $``、``$ =0$`` 这类脏数据（2026-03 审计 Minionese）。
    这里按公式边界分段处理：公式内部 strip，公式外侧只在必要时补一个空格。

    例外：公式内容**只有一个二元运算符**（``$\\times$`` / ``$\\cdot$`` / ``$-$`` …）
    时不补空格。LaTeX 里 ``Mixtral-8$\\times$7B``、``LT``12$\\times$12`` 这类写法是
    「把符号当连字符用」，两侧原本紧贴；补空格会把模型名/规格切成三段
    （2026-11 审计：17 处 ``Mixtral-8 $\\times$ 7B``）。
    """
    if "$" not in text:
        return text
    out: list[str] = []
    pos = 0
    last_tight = False
    for m in _MATH_SPAN_RE.finditer(text):
        out.append(re.sub(r"[ \t]+", " ", text[pos:m.start()]))
        inner = m.group(1).strip()
        last_tight = bool(_BARE_OP_RE.match(inner))
        if not last_tight:
            # 公式前：紧贴文字/右括号等则补一个空格（左括号/已有空白则不加）
            if out and out[-1] and not out[-1][-1].isspace() and out[-1][-1] not in "([{$":
                out.append(" ")
        out.append(f"${inner}$")
        pos = m.end()
    tail = re.sub(r"[ \t]+", " ", text[pos:])
    # 公式后：紧贴文字则补空格；后接标点则不补。运算符类公式两侧都不补。
    if out and out[-1].endswith("$") and not last_tight and tail and not tail[0].isspace() \
            and tail[0] not in ",.;:)]}，。；：）】":
        out.append(" ")
    out.append(tail)
    return "".join(out)


_FG_COLOR_RE = re.compile(
    r"(?:--ltx-fg-color|(?<![-a-zA-Z])color)\s*:\s*(#[0-9A-Fa-f]{3,8}|[a-zA-Z]+)")


def _fg_color_of(tag: Tag) -> str:
    """取元素的前景色（LaTeXML 写作 ``--ltx-fg-color``，HTML 直出表格里是 ``color``）。"""
    style = _as_str(tag.get("style")) or ""
    m = _FG_COLOR_RE.search(style)
    return m.group(1) if m else ""


def _rich_text(tag: Tag, keep_color: bool = False) -> str:
    """把含行内公式/强调/链接的片段转为保留公式的 markdown 文本。

    keep_color=True 时把 ``--ltx-fg-color`` 转成 ``<span style="color:…">``：
    表格 cell 里常靠前景色标注「哪些词是同义替换」（如 Table 5 的案例对比），
    纯文本提取会把这层信息抹掉。默认关闭，避免正文被大量灰色/彩色 span 淹没。
    """
    parts: list[str] = []

    def walk(node: Tag | NavigableString) -> None:
        if isinstance(node, NavigableString):
            s = str(node)
            # 源 HTML 的文本节点里常带原始换行（LaTeXML 保留了 .tex 源码换行），
            # 直接输出会在 markdown 里表现为硬折行、甚至从链接中间截断。这里把
            # 文本节点内的换行折叠为空格；结构性换行（<br>/块级元素边界）由下方
            # 各分支显式产生，不受影响。pre/code 等字面量上下文保持原样。
            if s and node.find_parent(["pre", "code"]) is None:
                s = re.sub(r"[ \t]*\r?\n[ \t]*", " ", s)
            parts.append(s)
            return
        if not isinstance(node, Tag):
            return

        def _walk_child(child: PageElement) -> None:
            if isinstance(child, (Tag, NavigableString)):
                walk(child)

        name = node.name
        cls = node.get("class") or []
        if "ltx_ERROR" in cls:
            # LaTeXML 环境转换错误标记（如损坏的 {wrapfigure}）——不是论文内容
            return
        if "ltx_note" in cls and ("ltx_role_footnote" in cls or "ltx_role_footnotemark" in cls):
            # 脚注：正文处只留 Markdown footnote 标记 [^n]（不把脚注正文内联进段落，
            # 避免重复编号与错位）；脚注正文由 parse_arxiv_html 统一收集到文末
            # [^n]: 定义区。此前只输出裸 "[n]" 且从不生成定义区 → 标记全部悬空、内容全丢。
            mark = node.find(class_="ltx_note_mark")
            if mark:
                mtxt = (mark.get_text() or "").strip()
                if mtxt:
                    parts.append(f"[^{mtxt}]")
            return
        if "ltx_cite" in cls:
            # 参考文献引用：
            #  - 把论文名换成搜索引擎链接；
            #  - 显示文本按 cite_display_mode 选择：
            #      "short" → 只显示作者年份（短链），论文名作为 hover 提示（浏览器原生 title）
            #      "title" → 显示作者年份 + 论文名（信息全，但长）
            display_mode = get_settings().cite_display_mode
            for c in node.children:
                if isinstance(c, Tag) and c.name == "a" and "ltx_ref" in (c.get("class") or []):
                    title = _as_str(c.get("title")) or ""
                    visible = c.get_text().strip()
                    url_override = None
                    # 正文引用的 <a title> 通常为空，论文名/外链在 bibliography 区块；
                    # 用预解析的 #bib.xxx -> {title, url} 映射补上，确保引用可点击直达。
                    if not title:
                        href = _as_str(c.get("href")) or ""
                        info = _BIB_MAP.get(href) or {}
                        title = info.get("title", "")
                        url_override = info.get("url")
                    if title:
                        # 去掉 title 末尾的 bibkey 年份后缀，如 ", 2024a" → "Title"
                        clean_title = re.sub(r",\s*\d{4}[a-z]?\s*$", "", title).strip()
                        vis = visible.rstrip(", ").strip()
                        if url_override:
                            # 条目带外部直链：直接指向文献页（arXiv/ACL/出版社等）
                            url = url_override
                        else:
                            # 无外链条目（如只有 ISBN）：用"一作姓氏 + 标题"兜底搜索。
                            # 绝不能用 cited-by 文本当查询词（信息有损且多篇同 URL）。
                            author = re.sub(
                                r"\b(?:et al\.?|and others)\b|(?:19|20)\d{2}[a-z]?",
                                " ", vis, flags=re.IGNORECASE)
                            author = re.sub(r"[^\w\u4e00-\u9fff-]+", " ", author).strip()
                            query = f"{author} {clean_title}".strip()
                            url = _cite_search_url(query or clean_title)
                        if display_mode == "title":
                            display = f"{vis}, {clean_title}" if vis else clean_title
                        else:  # "short"
                            display = vis if vis else clean_title
                        if url:
                            # 浏览器原生 title 属性显示为悬浮提示，论文名挂在这里。
                            # title 与 URL 里的 " 和 \ 必须转义：论文标题本身常带引号
                            # （如 …the cognitive basis of "theory of mind"），不转义会
                            # 提前闭合链接，正文漏出 `"")` 残片（2026-11 审计 4 处）。
                            safe_title = clean_title.replace("\\", "\\\\").replace('"', '\\"')
                            safe_url = url.replace(" ", "%20").replace('"', "%22")
                            parts.append(f"[{display}]({safe_url} \"{safe_title}\")")
                        else:
                            # cite_search_engine=none：不挂搜索引擎外链，退化为纯文本
                            parts.append(display)
                    else:
                        href = _as_str(c.get("href")) or ""
                        # 无标题引用：内部锚点只有在会真实输出锚点时才保留链接，
                        # 否则退化为纯文本，避免死链。
                        if href.startswith("#") and href[1:] not in _REFERENCED_ANCHORS:
                            href = ""
                        parts.append(f"[{visible}]({href})" if href else visible)
                else:
                    # 其他文本节点（如 "(Shi et al., "、"；"、")"）原样
                    if isinstance(c, NavigableString):
                        parts.append(str(c))
                    elif isinstance(c, Tag):
                        for cc in c.children:
                            _walk_child(cc)
            return
        if name == "math" or "ltx_Math" in cls or "ltx_math_unparsed" in cls:
            # 与 _rich_text 同步：ltx_math_unparsed 也是公式，不能落进通用遍历
            tex = _tex_of(node)
            if tex:
                disp = _as_str(node.get("display")) == "block" and not _looks_like_inline_math(tex)
                parts.append(f"\n$$\n{tex}\n$$\n" if disp else f"${tex}$")
            return
        if name in ("annotation", "annotation-xml"):
            return
        if name in ("sub", "sup"):
            # 数学上下标（如 HD<sub>max</sub> → $HD_{max}$），ar5iv 常将表头指标的下标
            # 写为 <sub>/<sup> 而非 <math>，若不处理会变成纯文本混入译文。
            # 取内层文本作为上下标内容，整体包成行内公式以保持渲染与不被翻译。
            inner = node.get_text().strip()
            if not inner:
                return
            sym = "_" if name == "sub" else "^"
            parts.append(f"${sym}{{{inner}}}$")
            return
        if name == "br":
            parts.append("\n")
            return
        if name == "img":
            # 单元格内嵌图片（如表格中的小图标/示意图）：直接输出 HTML <img>。
            # src 此时已被全局归一化为本地路径或完整网络 URL（见 parse_arxiv_html）。
            src = _as_str(node.get("src")) or _as_str(node.get("data")) or ""
            alt = _as_str(node.get("alt")) or ""
            if src:
                # base_width=120 适配行内/表格小图标；若原 width 较小，函数会原样返回原尺寸。
                parts.append(_html_img(alt, src, _img_size(node, base_width=120)))
            return
        # 块级元素边界插入换行，便于表格 cell 等"行内多段"场景保留段落结构。
        # ar5iv Table 1 等对话示例用 <span class="ltx_p"> / <p class="ltx_p">
        # 把多轮 User/Assistant 分段；如果这里不产生换行，所有内容会被吞成
        # 一段空白分隔的长串，导致模型翻译出来的对话丢失结构（参见 issue：
        # ICD 对话示例被压成一行）。下面的 re.sub(r"\n{2,}", "\n") 会把多换
        # 行折叠成单 \n，普通段落调用方不受影响（GFM 段落忽略单换行）。
        _BLOCK_NAMES = {
            "p", "div", "li", "ul", "ol", "tr", "td", "th",
            "blockquote", "pre", "section", "article",
        }
        if name in _BLOCK_NAMES:
            parts.append("\n")
            for c in node.children:
                _walk_child(c)
            parts.append("\n")
            return
        color = _fg_color_of(node) if keep_color else ""
        if color:
            start = len(parts)
            for c in node.children:
                _walk_child(c)
            inner = "".join(parts[start:])
            if inner.strip():
                parts[start:] = [f'<span style="color:{color};">{inner}</span>']
            return
        italic = "ltx_emph" in cls or "ltx_font_italic" in cls or name in ("em", "i")
        bold = "ltx_font_bold" in cls or name in ("b", "strong")
        # 下划线：markdown 没有对应语法，只能保留为 HTML <u>。LaTeXML 用
        # ltx_underline 标注"次优/最佳"，表格里常与粗体并用（粗体=最优、
        # 下划线=次优）。当成普通装饰类名丢掉后标记无法恢复（2409.17458
        # 的 Table 10 就有 94.36 等下划线数值被抹平）。
        underline = "ltx_underline" in cls or name == "u"
        if italic or bold or underline:
            # 逐个包裹：斜体 *…*、粗体 **…**、下划线 <u>…</u>；
            # 三者可叠加（\underline{\textbf{…}} 同时带 ltx_font_bold）。
            marks: list[tuple[str, str]] = []
            if italic:
                marks.append(("*", "*"))
            if bold:
                marks.append(("**", "**"))
            if underline:
                marks.append(("<u>", "</u>"))
            for opener, _ in marks:
                parts.append(opener)
            for c in node.children:
                _walk_child(c)
            for _, closer in reversed(marks):
                parts.append(closer)
            return
        if name == "a":
            href = _as_str(node.get("href")) or ""
            # 指向文档内不存在锚点的链接（如已丢弃元素的 #id）：退化为纯文本，
            # 避免 markdown 里留下点不动的死链。目标存在的锚点则由块输出
            # <a id="..."> 承载（见 _find_referenced_anchor）。
            if href.startswith("#") and href[1:] not in _EXISTING_IDS:
                for c in node.children:
                    _walk_child(c)
                return
            parts.append("[")
            for c in node.children:
                _walk_child(c)
            parts.append(f"]({href})" if href else "]")
            return
        for c in node.children:
            _walk_child(c)

    walk(tag)
    text = "".join(parts)
    text = text.replace("\u00a0", " ")  # NBSP 归一为普通空格
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    # 公式两侧保留单个空格，避免与正文中英文字粘连（如 "parameters $\theta$ define"）
    text = _fix_math_spacing(text)
    # 排版断字：行尾连字符 + 换行 + 小写字母 → 合并为连字符词
    # （保留连字符是保守选择：不会把真实复合词粘成 "machinetranslated"）
    text = re.sub(r"-\n(?=[a-z])", "-", text)
    text = re.sub(r" +", " ", text)
    # 修复：合并紧贴粗体标签的公式前缀（如 **H**$_{tok}$ → **$H_{tok}$**）
    # ar5iv 中表头常将指标名用 <strong>H</strong><sub>tok</sub> 分开渲染，
    # 导致 _rich_text 输出 **H**$_{tok}$ —— 粗体 H 和公式下标拆成两段，
    # Markdown 会把 ** 当作粗体边界而 $...$ 被拆散。这里把 1-3 个字母的粗体前缀
    # 移入紧随的 $_{...}$ / $^{...}$ 公式内，粗体 $...$ 包住合并后的完整公式。
    # 捕获：\1=前缀字母，\2=公式内部内容（去掉外层的 $...$）
    # 首字符须是 \ / _ / ^ / {，确保捕获的是 LaTeX（如 $_{max}$ / $^2$ / $\theta$）
    text = re.sub(
        r"\*\*([A-Za-z0-9_]{1,3})\*\*\$([\\_{}^][^$\n]+?)\$",
        r"**$\1\2$**",
        text,
    )
    # 转义行首的 Markdown ATX 标题标记（# ~ ######），避免正文 / 提示词模板里
    # 字面以 "#..." 开头的行（如附录 A 的 "## Given Question"）被误渲染成标题。
    # 实际章节标题由 heading 分支手动加 # 生成，不经过 _rich_text，因此此处
    # 转义不会影响真正的标题。
    text = "\n".join(
        re.sub(r"^(#{1,6})(\s|$)", r"\\\1\2", ln) if re.match(r"^#{1,6}(\s|$)", ln)
        else ln
        for ln in text.split("\n")
    )
    # 转义 setext 下划线：紧跟文本行的 "---" / "===" 会被 CommonMark 当作标题下划线，
    # 把上一行提升成 H1/H2。论文附录取 prompt 模板时，字面分隔线常与占位符相邻
    # （如 "{generation}" 下一行就是 "---"，2402.04249 附录 C.4.1 因此把 {generation}
    # 渲染成了二级标题）。转义后按原文显示为普通分隔线，不改变内容。
    text = _escape_setext_underlines(text)
    return text.strip()


_SETEXT_UNDERLINE_RE = re.compile(r"^[ \t]{0,3}(?:-{2,}|={2,})[ \t]*$")


def _escape_setext_underlines(text: str) -> str:
    """给紧跟在文本行后的 ``---`` / ``===`` 加反斜杠，避免上一行被当成标题。"""
    lines = text.split("\n")
    for i in range(1, len(lines)):
        if lines[i - 1].strip() and _SETEXT_UNDERLINE_RE.match(lines[i]):
            lines[i] = "\\" + lines[i].lstrip()
    return "\n".join(lines)


def _plain_text(node: Tag | NavigableString, *, wrap_math: bool = False) -> str:
    """遍历节点，提取纯文本。

    wrap_math=False（默认）：行内公式以裸 LaTeX 源码形式返回（如 \\theta、\\mathcal{Y}），
        用于标题/概要/图注等"向用户展示"的位置，避免肉眼看到 $...$。
    wrap_math=True：行内公式包成 $...$、行间公式包成 $$...$$，用于送入 LLM 的
        待译文本。配合 translator.protect_math 的 $...$ 规则，可在边界（$）上准
        确识别公式，避免 _MATH_BARE_RE 兜底正则误把 \\mathcal{S} denotes 之类
        "LaTeX 命令 + 普通词" 的混合串吞掉。
    """
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag):
        return ""
    cls = node.get("class") or []
    name = node.name
    if "ltx_ERROR" in cls:
        # LaTeXML 环境转换错误标记（如损坏的 {wrapfigure}）——不是论文内容
        return ""
    if name in ("annotation", "annotation-xml"):
        # <math> 内的 TeX 副本：只在 _tex_of 中读取，绝不能参与通用遍历，
        # 否则会与呈现节点重复输出（见下方 math 分支的历史 bug）。
        return ""
    if name == "math" or "ltx_Math" in cls or "ltx_math_unparsed" in cls:
        # 必须同时匹配 class="ltx_math_unparsed"：LaTeXML 遇到不支持的宏
        # （如 \coloneqq）时会把整个公式降级成该 class 的 <math>，
        # 此前只认 ltx_Math，于是走通用遍历 → 呈现节点被压成裸文字
        # "si,𝒱tgt≔𝒥(qi,…)" 再跟上 annotation 里的原始 LaTeX，双重泄漏
        # （2026-10 实测：Transfer Attack Success Rate 段落出现整串 TeX）。
        tex = _tex_of(node)
        if not tex:
            return ""
        if not wrap_math:
            return tex
        # display="block" 但内容像行内短变量（如 y, x, d, l）→ 强制 inline，
        # 避免 $$y$$ / $$\mathbf{d}$$ 打乱 protect_math 的正则匹配链
        disp = _as_str(node.get("display")) == "block" and not _looks_like_inline_math(tex)
        if disp:
            return f"\n$$\n{tex}\n$$\n"
        return f"${tex}$"
    if name in ("sub", "sup"):
        # ar5iv 中部分指标下标用 <sub>/<sup> 而非 <math> 渲染（如 HD<sub>max</sub>）。
        # _rich_text 已正确处理为 $_{max}$，这里必须同步，否则 LLM 会看到裸 "HDmax"
        # 而无法区分下标语义，导致翻译后格式错乱（如 "HD↓max{}_{\\max}\\downarrow"）。
        inner = node.get_text().strip()
        if not inner:
            return ""
        sym = "_" if name == "sub" else "^"
        if wrap_math:
            return f"${sym}{{{inner}}}$"
        return f"{sym}{{{inner}}}"
    if "ltx_note" in cls and ("ltx_role_footnote" in cls or "ltx_role_footnotemark" in cls):
        # footnote / footnotemark 在纯文本中只保留 Markdown footnote 标记 [^n]；
        # 忽略 ltx_note_outer 中的完整脚注内容（由文末定义区承载），避免把脚注
        # 正文泄露到标题/作者/图注等位置。
        mark = node.find(class_="ltx_note_mark")
        mtxt = (mark.get_text() or "").strip() if mark else ""
        return f"[^{mtxt}]" if mtxt else ""
    return "".join(
        _plain_text(c, wrap_math=wrap_math)
        for c in node.children
        if isinstance(c, (Tag, NavigableString))
    )


def _plain_text_for_translation(node: Tag | NavigableString) -> str:
    """翻译专用纯文本：行内/行间公式包成 $...$ / $$...$$。

    与 _plain_text 的差异：所有 inline 公式以 $...$ 形式保留，让
    LLMTranslator.protect_math 通过 _MATH_INLINE_RE 在 $...$ 边界上精确
    整段保护，避免 _MATH_BARE_RE 兜底把 "\\mathcal{S} denotes"、
    "p_{\\theta}(y\\mid x)" 这类 LaTeX 命令与普通词混合串误吞或漏保护，
    导致 LLM 把公式源码当普通文本改写/翻译。

    后处理：
      1. "H$...$" 紧邻单字符前缀 → 把 H 移入公式内（"H$_{\\text{tok}}$" →
         "$H_{\\text{tok}}$"），让 LLM 把整段当一个公式保护；
      2. $ 与汉字之间补空格，避免中英文混淆；
      3. 行间公式用换行隔离，KaTeX 自动进入 display 模式。

    仅影响送入 LLM 的 prompt，不影响最终 markdown 渲染（markdown 用
    _rich_text 输出，KaTeX 仍正确显示 $H_{\\text{tok}}$ / $x$）。
    """
    raw = _plain_text(node, wrap_math=True)
    text = raw
    # 步骤 1：合并紧邻 inline 公式的 ASCII 字母前缀（H/x/y/HD 等指标代号）
    # 到公式 LaTeX 源码内，让 LLMTranslator 通过 _MATH_INLINE_RE 整段保护。
    #
    # 约束：
    #   - prefix 最多 3 个 ASCII 字母/数字（H、HD、ASR 等），太长说明不是指标代号；
    #   - prefix 之前不能是反斜杠（避免吃掉 \theta 的 'eta'）；
    #   - $...$ 内部必须以 \、_ 或 ^ 开头，确保捕获的确实是 LaTeX 表达式——
    #     如果以空格/标点/普通字母开头就是普通英文文本，不是公式。
    #
    # 正确合并：
    #   "H$_{\text{tok}}$"   → "$H_{\text{tok}}$"
    #   "HD$_{\max}$"        → "$HD_{\max}$"
    #   "x$^2$"              → "$x^2$"
    #
    # 拒绝合并（内部不以 \ / _ / ^ 开头，是普通英文）：
    #   "d$ denotes cosine distance. High $H_{\text{sem}}$" → 不匹配 ← 之前写法的 bug
    #   "l$, the hidden state $\mathbf{h}_{l}$"            → 不匹配
    #   "area$_{X}$"        → 不匹配（area 超长）
    text = re.sub(
        r"(?<!\\)\b([A-Za-z0-9_]{1,3})\$([\\_{}^][^$\n]+?)\$",
        r"$\1\2$",
        text,
    )
    # 步骤 1.5：合并紧邻 $...$ 后面的 ↓/↑ Unicode 箭头
    # ar5iv 部分内容把指标下标用 <sub> 渲染（已转为 $_{...}$），
    # 箭头却以纯文本 ↓/↑ 跟在后面，导致 $HD_{max}$↓ 这种"公式+游离箭头"。
    # 把箭头转为 LaTeX 并入公式，让 protect_math 整段保护，避免 LLM 把箭头
    # 当作待译文本从而生成 HD↓max{}_{\max}\downarrow 之类的残骸。
    _ARROW_TEX = {"↓": r"\downarrow", "↑": r"\uparrow"}
    text = re.sub(
        r"\$([^$\n]+?)\$([↑↓])",
        lambda m: f"${m.group(1)}{_ARROW_TEX[m.group(2)]}$",
        text,
    )
    # 步骤 2：补空格，避免中英文混淆
    # CJK 与 $...$ 之间加空格（"使用$T=0.8$个" → "使用 $T=0.8$ 个"）
    text = re.sub(r"([一-鿿])(\$)", r"\1 \2", text)
    text = re.sub(r"(\$)([一-鿿])", r"\1 \2", text)
    return text


def _strip_tag_prefix(text: str) -> str:
    """保留标题原始文本（编号是学术论文有意义的章节引用，如 '3.4. Application'）。"""
    return _simplify_tex_plain(text)


# 标题类纯文本中可安全解包的 LaTeX 命令：这些命令只改变字形/装饰（上划线、
# 粗体、花体等），解包后保留花括号内文字即可还原可读语义。不含 \sqrt、\frac
# 等改变数学含义的命令。
_TEX_TEXTUAL_CMDS = re.compile(
    r"\\(?:overline|underline|bar|hat|check|breve|vec|tilde|widetilde|widehat|widecheck"
    r"|mathbf|boldsymbol|mathrm|mathit|mathsf|mathtt|mathbb|mathfrak|mathcal|mathscr"
    r"|hbox|mbox|text|textbf|textit|textsc|textsl|texttt|textrm|textup|textmd"
    r"|emph|operatorname)\s*\{"
)


def _simplify_tex_plain(text: str) -> str:
    """把标题类纯文本中「纯装饰性」的 LaTeX 命令解包为可读文本。

    背景：部分论文标题含装饰性公式，如 StrongREJECT 论文标题实际是
    ``A \\overline{\\hbox{{StrongREJECT}}} for Empty Jailbreaks``（红色上划线装饰）。
    _plain_text 会把公式源码原样带入标题，轻则显示为乱码命令，重则污染输出文件名
    （name_mode=title 时文件名变成 "A ＼overline{＼hbox{...}}"）。

    用平衡花括号读取参数（命令参数可能嵌套，如 \\overline{\\hbox{{X}}}），
    解包后从原位置重新扫描以处理嵌套命令。\\theta 这类无参数符号命令原样保留；
    解包残留的裸花括号组 {X} 亦展开（LaTeX 分组不产生可见字符）。
    """
    i = 0
    while i < len(text):
        m = _TEX_TEXTUAL_CMDS.match(text, i)
        if m:
            inner, j = _read_balanced_group(text, m.end() - 1)
            if j > 0:
                # 用参数内容替换整个命令，并从替换处重新扫描（处理嵌套）
                text = text[:i] + inner + text[j:]
                continue
        i += 1
    # 孤立花括号分组展开（解包残留的 {StrongREJECT} 之类）。
    # 不展开紧跟 \命令、字母数字、_ / ^ 的参数组：\sqrt{2}、\frac{a}{b}、
    # L_{atk} 这类数学参数括号保持原样。
    i = 0
    while i < len(text):
        if text[i] == "{" and (i == 0 or not (
                text[i - 1].isalnum() or text[i - 1] in "\\_^}")):
            inner, j = _read_balanced_group(text, i)
            if j > 0:
                text = text[:i] + inner + text[j:]
                continue
        i += 1
    return re.sub(r"\s+", " ", text).strip()


def _repair_swallowed_sections(soup: "BeautifulSoup") -> int:
    """把被未闭合 ``<code class="ltx_verbatim">`` 吞掉的章节提升回原层级。

    LaTeXML 偶发不闭合行内代码块：2404.01318 的 3.2 节末尾是
    ``<code class="ltx_verbatim">`` + 一张 SVG，之后直接跟
    ``<section id="S3.SS3">``，全文没有对应的 ``</code>``。于是 3.3 起的全部
    章节、第 4/5 节、参考文献与附录都成了这个 code 的后代，顶层 section
    遍历完全看不到 —— 表现为「正文到 3.2 就跳到参考文献」的截断假象。

    这里按文档顺序把错位的 section 提升到它本该所在的容器：顶层章节
    （``ltx_section`` / ``ltx_appendix``）不能有 section 祖先，subsection 的父级
    必须是 ``ltx_section``，subsubsection 的父级必须是 ``ltx_subsection``。
    因为章节是被连续吞成一串嵌套的，逐个「追加到目标末尾」恰好能还原原有先后
    顺序，所以循环到不再有变化为止。

    仅在检测到 verbatim 内含 section（畸形特征）时启用，不影响正常文档。

    返回被移动的 section 个数（0 表示 HTML 结构正常）。
    """
    weird = [vb for vb in soup.find_all(["code", "pre"], class_="ltx_verbatim")
             if vb.find(["section", "figure", "table"]) is not None]
    if not weird:
        return 0
    article = soup.find("article") or soup.find(class_="ltx_page_content") or soup.body
    if article is None:
        return 0
    moved = 0
    for _ in range(20):
        changed = False
        for sec in list(soup.find_all("section")):
            cls = sec.get("class") or []
            if not cls or "ltx_bibliography" in cls:
                continue  # 参考文献随所属章节移动，单独处理反而打乱顺序
            if "ltx_section" in cls or "ltx_appendix" in cls:
                if sec.find_parent("section") is not None:
                    sec.extract()
                    article.append(sec)
                    changed = True
                    moved += 1
            elif "ltx_subsection" in cls:
                target = sec.find_parent("section", class_="ltx_section")
                if target is not None and sec.parent is not target:
                    sec.extract()
                    target.append(sec)
                    changed = True
                    moved += 1
            elif "ltx_subsubsection" in cls:
                target = sec.find_parent("section", class_="ltx_subsection")
                if target is not None and sec.parent is not target:
                    sec.extract()
                    target.append(sec)
                    changed = True
                    moved += 1
        if not changed:
            break
    # 同一畸形还会把图表塞进代码块（2404.01318 的 Table 1 就在
    # <code class="ltx_verbatim"> 里）。这些块级结构不属于代码内容，
    # 挂回最近的 section 末尾即可恢复。
    for vb in weird:
        parent_sec = vb.find_parent("section")
        if parent_sec is None:
            continue
        for node in vb.find_all(["figure", "table"], recursive=False):
            node.extract()
            parent_sec.append(node)
            moved += 1
    return moved


def parse_arxiv_html(
    html_path: str | Path,
    *,
    img_mapping: dict[str, str] | None = None,
    base_url: str = "https://arxiv.org/html/",
) -> tuple[list[Block], "BeautifulSoup"]:
    """解析 ar5iv HTML，返回 (blocks, soup)。

    - blocks：结构化 Block 列表（正文顺序，不含参考文献/页脚）。
    - soup：已打好 data-zh-id 标注的 BeautifulSoup 对象，供翻译完成后回写
            译文、生成保留原 HTML 结构（表格合并/颜色/图片）的 .zh.html。

    img_mapping: 当开启本地图片模式时，传入 原始src -> 本地相对路径 的映射，
                 图片引用会被替换为本地路径；不传则保持原网络 URL。
    base_url: HTML 文档根 URL（可能含版本号，如
              https://arxiv.org/html/2603.16192v1/），用于把相对图片路径
              补全为完整网络 URL。默认 https://arxiv.org/html/。
    """
    html_path = Path(html_path)
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")
    # 先修复畸形 HTML（未闭合 verbatim 吞掉后续章节），否则后面按顶层 section
    # 遍历时会整段丢失（2404.01318 只剩到 3.2 节）。
    _repair_swallowed_sections(soup)
    img_mapping = img_mapping or {}
    # 非本地模式下用此基准把 HTML 里的相对图片路径补全为完整网络 URL。
    # ar5iv 的 <img src> 形如 "2605.26158v1/x1.png"（相对 HTML 文档根）。

    blocks: list[Block] = []

    # 清理 LaTeXML 环境转换错误残留（必须在 _assign_html_ids 之前，避免给垃圾
    # 节点打上回写 id）。部分论文 LaTeX 源码损坏（如把 \begin{wrapfigure} 写错），
    # LaTeXML 无法识别环境，会把错误标记 {wrapfigure} 与参数残骸 r0.53 一起当
    # 正文吐进 HTML（<span class="ltx_ERROR undefined">{wrapfigure}</span>r0.53）。
    # 这些不是论文内容：删除错误标记本身，并清理紧随其后（同层文本节点或紧随
    # <p> 开头，中间可能隔着纯空白文本节点）形如 "r0.53" 的位置/宽度参数残骸。
    _ENV_NAME_RE = re.compile("[{][a-zA-Z*]+[}]")
    _ENV_ARG_JUNK_RE = re.compile(r"^\s*[lcr]?[0-9][0-9.]*")
    for err in soup.find_all(class_="ltx_ERROR"):
        if not _ENV_NAME_RE.fullmatch(err.get_text(strip=True)):
            continue  # 其它类型的 ltx_ERROR 保留原样，不静默丢弃
        nxt = err.next_sibling
        while nxt is not None:
            if isinstance(nxt, NavigableString):
                if nxt.strip():
                    nxt.replace_with(_ENV_ARG_JUNK_RE.sub("", str(nxt), count=1))
                    break
                nxt = nxt.next_sibling  # 纯空白分隔：继续看下一个节点
                continue
            if isinstance(nxt, Tag):
                if nxt.name == "p":
                    # 残骸可能被 LaTeXML 挪进紧随的段落开头（换行分隔时）
                    for text_node in nxt.descendants:
                        if isinstance(text_node, NavigableString) and text_node.strip():
                            text_node.replace_with(
                                _ENV_ARG_JUNK_RE.sub("", str(text_node), count=1))
                            break
                break
            nxt = nxt.next_sibling
        err.decompose()

    # 把嵌在 <p class="ltx_p"> 内部的展示型插图（ltx_graphics）提升为其父容器的
    # 直接子节点。LaTeXML 对损坏的 wrapfigure 环境会生成
    # <div class="ltx_para"><p class="ltx_p">r0.5 <object class="ltx_graphics">…
    # 而解析器只按 ltx_para 的直接子节点分发（p/textable/…），嵌在 p 里的插图
    # 会被静默丢弃；提升后即可被 ltx_para 分支提取为图片块。
    for p_el in soup.find_all("p", class_="ltx_p"):
        graphics = [g for g in p_el.find_all(["img", "object"], recursive=False)
                    if "ltx_graphics" in (g.get("class") or [])]
        if not graphics:
            continue
        anchor: PageElement = p_el
        for g in graphics:
            g.extract()
            anchor.insert_after(g)
            anchor = g

    # 兼容 LaTeXML oxide（arxiv 新版官方 HTML 生成器）：没有 ltx_title_document，
    # 论文标题是首个 section 里伪装成 ltx_title_section 的 <h2>（其文本与 <title>
    # 标签一致）。把它改标为 ltx_title_document，走统一的标题提取路径——否则
    # 标题块为空，name_mode=title 时文件名回退成 arxiv ID，且正文里会出现与
    # 文档标题重复的伪一级标题。
    if not soup.find(class_="ltx_title_document"):
        def _norm_title(s: str) -> str:
            return re.sub(r"\s+", " ", s or "").strip().lower()
        html_title = _norm_title(soup.title.get_text()) if soup.title else ""
        if html_title:
            for h in soup.find_all(class_="ltx_title_section"):
                if _norm_title(h.get_text()) == html_title:
                    h["class"] = ["ltx_title", "ltx_title_document"]
                    break

    # 先清掉 LaTeXML 解析失败的导言区命令段（\lstset 等），否则它们会以
    # 整段配置文本的形式出现在正文最前面。
    _strip_preamble_leaks(soup)

    # 给每个"可翻译文本容器"打一个稳定的 data-zh-id，供翻译后回写 HTML
    # （生成 .zh.html，保留原 HTML 的表格合并/颜色/图片结构）。
    _assign_html_ids(soup)

    # 预解析 bibliography，建立 #bib.xxx -> 论文标题 映射，供正文引用生成链接用。
    global _BIB_MAP
    _BIB_MAP = _build_bib_map(soup)

    # 收集锚点信息：文档内被 <a href="#..."> 引用的 id，用于给对应块输出 <a id>，
    # 以及判断引用目标是否存在（不存在则退化为纯文本，避免死链）。
    global _EXISTING_IDS, _REFERENCED_ANCHORS, _FOOTNOTE_DEFS
    _EXISTING_IDS, _REFERENCED_ANCHORS = _build_anchor_sets(soup)

    # 收集全文脚注定义：正文只留 [^n] 标记，正文内容（URL 等）集中到文末输出。
    _FOOTNOTE_DEFS = []
    for note in soup.find_all("span", class_="ltx_note"):
        if "ltx_role_footnote" not in (note.get("class") or []):
            continue
        mark_el = note.find(class_="ltx_note_mark")
        mark = (mark_el.get_text() or "").strip() if mark_el else ""
        if not mark:
            continue
        note_body = _note_content_text(note)
        if note_body:
            _FOOTNOTE_DEFS.append((mark, note_body))

    # 图片路径归一化（必须在 _walk_section 之前执行，使所有块——含复杂表格
    # 走 HTML 路径直接 str(html_table) 输出——都能拿到正确的图片地址）：
    #   - 本地图片模式：把 <img src>/<object data> 改写为本地相对路径；
    #   - 网络模式（img_mapping 为空）：把相对路径补全为完整网络 URL。
    # 否则表格单元格里的相对路径图片（如 2605.26158v1/x1.png）在渲染时无法加载。
    def _norm_src(url: str) -> str:
        if img_mapping and url in img_mapping:
            return img_mapping[url]
        if url.startswith("http"):
            return url
        return base_url.rstrip("/") + "/" + url.lstrip("/")

    for img in soup.find_all("img"):
        src = img.get("src")
        if isinstance(src, str) and src:
            img["src"] = _norm_src(src)
    for obj in soup.find_all("object"):
        data = obj.get("data")
        if isinstance(data, str) and data:
            obj["data"] = _norm_src(data)

    doc_title = soup.find(class_="ltx_title_document")
    if doc_title:
        # ACL 等会议论文把 "WARNING: This paper contains model outputs…" 提示塞在
        # <h1 class="ltx_title_document"> 里（fa-warning 图标 + 橙色文字，
        # 2410.10700）。直接取全文会把警告拼进标题和输出文件名。在副本上剔除
        # 这些 aria-hidden 的装饰块，不改原 soup（避免影响译文回写）。
        title_source = doc_title
        if doc_title.find(attrs={"aria-hidden": "true"}) is not None:
            title_source = BeautifulSoup(str(doc_title), "html.parser").find(
                class_="ltx_title_document")
            for deco in title_source.find_all(attrs={"aria-hidden": "true"}):
                host = deco.find_parent(class_="ltx_inline-block")
                (host or deco).decompose()
        # 标题需「可读化」：装饰性公式解包（如 \overline{\hbox{StrongREJECT}} →
        # StrongREJECT），否则公式源码会进入 markdown 首行与输出文件名。
        title_plain = _simplify_tex_plain(_plain_text(title_source))
        blocks.append(Block(kind="title", level=1,
                            text=title_plain,
                            raw=title_plain,
                            meta={"html_id": _html_id_of(doc_title)}))
        # 部分论文把首页插图直接嵌在 <h1>（文档标题）内部，标题块只取文本会漏图
        for g in doc_title.find_all(["img", "object"]):
            src = _as_str(g.get("src")) or _as_str(g.get("data"))
            if not src:
                continue
            blocks.append(Block(kind="figure", text="",
                                raw=_html_img(_figure_alt(g), src, _img_size(g)),
                                meta={"src": src, "local_src": src,
                                      "html_id": _html_id_of(g)}))
    elif soup.title:
        # 兜底：任何 HTML 变体的 <title> 标签都是论文标题
        title_plain = _simplify_tex_plain(re.sub(r"\s+", " ", soup.title.get_text()))
        if title_plain:
            blocks.append(Block(kind="title", level=1, text=title_plain, raw=title_plain))

    # 提取作者与机构信息。ar5iv 把作者列表放在 <div class="ltx_authors"> 中，
    # 每位作者是 <span class="ltx_creator ltx_role_author">，内含 .ltx_personname
    #（姓名，姓名后可能带 <sup> 脚注上标）和 .ltx_contact.ltx_role_affiliation
    #（机构）；通讯作者 / 共同一作则通过 .ltx_contact.ltx_role_thanks 标出。
    # 该节点位于标题与摘要之间，之前未提取导致输出 markdown 丢失全部作者信息。
    # 注意：不输出"第几作者"序号——原始 HTML 不含此项，作者顺序由出现顺序体现，
    # 姓名后的 <sup> 上标（脚注标记）则原样保留以贴近原文排版。
    authors_div = soup.find(class_="ltx_authors")
    if authors_div:
        author_entries: list[str] = []
        for creator in authors_div.find_all(class_="ltx_creator ltx_role_author"):
            name_tag = creator.find(class_="ltx_personname")
            name = _plain_text(name_tag).strip() if name_tag else ""
            # 上标语义还原（裸 ^{...} 在 Markdown 中不会被渲染，会原样显示）：
            # · 脚注 mark：_plain_text 转成 [^mark]（如 "Pengyuan Liu[^2]"）→ <sup>
            # · 普通上标：sub/sup 元素产出 ^{∗}（共同一作 ∗、通讯 †、‡ 等）→ <sup>
            # · 下标（罕见）_{...} → <sub>
            name = re.sub(r"\[\^?([^][]+)\]", r"<sup>\1</sup>", name)
            name = re.sub(r"\^\{([^{}]*)}", r"<sup>\1</sup>", name)
            name = re.sub(r"_\{([^{}]*)}", r"<sub>\1</sub>", name)
            # 个别论文的 .ltx_creator 只有 contact 没有 ltx_personname（LaTeXML 把
            # 「第二个通讯作者的邮箱行」单独渲染成一个 creator）。这类条目不能
            # 直接 continue —— 会整条丢掉邮箱/机构信息（2026-11 审计：pujara@isi.edu
            # 就是这样消失的）。无姓名时仍然解析 contact，下面单独成行输出。
            if not name and creator.find(class_="ltx_contact") is None:
                continue
            affs: list[str] = []
            roles: list[str] = []

            def _role_of(text: str) -> str:
                """把 thanks 长句压缩为简短角色标签。"""
                lowered = text.lower()
                if re.search(r"correspond", lowered):
                    return "Corresponding author"
                if re.search(r"equal(ly)?|co[-\s]?first", lowered):
                    return "Equal contribution"
                return text

            # 一位作者可能同时带有 affiliation、thanks（通讯/共同一作）和 email。
            # 这里逐条解析 ltx_contact，避免只识别 affiliation 而漏掉共同一作等信息。
            for contact in creator.find_all(class_="ltx_contact"):
                cls = " ".join(contact.get("class") or [])
                contact_text = _plain_text(contact).strip()
                # 去掉 ar5iv 加的前缀标签
                contact_text = re.sub(
                    r"^(Affiliation|Email|Thanks):\s*", "", contact_text, flags=re.IGNORECASE
                )
                if not contact_text:
                    continue
                if "ltx_role_affiliation" in cls:
                    # 一位作者可挂多个机构（LaTeX 的 \affil{1,2}）。旧实现用
                    # 单变量覆盖，只留最后一个机构（2026-11 审计：Yifan Jiang
                    # 的 Hippocratic AI 被 USC 覆盖丢失）。
                    if contact_text not in affs:
                        affs.append(contact_text)
                elif "ltx_role_thanks" in cls:
                    roles.append(_role_of(contact_text))
                elif "ltx_role_email" in cls:
                    # 邮箱 contact 里常混入 "Correspondence to: xxx@yy" 整句：
                    # 只抽邮箱地址，通讯说明归入角色标签，避免出现
                    # "Email: Correspondence to: xxx" 这种自造畸形串。
                    if re.search(r"correspond", contact_text, re.IGNORECASE):
                        roles.append("Corresponding author")
                    emails = re.findall(r"[\w.+-]+@[\w.-]+\.\w+", contact_text)
                    if emails:
                        roles.append("Email: " + ", ".join(dict.fromkeys(emails)))
            # 作者脚注式说明（共同一作 / 通讯作者）：LaTeXML 把说明渲染成
            # <span class="ltx_note ltx_role_thanks">（带 ltx_note_content），它**不是**
            # ltx_contact，因此上面只扫 ltx_contact 时会整体漏掉这类说明（整条信息丢失）。
            for note in creator.find_all(class_="ltx_role_thanks"):
                if "ltx_contact" in (note.get("class") or []):
                    continue  # 已由上面的 ltx_contact 循环处理，避免重复
                note_text = _note_content_text(note)
                if note_text:
                    roles.append(_role_of(note_text))
            roles = list(dict.fromkeys(roles))  # 去重且保序
            if not name:
                # 无姓名的 contact 行：不拼成 "(…)" 空作者，只把 contact 本身
                # 作为一条独立行保留（通常是共享邮箱 / 第二通讯说明）。
                if not affs and not roles:
                    continue
                author_entries.append(" / ".join(dict.fromkeys(affs + roles)))
                continue
            # 组装：机构放最前（多机构用 "; " 连接），身份说明随后，姓名后的上标
            # 保留。例如：
            #   Changliang Li (Beijing Language and Culture University, Corresponding author)
            #   Pengyuan Liu<sup>2</sup> (MIT)
            #   Alice Foo (MIT, Equal contribution)
            parts: list[str] = []
            if affs:
                parts.append("; ".join(affs))
            parts.extend(roles)
            suffix = f" ({', '.join(parts)})" if parts else ""
            entry = f"{name}{suffix}"
            author_entries.append(entry)
        if author_entries:
            # text 为兼容旧调用方的单行形式；meta["lines"] 为结构化列表，
            # 供 pipeline 渲染为每行一个作者的格式。
            authors_text = "; ".join(author_entries)
            blocks.append(Block(kind="authors",
                                text=authors_text,
                                raw=authors_text,
                                meta={"html_id": _html_id_of(authors_div),
                                      "lines": author_entries}))

    # 作者声明（共同一作/通讯等）：LaTeXML 渲染成畸形串
    # "††affiliationnotice: Equal contribution"，且挂在 <article> 下（不在
    # authors 容器内），早期实现会整条丢失。这里取 note 正文并挂到作者块之后。
    for note in soup.find_all(
        class_=re.compile(r"ltx_role_affiliationnotice|ltx_role_thanks")
    ):
        if note.find_parent(class_="ltx_authors") is not None:
            continue  # 作者行内的 thanks 已由上面 authors 分支处理，避免重复
        note_text = _note_content_text(note)
        if not note_text:
            content_tag = note.find(class_="ltx_note_content") or note
            note_text = re.sub(r"^[^\w\u4e00-\u9fff]*", "", _plain_text(content_tag))
            note_text = re.sub(r"^(?:affiliationnotice|thanks|note)\s*:\s*", "",
                               note_text, flags=re.IGNORECASE).strip()
        if note_text:
            blocks.append(Block(kind="paragraph", text=note_text, raw=f"* {note_text}",
                                meta={"html_id": _html_id_of(note)}))

    # 前排"孤儿"段落容器（article 直属、不在任何 section 内）：Content Warning
    # 边框盒等。_walk_section 只遍历 section 子节点，这类内容此前被整体丢弃。
    _doc_root = soup.find("article") or soup.find(class_="ltx_page_content") or soup.body
    if _doc_root is not None:
        for para_div in _doc_root.find_all("div", class_="ltx_para", recursive=False):
            _emit_orphan_para(para_div, blocks, img_mapping, base_url)
        # 直接挂在 article 下的图/表/列表（不包在 ltx_para 里）同属正文内容，
        # 之前会被整体丢弃（如不属任何 section 的孤图）。
        for sub in _doc_root.find_all(["figure", "table", "ul", "ol"], recursive=False):
            sub_cls = sub.get("class") or []
            if sub.name == "figure" and "ltx_figure" in sub_cls:
                _append_figure(sub, blocks, img_mapping, base_url)
            elif "ltx_table" in sub_cls:
                _append_table(sub, blocks)
            elif sub.name == "table" and "ltx_equation" not in sub_cls:
                _append_table(sub, blocks)
            elif sub.name in ("ul", "ol"):
                _emit_list(sub, blocks)

    abstract = soup.find(class_="ltx_abstract")
    if abstract:
        abstract_title = abstract.find(class_="ltx_title_abstract")
        if abstract_title:
            blocks.append(Block(kind="heading", level=2,
                                text=_strip_tag_prefix(_plain_text(abstract_title)),
                                raw=_strip_tag_prefix(_plain_text(abstract_title)),
                                meta={"html_id": _html_id_of(abstract_title)}))
        for p in abstract.find_all(class_="ltx_p", recursive=False):
            rich = _rich_text(p)
            blocks.append(Block(kind="paragraph", text=_plain_text_for_translation(p), raw=rich,
                                meta={"html_id": _html_id_of(p), "section": "abstract"}))

    # 关键词：可能内嵌于 abstract，也可能是 <article> 直属的 div.ltx_keywords
    # （部分论文如此，只看 abstract 内部会整行丢失）。全局查找一次即可。
    keywords = soup.find(class_="ltx_keywords")
    if keywords is not None:
        label_tag = keywords.find(class_=re.compile(r"ltx_title_keywords"))
        label = _plain_text(label_tag).strip() if label_tag else "Keywords:"
        full = _plain_text(keywords).strip()
        value = full[len(label):].strip() if label and full.startswith(label) else full
        if value or label:
            blocks.append(Block(
                kind="paragraph",
                text=f"{label} {value}".strip(),
                raw=f"**{label}** {value}".strip(),
                meta={"html_id": _html_id_of(keywords)}))

    content = soup.find("article") or soup.find(class_="ltx_page_content") or soup.body
    if content is None:
        _finalize_anchor_meta(blocks, soup)
        _append_footnotes(blocks)
        return blocks, soup
    for sec in content.find_all(["section", "subsection", "subsubsection"],
                                class_=re.compile(r"ltx_section|ltx_appendix"),
                                recursive=False):
        # 附录标题用的是 ltx_title_appendix（非 ltx_title_section），需单独识别
        title_tag = sec.find(class_=re.compile(r"ltx_title_section|ltx_title_appendix"))
        if title_tag:
            raw_title = _strip_tag_prefix(_plain_text(title_tag))
            blocks.append(Block(kind="heading", level=2, text=raw_title, raw=raw_title,
                                meta={"html_id": _html_id_of(title_tag)}))
        _walk_section(sec, blocks, img_mapping, base_url, parent_level=2)

    # References 整节回收（此前被整节丢弃，正文引用 #bib.xxx 全部悬空）
    _append_bibliography(soup, blocks)

    # 给被内部链接引用的块补锚点，再追加脚注定义区。
    _finalize_anchor_meta(blocks, soup)
    _append_footnotes(blocks)

    return blocks, soup


def _finalize_anchor_meta(blocks: list[Block], soup: "BeautifulSoup") -> None:
    """给「被文档内链接引用」的块补 meta['anchor']，供渲染时输出 <a id="...">。

    做法：按块的 html_id（data-zh-id）反查 DOM 元素，再沿祖先链找被引用的 id。
    同一锚点只认领一次（块按文档顺序排列，标题会先于其正文认领），避免重复输出
    相同的 id。未被任何链接引用的 id 不输出锚点，保持 markdown 干净。
    """
    if not _REFERENCED_ANCHORS:
        return
    zh_index: dict[str, Tag] = {}
    for el in soup.find_all(attrs={"data-zh-id": True}):
        zid = _as_str(el.get("data-zh-id"))
        if zid and zid not in zh_index:
            zh_index[zid] = el
    claimed: set[str] = set()
    for b in blocks:
        # 块若已自带锚点（如公式/图片块按元素自身解析得到），认领；同一锚点只保留
        # 第一次出现（例如一组并列子图共享同一个 figure 锚点），避免重复 id。
        existing = (b.meta or {}).get("anchor")
        if existing:
            if existing in claimed:
                del b.meta["anchor"]
            else:
                claimed.add(existing)
            continue
        hid = (b.meta or {}).get("html_id")
        if not hid:
            continue
        el = zh_index.get(hid)
        if el is None:
            continue
        anchor = _find_referenced_anchor(el)
        if anchor and anchor not in claimed:
            claimed.add(anchor)
            b.meta["anchor"] = anchor


def _append_footnotes(blocks: list[Block]) -> None:
    """在文末集中输出脚注定义区（Markdown footnote 语法 [^n]: ...）。"""
    for mark, text in _FOOTNOTE_DEFS:
        if not text:
            continue
        blocks.append(Block(kind="footnote", text=text, raw=f"[^{mark}]: {text}",
                            meta={"mark": mark}))


def _emit_orphan_para(div: Tag, blocks: list[Block],
                      img_mapping: Optional[dict[str, str]] = None,
                      base_url: str = "") -> None:
    """提取"孤儿"段落容器（article 直属、不在任何 section 内）。

    典型：LaTeXML 把 Content Warning 边框盒、投稿信息等放在
    <div class="ltx_para"> 直接挂到 <article> 下。_walk_section 只遍历
    section 子节点，这类前排内容会被整体丢掉。
    """
    img_mapping = img_mapping or {}
    for sub in div.find_all(["p", "table", "figure", "ul", "ol", "pre"], recursive=False):
        sub_cls = sub.get("class") or []
        if sub.name == "pre" and "ltx_verbatim" in sub_cls:
            _emit_verbatim_pre(sub, blocks)
        elif "ltx_p" in sub_cls:
            rich = _rich_text(sub)
            if rich.strip():
                blocks.append(Block(kind="paragraph",
                                    text=_plain_text_for_translation(sub), raw=rich,
                                    meta={"html_id": _html_id_of(sub)}))
        elif "ltx_figure" in sub_cls:
            _append_figure(sub, blocks, img_mapping, base_url)
        elif "ltx_equation" in sub_cls or "ltx_equationgroup" in sub_cls:
            _append_equation(sub, blocks, html_id=_html_id_of(sub))
        elif sub.name == "table":
            _append_table(sub, blocks)
        elif sub.name in ("ul", "ol"):
            _emit_list(sub, blocks)


_EXTERNAL_LINKS_PREFIX_RE = re.compile(r"^\s*external links?\s*[:：]\s*", re.IGNORECASE)
# 数值型文献编号（"[12]" / "12" / "[3–5]"）；作者-年份风格（"Zou et al. (2023)"）不算编号
_NUMERIC_BIB_TAG_RE = re.compile(r"^\[?\s*(\d+(?:\s*[–\-]\s*\d+)?)\s*\]?$")


def _bib_external_links(block: Tag) -> str:
    """把 "External Links: 2310.08419, Link" 元数据块转成一条可点击的短链接。

    原样输出会得到 ``External Links: 2310.08419, [Link](https://arxiv.org/abs/…)
    ``——"External Links" 标签与无意义的 "Link" 都是 LaTeXML 的元数据噪声
    （2026-10 审计：全篇泄漏 38 处）。这里只保留 arXiv/DOI 标识符本身，
    挂在真实外链上；找不到标识符时退回 URL 文本。
    """
    links = [a for a in block.find_all("a", href=True)
             if isinstance(a.get("href"), str)
             and a["href"].startswith(("http://", "https://"))]
    text = _EXTERNAL_LINKS_PREFIX_RE.sub("", block.get_text(" ", strip=True))
    for a in links:
        visible = a.get_text(" ", strip=True)
        if visible:
            text = text.replace(visible, " ")
    ident = re.sub(r"\s+", " ", text).strip(" .,;:，；、")
    if not links:
        # 只有编号没有 <a>：按 arXiv 编号补出文献页；无法识别时保留编号原文
        url = _arxiv_url(ident)
        return f"[arXiv:{ident}]({url})" if url else ident
    # LaTeXML 先输出 Document(DOI) 再输出 Link，取最后一个以绕过坏 DOI 链接
    url = links[-1]["href"]
    if not ident:
        return f"[{url}]({url})"
    if "arxiv.org" in url and re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", ident):
        ident = f"arXiv:{ident}"
    return f"[{ident}]({url})"


def _join_bib_parts(parts: list[str]) -> str:
    """拼接文献条目的各 bibblock，并在缺句点的块之间补上分隔。

    LaTeXML 把作者串与标题拆成两个 ltx_bibblock，作者块通常没有句点，
    直接空格相拼会得到 "… and E. Wong Jailbreaking black-box llms"（审计
    2026-10：作者串与标题无分隔）。
    """
    out = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if not out:
            out = part
            continue
        out += (". " if re.search(r"[A-Za-z0-9)\]\"”'’]$", out) else " ") + part
    return out


def _append_bibliography(soup: "BeautifulSoup", blocks: list[Block]) -> None:
    """回收 References 整节（历史上被整节丢弃，导致正文引用锚点悬空）。

    每条文献输出为一个独立段落：
      * 用 ``[n]`` 编号（LaTeXML 的 ltx_tag_bibitem；作者-年份风格不重复输出）；
      * 剔除 "Cited by: §..." 反向索引块与 "External Links:" 元数据噪声，
        后者收敛成一条可点击的 arXiv/DOI 链接；
      * 块之间缺句点时补 ". "，避免作者串与标题粘成一句。
    """
    bib = soup.find("section", class_="ltx_bibliography")
    if bib is None:
        return
    blocks.append(Block(kind="heading", level=2, text="References", raw="References",
                        meta={"html_id": _html_id_of(bib)}))
    for li in bib.find_all("li", class_="ltx_bibitem"):
        label = ""
        tag_el = li.find(class_="ltx_tag_bibitem")
        if tag_el is not None:
            tag_text = re.sub(r"\s+", " ", _plain_text(tag_el)).strip()
            numeric = _NUMERIC_BIB_TAG_RE.match(tag_text)
            if numeric:
                label = f"[{numeric.group(1)}]"
        parts: list[str] = []
        for b in li.find_all(class_="ltx_bibblock"):
            text = b.get_text(" ", strip=True)
            if "ltx_bib_cited" in (b.get("class") or []) or text.lower().startswith("cited by"):
                continue
            if _EXTERNAL_LINKS_PREFIX_RE.match(text):
                link = _bib_external_links(b)
                if link:
                    parts.append(link)
                continue
            rich = _rich_text(b).strip()
            if rich:
                parts.append(rich)
        entry = _join_bib_parts(parts)
        if not entry:
            continue
        # 剔除"双重编码"的坏链：本页 Document 链接被渲染成
        # https://dx.doi.org/https%3A//doi.org/...，写进 markdown 无意义且不可点。
        # 只去掉链接外壳、保留可见文字（同条目通常还有正常的 Link 外链）。
        entry = re.sub(r"\[([^\]]+)\]\((?:https?://)[^)\s]*%3[Aa][^)\s]*\)", r"\1", entry)
        entry = f"{label} {entry}" if label else entry
        blocks.append(Block(kind="paragraph", level=0, text=entry, raw=entry,
                            meta={"html_id": _html_id_of(li)}))


def _emit_list(ul: Tag, blocks: list[Block]) -> None:
    """把一个 <ul>/<ol> 列表切成若干 list_item Block。

    ar5iv 列表项（<li class="ltx_item">）内部有两种结构：
      1) <li><p class="ltx_p">...</p></li>                  （扁平，p 是 li 直接子节点）
      2) <li><div class="ltx_para"><p class="ltx_p">...</p></div></li>
                                                                 （p 嵌在 div.ltx_para 里一层）
    因此查找 <p> 必须用 recursive=True，否则第 2 种结构下 li 直接子节点只有
    <span class="ltx_tag_item"> 和 <div>，<p> 在 div 内 → 列表项被整体漏掉。
    """
    if not any(c in " ".join(ul.get("class") or []) for c in ("ltx_itemize", "ltx_enumerate")):
        return
    for li in ul.find_all(class_="ltx_item", recursive=False):
        ps = li.find_all(class_="ltx_p", recursive=True)
        if not ps:
            # 部分论文（LaTeXML 新版）的 li 直接是文本 + ltx_tag_item，没有 ltx_p
            # 包裹；早期实现只认 ltx_p，导致整个列表丢失（Minionese 的 contributions
            # 与 18 语言 tier 清单）。此处退回用 li 自身文本，并剥离编号标记。
            rich = _rich_text(li)
            tag_el = li.find(class_=re.compile(r"ltx_tag_item|ltx_tag\b"), recursive=False)
            if tag_el is not None:
                marker = _rich_text(tag_el).strip()
                if marker and rich.lstrip().startswith(marker):
                    rich = rich.lstrip()[len(marker):].lstrip()
            if rich.strip():
                blocks.append(Block(kind="list_item", level=0,
                                    text=_plain_text_for_translation(li), raw="- " + rich.strip(),
                                    meta={"html_id": _html_id_of(li)}))
            continue
        for p in ps:
            rich = _rich_text(p)
            if rich:
                blocks.append(Block(kind="list_item", level=0,
                                    text=_plain_text_for_translation(p), raw="- " + rich,
                                    meta={"html_id": _html_id_of(p)}))


def _emit_text_box(span: Tag, blocks: list[Block]) -> None:
    """处理 ar5iv 的"图片化文本框"（带边框的灰色提示框，通常是 Prompt 示例、
    调用样例等可视化代码块）。

    ar5iv 把这类文本框直接渲染成一张 SVG 图片（<span class="ltx_inline-block">
    包 <svg class="ltx_picture"> + <foreignobject>），但 SVG 内部仍然保留
    真实段落（<span class="ltx_p">），可结构化提取。早期实现只识别
    <p>/<table>/<ul>/<ol>，对这种 span 容器直接 continue，导致整段内容丢失。

    策略：把 span 内的所有 <span class="ltx_p"> 段落**合并成一个** Block（类型
    ``text_box``），原始 markdown 用 ``> `` 引用块逐行包裹，保留"框"的视觉语义。
    合并的多段一起翻译，确保模型/手动翻译时能保留段落间上下文衔接。
    """
    # 防御：必须是 ltx_inline-block；非则不处理
    if "ltx_inline-block" not in " ".join(span.get("class") or []):
        return

    # 找出"实在的"段落：<span class="ltx_p"> 内嵌在 foreignobject 之下。
    # 纯插图段落（oxide 图形结构里 p 只包着 img）不算文字段落——交给下方
    # graphics 逻辑输出，否则同一张图会以 "> <img>" 和独立图片块重复出现。
    paragraphs = span.find_all(class_="ltx_p", recursive=True)
    real_ps: list[Tag] = []
    for p in paragraphs:
        rich = _rich_text(p).strip()
        if not rich:
            continue
        if not re.sub(r"<img[^>]*/?>", "", rich).strip():
            continue
        real_ps.append(p)

    # 同时提取内嵌的展示型插图：LaTeXML oxide（arxiv 新版 HTML）把论文插图包在
    # <div class="ltx_inline-block"><div transformed_outer><span transformed_inner>
    # <p><span><img class="ltx_graphics"> 五层结构里。只提取文字会丢整张图。
    graphics: list[Block] = []
    for g in span.find_all(["img", "object"], recursive=True):
        if "ltx_graphics" not in (g.get("class") or []):
            continue
        src = _as_str(g.get("src")) or _as_str(g.get("data"))
        if not src:
            continue
        # src 已在 parse_arxiv_html 预处理阶段归一化（本地路径或完整 URL）
        # object(SVG) 同样带 width/height，不能只对 img 取尺寸。
        graphics.append(Block(
            kind="figure", text="",
            raw=_html_img(_figure_alt(g), src, _img_size(g)),
            meta={"src": src, "local_src": src, "html_id": _html_id_of(g)}))

    if not real_ps and not graphics:
        return

    # 合并所有段落：原文按 "\n" 拼接（保持多段结构），富文本 raw 用 "> " 逐段包裹
    plain_parts: list[str] = []
    rich_parts: list[str] = []
    for p in real_ps:
        rich = _rich_text(p)
        plain = _plain_text_for_translation(p)
        if not rich.strip():
            continue
        plain_parts.append(plain)
        rich_parts.append(f"> {rich}")

    if rich_parts:
        # 主动给这个 text_box 容器打一个 data-zh-id，供后续 .zh.html 回填时定位。
        # 它内嵌在 SVG <foreignobject> 里，不会被子流程 _assign_html_ids 自动打标。
        # 用块序号生成稳定 id（soup 在 parse 阶段已经过 _assign_html_ids，
        # 这里追加的新 id 不会与已有冲突，因为已用的 id 是 zh-N 形式）。
        box_id = f"zh-textbox-{len(blocks)}"
        span["data-zh-id"] = box_id

        blocks.append(Block(
            kind="text_box",
            text="\n".join(plain_parts),
            raw="\n".join(rich_parts),
            meta={"html_id": box_id,
                  "text_box_md": "\n".join(rich_parts)},
        ))

        # 同一文本框内可能还包含 SVG <foreignobject> 包裹的 <span class="ltx_listing">——
        # 也就是"带框的代码块 / Prompt 模板正文"。例如 Furina 论文 Appendix A 的
        # "Minor / Moderate / High / Semantic Rewrite Prompt"：外层是图片化文本框
        # （ltx_inline-block + SVG），框内第一段是标题（已作为 text_box 第一段输出），
        # 第二段是真正的提示词代码块（带行号的 ltx_listing）。早期实现只在 ltx_paragraph
        # 直接子节点是 ltx_listing 时才调 _append_listing，嵌在 inline-block 内的
        # listing 被静默忽略，导致整段 prompt 文本丢失。补一次扫描：对该 span 内的
        # 每个 ltx_listing 复用行提取逻辑，以 fenced code block 形式输出
        # （不含行内数学，故无需 GFM 表格），标题已由 text_box 第一段承载，避免重复。
        _emit_inline_listings(span, blocks, box_id)

    # 内嵌插图（oxide 论文图的所在处）放在文本之后输出
    blocks.extend(graphics)


def _emit_inline_listings(span: Tag, blocks: list[Block], box_id: str) -> None:
    """对 ltx_inline-block 内的 <span class="ltx_listing"> 逐个生成 listing 块。

    与 _append_listing 的差异：本函数不重新解析 caption（标题由 text_box 承载），
    且不调用 decompose() 破坏 soup——本函数假定 listing 在文本框中以装饰性形式
    出现，外层仍需保留原 DOM 结构供后续 .zh.html 回填定位。

    这类 listing 通常是"提示词模板 / 伪代码"等纯文本代码块，**不含行内数学**
    （已验证 Furina 论文 5 个 Rewrite/Judge Prompt 均如此），因此直接用
    fenced code block 输出比 GFM 表格更自然、可读性更好，也不会把代码里的
    ``|`` 当成表格分隔符。行号以 ``N |`` 前缀形式保留，忠实反映原排版。
    """
    listings = span.find_all(class_="ltx_listing", recursive=True)
    # 若一个 ltx_inline-block 嵌套包含多个 listing（如罕见的多代码块框），按文档顺序逐个输出。
    for listing in listings:
        code_lines: list[str] = []
        for line_div in listing.find_all(class_="ltx_listingline", recursive=False):
            # 行号标签文本（ltex_listingline 含 <span class="ltx_tag_listingline">N</span>）
            tag = line_div.find(class_="ltx_tag_listingline")
            line_no = tag.get_text().strip() if tag else ""
            # 不 decompose：_listing_line_text 内部已对 ltx_tag_listingline 节点 return，
            # 不会把行号泄漏到 content。
            for br in line_div.find_all("br"):
                br.decompose()
            content = _listing_line_text(line_div)
            content = content.replace("\r", "").strip("\n")
            content = re.sub(r"[ \t]{2,}", " ", content).rstrip()
            if not content and not line_no:
                # 空行保留为空白行（不丢排版）
                code_lines.append("")
                continue
            if line_no:
                code_lines.append(f"{line_no} | {content}")
            else:
                code_lines.append(content)
        if not code_lines:
            continue
        # 剥掉结尾可能出现的连续空行
        while code_lines and code_lines[-1] == "":
            code_lines.pop()
        code_block = "```python\n" + "\n".join(code_lines) + "\n```"
        blocks.append(Block(
            kind="listing",
            text="",
            raw=code_block,
            meta={"html_id": _html_id_of(listing),
                  "listing_md": code_block,
                  "listing_raw": code_block,
                  "text_box_id": box_id},
        ))


def _emit_verbatim_pre(pre: Tag, blocks: list[Block]) -> None:
    """提取 <pre class="ltx_verbatim"> 代码块为 fenced code block。

    ar5iv 旧版把 verbatim 包在 ltx_listing / figure 里（已有对应分支）；
    LaTeXML oxide（arxiv 新版官方 HTML）则把 <pre class="ltx_verbatim"> 直接
    挂在 ltx_para 下（附录的 judge prompt / 攻击 wrapper 代码块）。两条路径
    都不覆盖后者，导致代码块整体丢失。
    """
    text = pre.get_text().strip("\n")
    if not text.strip():
        return
    fence = "```"
    while fence in text:
        fence += "`"
    code_block = f"{fence}\n{text}\n{fence}"
    blocks.append(Block(kind="listing", text="",
                        raw=code_block,
                        meta={"html_id": _html_id_of(pre),
                              "listing_md": code_block,
                              "listing_raw": code_block}))


def _walk_section(sec: Tag, blocks: list[Block], img_mapping: dict[str, str],
                  base_url: str = "", parent_level: int = 2) -> None:
    """按文档顺序遍历 section 的直接子内容节点。

    ``parent_level`` 是当前 section 自身标题的 markdown 级别；子标题一律取
    ``parent_level + 1``（最多 4），而不是按标签类型固定 H3/H4。

    LaTeXML 会把未命名的中间层折叠掉，出现 ``\\subsubsection`` 直接嵌在
    ``section`` 下的形态（如 ``<section id="S6.SS0.SSSx1" class="ltx_subsubsection">``，
    中间那层 subsection 无标题被丢弃）。此时若按标签硬编码 H4，大纲会出现
    H2 → H4 的跳级；按实际深度给 H3 才符合 markdown 语义。
    """
    for child in sec.children:
        if not isinstance(child, Tag):
            continue
        cls = child.get("class") or []

        if child.name in ("section", "subsection", "subsubsection") and any(
            c in " ".join(cls) for c in ("ltx_subsection", "ltx_subsubsection")
        ):
            title_tag = child.find(class_=re.compile(r"ltx_title_(subsection|subsubsection)"))
            level = min(parent_level + 1, 4)
            if title_tag:
                raw_title = _strip_tag_prefix(_plain_text(title_tag))
                blocks.append(Block(kind="heading", level=level, text=raw_title, raw=raw_title,
                                    meta={"html_id": _html_id_of(title_tag)}))
            _walk_section(child, blocks, img_mapping, base_url, parent_level=level)
            continue

        # LaTeXML oxide 可能把 verbatim 代码块直接挂在 section 下（罕见，防御）
        if child.name == "pre" and "ltx_verbatim" in cls:
            _emit_verbatim_pre(child, blocks)
            continue

        if "ltx_para" in cls:
            # ltx_para 内部通常交错着 <p class="ltx_p"> 段落和 <table class="ltx_equation...">
            # 公式块。早期实现是"先按段落、再按公式"两轮 append，会把整个段落容器
            # 内所有段落挤在前面、所有公式挤在后面，丢失原文的"段-公式-段-公式"交错
            # 顺序（例如 3.4 节：P1, Eq1, Eq2, P2, Eq3, P4, Eq4 会被展平成
            #       P1, P2, P4, Eq1, Eq2, Eq3, Eq4）。
            # 修复：按子节点文档顺序遍历，逐节点分发到 paragraph / equation append，
            #       保留原始位置关系。
            for sub in child.find_all(["p", "table", "ul", "ol", "span", "img", "object",
                                       "pre", "div"],
                                      recursive=False):
                sub_cls = sub.get("class") or []
                if sub.name == "pre" and "ltx_verbatim" in sub_cls:
                    # LaTeXML oxide 把 verbatim 代码块直接挂在 ltx_para 下
                    _emit_verbatim_pre(sub, blocks)
                    continue
                if sub.name in ("img", "object") and "ltx_graphics" in sub_cls:
                    # 损坏的 wrapfigure 等浮动环境会让 LaTeXML 把插图直接挂在
                    # ltx_para 下（不经 <figure> 包裹、常无图注）。提取为图片块，
                    # 避免整张图丢失。
                    src = _as_str(sub.get("src")) or _as_str(sub.get("data"))
                    if src:
                        render_src = src if src.startswith("http") else (
                            base_url.rstrip("/") + "/" + src.lstrip("/"))
                        blocks.append(Block(
                            kind="figure", text="",
                            raw=_html_img(_figure_alt(sub), render_src, _img_size(sub)),
                            meta={"src": src, "local_src": render_src,
                                  "html_id": _html_id_of(sub)}))
                    continue
                if "ltx_p" in sub_cls:
                    rich = _rich_text(sub)
                    if rich:
                        blocks.append(Block(
                            kind="paragraph",
                            text=_plain_text_for_translation(sub),
                            raw=rich,
                            meta={"html_id": _html_id_of(sub)},
                        ))
                elif "ltx_equation" in sub_cls or "ltx_equationgroup" in sub_cls:
                    _append_equation(sub, blocks, html_id=_html_id_of(sub))
                elif sub.name in ("ul", "ol"):
                    # ltx_para 内可能直接嵌套列表（这是 ar5iv 把整个小节包进
                    # 一个 ltx_para 时的常见结构，例如 4.2 Datasets 节：
                    # <div class="ltx_para"><ul class="ltx_itemize">...</ul></div>）。
                    # 早期实现漏掉了这种情况，导致列表项整体丢失。
                    _emit_list(sub, blocks)
                elif sub.name == "table":
                    # 裸 <table class="ltx_tabular"> 直接挂在 ltx_para 下（附录 E 的
                    # 示例内容就是这种形态）：只有 ltx_equation 分支、没有通用表格
                    # 分支时会被整块丢弃。公式表已被上面的 elif 拦下，这里处理其余。
                    _append_table(sub, blocks)
                elif "ltx_inline-block" in sub_cls:
                    # ar5iv 把"Prompt 示例"等带框内容渲染成 SVG 图片
                    # （<span class="ltx_inline-block"><svg class="ltx_picture">...
                    # <foreignobject><span class="ltx_p">真实文本</span></foreignobject>）。
                    # 实际文本可回收利用，必须在 ltx_para 分支里递归挖出来。
                    # LaTeXML oxide（arxiv 新版 HTML）的论文插图同样包在
                    # <div class="ltx_inline-block"> 里（img.ltx_graphics 深嵌
                    # transformed_inner > p > span），若不分发整个图会被丢弃。
                    _emit_text_box(sub, blocks)
            continue

        # ar5iv 实际生成的段落容器是 <section class="ltx_paragraph">，与上文
        # ltx_para（div 容器）不同；这里用子串匹配兼容 ltx_paragraph，
        # 并收集挂载在其内部的 figure/table/listing。
        if "ltx_paragraph" in " ".join(cls):
            # 段落小标题（如 <h4 class="ltx_title_paragraph">）—— 这些是结构性子节点，
            # 不参与下面的"按文档顺序混合 paragraph/equation"传递。
            # \paragraph 的 md 层级跟随实际嵌套深度，而不是固定 H4：它直接挂在
            # section 下时（如 Related Work 里的两个小标题）固定在 H4 会让大纲出现
            # H2 → H4 的跳级；挂在 subsection/subsubsection 下才保留 H4。
            para_level = min(parent_level + 1, 4)
            for h4 in child.find_all(class_="ltx_title_paragraph", recursive=False):
                raw_title = _strip_tag_prefix(_plain_text(h4))
                if raw_title:
                    blocks.append(Block(kind="heading", level=para_level,
                                        text=raw_title, raw=raw_title,
                                        meta={"html_id": _html_id_of(h4)}))

            # ltx_paragraph 内可能嵌套 <div class="ltx_para"> 而 <div> 内再嵌
            # <p class="ltx_p">；而公式块（<table class="ltx_equation...">）、
            # figure、table、listing 通常直接挂在 ltx_paragraph 下。
            # 行为约束：paragraph / equation 必须保持文档顺序；
            # figure / table / listing 是块级结构元素也参与顺序维护。
            tag_kinds = ("h4", "div", "p", "table", "figure", "pre")

            def _emit(el):
                el_cls = el.get("class") or []
                el_cls_set = set(el_cls)
                if el.name == "pre" and "ltx_verbatim" in el_cls_set:
                    _emit_verbatim_pre(el, blocks)
                    return
                if "ltx_p" in el_cls_set:
                    para_text = _rich_text(el)
                    if para_text:
                        blocks.append(Block(
                            kind="paragraph",
                            text=_plain_text_for_translation(el),
                            raw=para_text,
                            meta={"html_id": _html_id_of(el)},
                        ))
                    return
                if "ltx_title_paragraph" in el_cls_set:
                    # 已在上方统一处理；此处忽略，避免重复。
                    return
                if "ltx_equation" in el_cls_set or "ltx_equationgroup" in el_cls_set:
                    _append_equation(el, blocks, html_id=_html_id_of(el))
                    return
                if "ltx_figure" in el_cls_set:
                    _append_figure(el, blocks, img_mapping, base_url)
                    return
                if "ltx_table" in el_cls_set:
                    _append_table(el, blocks)
                    return
                if el.name == "table":
                    # 裸表格（class 只有 ltx_tabular，无 ltx_table 包裹）同样要提取
                    _append_table(el, blocks)
                    return
                if el.name in ("ul", "ol"):
                    _emit_list(el, blocks)
                    return
                if any(c in el_cls_set for c in ("ltx_algorithm", "ltx_listing", "ltx_float_algorithm")):
                    _append_listing(el, blocks)
                    return
                if el.name == "div" and ("ltx_logical-block" in el_cls_set
                                           or "ltx_para" in el_cls_set):
                    # 嵌套段落容器：把它的 paragraph / equation / figure / table
                    # 子元素按文档顺序追加到外层 block 列表（递归传递 transparent
                    # 包装容器 ltx_logical_block 与 ltx_para，使整张示意图保留）。
                    #
                    # 兼容两种包装：
                    #   * <div class="ltx_para">         —— 段落容器，承载单/多个
                    #     <p class="ltx_p"> 段落和 <table class="ltx_equation...">
                    #     公式块。
                    #   * <div class="ltx_logical-block"> —— ar5iv 经常用它把一组居中排版的
                    #     <span class="ltx_p ltx_minipage ..."> 包起来模拟两/三列并排示意
                    #     （典型如 prompt 模板的 Original → Transformed 对照表）。
                    #     它内部还会再嵌套 <div class="ltx_para">，因此这里用
                    #     recursive=True 才能跨越中间包装层把最里层的 ltx_p
                    #     /figure/table/equation 都正确挖出来。
                    #
                    # 忽略两者会令整张示意图被静默丢弃（参见 issue：Datasets 节里
                    # Original → Transformed 翻译后消失）。
                    def _walk_transparent(node: Tag, depth: int) -> None:
                        if depth > 8:
                            return
                        node_cls = node.get("class") or []
                        is_transparent = (
                            "ltx_logical-block" in node_cls
                            or "ltx_para" in node_cls
                        )
                        if is_transparent:
                            for c in node.children:
                                if isinstance(c, Tag):
                                    _walk_transparent(c, depth + 1)
                            return
                        if node.name == "p" and "ltx_p" in node_cls:
                            _emit(node)
                            return
                        if node.name == "table" and (
                            "ltx_equation" in node_cls
                            or "ltx_equationgroup" in node_cls
                        ):
                            _emit(node)
                            return
                        if node.name in ("figure", "table"):
                            _emit(node)
                            return
                        if node.name in ("ul", "ol"):
                            # 列表嵌在透明容器里（如 section.ltx_paragraph >
                            # div.ltx_para > ul.ltx_itemize：18 语言 tier 清单）
                            _emit_list(node, blocks)
                            return
                        # 其他容器（比如更深层 div）继续透传
                        if node.name in ("div", "section"):
                            for c in node.children:
                                if isinstance(c, Tag):
                                    _walk_transparent(c, depth + 1)

                    _walk_transparent(el, 0)
                    return
                # 其他标签（maketitle 残余等）：不展开，避免污染。

            for sub in child.find_all(tag_kinds, recursive=False):
                _emit(sub)
            continue

        if child.name in ("ul", "ol") and any(
            c in " ".join(cls) for c in ("ltx_itemize", "ltx_enumerate")
        ):
            _emit_list(child, blocks)
            continue

        if "ltx_equation" in cls:
            _append_equation(child, blocks, html_id=_html_id_of(child))
            continue

        if "ltx_figure" in cls:
            _append_figure(child, blocks, img_mapping, base_url)
            continue

        if "ltx_table" in cls:
            _append_table(child, blocks)
            continue

        # 伪代码 / 算法块（ltx_algorithm + ltx_listing + ltx_float_algorithm）
        if "ltx_algorithm" in cls or "ltx_listing" in cls or "ltx_float_algorithm" in cls:
            _append_listing(child, blocks)
            continue

        # LaTeXML 把自定义浮动环境（如 \begin{myfloat}）渲染成
        # <figure class="ltx_float ltx_float_xxx">，真正的 ltx_figure / ltx_table
        # 嵌在它的 flex 容器里（2404.01318 的 Table 2/3）。不认识这个容器会让
        # 整张表被静默丢弃，这里递归分发其内部的图表节点（只看最外层，
        # 内层由对应分支自行处理）。算法块同样带 ltx_float_algorithm，
        # 已在上面的分支拦下，不会走到这里。
        if "ltx_float" in cls:
            for sub in child.find_all(["figure", "table"], recursive=True):
                parent_fig = sub.find_parent("figure")
                if parent_fig is not None and parent_fig is not child:
                    continue
                sub_cls = sub.get("class") or []
                if sub.name == "table":
                    if "ltx_equation" not in sub_cls:
                        _append_table(sub, blocks)
                elif "ltx_table" in sub_cls:
                    _append_table(sub, blocks)
                elif "ltx_figure" in sub_cls:
                    _append_figure(sub, blocks, img_mapping, base_url)
            continue


def _append_equation(eq: Tag, blocks: list[Block], html_id: str | None = None) -> None:
    is_group = "ltx_equationgroup" in (eq.get("class") or [])
    tex = _collect_equationgroup_tex(eq) if is_group else _collect_equation_tex(eq)
    if not tex:
        return
    label = eq.find(class_=re.compile(r"ltx_tag_equation"))
    lbl = _plain_text(label).strip() if label else ""
    # 公式编号用 KaTeX 的 \tag 放进公式内：渲染时编号出现在公式同一行右侧
    # （LaTeX 排版习惯）。若把 (1) 作为 $$ 块外的普通文本，Markdown 会把它
    # 排到公式下一行，编号与公式分离。
    # aligned 等多行环境的 \tag 会落在最后一行右侧，与 LaTeX 的整组编号一致。
    # 结尾不带换行：_block_to_md 会补一个，若这里再带一个会在公式后留下连续
    # 两个空行（Markdown 渲染成额外空白）。
    md = f"$$\n{tex}\n$$"
    if lbl:
        m = re.fullmatch(r"\((.+)\)", lbl)
        tag = m.group(1) if m else lbl
        md = f"$$\n{tex}\n\\tag{{{tag}}}\n$$"
    meta: dict = {"label": lbl}
    if html_id:
        meta["html_id"] = html_id
    # 公式元素本身可能没有 data-zh-id（挂在已有 id 的容器下），故这里直接用元素
    # 自身解析锚点，保证 [eq](#S3.E1) 这类引用能跳转。
    anchor = _find_referenced_anchor(eq) or _find_referenced_anchor_in_subtree(eq)
    if anchor:
        meta["anchor"] = anchor
    blocks.append(Block(kind="equation", text="", raw=md, meta=meta))


def _unescape_verbatim(text: str) -> str:
    """还原 ar5iv <pre class="ltx_verbatim"> 中的反斜杠转义。

    LaTeXML 会把 verbatim 中的换行/引号/反斜杠输出为 \\n、\\"、\\\\ 等。
    这里只处理常见安全转义，避免误伤原始反斜杠或触发 codecs 的二次编码问题。
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == '"':
                out.append('"')
                i += 2
                continue
            if nxt == "'":
                out.append("'")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _figure_body_to_markdown(fig: Tag) -> str:
    """把不含 img/object 的纯文本 figure 主体（不含 figcaption）转成 markdown。

    ar5iv 中常见「文本框」figure，例如 JSP prompt（Figure 2）：整个图是一个带边框的
    段落 + 枚举列表，没有图片资源。如果按普通 figure 处理，只会留下 caption，导致
    主体内容完全丢失。该函数把内部 ltx_p/ltx_enumerate 转成 markdown 段落/列表，
    保留其可读文本。
    """
    parts: list[str] = []

    def _is_block(tag: Tag) -> bool:
        cls = tag.get("class") or []
        return ("ltx_p" in cls or tag.name == "p" or "ltx_enumerate" in cls
                or "ltx_verbatim" in cls or tag.name == "pre")

    def _emit_paragraph(tag: Tag) -> None:
        text = _rich_text(tag).strip()
        if text:
            parts.append(text)

    def _emit_enumerate(enum: Tag) -> None:
        for sub in enum.children:
            if not isinstance(sub, Tag) or "ltx_item" not in (sub.get("class") or []):
                continue
            tag_el = sub.find(class_="ltx_tag_item", recursive=False)
            marker = _rich_text(tag_el).strip() if tag_el else "-"
            para = sub.find(class_="ltx_p", recursive=True)
            content = _rich_text(para).strip() if para else _rich_text(sub).strip()
            if content.startswith(marker):
                content = content[len(marker):].strip()
            parts.append(f"{marker} {content}")

    def _emit_verbatim(tag: Tag) -> None:
        # ar5iv 会把 tcolorbox/verbatim 环境渲染成 <pre class="ltx_verbatim">，
        # 其中保留了原始文本（含 LaTeXML 转义的 \" \\n 等）。提取并做最小化
        # 反斜杠转义还原，使 Prompt/Response 示例可读。
        # 注意：不能直接用 codecs.decode(..., "unicode_escape")，Python 会先把 str
        # 编码成 UTF-8 bytes 再解码，导致非 ASCII 字符（如 ’）出现二次 mojibake。
        text = tag.get_text()
        text = _unescape_verbatim(text)
        text = text.strip("\n")
        if not text:
            return
        # 避免文本内部出现与围栏相同的反引号序列
        fence = "```"
        while fence in text:
            fence += "`"
        parts.append(f"{fence}\n{text}\n{fence}")

    def walk(node: Tag) -> None:
        cls = node.get("class") or []
        if "ltx_caption" in cls:
            return
        if "ltx_enumerate" in cls:
            _emit_enumerate(node)
            return
        if "ltx_verbatim" in cls or node.name == "pre":
            _emit_verbatim(node)
            return
        if "ltx_p" in cls or node.name == "p":
            # 段落节点若内部还嵌套段落/列表/代码块，则继续递归到最内层块，避免把整段
            # 文字和列表拼成一锅粥。
            for desc in node.descendants:
                if isinstance(desc, Tag) and _is_block(desc) and desc is not node:
                    for child in node.children:
                        if isinstance(child, Tag):
                            walk(child)
                    return
            _emit_paragraph(node)
            return
        # 其它容器继续递归
        for child in node.children:
            if isinstance(child, Tag):
                walk(child)

    for child in fig.children:
        if isinstance(child, Tag):
            walk(child)

    return "\n\n".join(parts).strip()


def _append_caption_block(figure: Tag, blocks: list[Block]) -> bool:
    """把「并列子图/子表」外层容器自己的总 caption 追加为一个独立块。

    用于 ltx_flex_figure / ltx_flex_table 这类"多个 panel + 一个总标题"的结构：
    panel 各自有 caption（"(a) …"），外层的 "Figure N: …" / "Table N: …" 是
    直接子节点，必须单独输出，否则总标题整条丢失（2026-10 审计：Table 9 只剩
    (a)(b)(c) 三个子标题）。
    """
    # 注意：不能用 find(recursive=True) —— 那会匹配到子 panel 的 caption。
    outer_caption = figure.find("figcaption", class_="ltx_caption", recursive=False)
    if outer_caption is None:
        all_caps = figure.find_all(class_="ltx_caption", recursive=False)
        outer_caption = all_caps[-1] if all_caps else None
    if outer_caption is None:
        return False
    outer_text = _rich_text(outer_caption).strip()
    if not outer_text:
        return False
    # 引用块语法 `> ...`，多行也用 `> ` 前缀
    raw_cap = "\n".join(f"> {ln}" for ln in outer_text.split("\n") if ln.strip())
    if not raw_cap:
        return False
    # 使用 kind="figure" 而不是 heading/text：
    # 1) heading 会让 caption 进入 markdown 大纲被渲染为大标题，破坏文章结构；
    # 2) text 会让 LLM 把图注当正文翻译；
    # figure 类与子 panel caption 同流，直接走 raw 输出，不进大纲。
    blocks.append(Block(kind="figure", text=outer_text, raw=raw_cap,
                        meta={"caption": outer_text,
                              "anchor": _find_referenced_anchor(figure)}))
    return True


def _append_figure(fig: Tag, blocks: list[Block], img_mapping: dict[str, str],
                   base_url: str = "") -> None:
    # LaTeXML 偶尔把纯表格渲染成 <figure class="ltx_figure ltx_figure_panel">，
    # 内部只有 <table class="ltx_tabular">、没有任何 <img>，题注仍写成
    # "Table 2:"（2404.01318 的自定义 float）。按图片处理会整表丢失，这里转交
    # 表格分支。条件必须限定题注为 "Table N"：算法块、Example 输出框内部同样
    # 有排版用的 ltx_tabular，误判会把伪代码/示例整块吃掉。
    if fig.find(["img", "object"]) is None and fig.find("table") is not None:
        _cap = fig.find(class_="ltx_caption")
        if _cap is not None and re.match(r"Table\s+\d", _plain_text(_cap).strip()):
            _append_table(fig, blocks)
            return

    # ar5iv 中"并列多图"结构：一个外层 <figure class="ltx_figure"> 包了一个
    # ltx_flex_figure 容器，内部并排放了多个 <figure class="ltx_figure_panel">，
    # 每个 panel 是独立的子图（含自己的 <img> + figcaption）。若直接对外层
    # figure 解析，find("img") 只会在 panel 内查找而这里查不到，整张组合图
    # 会被吞掉。遇到这种结构时分别处理每个 panel。
    panels = fig.find_all("figure", class_="ltx_figure_panel", recursive=True)
    if len(panels) > 1:
        # 外层若有总 caption（"Figure 2: …"），以引用块 `> ...` 形式输出，
        # 作为后续 panel 集合的总体说明，避免子 panel 全部丢失。
        # 不使用 heading 类型，否则图注会进入 markdown 大纲、被渲染为大标题，
        # 破坏文章结构（类似 matplotlib 的 figure caption，应保持为说明性段落）。
        # 注意顺序：论文中图注通常在所有子图之后，因此先递归输出各 panel，
        # 最后再追加外层总 caption（否则会出现"图注在图片之前"的错位）。
        for panel in panels:
            _append_figure(panel, blocks, img_mapping, base_url)
        _append_caption_block(fig, blocks)
        return

    # ar5iv 中"图网格"结构：<figure class="ltx_figure"> 直接包了一个 <table class="ltx_tabular">，
    # 表格内每行多列图片（如 Figure 6 的 5×4 深度估计演示图网格）。若直接 fig.find("img")
    # 只能取到第一张图，其余 19 张全部丢失。遇到这种结构时把整个表格按 markdown/HTML 输出，
    # 保留所有图片及其相对布局，并在 caption 行加 ltx_text 文本作为列说明。
    inner_tabular = fig.find("table", class_="ltx_tabular")
    if inner_tabular is not None and fig.find("img") is not None:
                # 仅在 fig 内部存在 ≥2 张图片时才走"图网格"路径，避免与单图 figure 混淆
                img_count = len(fig.find_all("img"))
                if img_count >= 2:
                    table_html = _collect_table_text(inner_tabular)
                    # 注意：parse_arxiv_html 内的 _norm_src 已经把所有 <img src>/<object data>
                    # 归一化为本地/网络完整 URL，因此这里直接 str() 输出即可。
                    caption = fig.find(class_="ltx_caption")
                    cap_text = _rich_text(caption) if caption else ""
                    cap_text = cap_text.replace("\n", " ").strip()
                    blocks.append(Block(kind="figure",
                                        text=_plain_text(caption) if caption else "",
                                        raw=(table_html + "\n\n" if table_html else "")
                                             + (f"> {cap_text}" if cap_text else ""),
                                        meta={"caption": cap_text, "html_id": _html_id_of(fig),
                                              "anchor": _find_referenced_anchor(fig)}))
                    return

    # ar5iv 中另一种"并列多图"结构：外层 <figure> 内是 <div class="ltx_flex_figure">，
    # 内含多个 <div class="ltx_flex_cell">，每个 cell 直接含一张 <img>（无 ltx_figure_panel
    # 子 figure 包裹，区别于上面的 panels 分支）。例如 Figure 10 的 42 张失败案例图网格。
    # 若走主流程 fig.find("img") 只会取到 caption 内联的小图标 vb4.png，
    # 真正的并列图全部丢失。遍历每个 flex_cell 输出其 img，最后追加外层总 caption。
    flex_fig = fig.find("div", class_="ltx_flex_figure")
    if flex_fig is not None:
        cells = flex_fig.find_all("div", class_="ltx_flex_cell")
        # 仅在这些 cell 内存在 ≥2 张图时才走此分支（避免与单图 figure 混淆）。
        # 注意：ltx_flex_cell 可能包含"纯文字标签"cell（如 Figure 10 第一列是
        # "Original Image / GT a / GT b …" 列标题，其内部 <span class="ltx_tabular">
        # 内嵌了 vb4.png 这类行内小图标），这类内联图标不能当作独立图片输出。
        # 因此只收集不在 ltx_tabular 祖先内的 <img>（即真正的独立图）。
        flex_imgs: list[Tag] = []
        for c in cells:
            img = c.find("img")
            if img is None:
                continue
            # 跳过内联在表格标签列（ltx_tabular）中的小图标
            if img.find_parent(class_="ltx_tabular") is not None:
                continue
            flex_imgs.append(img)
        if len(flex_imgs) >= 2:
            for img in flex_imgs:
                size = _img_size(img)
                src = _as_str(img.get("src"))
                if not src:
                    continue
                if img_mapping:
                    render_src = img_mapping.get(src, src)
                else:
                    render_src = src if src.startswith("http") else (base_url.rstrip("/") + "/" + src.lstrip("/"))
                blocks.append(Block(kind="figure", text="",
                                    raw=_html_img(_figure_label(fig) or "figure", render_src, size),
                                    meta={"src": src, "local_src": render_src,
                                          "html_id": _html_id_of(fig),
                                          "anchor": _find_referenced_anchor(fig)}))
            # 外层总 caption（"Figure 10: …"）以引用块形式追加，顺序在所有子图之后
            _append_caption_block(fig, blocks)
            return

    # ar5iv 对较大/矢量图（如阈值敏感性分析的 SVG）使用 <object data="*.svg"> 嵌入，
    # 而不是 <img src="*.png">。<object> 在浏览器中渲染正常但不在 fig.find("img") 范围内，
    # 必须同时兼容这两种资源嵌入方式，否则会产生"caption 在但图缺失"的现象。
    src: str | None = None
    media: Optional[Tag] = None   # 实际承载图片的元素（img 或 object），用于取尺寸
    img = fig.find("img")
    if img is not None:
        s = _as_str(img.get("src"))
        if s:
            src, media = s, img
    if not src:
        obj = fig.find("object")
        if obj is not None:
            s = _as_str(obj.get("data"))
            if s:
                src, media = s, obj
    if not src:
        # 不是图片/OBJECT 资源，可能是「纯文本 figure」（如带边框的提示词模板、
        # 算法伪代码文字框）。此时把主体文本转成 markdown，避免只剩 caption。
        body_md = _figure_body_to_markdown(fig)
        if body_md.strip():
            raw = body_md
            if cap_text := fig.find(class_="ltx_caption"):
                cap_text = _rich_text(cap_text).replace("\n", " ").strip()
            else:
                cap_text = ""
            if cap_text:
                raw += f"\n\n> {cap_text}"
            # text 字段包含 body + caption，便于若该 figure 参与翻译时也能被处理
            text = _plain_text(fig)
            blocks.append(Block(kind="figure", text=text,
                                raw=raw,
                                meta={"src": None, "local_src": None, "caption": cap_text,
                                      "html_id": _html_id_of(fig),
                                      "anchor": _find_referenced_anchor(fig)}))
            return
        render_src = None
    elif img_mapping:
        # 本地模式：优先用已下载的本地相对路径
        render_src = img_mapping.get(src, src)
    else:
        # 非本地模式：必须补全为完整网络 URL，否则 Markdown 里的相对路径无法加载
        render_src = src if src.startswith("http") else (base_url.rstrip("/") + "/" + src.lstrip("/"))
    caption = fig.find(class_="ltx_caption")
    cap_text = _rich_text(caption) if caption else ""
    # caption 可能是多行（标签 + 描述），合并成单行引用避免 markdown 引用断裂
    cap_text = cap_text.replace("\n", " ").strip()
    blocks.append(Block(kind="figure", text=_plain_text(caption) if caption else "",
                        raw=((_html_img(_figure_label(fig) or "figure", render_src,
                                        _img_size(media) if media is not None else None) + "\n\n")
                             if render_src else "")
                             + (f"> {cap_text}" if cap_text else ""),
                        meta={"src": src, "local_src": render_src, "caption": cap_text,
                              "html_id": _html_id_of(fig),
                              "anchor": _find_referenced_anchor(fig)}))


def _escape_bare_asterisks(text: str) -> str:
    """转义不在 $...$ 公式内的 '*'。

    算法伪代码里的 C 风格注释 ``/* ... */`` 会被 markdown 当作强调（斜体），
    导致 cell 内容错乱。这里只转义公式外的 '*'（公式内的 '*' 可能是有意义
    的数学符号，保持原样）。
    """
    if "*" not in text:
        return text
    out: list[str] = []
    in_math = False
    for ch in text:
        if ch == "$":
            in_math = not in_math
            out.append(ch)
        elif ch == "*" and not in_math:
            out.append("\\*")
        else:
            out.append(ch)
    return "".join(out)


def _append_listing(fig: Tag, blocks: list[Block]) -> None:
    """解析 ar5iv 伪代码/算法块（ltx_algorithm / ltx_listing）。

    ltx_listing 中每行是一个 ltx_listingline，含行号标签、正文（含 inline math）
    ／关键字加粗等。caption 走 LLM 翻译，代码内容本身保留英文不翻译（因其由
    公式/变量名/伪代码关键字组成，翻译毫无意义且会破坏语义）。

    输出为 **两列 GFM 表格**（列1 = 行号标签，列2 = 代码内容），而非 fenced code
    block —— 这样 Typora 等渲染器能在代码内容中正常解析 inline math（$…$），
    同时行号与代码左右对齐、可读性好。代码内容中的 `|` 会转义避免破坏表格结构。
    caption 置于表格**上方**：算法题注在源 HTML 中本就位于块顶（ltx_framed_top），
    此前被搬到块后，与原文顺序相反（2026-10 审计）。

    嵌套层级用 `&nbsp;` 前缀表达（见 :func:`_split_listing_indent`）：GFM 表格会
    trim 普通的前导空格，只有 NBSP 能在 Markdown / Typora / docx 中存活下来。
    """
    # --- caption ---
    caption = fig.find("figcaption") or fig.find(class_="ltx_caption")
    cap_text = _rich_text(caption) if caption else ""
    # 提取纯文本供翻译（类似 _append_table 只传 caption 给 translator）
    cap_plain = _plain_text(caption).strip() if caption else ""

    # --- listing content ---
    listing = fig.find(class_="ltx_listing")
    if listing is None:
        listing = fig  # 可能是裸 ltx_listing div（非 figure 包裹）

    rows: list[tuple[str, str]] = []  # (label, content)
    # LaTeXML 有时给算法块套两层 ltx_listing：外层只有一个 wrapper listingline，
    # 真正的代码行在内层（2410.10700 的 Algorithm 1）。只取直接子行会把整段
    # 伪代码吞成一行、全挤进表格的一个单元格，因此递归取所有"叶子"行，
    # 同时跳过含嵌套行的 wrapper，避免重复输出。
    for line_div in [ln for ln in listing.find_all(class_="ltx_listingline")
                     if ln.find(class_="ltx_listingline") is None]:
        # 行号标签
        tag = line_div.find(class_="ltx_tag_listingline")
        line_no = ""
        if tag:
            line_no = tag.get_text().strip()
            tag.decompose()
        for br in line_div.find_all("br"):
            br.decompose()
        content = _listing_line_text(line_div)
        # 单元格内不允许换行：多个 listingline 内嵌的 <br>/多行 math（如 cases）
        # 会以 \n 出现，统一替换为空格（LaTeX cases 内的 \\ 换行已在前置处理为
        # 字面 \\，保留语义）。同时压缩多余空白。
        content = content.replace("\n", " ").strip()
        content = re.sub(r"[ \t]{2,}", " ", content)
        if not content and not line_no:
            continue
        if line_no:
            rows.append((line_no, content))
        else:
            # 无行号行：Data: / Result: 等声明行，用自身前缀作标签
            # 尝试识别 "Word:" 形式
            m = re.match(r"^([A-Za-z][A-Za-z ]*?):\s*(.*)$", content)
            if m and len(m.group(1)) <= 12:
                # 保留冒号，忠实反映原文的 "Input: …" / "Output: …" 写法
                rows.append((m.group(1) + ":", m.group(2)))
            else:
                rows.append(("", content))

    # 组装两列表格。GFM 表格强制要求 header row 且单元格非空，否则不识别为表格。
    # 用可见的 &nbsp; 作空白占位（不再使用零宽空格 U+200B，避免输出里残留不可见
    # 字符）；分隔行用规范的三横线写法。
    table_lines: list[str] = ["| &nbsp; | &nbsp; |", "| :--- | :--- |"]
    for label, content in rows:
        # 单元格内 | 转义，避免破坏表格
        cell_content = _escape_bare_asterisks(content.replace("|", "\\|").strip())
        label_cell = _escape_bare_asterisks(label.replace("|", "\\|").strip())
        if cell_content == "":
            table_lines.append(f"| {label_cell} | |")
        else:
            table_lines.append(f"| {label_cell} | {cell_content} |")
    code_block = "\n".join(table_lines)

    # --- caption 翻译交给 translator，代码块原样保留 ---
    # 题注在源 HTML 中位于算法块顶部，这里保持同样的顺序（题注 + 代码表格）。
    raw_parts: list[str] = []
    if cap_text:
        raw_parts.append(f"> {cap_text.replace(chr(10), ' ').strip()}")
    raw_parts.append(code_block)
    raw = "\n\n".join(p for p in raw_parts if p) or "(伪代码)"

    blocks.append(Block(
        kind="listing",  # 独立类型，与 figure/table 区分
        text=cap_plain,
        raw=raw,
        meta={"caption": cap_text, "listing_md": code_block, "listing_raw": raw,
              "html_id": _html_id_of(fig)},
    ))


# LaTeXML 的 algpseudocode 用「EN SPACE + NBSP + EM SPACE」表示**一层**缩进，
# 视觉宽度约 3 个空格。str.strip() 会把这类 Unicode 空白整段吃掉，导致伪代码
# 失去嵌套层级；GFM 表格又会 trim 普通前导空格，所以这里换算成 &nbsp; 前缀
# （Markdown-it / Typora / docx 都会把它还原成一个不断行的空格）。
_LISTING_INDENT_PROBE = "\u2002\xa0\u2003 \t"
_LISTING_NBSP_PER_DEPTH = 4


def _split_listing_indent(text: str) -> tuple[int, str]:
    """把行首缩进量化为层数，返回 (层数, 去掉缩进后的文本)。"""
    i = 0
    while i < len(text) and text[i] in _LISTING_INDENT_PROBE:
        i += 1
    head = text[:i]
    # 只认 LaTeXML 的宽空白（EN / EM SPACE）：纯 ASCII 空格沿用原来的压缩行为，
    # 避免把普通代码行里零星的 1–2 个空格放大成一整层缩进
    if not head or not any(c in "\u2002\u2003" for c in head):
        return 0, text
    # 一个缩进单元是 3 个字符，取整后至少一层
    return max(1, round(len(head) / 3)), text[i:]


def _listing_line_text(tag: Tag) -> str:
    """将 listing 行内容转为保留 inline 数学公式的纯文本（不用 _rich_text 以避免 ** 等标记）。"""
    parts: list[str] = []

    def walk(node: Tag | NavigableString) -> None:
        if isinstance(node, NavigableString):
            parts.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        cls = node.get("class") or []
        # 匹配 ltx_Math、ltx_math_unparsed 以及裸 <math> 标签
        if node.name == "math" or "ltx_Math" in cls or "ltx_math" in cls:
            tex = _tex_of(node)
            if tex:
                parts.append(f"${tex}$")
            return
        if node.name in ("sub", "sup"):
            inner = node.get_text().strip()
            if inner:
                sym = "_" if node.name == "sub" else "^"
                parts.append(f"${sym}{{{inner}}}$")
            return
        # 忽略行号标签和 <br>
        if "ltx_tag_listingline" in cls or node.name == "br":
            return
        for c in node.children:
            if isinstance(c, (Tag, NavigableString)):
                walk(c)

    walk(tag)
    text = "".join(parts)
    depth, text = _split_listing_indent(text)
    # 压缩多余空白（代码块中不需要中英文间距调整）
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return ""
    return "&nbsp;" * (_LISTING_NBSP_PER_DEPTH * depth) + text


def _own_table_of(node: Tag) -> Optional[Tag]:
    """返回 node 所属的最近祖先 <table>；node 本身是 table 时返回其父级表格。"""
    parent = node.parent if isinstance(node, Tag) else None
    while isinstance(parent, Tag):
        if parent.name == "table":
            return parent
        parent = parent.parent
    return None


def _table_rows(table: Tag) -> list[Tag]:
    """table **自身**的行，排除单元格内嵌套表格的行。

    LaTeXML 会把"单元格内换行"的表头渲染成嵌套表格：
    ``<td><table class="ltx_tabular"><tr><td>Open-source</td></tr>
    <tr><td>Attacker LLM</td></tr></table></td>``。
    若用 ``find_all("tr")`` 递归收集，这些嵌套行会被当成外层表格的数据行，
    导致 7 列的表被撑成 19 列、``<br>`` 变成列分隔符（2026-10 审计 T1/T10）。
    """
    return [tr for tr in table.find_all("tr") if _own_table_of(tr) is table]


def _row_cells(tr: Tag) -> list[Tag]:
    """tr 的直接单元格，排除单元格内嵌套表格的单元格。"""
    return [c for c in tr.find_all(["td", "th"], recursive=False)]


def _is_rule_row(tr: Tag) -> bool:
    """识别 LaTeX 表格的横线装饰行（\\toprule / \\midrule / \\bottomrule）。

    ar5iv 会把这些横线渲染成仅含 <span class="ltx_rule"> 的全宽 cell 行，
    文本为空或只有不间断空格。若保留，markdown/HTML 表格都会多出一行。
    """
    cells = _row_cells(tr)
    if not cells:
        return False
    for cell in cells:
        text = cell.get_text(" ", strip=True).replace("\u00a0", "").strip()
        if text:
            return False
    for cell in cells:
        if cell.find(class_="ltx_rule"):
            return True
        try:
            cs = int(_as_str(cell.get("colspan")) or 1)
        except (ValueError, TypeError):
            cs = 1
        if cs > 1:
            return True
    return False


def _is_likely_data_cell(text: str) -> bool:
    """判断表格 cell 是否更像「数据」而非表头标签。

    用于阻止"双层表头"启发式把数据行误判为第二层表头：一旦误判，这些行会被
    `<br>` 合并进唯一的表头行，整张表塌成一行（2026-10 审计：T9/T10 行塌缩）。
    """
    s = text.strip()
    if not s:
        return False
    # 引文（"Li et al. (2020)"）或括号年份
    if re.search(r"\bet\s+al\.?", s, re.IGNORECASE):
        return True
    if re.search(r"\(\s*(?:19|20)\d{2}[a-z]?\s*\)", s):
        return True
    # 剥离前导标签 / 公式 / 命令后，以数字或正负号打头的数值（"510.7M"、"$>$ 355M"）
    core = re.sub(r"^(?:\s|<[^>]+>|\$[^$]*\$|\\[a-zA-Z]+)+", "", s)
    if re.match(r"^[-–—]?\s*\d", core):
        return True
    # 百分比
    if re.search(r"\d+(?:\.\d+)?\s*%", s):
        return True
    return False


def _span_tabular_to_markdown(tab: Tag) -> str:
    """把 span 版表格（<span class="ltx_tabular"> + ltx_tr / ltx_td）转为 GFM markdown。

    LaTeXML 新版本偶尔不生成真 <table>，而是用 <span> + class 复刻表格结构
    （ltx_thead / ltx_tbody 包 ltx_tr，行内是 ltx_td 单元格）。GFM 不支持
    colspan/rowspan，这里把 rowspan（ltx_rowspan_N class）在后续行补占位单元格，
    保证各行列数对齐；colspan 直接原样保留第一个单元格、其余列留空。
    """
    rows = tab.find_all(class_="ltx_tr", recursive=True)
    if not rows:
        return ""
    grid: list[dict[int, str]] = []
    pending: dict[int, list] = {}  # col -> [剩余行数, 占位文本]
    for tr in rows:
        row: dict[int, str] = {}
        col = 0
        empty = True
        created_now: set[int] = set()  # 本行新建的 rowspan 占位（不当行递减）
        for cell in tr.find_all(class_="ltx_td", recursive=False):
            # 先补上被上方 rowspan 占据的列
            while col in pending:
                row[col] = pending[col][1]
                col += 1
            text = _rich_text(cell, keep_color=True).replace("\n", " ").strip()
            if text:
                empty = False
            try:
                colspan = int(_as_str(cell.get("colspan")) or 1)
            except (ValueError, TypeError):
                colspan = 1
            rowspan = 0
            for c in cell.get("class") or []:
                m = re.match(r"ltx_rowspan_(\d+)$", c)
                if m:
                    rowspan = int(m.group(1))
                    break
            if not rowspan:
                try:
                    rowspan = int(_as_str(cell.get("rowspan")) or 1)
                except (ValueError, TypeError):
                    rowspan = 1
            row[col] = text
            if rowspan > 1:
                pending[col] = [rowspan - 1, text]
                created_now.add(col)
            col += colspan
        while col in pending:
            row[col] = pending[col][1]
            col += 1
        # 该行结束后递减 pending 计数（跳过本行新建的项：它们的行数从下一行起算）
        for c in list(pending):
            if c in created_now:
                continue
            pending[c][0] -= 1
            if pending[c][0] <= 0:
                del pending[c]
        if not empty:
            grid.append(row)
    if not grid:
        return ""
    max_cols = max(max(r) + 1 for r in grid if r)

    def fmt(r: dict[int, str]) -> str:
        cells_out = []
        for i in range(max_cols):
            t = r.get(i, "").replace("|", "\\|")
            cells_out.append(t)
        return "| " + " | ".join(cells_out) + " |"

    lines = [fmt(grid[0]), "| " + " | ".join(["---"] * max_cols) + " |"]
    for r in grid[1:]:
        lines.append(fmt(r))
    return "\n".join(lines)


def _simplify_table_math(table: Tag) -> None:
    """精简 HTML 直出表格内的 <math>：去掉语义包装，保留可渲染的 MathML 呈现。

    为什么这里**不能**像正文那样换成 ``$...$``：表格走"HTML 直出"路径，整段以
    raw HTML 写进 markdown，而 CommonMark 规定 raw HTML 块内部不再解析 markdown
    —— ``$\\rightarrow$`` 不会被任何渲染器（Typora / Obsidian / GitHub）当公式
    处理，只会字面显示成 "$\\rightarrow$"（2026-10 实测）。MathML 是浏览器原生
    呈现格式，因此保留 <math> 的呈现子节点，只删掉两部分纯冗余：
      * <semantics> 包装层（无呈现作用）；
      * <annotation> / <annotation-xml>：同一公式的 TeX / 其它编码副本，
        内容与呈现节点重复，占 MathML 体积一半以上。
    ``alttext`` 属性里保留了原 LaTeX，供复制与检索使用。
    """
    for math_tag in table.find_all("math"):
        # LaTeXML 私有的 intent 属性对渲染无作用，只会污染源文件
        math_tag.attrs.pop("intent", None)
        for ann in math_tag.find_all(["annotation", "annotation-xml"]):
            ann.decompose()
        for sem in math_tag.find_all("semantics"):
            sem.unwrap()
        # 呈现节点被清空（原公式只有 annotation、没有呈现内容）时，退化为空标签
        if not math_tag.get_text(strip=True) and not math_tag.find(["img", "mspace", "mphantom"]):
            math_tag.decompose()


def _sanitize_table_links(table: Tag) -> None:
    """净化表格里的引用/锚点标签：<cite> 展开、内部引用改外链、去掉死锚点。

    ar5iv 表格单元格里的文献引用是
    ``<cite>(<a href="#bib.bib11" title="">Zou et al., 2023</a>)</cite>``：
      * ``<cite>`` 在 markdown 渲染器里没有样式，纯噪声 → 展开；
      * ``href="#bib.xxx"`` 指向的参考文献条目在输出中不带 ``<a id>``
        （条目被渲染成纯段落），保留就会成为点不动的死链 → 按 _BIB_MAP
        换成文献外链，无外链时退化为纯文本；
      * 单元格上的 id 属性没有任何用途（不参与锚点解析），一并去掉。

    注意：这里**不能**把 <a> 改写成 markdown 的 ``[文字](url)``。表格走的是
    "HTML 直出"路径（<table> 原样保留），而 CommonMark 规定 raw HTML 块内部
    不再解析 markdown —— 改写后的链接语法会连同 URL、title 一起被当成字面
    文本显示在单元格里（2026-10 回归）。因此只就地改 href。
    """
    for cite in table.find_all("cite"):
        cite.unwrap()
    for a in table.find_all("a"):
        href = _as_str(a.get("href")) or ""
        if href.startswith("#"):
            info = _BIB_MAP.get(href)
            if info is not None:
                url = info.get("url") or ""
                if url:
                    a["href"] = url
                    title = re.sub(r",\s*\d{4}[a-z]?\s*$", "",
                                   info.get("title") or "").strip() or _as_str(a.get("title")) or ""
                    if title:
                        a["title"] = title
                    elif a.has_attr("title"):
                        del a["title"]
                else:
                    a.unwrap()
            elif href in _EXISTING_IDS:
                continue          # 指向正文里确实存在、且会输出锚点的 id，保留
            else:
                a.unwrap()        # 无对应条目的死锚点
        elif href.startswith(("http://", "https://")):
            continue
        elif a.get_text(strip=True):
            a.unwrap()
        else:
            a.decompose()
    # 去掉退化为纯文本后留下的空 <a>（unwrap 后不会残留，此处兜底）
    for a in table.find_all("a"):
        if not a.get_text(strip=True):
            a.decompose()
    for tag in table.find_all(True):
        if tag is table:
            continue
        if tag.has_attr("id"):
            del tag["id"]


def _normalize_cell_styles(table: Tag) -> None:
    """归一化 cell/span 的内联样式：``--ltx-bg-color`` / ``--ltx-fg-color`` → 标准属性。

    LaTeXML 用 CSS 自定义属性传递单元格底色与文字颜色
    （``style="--ltx-bg-color:#EFEFEF;"`` / ``--ltx-fg-color:#128D15;``），
    单独定义的自定义属性在 markdown 渲染器里不产生任何视觉效果，只是噪声；
    换成标准属性后颜色语义就能真正渲染出来（2026-10 审计：T6 有 198 处）。
    其余排版类属性（padding/vertical-align/border-*）对 markdown 无意义，删除。
    """
    for tag in table.find_all(True):
        if not tag.has_attr("style"):
            continue
        style = _as_str(tag.get("style")) or ""
        style = re.sub(r"--ltx-bg-color\s*:", "background-color:", style, flags=re.IGNORECASE)
        style = re.sub(r"--ltx-fg-color\s*:", "color:", style, flags=re.IGNORECASE)
        # 只保留颜色相关声明；其余排版声明（padding/vertical-align/width…）对 markdown 无意义
        kept = [d.strip() for d in style.split(";")
                if d.strip() and "color" in d.split(":")[0].lower()]
        if kept:
            tag["style"] = ";".join(kept) + ";"
        else:
            del tag["style"]


def _clean_table_html(table: Tag) -> None:
    """净化「HTML 直出」表格：映射语义标签 + 清除 ltx_* 装饰类名。

    LaTeXML 用 <span class="ltx_text ltx_font_bold"> 表示粗体，直接 str() 输出会把
    ltx_* 类名原样泄漏进 markdown（渲染器没有对应 CSS，粗体/斜体全部失效，
    且正文出现大量 ltx_* 噪声，2026-10 审计）。这里：
      * ltx_font_bold → <strong>、ltx_font_italic → <em>（保住粗/斜体语义）；
      * 其余 ltx_* 类名（ltx_td/ltx_align_center/ltx_text/ltx_border_t…）全部删除；
      * 清掉因此失去全部属性的空 <span> 包装，减少无意义标签。
    """
    _simplify_table_math(table)
    _sanitize_table_links(table)
    for span in table.find_all("span"):
        cls = span.get("class") or []
        # 语义标签按粗体 → 斜体 → 下划线顺序排列，组合时依次嵌套
        # （\underline{\textbf{…}} 这类"既加粗又下划线"的标注在评估表里很常见：
        #  粗体=当列最优、下划线=次优，两者必须能同时表达）。
        marks = [name for name, key in (("strong", "ltx_font_bold"),
                                        ("em", "ltx_font_italic"),
                                        ("u", "ltx_underline"))
                 if key in cls]
        if not marks:
            continue
        if len(marks) == 1:
            span.name = marks[0]
            continue
        # 多标签叠加：最内层用 marks[-1] 包住原有内容，其余从内向外逐层包裹，
        # 最外层直接复用 span 自身，避免多一层无意义包装。
        inner = BeautifulSoup("", "html.parser").new_tag(marks[-1])
        for child in list(span.contents):
            inner.append(child.extract())
        span.append(inner)
        node = inner
        for tag_name in reversed(marks[1:-1]):
            outer = BeautifulSoup("", "html.parser").new_tag(tag_name)
            node.wrap(outer)
            node = outer
        span.name = marks[0]
    # 注意：find_all 不含自身，需把 <table> 根节点也纳入类名清理。
    for tag in [table, *table.find_all(True)]:
        cls = tag.get("class")
        if not cls:
            continue
        kept = [c for c in cls if not c.startswith("ltx_")]
        if kept:
            tag["class"] = kept
        else:
            del tag["class"]
    # 清掉单元格上的纯排版 style（padding/vertical-align 等，对 markdown 无意义）；
    # 含 color 的样式保留（用于保留表格里的颜色标注）。
    _normalize_cell_styles(table)
    # 内层 span 与所在单元格背景色完全相同时，这层 span 只是重复声明，展开掉
    for cell in table.find_all(["td", "th"]):
        cell_style = _as_str(cell.get("style"))
        if not cell_style:
            continue
        for span in cell.find_all("span"):
            if list(span.attrs) == ["style"] and _as_str(span.get("style")) == cell_style:
                span.unwrap()
    for _ in range(3):
        changed = False
        for span in table.find_all("span"):
            if not span.attrs:
                span.unwrap()
                changed = True
        if not changed:
            break
    # 删除完全空的 span（无文字、无子元素）。LaTeXML 用
    # <span style="background-color:black;"></span> 画表头分组线，这类 span 宽高
    # 都是 0，在浏览器里不产生任何视觉效果，但 Typora 会把空标签显式显示成源码
    # （2409.17458 的 T14 有 16 处）。
    for span in table.find_all("span"):
        if not span.get_text(strip=True) and span.find(True) is None:
            span.decompose()


# HTML 直出表格统一套在带有该样式的 <div> 里：表格按内容撑宽，超出正文栏宽时由
# 这个块级容器出横向滚动条。必须给容器一个确定的宽度（width:100%），否则容器
# 宽度 auto 会与内容同宽，永远不触发溢出，滚动条不出现。
_TABLE_SCROLL_STYLE = "overflow-x:auto;width:100%;"


def _collect_table_text(tbl: Tag) -> str:
    """将 ar5iv 表格转为 markdown 或 HTML 字符串。

    简单表格（无 colspan/rowspan、无分组标识行）：输出 GFM markdown；
      如有"双层表头"则用 <br> 堆叠保留信息。
    复杂表格（任一 cell 含 colspan>1 或 rowspan>1、或含"分组标识行"
      即单 cell + colspan>=2）：改走 HTML 路径，输出原始 <table>
      HTML 字符串（外面再套一层滚动容器 <div>）。GFM 允许 raw HTML 嵌入，
      markdown 渲染器会保留 colspan/rowspan 合并、双层表头、分组行等所有
      原结构；pipeline 翻译阶段单独走"按 cell 翻译"路径，不会损坏结构。

    返回值仅为一个字符串，pipeline 通过"是否含 '<table'"判断走哪种 cell
    翻译通道；两种路径都把字符串也用作最终的 block.raw 直接落地
    （markdown 路径 → GFM；HTML 路径 → raw HTML）。
    """
    # 提取真正的 <table> 元素。注意：不能简单地用
    # `tbl.find(class_="ltx_tabular")`，因为部分论文会把多行描述文本用
    # <span class="ltx_tabular"> 内联包裹（如 Figure 12 第 9 行的 prompt 描述），
    # 这种 span 并非真正表格，误匹配会导致 html_table 为 None、整张表被丢弃。
    # 这里优先匹配 tbl 自身或其后裔中 name 为 "table" 的节点。
    if tbl.name == "table":
        html_table = tbl
    else:
        html_table = tbl.find("table")
    if html_table is None:
        # span 版表格：部分论文（LaTeXML 新版本）把整张表渲染成
        # <span class="ltx_tabular"> + <span class="ltx_tr">/ltx_td，
        # 没有任何真 <table> 节点（如 2507.11878 Table 3）。此时若该
        # ltx_tabular 内含 ltx_tr 行，则按 span 表格转 GFM markdown，
        # 否则维持原行为（视为行内包裹、丢弃）。
        span_tab = (tbl if "ltx_tabular" in (tbl.get("class") or [])
                    else tbl.find(class_="ltx_tabular"))
        if span_tab is not None and span_tab.find(class_="ltx_tr") is not None:
            return _span_tabular_to_markdown(span_tab)
        return ""

    # 剔除 LaTeX 横线装饰行（\toprule / \midrule / \bottomrule），避免表格首尾/中间
    # 出现空白行；剔除后再重新判定复杂度，可能让更多简单表格走 markdown 路径。
    for tr in _table_rows(html_table):
        if _is_rule_row(tr):
            tr.decompose()
    # 横线行被移除后可能留下空的 <thead>/<tfoot>，一并清理避免渲染器产生空行。
    for tag in list(html_table.find_all(["thead", "tfoot"])):
        if not tag.get_text(strip=True):
            tag.decompose()

    # 复杂度先判定：任一 cell 含 colspan>1 或 rowspan>1 → HTML 路径。
    has_complex = False
    for cell in [c for tr in _table_rows(html_table) for c in _row_cells(tr)]:
        try:
            cs = int(_as_str(cell.get("colspan")) or 1)
        except (ValueError, TypeError):
            cs = 1
        try:
            rs = int(_as_str(cell.get("rowspan")) or 1)
        except (ValueError, TypeError):
            rs = 1
        if cs > 1 or rs > 1:
            has_complex = True
            break

    if has_complex:
        # 重置 BeautifulSoup 的属性避免 selector 序列化干扰；保留原 ltx 标签。
        # 直接 str() 输出，让 markdown 渲染器（GFM + Typora）原样保留表格。
        # 关键：必须把内部 cell 文本里的换行折叠（_cell_text 已处理），但保留
        # 任何原始 HTML 标签（<strong>、<b>、<sup>、$...$ 公式由 LLM 翻译阶段
        # 内的 protect_math + _rich_text 处理）。
        # 这里调用 decode_contents 不可行：bs4 解析器会漏 cdata 与实体；
        # prefer 直接抓 outer HTML。
        # 注意：ar5iv 表格内 table 元素可能含 ltx 的子 class，需要保留。
        #
        # ===== 防止超宽表格溢出屏幕 =====
        # ar5iv 对超宽表格会用嵌套装饰 + CSS transform 缩放显示：
        #   <div class="ltx_inline-block ltx_transformed_outer" style="width:..">
        #     <span class="ltx_transformed_inner" style="transform:translate(...) scale(0.29)">
        #       <table>...</table>
        #     </span>
        #   </div>
        # markdown 渲染器（Typora 等）会忽略 CSS transform 按原尺寸渲染，
        # 同时外层 div 的 ltx_inline-block 会让 table 表现为 inline-block，
        # 极易撑爆页面。本处理：
        #   1) 先把 ltx_transformed_outer 上的 style 全部去掉（不再受其 width/vertical-align 控制）
        #   2) 把 ltx_transformed_inner 上的 transform:... 样式也去掉（避免 Typora 二次缩放）
        #   3) 统一在最外层套一个滚动容器 <div style="overflow-x:auto">，超宽时
        #      由它出横向滚动条（详见下方 _TABLE_SCROLL_STYLE 注释）
        for deco_cls in ("ltx_transformed_outer", "ltx_transformed_inner"):
            for deco in html_table.find_all(class_=deco_cls):
                if deco.has_attr("style"):
                    style_val = _as_str(deco["style"]) or ""
                    cleaned = re.sub(
                        r"transform\s*:\s*[^;\"]*;?", "", style_val, flags=re.IGNORECASE
                    )
                    cleaned = re.sub(r"\s+;", ";", cleaned).strip()
                    if cleaned:
                        deco["style"] = cleaned
                    else:
                        del deco["style"]
        # ltx_transformed_outer 上的 style 也整体清掉（width/vertical-align 等约束对 md 渲染无意义）
        for deco in html_table.find_all(class_="ltx_transformed_outer"):
            if deco.has_attr("style"):
                del deco["style"]
        _clean_table_html(html_table)
        # 统一套滚动容器：超宽表格由外层 div 出横向滚动条，不再溢出屏幕。
        # 不能把 overflow-x 加在 <table> 自身上 —— table 是独立格式化上下文，
        # 会无视自身 overflow 按内容撑宽（实测 Typora 下就是整表冲出页面、
        # 且不出现滚动条，2026-10）。滚动容器必须是外层块级元素。
        html = f'<div style="{_TABLE_SCROLL_STYLE}">\n{str(html_table).strip()}\n</div>'
        # 块内绝不能出现空行：CommonMark 的 HTML 块以空行结束，一旦出现空行，
        # 后面半张表就会被当 markdown 解析，结构全毁。
        html = re.sub(r"\n[ \t]*\n+", "\n", html)
        # 末尾不保留换行：_render_block_md 会统一补一个 \n，并在块间补空行。
        # 这里多带一个会让表注与表格之间出现两个空行（Typora 里看到多余空行）。
        return html.strip()

    # ===== 后续是简单表格 markdown 路径（保持原行为）=====

    def _cell_text(cell_node: Tag) -> str:
        rich = _rich_text(cell_node, keep_color=True)
        # 把行内换行折叠成单个 "\n"（_rich_text 已把相邻 \n 压成单个），
        # 然后再按行去除首尾空白后用 "<br>" 拼接 —— 这样表格 cell 里的
        # 多段对话（ar5iv 常用 <span class="ltx_p"> 模拟多行）能保留可读
        # 结构，不会被压成一行。原实现直接 replace("\n"," ") 会把同一
        # 个 cell 的所有对话挤成一段乱序文本，对 LLM 输入和最终渲染都不利。
        cell_lines = [ln.strip().replace("\xa0", " ") for ln in rich.split("\n")]
        # 过滤纯空行（不影响相邻 <br>）
        cell_text = "<br>".join(ln for ln in cell_lines if ln)
        cell_text = cell_text.replace("|", "\\|")
        # 规范化：$...$ 与 **..** 之间必须有空格分隔，否则部分渲染器
        # （如 Typora / 部分 markdown → HTML 转换器）会把紧贴的 ** 误判为
        # 数学公式内部符号（特别是 KaTeX/MathJax 的"^"或"…")，导致列被吞掉。
        # 同时压缩内部多余空格。
        cell_text = re.sub(r"\$([^$\n|]+?)\$\*\*", r"$ \1$ **", cell_text)
        cell_text = re.sub(r"\*\*\$([^$\n|]+?)\$", r"** $ \1$", cell_text)
        cell_text = re.sub(r"[ \t]{2,}", " ", cell_text)
        # 把已配对的 **...** 转成 <strong>...</strong>（HTML bold）。
        # 这样在双层 header 用 <br> 拼接 cell 时，markdown ** 不会跨 <br>
        # 错误配对（GFM 表格 cell 完全支持 HTML 标签，且 KaTeX auto-render
        # 会扫描 <strong> 内部文本识别 $...$ 数学）。
        cell_text = re.sub(r"\*\*([^*\n|]+?)\*\*", r"<strong>\1</strong>", cell_text)
        return cell_text

    # 第一遍：解析每行 cells + 标记表头 + 统计 max_cols（取所有非分组行中 colspan=1 cell 数最大值）
    raw_rows: list[tuple[list[tuple[str, int, int]], bool]] = []
    max_cols = 0
    for tr in _table_rows(html_table):
        cls = " ".join(tr.get("class") or [])
        is_header = "ltx_thead" in cls or "ltx_row_header" in cls
        row: list[tuple[str, int, int]] = []
        for td in _row_cells(tr):
            text = _cell_text(td)
            cs = max(int(_as_str(td.get("colspan")) or 1), 1)
            rs = max(int(_as_str(td.get("rowspan")) or 1), 1)
            row.append((text, cs, rs))
        if row:
            # 分组行识别：单 cell 且 colspan >= 2 （或者单 cell + 整组后续行用）
            cs_sum = sum(cs for _, cs, _ in row)
            is_group = len(row) == 1 and cs_sum >= 2
            if not is_group and not is_header:
                # 普通数据行：按 colspan=1 cell 数累计最大列数
                cols_here = sum(1 for _, cs, _ in row if cs == 1) + sum(
                    cs for _, cs, _ in row if cs > 1
                )
                max_cols = max(max_cols, cols_here)
            raw_rows.append((row, is_header))

    # 启发式识别"双层表头"：当首 row 被显式标 header，但后续行具有以下特征
    # 时也视为 header（多层 LLM 名称 + 指标头是 ar5iv 常见结构）：
    #   1. 单元格数 + 行内 colspan padding 之和不超过 max_cols（说明还在用
    #      上一行的 colspan 锁住的列）；
    #   2. 不含明显的数据特征：典型 method 名（短缩写如 GCG/PRP 等）或数字；
    #   3. 不含 `<td rowspan=大型>` 的长并行 cell。
    # 数据特征 = 短全大写字母缩写 + 数字 + '-' + 中等长度单 cell（method）
    _SHORT_ABBR = re.compile(r"^[A-Z]{2,5}$")

    # ar5iv 大量表格根本没有 ltx_thead / ltx_row_header class，需要根据内容
    # 启发识别：若首行包含 "Dataset" / "Method" 这种常见表头标签，则视为 header。
    # 注意：表格 label 通常被 `**` 加粗（parser 转后变成 `**Dataset**`），需
    # 兼容 markdown bold 标记（标签前后的 `**` 也允许存在）。
    first_header_label = re.compile(
        r"^\s*\**\s*(Dataset|Method|Symbol|Description|"
        r"Type|Category|Task|Setting|Model|"
        r"Configuration|Component|Step|"
        r"Hyper-?parameter|Layer|Methods?|Models?|Datasets?|Threat\s*Model|"
        r"Defense\s*Strategy|Attack\s*Type|Target(?:ed)?\s*(?:LLM|Model)?|"
        r"Defense|Attack|Hyperparameter)\s*\**\s*$",
        re.IGNORECASE,
    )
    # 允许标签在 `**...**` 加粗内部（被 `_rich_text` 加的 markdown bold）。
    # 用更宽松的正则匹配"cell 内含 Dataset/Method 关键字且非纯数字/单位"。
    first_header_label_loose = re.compile(
        r"\b(Dataset|Method|Symbol|Description|Type|Category|Task|"
        r"Setting|Model|Configuration|Component|Step|Hyper-?parameter|"
        r"Layer|Methods?|Models?|Datasets?|Threat\s*Model|"
        r"Defense\s*Strategy|Attack\s*Type|Target(?:ed)?\s*(?:LLM|Model)?|"
        r"Defense|Attack|Hyperparameter)\b",
        re.IGNORECASE,
    )
    if raw_rows and not raw_rows[0][1]:
        # 至少在首 row 含 "Dataset/Method" 等标签时把它视为 header
        if any(first_header_label.match(t) for t in (text for text, _, _ in raw_rows[0][0])):
            r0 = raw_rows[0][0]
            raw_rows[0] = (r0, True)
        elif any(first_header_label_loose.search(t) and len(t.strip()) <= 60
                  for t in (text for text, _, _ in raw_rows[0][0])):
            # 加粗形式 `**Dataset**` 也能匹配（前后有 ** 也能进）
            r0 = raw_rows[0][0]
            raw_rows[0] = (r0, True)

    if raw_rows and raw_rows[0][1]:
        last_header_row = 0
        for ri in range(1, len(raw_rows)):
            row, _ = raw_rows[ri]
            cols_span = sum(cs for _, cs, _ in row)
            cell_count = len(row)
            max_rs = max((rs for _, _, rs in row), default=1)
            # 双层 header 检测：单列 / 短 col 的 row 不是双层 header；
            # 必须 cell 数明显多（>2 且 ≥ max_cols 的一半），且列跨度
            # 不超过首层（因 colspan padding 来自上一层）。
            # 进一步：双层 header rows 的单元格内容通常较短、不含数字
            # 单位（"s" "ms" 等除外）和时间戳/括号比例。
            def _is_metric_data(t: str) -> bool:
                # 含时间后缀（"45.5s"）、括号比例（"(+16.3%)"）或纯数字主导 cell → 数据。
                s = t.strip()
                if not s:
                    return False
                # 纯数字 / 数字+括号比例 → 数据（如 "1.0" "45.5s" "52.9s (+16.3%)"）
                if re.match(r"^\d[\d.,()+\-*\s]*$", s):
                    return True
                return bool(re.search(r"\(\+\d", s))

            looks_like_header = (
                max_cols >= 4                     # 表格至少 4 列（避免窄表误识）
                and cell_count >= 3               # 至少 3 个 cell
                and cell_count >= max_cols // 2   # 至少要有一半 cell
                and cols_span <= max_cols + 1     # 且不能超过首层
                and max_rs <= 2
                # 至少 2 个非空 cell：整行只有 1 个值（如 T9 的 "Ours" 分组标签行）是
                # 数据/分组行，不是表头，合并进表头会丢失该行。
                and sum(1 for t in (text for text, _, _ in row) if t.strip()) >= 2
                # 含引文/年份/数值的 cell → 数据行，不能当表头（T10 每行首列是引文）。
                and not any(_is_likely_data_cell(t)
                            for t in (text for text, _, _ in row))
                and not any(_SHORT_ABBR.match(t) and t.isalpha() and t.upper() == t and len(t) <= 5
                            and t not in ("DATASET", "METHOD", "TABLE", "ABBR")
                            for t in (text for text, _, _ in row))
                and not any(_is_metric_data(t)
                            for t in (text for text, _, _ in row))
            )
            if not looks_like_header:
                break
            last_header_row = ri
        if last_header_row > 0:
            raw_rows = [(r, True if i <= last_header_row else h)
                        for i, (r, h) in enumerate(raw_rows)]

    if not raw_rows:
        return ""

    # 若未能从数据行推断 max_cols，回退用首行 colspan 之和
    if max_cols == 0:
        max_cols = sum(cs for _, cs, _ in raw_rows[0][0])

    # 第二遍：展开为等宽 grid
    col_remaining: list[int] = []   # 每列上方 cell 还占用多少行（rowspan）
    col_text: list[str] = []        # 被占用列应填的文本
    col_origin_header: list[bool] = []  # 每列占用 cell 是否 header（True=占位列
                                        # 在被后续 header row 占据时应为空）
    grid: list[list[str]] = []
    header_idx = -1
    current_group_text = ""         # 最近分组头文本（子项行 Condition 列复用）

    def _ensure_col(idx: int) -> None:
        while len(col_remaining) <= idx:
            col_remaining.append(0)
            col_text.append("")
            col_origin_header.append(False)

    for ri, (row, is_header) in enumerate(raw_rows):
        out_row: list[str] = []
        col = 0
        cs_sum = sum(cs for _, cs, _ in row)
        is_group = len(row) == 1 and cs_sum >= 2 and not is_header

        if is_group:
            # 分组头行：仅占第 1 列，文本写入第 1 列，后续列在该行填空
            text = row[0][0]
            current_group_text = text
            # 第 1 列上方可能被 rowspan 占用，跳过
            while col < len(col_remaining) and col_remaining[col] > 0:
                out_row.append(col_text[col])
                col_remaining[col] -= 1
                col += 1
            _ensure_col(col)
            out_row.append(text)
            col_text[col] = text
            col_remaining[col] = 0  # 分组头本身不占用后续行（由子项行复用）
            col_origin_header[col] = is_header
            col += 1
            # 其余列填空（保持等宽）
            while col < max_cols:
                _ensure_col(col)
                out_row.append("")
                col += 1
        else:
            for text, cs, rs in row:
                # 先跳过上方 rowspan 占用的列
                while col < len(col_remaining) and col_remaining[col] > 0:
                    # 若占位的来源是 header（双层 header 中第 1 层 rowspan 占据
                    # 第 2 层），输出空而不是 col_text——避免 header 行重复。
                    if is_header and col_origin_header[col]:
                        out_row.append("")
                    else:
                        out_row.append(col_text[col])
                    col_remaining[col] -= 1
                    col += 1
                # 若当前 col 是 Condition 列（第 0 列）且本行只有 (max_cols-1) 个 cell
                #   且 current_group_text 非空 → 把 current_group_text 注入第 0 列
                if (col == 0 and current_group_text and not is_header
                        and len(row) <= max_cols - 1):
                    # 本行是子项：先放分组头文本在 Condition 列
                    _ensure_col(0)
                    out_row.append(current_group_text)
                    col_text[0] = current_group_text
                    col_remaining[0] = 0
                    col_origin_header[0] = is_header
                    col = 1
                    # 重新进入内层：跳过上方占用 + 写本 cell（其实下面立即会处理第一个 cell）
                # 写入当前 cell 起始列
                _ensure_col(col)
                out_row.append(text)
                col_text[col] = text
                col_remaining[col] = rs - 1
                col_origin_header[col] = is_header
                col += 1
                # colspan：右侧 cs-1 列在当前行输出空（不属于 rowspan 占用）
                for _ in range(cs - 1):
                    _ensure_col(col)
                    out_row.append("")
                    # colspan 占位符不应锁住下方行——把 col_remaining[col] 设为 0
                    # 避免让后续行误以为该列被 rowspan 占用而写出空字符串。
                    col_remaining[col] = 0
                    col_origin_header[col] = is_header
                    col += 1
            # 行末处理仍有 rowspan 占用的列
            while col < len(col_remaining) and col_remaining[col] > 0:
                if is_header and col_origin_header[col]:
                    out_row.append("")
                else:
                    out_row.append(col_text[col])
                col_remaining[col] -= 1
                col += 1
            # 补齐到 max_cols
            while col < max_cols:
                out_row.append("")
                col += 1
            # 移除尾部完全空闲的列（仅清理不在 max_cols 之内的尾部空闲，
            # 避免把 rowspan 占用的合法列误删——这些列 col_remaining[col]>0
            # 但 col_text[col] 在被 pop 后下一行读取会 IndexError 或丢内容）。
            # 安全规则：只有 col >= max_cols 范围内的尾部空闲列才能 pop，
            # 同时被 rowspan 锁住的列（col_remaining[col] > 0）永远不能 pop。
            while len(col_remaining) > max_cols and col_remaining[-1] == 0:
                col_remaining.pop()
                col_text.pop()

        grid.append(out_row)
        if is_header and header_idx == -1:
            header_idx = ri

    if not grid:
        return ""
    max_cols = max(max_cols, max(len(r) for r in grid))

    # 单列表不是表：LaTeXML 会把「整块文本」渲染成 1 列 <table>（如实验输出样例、
    # System Prompt、失败案例，本论文 Table 8/9/20–25 共 8 张）。GFM 表格强制
    # 有表头，唯一那行会被当成 <thead> 渲染 —— 既加粗居中，又让读者以为它是
    # 表头而不是正文。这类结构按段落输出，保留 <br> 换行与颜色 span。
    # 注意：GFM 语法本身允许 1 列，但语义上它不是表；宁可退化成段落。
    if max_cols == 1:
        paras = [r[0].strip() for r in grid if r and r[0].strip()]
        return "\n\n".join(paras)
    grid = [r + [""] * (max_cols - len(r)) for r in grid]

    # 收集所有被识别为 header 的 rows；非 header rows 才是 body row。
    # 这样双层 header（如 ar5iv Table II）只输出一次 header（已经"合并"
    # 在 grid 的多 row 中间——下面会把多 header row 折叠为单格的多 row
    # markdown 写法）。
    header_rows: list[int] = []
    body_rows_idx: list[int] = []
    # 重读 raw_rows 的 is_header 状态用于 grid 行筛选
    for i, (row, is_h) in enumerate(raw_rows[: len(grid)]):
        if is_h:
            header_rows.append(i)
        else:
            body_rows_idx.append(i)

    # 如果有双层 header，把它折叠为单层 header（把 LLM 名 + 指标合并）
    # 做法：对每个列，逐行扫描 header，把 rowspan 占位的空 cell 改为
    # "Llama-3 / ASR_L (%)" 这种合并显示形式不可行（GFM 表格不合并），
    # 所以采用更简单的方法：直接丢弃"次层" header（指标行），并把主 header
    # 的 colspan=2 内容作为分组的语义保留在原位。
    #
    # 因为 markdown 表格不支持嵌套单元格，去掉次层 header 会让指标（ASR_L/QS）
    # 消失——所以这里采用**保留全部 header rows**但合并成一个 header row：
    # 对每个列，从上到下选取**最后一个非空**值（这样深层指标的渲染不会被
    # 顶层 LLM 名覆盖）。
    body_rows = [grid[i] for i in body_rows_idx]

    if len(header_rows) >= 2:
        # 多 header row：把每列的多层 cell 内容用 <br> 拼接为一个 cell。
        # 这样既保留了两层 header 信息（外层 LLM 名 + 内层指标）又不破坏 GFM
        # 单行 header 的规则。Typora 会渲染 <br> 为软换行，视觉上模拟 colspan。
        merged_header: list[str] = []
        ncols = max(len(grid[r]) for r in header_rows)
        for c in range(ncols):
            pieces = []
            for r in header_rows:
                hrow = grid[r]
                if c < len(hrow) and hrow[c].strip():
                    pieces.append(hrow[c].strip())
            # 拼接方式：如果只有一个非空，直接用；否则 <br> 堆叠
            if not pieces:
                merged_header.append("")
            elif len(pieces) == 1:
                merged_header.append(pieces[0])
            else:
                # 用 <br> 拼接（GFM 表格 cell 内允许 <br>）
                merged_header.append("<br>".join(pieces))
        header_row = merged_header
        # 回归预警：多行表头里若出现数值/引文等「数据」特征，很可能是数据行被
        # 误判为第二层表头后合并了进来（曾导致 T9/T10 整表塌成一行）。这里给出
        # 运行时可观测的告警，便于及时发现并修正启发式规则。
        if any(_is_likely_data_cell(t) for r in header_rows for t in grid[r]):
            logger.warning(
                "表格疑似把数据行并入表头（表头 %d 行），请检查该表行是否完整",
                len(header_rows),
            )
    elif len(header_rows) == 1:
        header_row = grid[header_rows[0]]
    else:
        # 没识别出 header（fallback）
        if grid:
            header_row = grid[0]
            body_rows = grid[1:]
        else:
            return ""

    lines = ["| " + " | ".join(header_row) + " |",
             "| " + " | ".join(["---"] * max_cols) + " |"]
    for r in body_rows:
        lines.append("| " + " | ".join(r) + " |")

    # 丢弃"全为空"的尾列：ar5iv 把 LaTeX 的右 border 装饰 td 渲染成空的尾
    # `<td></td>`（用于在 PDF 里给表格画线），不带任何 cell 文本。如果整张表的
    # 头/体每一行该列都是空字符串，则在 markdown 里就是一个纯空 cell 列，
    # 多余且对渲染毫无意义。这里智能剔除，最右优先（PDF 装饰 td 在尾）。
    # 安全：只在至少保留 2 列时剔除（避免单/双列表被删光，破坏数据）。
    if max_cols >= 3:
        def _col_is_all_empty(col_idx: int) -> bool:
            if col_idx < len(header_row) and header_row[col_idx].strip():
                return False
            for r in body_rows:
                if col_idx < len(r) and r[col_idx].strip():
                    return False
            return True

        # 从右往左扫描（典型 ar5iv 装饰尾列在尾部），可连续删除多个全空尾列
        while len(header_row) > 2 and _col_is_all_empty(len(header_row) - 1):
            cur = len(header_row) - 1
            header_row = header_row[:cur]
            body_rows = [r[:cur] for r in body_rows]
        # 同步重建 lines
        lines = ["| " + " | ".join(header_row) + " |",
                 "| " + " | ".join(["---"] * len(header_row)) + " |"]
        lines.extend("| " + " | ".join(r) + " |" for r in body_rows)

    return "\n".join(lines)


def _append_table(tbl: Tag, blocks: list[Block]) -> None:
    # ar5iv 中"并列多表"结构：一个外层 <figure class="ltx_table"> 包了一个
    # ltx_flex_table 容器，内部并排放了多个 <figure class="ltx_figure_panel">，
    # 每个 panel 都有自己独立的 <table> + figcaption，对应论文里的 Table N、M……
    # 若直接对外层 figure 调 _collect_table_text 只会取到第一个 <table>，导致
    # 后续多张表被吞掉。遇到这种结构时分别处理每个 panel。
    panels = tbl.find_all("figure", class_="ltx_figure_panel", recursive=True)
    if len(panels) > 1:
        emitted = 0
        for panel in panels:
            # panel 内若有真正的 <table>，当作独立表处理；否则视为空容器跳过
            if panel.find("table") is not None:
                before = len(blocks)
                _append_table(panel, blocks)
                emitted += len(blocks) - before
        # 外层总标题（"Table 9: …"）不属于任何单个 panel，必须单独补一次，
        # 否则只剩 (a)(b)(c) 三个子标题、读者不知道这是哪张表。顺序在各子表之后，
        # 与"表注置于表下方"的惯例一致。
        if emitted:
            _append_caption_block(tbl, blocks)
        return
    # 单面板：panel 本身就是 table，递归回来后 tbl 不再含 figure_panel，
    # 正常走下面逻辑即可。

    caption = tbl.find(class_="ltx_caption")
    cap_text = _rich_text(caption) if caption else ""
    table_md = _collect_table_text(tbl)
    # 完全空的 <table>（LaTeXML 偶尔为版面留白生成一个空 ltx_tabular）不应产出
    # 一个只有占位符 "(表格)" 的块，否则正文里会凭空多出一行垃圾。
    if not table_md and not cap_text.strip() and not tbl.get_text(strip=True):
        return
    # raw 同时保留表格结构与 caption，便于翻译与最终输出。
    # 学术规范：表说明（表注）置于表格下方。
    raw_parts = []
    if table_md:
        raw_parts.append(table_md)
    if cap_text:
        raw_parts.append(f"> {cap_text.replace(chr(10), ' ').strip()}")
    raw = "\n\n".join(raw_parts) if raw_parts else "(表格)"
    blocks.append(Block(kind="table", text=(_plain_text(caption) if caption else "") +
                        ("\n" + table_md if table_md else ""),
                        raw=raw,
                        meta={"caption": cap_text, "table_md": table_md,
                              "html_id": _html_id_of(tbl)}))


def _collect_equation_tex(eq: Tag) -> str:
    """单行 equation：直接返回去除 \\displaystyle 并经 KaTeX 归一化后的 LaTeX。"""
    parts: list[str] = []
    for ann in eq.find_all("annotation", attrs={"encoding": "application/x-tex"}):
        ann_text = ann.string
        if ann_text:
            parts.append(_normalize_tex_for_katex(_strip_displaystyle(ann_text.strip())))
    return " ".join(parts)


def _collect_equationgroup_tex(eq: Tag) -> str:
    """equationgroup（多行对齐公式）：按 row 收集，用 & 拼接各列，\\\\ 换行，包 aligned。"""
    rows: list[str] = []
    for tr in eq.find_all("tr", class_="ltx_equation"):
        cells = []
        for td in tr.find_all("td", class_=re.compile(r"ltx_eqn_cell")):
            # 跳过空白 pad 单元格
            cls = " ".join(td.get("class") or [])
            if "ltx_eqn_center_padleft" in cls or "ltx_eqn_center_padright" in cls:
                continue
            cell_tex: list[str] = []
            for ann in td.find_all("annotation", attrs={"encoding": "application/x-tex"}):
                ann_text = ann.string
                if ann_text:
                    cell_tex.append(_normalize_tex_for_katex(_strip_displaystyle(ann_text.strip())))
            if cell_tex:
                cells.append(" ".join(cell_tex))
        if cells:
            rows.append(" & ".join(cells))
    if not rows:
        return ""
    body = " \\\\ \n".join(rows)
    return r"\begin{aligned}" + "\n" + body + "\n" + r"\end{aligned}"
