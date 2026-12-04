"""Typeset Hakimi Daily Tech & AI Report (A4, 2-3 pages, mobile-friendly) with XeLaTeX."""
from __future__ import annotations

import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

_ESC = {
    '\\': r'\textbackslash{}',
    '{': r'\{',
    '}': r'\}',
    '$': r'\$',
    '&': r'\&',
    '#': r'\#',
    '%': r'\%',
    '_': r'\_',
    '~': r'\textasciitilde{}',
    '^': r'\textasciicircum{}',
}

_PROFILES = {
    'relaxed': {
        'body_pt': '14pt',
        'lead_pt': '22.5pt',
        'title_pt': '23pt',
        'title_lead': '29pt',
        'sec_pt': '15.5pt',
        'sec_lead': '20pt',
        'head_pt': '14.5pt',
        'head_lead': '20.5pt',
        'margin_lr': '21mm',
        'margin_tb': '20mm',
        'box_pad': '4.2mm',
        'sec_space': '5.5mm',
        'item_gap': '4.5mm',
    },
    'normal': {
        'body_pt': '13pt',
        'lead_pt': '20.5pt',
        'title_pt': '21pt',
        'title_lead': '27pt',
        'sec_pt': '14.5pt',
        'sec_lead': '19pt',
        'head_pt': '13.5pt',
        'head_lead': '19pt',
        'margin_lr': '19mm',
        'margin_tb': '19mm',
        'box_pad': '3.8mm',
        'sec_space': '4.5mm',
        'item_gap': '3.8mm',
    },
    'compact': {
        'body_pt': '12pt',
        'lead_pt': '18.5pt',
        'title_pt': '19.5pt',
        'title_lead': '25pt',
        'sec_pt': '13.5pt',
        'sec_lead': '17.5pt',
        'head_pt': '12.5pt',
        'head_lead': '17.5pt',
        'margin_lr': '17mm',
        'margin_tb': '17mm',
        'box_pad': '3.2mm',
        'sec_space': '3.5mm',
        'item_gap': '3.0mm',
    },
    'tight': {
        'body_pt': '11pt',
        'lead_pt': '17pt',
        'title_pt': '18pt',
        'title_lead': '23pt',
        'sec_pt': '12.5pt',
        'sec_lead': '16.5pt',
        'head_pt': '11.5pt',
        'head_lead': '16pt',
        'margin_lr': '15mm',
        'margin_tb': '15.5mm',
        'box_pad': '2.6mm',
        'sec_space': '2.8mm',
        'item_gap': '2.4mm',
    },
}


def _escape(value: object) -> str:
    text = str(value or '').replace('\r\n', '\n').replace('\r', '\n')
    result = []
    for ch in text:
        n = ord(ch)
        if 0x1F000 <= n <= 0x1FAFF or 0x2600 <= n <= 0x27BF:
            result.append(r'\emoji{' + format(n, 'X') + '}')
        elif n in (0xFE0E, 0xFE0F, 0x200D):
            continue
        elif ch == '\n':
            result.append(' ')
        else:
            result.append(_ESC.get(ch, ch))
    return ''.join(result)


def _paragraphs(value: object) -> str:
    raw = str(value or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return ''
    blocks = [part.strip() for part in re.split(r'\n\s*\n', raw) if part.strip()]
    if not blocks:
        return ''
    return r'\par\vspace{0.5em}'.join(_escape(b) for b in blocks)


def _article_blocks(items: list[dict], *, cfg: dict) -> str:
    chunks = []
    half_gap = cfg['item_gap']
    for idx, item in enumerate(items):
        tag = _escape(item.get('tag') or '前沿')
        lang = _escape(item.get('lang') or '')
        headline = _escape(item.get('headline') or '')
        source = _escape(item.get('source') or '')
        body = _paragraphs(item.get('body') or '')
        comment = _paragraphs(item.get('comment') or '')
        meta = f'{{\\sffamily\\footnotesize\\color{{accent}}\\textbf{{[{tag}]}}}}'
        lang_part = f' {{\\sffamily\\footnotesize\\color{{inklight}}· {lang}}}' if lang else ''
        src = f' {{\\sffamily\\footnotesize\\color{{inklight}}· {source}}}' if source else ''
        comment_box = ''
        if comment:
            comment_box = (
                '\n\\par\\vspace{0.3em}\n'
                r'\begin{tcolorbox}[colback=accentsoft,colframe=accent,leftrule=1.8pt,rightrule=0pt,toprule=0pt,bottomrule=0pt,arc=1mm,left=2.6mm,right=2.6mm,top=1.6mm,bottom=1.6mm,boxsep=0pt]' + '\n'
                + f'{{\\sffamily\\small\\color{{accent}}\\textbf{{哈基米锐评：}}}}{{\\small\\color{{ink}} {comment}}}\n'
                + r'\end{tcolorbox}'
            )
        divider = (
            f'\n\\par\\vspace{{{half_gap}}}{{\\color{{rulegray}}\\hrule height 0.35pt}}\\par\\vspace{{{half_gap}}}'
            if idx < len(items) - 1 else ''
        )
        chunks.append(
            r'\begin{samepage}'
            + f'\\noindent {meta}{lang_part}{src}\\par\\vspace{{0.2em}}\n'
            + f'{{\\fontsize{{{cfg["head_pt"]}}}{{{cfg["head_lead"]}}}\\selectfont\\sffamily\\bfseries\\color{{ink}} {headline}}}\\par\\vspace{{0.35em}}\n'
            + f'{{\\color{{ink}} {body}}}\\par'
            + comment_box
            + r'\end{samepage}'
            + divider
        )
    return '\n'.join(chunks)


def make_tex(report: dict, outdir: Path, *, density: str = 'normal') -> Path:
    """Write a self-contained A4 XeLaTeX source optimized for mobile vertical reading."""
    if density not in _PROFILES:
        raise ValueError(f'unknown density profile: {density}')
    cfg = _PROFILES[density]
    day = str(report['day'])
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise ValueError('day must be YYYY-MM-DD')
    date.fromisoformat(day)

    outdir = Path(outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    issue = int(report.get('issue') or 1)
    title = _escape(report.get('title') or '哈基米科技早报')
    subtitle = _escape(report.get('subtitle') or 'AI 与前沿科技精选')
    editors_note = _paragraphs(report.get('editors_note') or '')

    has_fun = bool(report.get('fun_picks'))

    lead = report.get('lead_story') or {}
    lead_cat = _escape(lead.get('tag') or '今日头版')
    lead_lang = _escape(lead.get('lang') or '')
    lead_lang_part = f' {{\\sffamily\\footnotesize\\color{{inklight}}· {lead_lang}}}' if lead_lang else ''
    lead_head = _escape(lead.get('headline') or '')
    lead_src = _escape(lead.get('source') or '')
    lead_body = _paragraphs(lead.get('summary') or '')
    lead_takeaway = _paragraphs(lead.get('takeaway') or '')

    ai_items = report.get('ai_frontiers') or []
    radar_items = report.get('fun_picks') or [] if has_fun else (report.get('tech_radar') or [])

    paper = report.get('paper_spotlight') or {}
    paper_title = _escape(paper.get('title') or '')
    paper_src = _escape(paper.get('source') or '')
    paper_prob = _paragraphs(paper.get('problem') or '')
    paper_method = _paragraphs(paper.get('method') or '')
    paper_val = _paragraphs(paper.get('value') or '')
    paper_comment = _paragraphs(paper.get('comment') or '')

    quick = report.get('quick_bytes') or []
    quick_lines = []
    for item in quick:
        if isinstance(item, dict):
            q_lang = _escape(item.get('lang') or '')
            q_head = _escape(item.get('headline') or '')
            q_src = _escape(item.get('source') or '')
            q_note = _escape(item.get('note') or '')
            lang_part = f'{{\\sffamily\\footnotesize\\color{{accent}}[{q_lang}]}} ' if q_lang else ''
            src_part = f' {{\\footnotesize\\color{{inklight}}({q_src})}}' if q_src else ''
            quick_lines.append(f'\\item {lang_part}\\textbf{{{q_head}}}{src_part}：{q_note}')
        else:
            quick_lines.append(f'\\item {_escape(item)}')

    closing = _paragraphs(report.get('closing_note') or '')

    preamble = (
        "\\documentclass[12pt,a4paper]{article}\n"
        f"\\usepackage[a4paper,left={cfg['margin_lr']},right={cfg['margin_lr']},"
        f"top={cfg['margin_tb']},bottom={cfg['margin_tb']},headheight=15pt,headsep=5.5mm,footskip=8.5mm]{{geometry}}\n"
        r'''\usepackage{fontspec,xeCJK,xcolor,fancyhdr,lastpage,enumitem,hyperref}
\usepackage[most]{tcolorbox}
\setmainfont{Noto Serif CJK SC}
\setsansfont{Noto Sans CJK SC}
\setCJKmainfont{Noto Serif CJK SC}
\setCJKsansfont{Noto Sans CJK SC}
\definecolor{paper}{HTML}{FAF8F4}
\definecolor{ink}{HTML}{1F2430}
\definecolor{inklight}{HTML}{5B6475}
\definecolor{accent}{HTML}{6B5B95}
\definecolor{accentsoft}{HTML}{F3EFFA}
\definecolor{accentborder}{HTML}{C9BFE0}
\definecolor{paperpanel}{HTML}{F3EFE6}
\definecolor{rulegray}{HTML}{D8D2E5}
\pagecolor{paper}\color{ink}
\hypersetup{unicode,hidelinks,pdfcreator={XeLaTeX},pdftitle={''' + title + r'''}}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0pt}
\widowpenalty=10000 \clubpenalty=10000 \displaywidowpenalty=10000
\emergencystretch=2em
\pagestyle{fancy}
\fancyhf{}
\fancyhead[L]{\sffamily\small\color{inklight} HAKIMI DAILY · 哈基米日报}
\fancyhead[R]{\sffamily\small\color{inklight} ''' + f'{day} · 第 {issue} 期' + r'''}
\fancyfoot[L]{\sffamily\small\color{inklight} AI \& TECH EDITION · 科技与人工智能专栏（非时政）}
\fancyfoot[R]{\sffamily\small\color{inklight} 第 \thepage{} 页 / 共 \pageref{LastPage} 页}
\renewcommand{\headrulewidth}{0.4pt}
\renewcommand{\headrule}{\hbox to\headwidth{\color{rulegray}\leaders\hrule height \headrulewidth\hfill}}
\renewcommand{\footrulewidth}{0.4pt}
\renewcommand{\footrule}{\hbox to\headwidth{\color{rulegray}\leaders\hrule height \footrulewidth\hfill}}
\IfFontExistsTF{Symbola}{\newfontfamily\emojifont{Symbola}}{\IfFontExistsTF{Noto Sans Symbols 2}{\newfontfamily\emojifont{Noto Sans Symbols 2}}{\newfontfamily\emojifont{Noto Sans CJK SC}}}
\newcommand{\emoji}[1]{{\emojifont\iffontchar\font "#1 \char"#1\else\sffamily\footnotesize [图]\fi}}
'''
        f"\\newcommand{{\\secbar}}[1]{{\\par\\vspace{{{cfg['sec_space']}}}{{\\fontsize{{{cfg['sec_pt']}}}{{{cfg['sec_lead']}}}\\selectfont\\sffamily\\bfseries\\color{{accent}} #1}}\\par\\vspace{{0.25em}}{{\\color{{accentborder}}\\hrule height 0.9pt}}\\par\\vspace{{0.55em}}}}\n"
        r'\begin{document}' + '\n'
        f"\\fontsize{{{cfg['body_pt']}}}{{{cfg['lead_pt']}}}\\selectfont\n"
        r'\thispagestyle{fancy}' + '\n'
        r'\begin{tcolorbox}[colback=accentsoft,colframe=accentborder,boxrule=0.8pt,arc=2.5mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\footnotesize\\color{{accent}}\\textbf{{HAKIMI DAILY · AI \\& TECH REPORT}} \\hfill {day} · 第 {issue} 期 · America/New\\_York}}\\par\\vspace{{0.35em}}\n"
        f"{{\\fontsize{{{cfg['title_pt']}}}{{{cfg['title_lead']}}}\\selectfont\\sffamily\\bfseries\\color{{ink}} {title}}}\\par\\vspace{{0.3em}}\n"
        f"{{\\sffamily\\color{{inklight}} {subtitle}}}\\par\\vspace{{0.5em}}\n"
        r'{\color{accentborder}\hrule height 0.5pt}\par\vspace{0.45em}' + '\n'
        f"{{\\color{{ink}} {editors_note}}}\n"
        r'\end{tcolorbox}' + '\n'
    )

    lead_block = (
        r'\secbar{今日头版 · LEAD STORY}' + '\n'
        r'\begin{tcolorbox}[breakable,colback=paperpanel,colframe=rulegray,boxrule=0.7pt,arc=2mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\footnotesize\\color{{accent}}\\textbf{{[{lead_cat}]}}}}{lead_lang_part} {{\\sffamily\\footnotesize\\color{{inklight}}· 来源：{lead_src}}}\\par\\vspace{{0.25em}}\n"
        f"{{\\fontsize{{{cfg['head_pt']}}}{{{cfg['head_lead']}}}\\selectfont\\sffamily\\bfseries\\color{{ink}} {lead_head}}}\\par\\vspace{{0.45em}}\n"
        f"{lead_body}\\par\\vspace{{0.55em}}\n"
        r'{\color{accentborder}\hrule height 0.45pt}\par\vspace{0.4em}' + '\n'
        f"{{\\sffamily\\color{{accent}}\\textbf{{哈基米锐评：}}}}{lead_takeaway}\n"
        r'\end{tcolorbox}' + '\n'
    )

    ai_sec_title = '重磅要闻 · KEY FRONTIERS' if has_fun else 'AI 前沿 · AI FRONTIERS'
    ai_block = (
        f'\\secbar{{{ai_sec_title}}}\n'
        + _article_blocks(ai_items, cfg=cfg) + '\n'
    )

    radar_sec_title = r'趣味奇观 · FUN \& GEEK' if has_fun else '科技雷达 · TECH RADAR'
    tech_block = (
        f'\\secbar{{{radar_sec_title}}}\n'
        + _article_blocks(radar_items, cfg=cfg) + '\n'
    )

    paper_sec_title = '论文趣读 · PAPER SPOTLIGHT' if has_fun else '论文速读 · PAPER SPOTLIGHT'
    paper_comment_line = (
        '\n' + r'\par\vspace{0.45em}{\color{accentborder}\hrule height 0.45pt}\par\vspace{0.35em}' + '\n'
        + f"{{\\sffamily\\color{{accent}}\\textbf{{哈基米锐评：}}}}{paper_comment}"
        if paper_comment else ''
    )
    paper_block = (
        f'\\secbar{{{paper_sec_title}}}\n'
        r'\begin{tcolorbox}[breakable,colback=accentsoft,colframe=accent,leftrule=2.5pt,rightrule=0.5pt,toprule=0.5pt,bottomrule=0.5pt,arc=2mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\fontsize{{{cfg['head_pt']}}}{{{cfg['head_lead']}}}\\selectfont\\sffamily\\bfseries\\color{{ink}} {paper_title}}} {{\\sffamily\\footnotesize\\color{{inklight}}· {paper_src}}}\\par\\vspace{{0.45em}}\n"
        f"\\textbf{{研究问题：}}{paper_prob}\\par\\vspace{{0.35em}}\n"
        f"\\textbf{{核心方法：}}{paper_method}\\par\\vspace{{0.35em}}\n"
        f"\\textbf{{关注价值：}}{paper_val}"
        + paper_comment_line + '\n'
        r'\end{tcolorbox}' + '\n'
    )

    quick_sec_title = '双语快讯 · QUICK BYTES' if has_fun else '极速资讯 · QUICK BYTES'
    quick_block = (
        f'\\secbar{{{quick_sec_title}}}\n'
        r'\begin{itemize}[leftmargin=1.2em,itemsep=0.55em,parsep=0pt,topsep=0.2em]' + '\n'
        + '\n'.join(quick_lines) + '\n'
        r'\end{itemize}' + '\n'
    )

    closing_label = '哈基米总评：' if has_fun else '猫猫编者记：'
    closing_block = (
        f"\\vspace{{{cfg['sec_space']}}}"
        r'\begin{tcolorbox}[colback=paperpanel,colframe=rulegray,boxrule=0.6pt,arc=2mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\color{{accent}}\\textbf{{{closing_label}}}}}{{\\color{{ink}} {closing}}}\n"
        r'\end{tcolorbox}' + '\n'
        r'\end{document}' + '\n'
    )

    tex = outdir / 'daily_report.tex'
    tex.write_text(
        preamble + lead_block + ai_block + tech_block + paper_block + quick_block + closing_block,
        encoding='utf-8',
        newline='\n',
    )
    return tex


def _run_xelatex(tex: Path) -> Path:
    executable = shutil.which('xelatex')
    if not executable:
        raise RuntimeError('xelatex not found')
    for _ in range(2):
        result = subprocess.run(
            [executable, '-no-shell-escape', '-interaction=nonstopmode', '-halt-on-error', tex.name],
            cwd=tex.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=90,
            check=False,
        )
        if result.returncode:
            raise RuntimeError('xelatex failed:\n' + result.stdout.decode('utf-8', 'replace')[-5000:])
    pdf = tex.with_suffix('.pdf')
    if not pdf.is_file():
        raise RuntimeError('xelatex did not produce PDF')
    return pdf


def _page_count(pdf: Path) -> int:
    import pymupdf
    with pymupdf.open(pdf) as doc:
        return len(doc)


def compile_pdf(report: dict, outdir: Path) -> tuple[Path, int]:
    """Compile A4 PDF and adapt layout density toward 2-3 pages."""
    tex = make_tex(report, outdir, density='normal')
    pdf = _run_xelatex(tex)
    pages = _page_count(pdf)
    if pages < 2:
        tex = make_tex(report, outdir, density='relaxed')
        pdf = _run_xelatex(tex)
        pages = _page_count(pdf)
    elif pages > 3:
        for profile in ('compact', 'tight'):
            tex = make_tex(report, outdir, density=profile)
            pdf = _run_xelatex(tex)
            pages = _page_count(pdf)
            if pages <= 3:
                break
    return pdf, pages
