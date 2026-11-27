#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["pikepdf"]
# ///
"""WaBook/mdBook 结构 markdown 图书的一键 PDF 构建工具。

用法:
    uv run build.py <图书根目录> [输出PDF文件或目录]   # 推荐:uv 自动装好 pikepdf
    python build.py <图书根目录> [输出PDF文件或目录]   # pikepdf 缺失时跳过文本层修正
  第二个参数以 .pdf 结尾视为输出文件,否则视为输出目录(生成 目录/book.pdf);
  省略时输出到当前目录的 book.pdf。
  选项:
    --verbose / -v   详细模式:打印聚合进度、完整 pandoc 命令,
                     并把 --verbose 透传给 pandoc(显示 xelatex 多轮编译过程)
  环境变量:
    PANDOC   pandoc 可执行文件路径(默认 "pandoc", 需在 PATH 中)
    XELATEX  XeLaTeX 可执行文件路径或 bin 目录(默认 "xelatex", 需在 PATH 中)
    CJK_FONT 中文字体名(默认 "SimHei")

解析方式:按 SUMMARY.md 的顺序与包含关系展开各 md 文件,标题按原文格式
透传(章 = #、节 = ##、三级 = ###);目录只有 SUMMARY 中的条目,前置文档
(译者序/前言)内部的次级标题转为粗体段落以免进入目录。

不改动图书仓库任何文件;聚合中间文件在系统临时目录,编译后自动清理。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SELF_DIR: Path = Path(__file__).resolve().parent
HEADER_TEX: Path = SELF_DIR / "header.tex"

FENCE_RE: re.Pattern[str] = re.compile(r"^(`{3,}|~{3,})")
VERBATIM_INDENT_RE: re.Pattern[str] = re.compile(r"^( {4}|\t)")
INNER_HEADING_RE: re.Pattern[str] = re.compile(r"^#{2,6}\s+(.+)$")
SUMMARY_ENTRY_RE: re.Pattern[str] = re.compile(r"^(\s*)\*?\s*\[([^\]]+)\]\(([^)]+)\)\s*$")

# ---- 正文清洗用的正则 ----
CODE_SPAN_RE: re.Pattern[str] = re.compile(r"(`[^`\n]*`|``[^`\n]*``)")
# pandoc 把 <sup>/<i>/<b> 等 HTML 标签当作 RawInline 输出到 PDF 时会被丢弃,
# 这里统一转为 pandoc 原生标记;生成的上标/下标开闭符先用哨兵 \x01/\x02 占位,
# 等裸 ^ ~ 全部转义后再恢复,避免自生成的标记被再次转义。
STRONG_HTML_RE: re.Pattern[str] = re.compile(r"<\s*(?:strong|b)\s*>(.*?)<\s*/\s*(?:strong|b)\s*>", re.I | re.S)
EMPH_HTML_RE: re.Pattern[str] = re.compile(r"<\s*(?:em|i)\s*>(.*?)<\s*/\s*(?:em|i)\s*>", re.I | re.S)
# 原书示例路径惯用 <u><i>gopl.io/ch1/server1</i></u>:统一转行内代码样式(下划线在 PDF 无渲染)
UL_EMPH_HTML_RE: re.Pattern[str] = re.compile(r"<\s*u\s*>\s*<\s*i\s*>(.*?)<\s*/\s*i\s*>\s*<\s*/\s*u\s*>", re.I | re.S)
SUP_HTML_RE: re.Pattern[str] = re.compile(r"<\s*sup\s*>(.*?)<\s*/\s*sup\s*>", re.I | re.S)
SUB_HTML_RE: re.Pattern[str] = re.compile(r"<\s*sub\s*>(.*?)<\s*/\s*sub\s*>", re.I | re.S)
# $2^n$ 这类"简单幂"公式:$base^exp$,base 不含 \ _ { } $ ^ ~ 与空白,
# exp 仅限字母/数字/+-(如 2^n、2^64-1、O(n^2),exp 非贪婪防吞相邻内容)
MATH_POW_RE: re.Pattern[str] = re.compile(r"\$([^\s\\_{}~$^]+)\^([0-9A-Za-z+-]+?)\$")
# 其余 $...$ 公式:保留为字面文本(可读),内部 ^ ~ _ 转义防 pandoc 误解析
MATH_LITERAL_RE: re.Pattern[str] = re.compile(r"\$([^$\n]+)\$")
# 转义后剩余的裸 ^ ~(如 §8.2 的 ^C/^D 终端提示):防 pandoc 超尾/下尾扩展跨段误配对
BARE_MARK_RE: re.Pattern[str] = re.compile(r"(?<!\\)([\^~])")

SUP_SENTINEL: str = "\x01"
SUB_SENTINEL: str = "\x02"

# ---- PDF 文本层修正 ----
# Consolas / Cambria 的字体 cmap 把 U+002D 和 U+2010/U+2011 登记在同一个字形上,
# XeTeX 生成 ToUnicode 反查表(字形 -> Unicode)时只挑了一个,于是代码块、正文里的
# ASCII "-" 复制/检索出来变成 U+2010(‐)/U+2011(‑)。源码里只有 ASCII "-",所以把
# 反查表里指向这两个码位的条目改回 U+002D 即可。只改 ToUnicode(供文字抽取),不动
# 内容流与字形,排版和鼠标划词行为完全不变。
CMAP_SRC_DST_RE: re.Pattern[bytes] = re.compile(rb"^<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4,8})>\s*$")
CMAP_RANGE_RE: re.Pattern[bytes] = re.compile(
    rb"^<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>\s*$")
HYPHEN_CODEPOINTS: tuple[bytes, ...] = (b"2010", b"2011")


def fix_tounicode_hyphen(pdf_path: Path) -> int:
    """把 PDF 各字体的 ToUnicode 反查表中 U+2010/U+2011 的映射改写为 U+002D。
    返回改写条目数;pikepdf 不可用时返回 -1(跳过修正)。"""
    try:
        import pikepdf
    except ImportError:
        print("提示: 未安装 pikepdf,跳过文本层连字符修正(复制出的 \"-\" 可能不是 ASCII)",
              file=sys.stderr)
        print("     改用 uv run build.py 运行即可自动安装(PEP 723 内联依赖)", file=sys.stderr)
        return -1

    pdf = pikepdf.open(str(pdf_path))
    hits: int = 0
    for obj in pdf.objects:
        try:
            if not isinstance(obj, pikepdf.Stream):
                continue
            data: bytes = obj.read_bytes()
        except Exception:
            continue
        if b"begincmap" not in data:  # 只处理 ToUnicode CMap
            continue
        # 逐行解析 bfchar/bfrange(CMap 里这两段可重复出现,需按行判断)
        out: list[bytes] = []
        section: bytes = b""
        changed: int = 0
        for line in data.split(b"\n"):
            s: bytes = line.strip()
            # 注意:CMap 里写作 "9 beginbfchar"(带条目计数),不能用 startswith
            if b"beginbfchar" in s:
                section = b"bfchar"
            elif b"beginbfrange" in s:
                section = b"bfrange"
            elif b"endbfchar" in s or b"endbfrange" in s:
                section = b""
            elif section == b"bfchar":
                m = CMAP_SRC_DST_RE.match(s)
                if m and m.group(2) in HYPHEN_CODEPOINTS:
                    line = line.replace(b"<" + m.group(2) + b">", b"<002D>")
                    changed += 1
            elif section == b"bfrange":
                m = CMAP_RANGE_RE.match(s)
                # 仅处理"单元素 range";真正的区间(起始即连字符)需拆分,原样保留并告警
                if m and m.group(3) in HYPHEN_CODEPOINTS:
                    if m.group(1) == m.group(2):
                        line = line.replace(b"<" + m.group(3) + b">", b"<002D>")
                        changed += 1
                    else:
                        print("警告: ToUnicode 有以连字符起始的多元素 bfrange,未修正",
                              file=sys.stderr)
            out.append(line)
        if changed:
            obj.write(b"\n".join(out))  # 写回时自动重新压缩
            hits += changed
    tmp: Path = pdf_path.with_suffix(".tounicode.pdf")
    pdf.save(str(tmp))
    pdf.close()
    tmp.replace(pdf_path)
    return hits


def esc_math(s: str) -> str:
    """数学/上标内容转义:反斜杠、^、~、_ 都转为字面(防 pandoc 误解析)。"""
    return s.replace("\\", "\\\\").replace("^", r"\^").replace("~", r"\~").replace("_", r"\_")


def sanitize_line(line: str) -> str:
    """单行正文清洗:HTML 装饰标签 -> pandoc 原生标记;公式分类处理;裸 ^/~ 转义。

    顺序很重要:
    1. 行内代码先占位保护(其内容不受任何规则影响);
    2. strong/em/sup/sub/<sup> 式公式 -> pandoc 原生标记(上/下标记哨兵占位);
    3. $...$ 简单幂(2^n)转上标,其余公式保留字面;
    4. 剩余裸 ^ ~ 全部转义(否则 pandoc 会把一行内两个 ^ 误配成上标,
       吞掉中间整段正文——这是 $2^n$ 公式格式混乱的根源);
    5. 恢复哨兵与行内代码。"""
    codes: list[str] = []

    def hold_code(m: re.Match[str]) -> str:
        codes.append(m.group(0))
        return f"\x00{len(codes) - 1}\x00"

    s = CODE_SPAN_RE.sub(hold_code, line)
    s = UL_EMPH_HTML_RE.sub(lambda m: f"`{m.group(1)}`", s)  # 先于 STRONG/EMPH,避免 <i> 被二次转换
    s = STRONG_HTML_RE.sub(lambda m: f"**{esc_math(m.group(1))}**", s)
    s = EMPH_HTML_RE.sub(lambda m: f"*{esc_math(m.group(1))}*", s)
    s = SUP_HTML_RE.sub(lambda m: f"{SUP_SENTINEL}{esc_math(m.group(1))}{SUP_SENTINEL}", s)
    s = SUB_HTML_RE.sub(lambda m: f"{SUB_SENTINEL}{esc_math(m.group(1))}{SUB_SENTINEL}", s)
    s = MATH_POW_RE.sub(lambda m: f"{m.group(1)}{SUP_SENTINEL}{m.group(2)}{SUP_SENTINEL}", s)
    s = MATH_LITERAL_RE.sub(lambda m: f"${esc_math(m.group(1))}$", s)
    s = BARE_MARK_RE.sub(lambda m: "\\" + m.group(1), s)
    s = s.replace(SUP_SENTINEL, "^").replace(SUB_SENTINEL, "~")
    for i, code in enumerate(codes):
        s = s.replace(f"\x00{i}\x00", code)
    return s


def sanitize(body: str) -> str:
    """普通文本清洗:裸 \\r\\n 字面包为行内代码(防 LaTeX 误解析);
    HTML 标签、$...$ 公式等按 sanitize_line 规则处理;代码块/缩进块不动。"""
    lines: list[str] = body.split("\n")
    in_fence = False
    out: list[str] = []
    for ln in lines:
        stripped: str = ln.lstrip()
        if FENCE_RE.match(stripped):
            in_fence = not in_fence
            out.append(ln)
            continue
        if not in_fence and not VERBATIM_INDENT_RE.match(ln):
            out.append(sanitize_line(ln.replace(r"\r\n", r"`\r\n`")))
        else:
            out.append(ln)
    return "\n".join(out)


def flatten_inner_headings(body: str) -> str:
    """前置文档(译者序/前言)专用:将文件内部所有次级标题(## 及以上)转为
    粗体段落,使其进入目录(前置文档本身是 SUMMARY 顶层条目,内部小节不属于目录)。"""
    lines: list[str] = body.split("\n")
    in_fence = False
    out: list[str] = []
    for ln in lines:
        stripped: str = ln.lstrip()
        if FENCE_RE.match(stripped):
            in_fence = not in_fence
            out.append(ln)
            continue
        hm = None if in_fence else INNER_HEADING_RE.match(ln)
        if hm:
            out.append(f"**{hm.group(1).strip()}**")
        else:
            out.append(ln)
    return "\n".join(out)


def build_cover(file_path: Path) -> str:
    """index.md 作为封面(首页):标题转粗体段落,其余内容原样。"""
    body: str = file_path.read_text(encoding="utf-8").lstrip("\ufeff")
    body = re.sub(r"^#\s+(.+)$", r"**\1**", body, count=1, flags=re.M)
    body = body.replace("](../", "](./")
    return sanitize(body)


def load_chapter(file_path: Path, flatten: bool) -> str:
    """读取章节文件,按规则预处理后返回:
    - 去 BOM;
    - 图片相对路径 ../images/.. -> images/..(聚合文件在临时目录,由 --resource-path 指回图书目录);
    - 前置文档(flatten=True)内部次级标题转粗体;
    - 文本清洗(sanitize)。"""
    body: str = file_path.read_text(encoding="utf-8").lstrip("\ufeff")
    body = body.replace("](../", "](./")
    if flatten:
        body = flatten_inner_headings(body)
    return sanitize(body)


def resolve_xelatex(value: str) -> str:
    """解析 XELATEX 环境变量:可给可执行文件路径,也可直接给 bin 目录
    (如 MiKTeX portable 的 ...\\miktex\\bin\\x64),自动补 xelatex(.exe)。
    保持默认 "xelatex" 时由 pandoc 按 PATH 查找。"""
    d: Path = Path(value)
    if d.is_dir():
        for name in ("xelatex.exe", "xelatex"):
            cand: Path = d / name
            if cand.exists():
                return str(cand)
    return value


def resolve_output(arg: str | None) -> Path:
    """解析输出路径参数:以 .pdf 结尾视为输出文件路径,否则视为输出目录
    (生成 目录/book.pdf);缺省输出到当前目录的 book.pdf。"""
    if arg is None:
        return Path.cwd() / "book.pdf"
    p: Path = Path(arg)
    if p.suffix.lower() == ".pdf":
        return p.resolve()
    return (p / "book.pdf").resolve()


def main() -> int:
    raw_args: list[str] = sys.argv[1:]
    verbose: bool = "--verbose" in raw_args or "-v" in raw_args
    pos_args: list[str] = [a for a in raw_args if not a.startswith("-")]

    book_dir: Path = Path(pos_args[0]).resolve() if pos_args else Path.cwd()
    pdf_out: Path = resolve_output(pos_args[1] if len(pos_args) > 1 else None)
    pandoc: str = os.environ.get("PANDOC", "pandoc")
    xelatex: str = resolve_xelatex(os.environ.get("XELATEX", "xelatex"))
    cjk_font: str = os.environ.get("CJK_FONT", "SimHei")

    summary_path: Path = book_dir / "SUMMARY.md"
    if not summary_path.exists():
        print("错误: 未找到", summary_path, file=sys.stderr)
        print("用法: uv run build.py <图书根目录> [输出PDF文件或目录]", file=sys.stderr)
        return 1

    # ---- 按 SUMMARY.md 展开各章节 ----
    summary: str = summary_path.read_text(encoding="utf-8")
    out: list[str] = []
    cover: str = ""

    for line in summary.split("\n"):
        if re.match(r"^\s*#", line):  # "# Summary"
            continue
        m = SUMMARY_ENTRY_RE.match(line)
        if not m:
            continue
        indent: int = len(m.group(1))
        file: str = m.group(3)
        if not file.endswith(".md"):
            continue
        file_path: Path = book_dir / file
        if not file_path.exists():
            print("MISSING:", file, file=sys.stderr)
            continue
        if file == "index.md":
            cover = build_cover(file_path)
            if verbose:
                print("[聚合] 封面:", file)
            continue

        is_top: bool = indent == 0 and not line.lstrip().startswith("*")
        body: str = load_chapter(file_path, flatten=is_top)
        out.append("\\clearpage\n\n" + body)  # 每个 SUMMARY 条目均从新页开始
        out.append("")
        if verbose:
            print("[聚合]", file, "(前置)" if is_top else "")

    # ---- 组装:封面(可选)→ 目录 → 正文 ----
    blocks: list[str] = []
    if cover:
        blocks.append(cover)
    blocks.append("\\clearpage\n\n\\tableofcontents")
    blocks.append("\n".join(out))
    final_md: str = "\n\n".join(blocks)

    # ---- 中间文件放系统临时目录(不污染图书目录) ----
    tmp_dir: Path = Path(tempfile.mkdtemp(prefix="wabook-pdf-"))
    md_file: Path = tmp_dir / "book.md"
    md_file.write_text(final_md, encoding="utf-8")

    # ---- 调用 pandoc 编译 PDF ----
    pdf_out.parent.mkdir(parents=True, exist_ok=True)
    args: list[str] = [
        str(md_file), "-o", str(pdf_out),
        "--pdf-engine=" + xelatex,
        "--pdf-engine-opt=--enable-installer",
        f"--resource-path={book_dir}",
        # -smart: pandoc 的 smart 扩展把直引号 " 智能配对为弯引号 ``/''，
        # 改变了原文码位;关闭以保持字面
        "-f", "markdown-tex_math_dollars-smart",
        f"--include-in-header={HEADER_TEX}",
        "-V", "mainfont=Cambria",
        # 清空 XeTeX 的 tex-text 输入映射:fontspec 对正文字体默认启用它,
        # 会把 " (U+0022) 逐字符改写为弯引号 ” (U+201D)、' 改写为 ’ 等,
        # 即使 pandoc 侧已关 smart 也会在 XeLaTeX 层再次替换;置空以尊重原文。
        # Ligatures=CommonOff:关闭 fi/fl/ff 连字。连字是"一个字形两个字符",
        # ToUnicode 只能记录其中一个,会让 extract 出的 reflect/float64/flag
        # 变成 re lect/loat64/lag(词首字母被吞),检索与复制失真。
        "-V", "mainfontoptions=Mapping=,Ligatures=CommonOff",
        "-V", f"CJKmainfont={cjk_font}",
        "-V", "monofont=Consolas",
        "-V", "fontsize=12pt",
        "-V", "linestretch=1.25",
        "-V", "geometry:margin=2.5cm",
        "--syntax-highlighting=tango",
    ]
    if verbose:
        args.append("--verbose")
        print("[pandoc]", pandoc, " ".join(args))

    print("图书目录:", book_dir)
    print("输出 PDF:", pdf_out)
    print("调用 pandoc:", pandoc)
    print("PDF 引擎:", xelatex)
    # 编译失败/中断也要清掉聚合中间文件,故用 try/finally 包住
    try:
        try:
            proc: subprocess.CompletedProcess[str] = subprocess.run([pandoc, *args], check=False)
        except OSError as exc:  # pandoc 不存在/不可执行:别抛 traceback
            print(f"无法执行 pandoc ({pandoc}): {exc}", file=sys.stderr)
            print("提示: 用 PANDOC 环境变量指定 pandoc 可执行文件", file=sys.stderr)
            return 1
        if proc.returncode != 0:
            print(f"pandoc 编译失败 (退出码 {proc.returncode})", file=sys.stderr)
            return proc.returncode if proc.returncode is not None else 1
        n_fixed: int = fix_tounicode_hyphen(pdf_out)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if n_fixed > 0:
        print(f"[文本层] 连字符反查表已修正 {n_fixed} 处")
    print("完成:", pdf_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())