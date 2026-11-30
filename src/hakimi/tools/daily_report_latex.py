"""Typeset Hakimi Daily Tech & AI Report (A4, 2-3 pages) with XeLaTeX."""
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
        'pt': '11pt',
        'margin_lr': '18mm',
        'margin_tb': '19mm',
        'linespread': '1.36',
        'box_pad': '3.4mm',
        'sec_space': '3.5mm',
        'item_gap': '3.2mm',
        'col_sep': '6mm',
    },
    'normal': {
        'pt': '10pt',
        'margin_lr': '16mm',
        'margin_tb': '17mm',
        'linespread': '1.24',
        'box_pad': '2.8mm',
        'sec_space': '2.6mm',
        'item_gap': '2.4mm',
        'col_sep': '5.5mm',
    },
    'compact': {
        'pt': '9.5pt',
        'margin_lr': '14mm',
        'margin_tb': '14.5mm',
        'linespread': '1.14',
        'box_pad': '2.2mm',
        'sec_space': '2.0mm',
        'item_gap': '1.8mm',
        'col_sep': '5mm',
    },
    'tight': {
        'pt': '9pt',
        'margin_lr': '12.5mm',
        'margin_tb': '13mm',
        'linespread': '1.08',
        'box_pad': '1.8mm',
        'sec_space': '1.5mm',
        'item_gap': '1.4mm',
        'col_sep': '4.5mm',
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
    return r'\par\vspace{0.35em}'.join(_escape(b) for b in blocks)


def _article_blocks(items: list[dict], *, item_gap: str) -> str:
    chunks = []
    for idx, item in enumerate(items):
        tag = _escape(item.get('tag') or '前沿')
        headline = _escape(item.get('headline') or '')
        source = _escape(item.get('source') or '')
        body = _paragraphs(item.get('body') or '')
        meta = f'{{\\sffamily\\scriptsize\\color{{accent}}\\textbf{{[{tag}]}}}}'
        src = f' {{\\sffamily\\scriptsize\\color{{inklight}}· {source}}}' if source else ''
        chunks.append(
            r'\begin{samepage}'
            + f'\\noindent {meta} {{\\sffamily\\bfseries\\color{{ink}} {headline}}}{src}\\par\\vspace{{0.25em}}\n'
            + f'{{\\color{{ink}} {body}}}\\par'
            + r'\end{samepage}'
            + (f'\\vspace{{{item_gap}}}' if idx < len(items) - 1 else '')
        )
    return '\n'.join(chunks)


def make_tex(report: dict, outdir: Path, *, density: str = 'normal') -> Path:
    """Write a self-contained A4 XeLaTeX source for one Hakimi Daily Report."""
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

    lead = report.get('lead_story') or {}
    lead_cat = _escape(lead.get('tag') or '今日头版')
    lead_head = _escape(lead.get('headline') or '')
    lead_src = _escape(lead.get('source') or '')
    lead_body = _paragraphs(lead.get('summary') or '')
    lead_takeaway = _paragraphs(lead.get('takeaway') or '')

    ai_items = report.get('ai_frontiers') or []
    tech_items = report.get('tech_radar') or []

    paper = report.get('paper_spotlight') or {}
    paper_title = _escape(paper.get('title') or '')
    paper_src = _escape(paper.get('source') or '')
    paper_prob = _paragraphs(paper.get('problem') or '')
    paper_method = _paragraphs(paper.get('method') or '')
    paper_val = _paragraphs(paper.get('value') or '')

    quick = report.get('quick_bytes') or []
    quick_lines = []
    for item in quick:
        if isinstance(item, dict):
            q_head = _escape(item.get('headline') or '')
            q_src = _escape(item.get('source') or '')
            q_note = _escape(item.get('note') or '')
            src_part = f' {{\\scriptsize\\color{{inklight}}({q_src})}}' if q_src else ''
            quick_lines.append(f'\\item \\textbf{{{q_head}}}{src_part}：{q_note}')
        else:
            quick_lines.append(f'\\item {_escape(item)}')

    closing = _paragraphs(report.get('closing_note') or '')

    preamble = (
        f"\\documentclass[{cfg['pt']},a4paper]{{article}}\n"
        f"\\usepackage[a4paper,left={cfg['margin_lr']},right={cfg['margin_lr']},"
        f"top={cfg['margin_tb']},bottom={cfg['margin_tb']},headheight=14pt,headsep=5mm,footskip=8mm]{{geometry}}\n"
        r'''\usepackage{fontspec,xeCJK,xcolor,fancyhdr,lastpage,multicol,enumitem,hyperref}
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
'''
        f"\\linespread{{{cfg['linespread']}}}\n"
        f"\\setlength{{\\columnsep}}{{{cfg['col_sep']}}}\n"
        r'''\widowpenalty=10000 \clubpenalty=10000 \displaywidowpenalty=10000
\emergencystretch=2em
\pagestyle{fancy}
\fancyhf{}
\fancyhead[L]{\sffamily\footnotesize\color{inklight} HAKIMI DAILY · 哈基米日报}
\fancyhead[R]{\sffamily\footnotesize\color{inklight} ''' + f'{day} · 第 {issue} 期' + r'''}
\fancyfoot[L]{\sffamily\footnotesize\color{inklight} AI \& TECH EDITION · 科技与人工智能专栏（非时政）}
\fancyfoot[R]{\sffamily\footnotesize\color{inklight} 第 \thepage{} 页 / 共 \pageref{LastPage} 页}
\renewcommand{\headrulewidth}{0.4pt}
\renewcommand{\headrule}{\hbox to\headwidth{\color{rulegray}\leaders\hrule height \headrulewidth\hfill}}
\renewcommand{\footrulewidth}{0.4pt}
\renewcommand{\footrule}{\hbox to\headwidth{\color{rulegray}\leaders\hrule height \footrulewidth\hfill}}
\IfFontExistsTF{Symbola}{\newfontfamily\emojifont{Symbola}}{\IfFontExistsTF{Noto Sans Symbols 2}{\newfontfamily\emojifont{Noto Sans Symbols 2}}{\newfontfamily\emojifont{Noto Sans CJK SC}}}
\newcommand{\emoji}[1]{{\emojifont\iffontchar\font "#1 \char"#1\else\sffamily\footnotesize [图]\fi}}
\newcommand{\secbar}[1]{\par\vspace{''' + cfg['sec_space'] + r'''}{\sffamily\bfseries\large\color{accent} #1}\par\vspace{0.18em}{\color{accentborder}\hrule height 0.8pt}\par\vspace{0.45em}}
\begin{document}
\thispagestyle{fancy}
\begin{tcolorbox}[colback=accentsoft,colframe=accentborder,boxrule=0.8pt,arc=2mm,left=''' + cfg['box_pad'] + r''',right=''' + cfg['box_pad'] + r''',top=''' + cfg['box_pad'] + r''',bottom=''' + cfg['box_pad'] + r''']
{\sffamily\scriptsize\color{accent}\textbf{HAKIMI DAILY · AI \& TECH REPORT} \hfill ''' + f'{day} · 第 {issue} 期 · America/New\\_York' + r'''}\par\vspace{0.3em}
{\sffamily\bfseries\LARGE\color{ink} ''' + title + r'''}\par\vspace{0.25em}
{\sffamily\normalsize\color{inklight} ''' + subtitle + r'''}\par\vspace{0.45em}
{\color{accentborder}\hrule height 0.5pt}\par\vspace{0.4em}
{\small\color{ink} ''' + editors_note + r'''}
\end{tcolorbox}
'''
    )

    lead_block = (
        r'\secbar{今日头版 · LEAD STORY}' + '\n'
        r'\begin{tcolorbox}[breakable,colback=paperpanel,colframe=rulegray,boxrule=0.7pt,arc=1.5mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\scriptsize\\color{{accent}}\\textbf{{[{lead_cat}]}}}} {{\\sffamily\\scriptsize\\color{{inklight}}来源：{lead_src}}}\\par\\vspace{{0.25em}}\n"
        f"{{\\sffamily\\bfseries\\large\\color{{ink}} {lead_head}}}\\par\\vspace{{0.4em}}\n"
        f"{lead_body}\\par\\vspace{{0.45em}}\n"
        r'{\color{accentborder}\hrule height 0.4pt}\par\vspace{0.35em}' + '\n'
        f"{{\\sffamily\\small\\color{{accent}}\\textbf{{哈基米锐评：}}}}{lead_takeaway}\n"
        r'\end{tcolorbox}' + '\n'
    )

    ai_block = (
        r'\secbar{AI 前沿 · AI FRONTIERS}' + '\n'
        + _article_blocks(ai_items, item_gap=cfg['item_gap']) + '\n'
    )

    tech_block = (
        r'\secbar{科技雷达 · TECH RADAR}' + '\n'
        + _article_blocks(tech_items, item_gap=cfg['item_gap']) + '\n'
    )

    paper_block = (
        r'\secbar{论文速读 · PAPER SPOTLIGHT}' + '\n'
        r'\begin{tcolorbox}[breakable,colback=accentsoft,colframe=accent,leftrule=2.2pt,rightrule=0.5pt,toprule=0.5pt,bottomrule=0.5pt,arc=1.5mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\bfseries\\color{{ink}} {paper_title}}} {{\\sffamily\\scriptsize\\color{{inklight}}· {paper_src}}}\\par\\vspace{{0.35em}}\n"
        f"\\textbf{{研究问题：}}{paper_prob}\\par\\vspace{{0.25em}}\n"
        f"\\textbf{{核心方法：}}{paper_method}\\par\\vspace{{0.25em}}\n"
        f"\\textbf{{关注价值：}}{paper_val}\n"
        r'\end{tcolorbox}' + '\n'
    )

    quick_block = (
        r'\secbar{极速资讯 · QUICK BYTES}' + '\n'
        r'\begin{multicols}{2}' + '\n'
        r'\begin{itemize}[leftmargin=1.1em,itemsep=0.3em,parsep=0pt,topsep=0pt]' + '\n'
        + '\n'.join(quick_lines) + '\n'
        r'\end{itemize}' + '\n'
        r'\end{multicols}' + '\n'
    )

    closing_block = (
        f"\\vspace{{{cfg['sec_space']}}}"
        r'\begin{tcolorbox}[colback=paperpanel,colframe=rulegray,boxrule=0.6pt,arc=1.5mm,'
        f"left={cfg['box_pad']},right={cfg['box_pad']},top={cfg['box_pad']},bottom={cfg['box_pad']}]\n"
        f"{{\\sffamily\\small\\color{{accent}}\\textbf{{猫猫编者记：}}}}{{\\small\\color{{ink}} {closing}}}\n"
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
