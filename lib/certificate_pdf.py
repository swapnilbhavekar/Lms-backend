"""Server-side certificate rendering. `certificate_svg` is a 1:1 port of frontend certificateData.ts `certificateSvg`
(same 1200×850 layout, Classic / Modern / Minimal, placeholders, wrapping, en-GB dates); `certificate_pdf` converts it to
PDF with CairoSVG. Only inline `data:` images (uploaded template logos) are loaded — never remote URLs."""
from datetime import date
from html import escape

import cairosvg


def _esc(s) -> str:
    return escape(str(s or ""), quote=True)


def fmt_day(v: str) -> str:
    if not v:
        return "No expiry"
    try:
        return date.fromisoformat(v[:10]).strftime("%d %b %Y")
    except ValueError:
        return v


def fill_placeholders(text: str, d: dict) -> str:
    return ((text or "").replace("{{learner_name}}", d["learnerName"]).replace("{{course_name}}", d["courseName"])
            .replace("{{issue_date}}", fmt_day(d["issuedAt"])).replace("{{completion_date}}", fmt_day(d["issuedAt"]))
            .replace("{{certificate_id}}", d["certId"]))


def _wrap(text: str, max_len: int) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        if len((line + " " + word).strip()) > max_len:
            if line:
                lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        lines.append(line)
    return lines[:4]


def certificate_svg(t: dict, d: dict) -> str:
    W, H = 1200, 850
    serif = "Georgia, 'Times New Roman', serif"
    sans = "'Helvetica Neue', Arial, sans-serif"
    layout = t.get("layout") or "Classic"
    primary, accent = t.get("primary") or "#1e3a8a", t.get("accent") or "#c9a227"
    org = t.get("orgName") or ""
    title_font = sans if layout == "Minimal" else serif
    cx = 690 if layout == "Modern" else W / 2
    initials = "".join(w[0].upper() for w in org.split()[:2] if w)
    logo = (f'<image href="{_esc(t["logo"])}" x="{cx - 45}" y="70" width="90" height="90" preserveAspectRatio="xMidYMid meet"/>' if t.get("logo")
            else f'<circle cx="{cx}" cy="115" r="42" fill="{primary}"/><text x="{cx}" y="128" text-anchor="middle" font-family="{sans}" font-size="34" font-weight="700" fill="#fff">{_esc(initials)}</text>')
    if layout == "Classic":
        frame = f'<rect x="24" y="24" width="{W - 48}" height="{H - 48}" fill="none" stroke="{primary}" stroke-width="6"/><rect x="42" y="42" width="{W - 84}" height="{H - 84}" fill="none" stroke="{accent}" stroke-width="2"/>'
    elif layout == "Modern":
        frame = (f'<rect x="0" y="0" width="300" height="{H}" fill="{primary}"/><rect x="300" y="0" width="14" height="{H}" fill="{accent}"/>'
                 f'<text x="150" y="{H / 2}" text-anchor="middle" font-family="{sans}" font-size="28" font-weight="700" fill="#fff" transform="rotate(-90 150 {H / 2})" letter-spacing="6">{_esc(org.upper())}</text>')
    else:
        frame = f'<rect x="0" y="0" width="{W}" height="12" fill="{primary}"/><rect x="0" y="{H - 12}" width="{W}" height="12" fill="{accent}"/>'
    body = "".join(f'<tspan x="{cx}" dy="{0 if i == 0 else 34}">{_esc(line)}</tspan>'
                   for i, line in enumerate(_wrap(fill_placeholders(t.get("body", ""), d), 62 if layout == "Modern" else 78)))
    footer_y = 700
    left_x = 440 if layout == "Modern" else 240
    right_x = 940 if layout == "Modern" else 960
    custom = (f'<text x="{cx}" y="640" text-anchor="middle" font-family="{sans}" font-size="16" font-style="italic" fill="#64748b">{_esc(fill_placeholders(t["customText"], d)[:110])}</text>'
              if t.get("customText") else "")
    valid = f" · Valid until {_esc(fmt_day(d['expiresAt']))}" if d.get("expiresAt") else ""
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
<rect width="{W}" height="{H}" fill="#fffdf8"/>{frame}{logo}
<text x="{cx}" y="200" text-anchor="middle" font-family="{sans}" font-size="20" font-weight="600" fill="#475569" letter-spacing="3">{_esc(org.upper())}</text>
<text x="{cx}" y="285" text-anchor="middle" font-family="{title_font}" font-size="54" font-weight="700" fill="{primary}">{_esc(t.get("title"))}</text>
<text x="{cx}" y="345" text-anchor="middle" font-family="{sans}" font-size="20" fill="#64748b">This certificate is proudly presented to</text>
<text x="{cx}" y="420" text-anchor="middle" font-family="{serif}" font-size="50" font-style="italic" fill="#0f172a">{_esc(d["learnerName"])}</text>
<line x1="{cx - 260}" y1="440" x2="{cx + 260}" y2="440" stroke="{accent}" stroke-width="2"/>
<text x="{cx}" y="485" text-anchor="middle" font-family="{sans}" font-size="22" font-weight="600" fill="#1e293b">{_esc(d["courseName"])}</text>
<text x="{cx}" y="540" text-anchor="middle" font-family="{sans}" font-size="19" fill="#475569">{body}</text>
{custom}
<line x1="{left_x - 120}" y1="{footer_y}" x2="{left_x + 120}" y2="{footer_y}" stroke="#94a3b8"/>
<text x="{left_x}" y="{footer_y + 30}" text-anchor="middle" font-family="{sans}" font-size="18" font-weight="600" fill="#1e293b">{_esc(t.get("signatory"))}</text>
<text x="{left_x}" y="{footer_y + 54}" text-anchor="middle" font-family="{sans}" font-size="15" fill="#64748b">{_esc(t.get("signatoryTitle"))}</text>
<text x="{right_x}" y="{footer_y - 10}" text-anchor="middle" font-family="{sans}" font-size="15" fill="#64748b">Issued {_esc(fmt_day(d["issuedAt"]))}{valid}</text>
<text x="{right_x}" y="{footer_y + 22}" text-anchor="middle" font-family="'Courier New', monospace" font-size="18" font-weight="700" fill="{primary}">ID: {_esc(d["certId"])}</text>
<text x="{right_x}" y="{footer_y + 48}" text-anchor="middle" font-family="{sans}" font-size="13" fill="#94a3b8">Verify this ID in the LMS certificate verification</text>
</svg>'''


def _data_only_fetcher(url, resource_type=None):
    if not str(url).startswith("data:"):
        raise ValueError("Remote resources are not loaded in certificates.")
    return cairosvg.url.fetch(url, resource_type)


def certificate_pdf(template: dict, cert: dict) -> bytes:
    data = {"learnerName": cert.get("learnerName", ""), "courseName": cert.get("targetName", ""), "issuedAt": cert.get("issuedAt", ""),
            "certId": cert.get("certId", ""), "expiresAt": cert.get("expiresAt", "")}
    return cairosvg.svg2pdf(bytestring=certificate_svg(template, data).encode("utf-8"), url_fetcher=_data_only_fetcher, unsafe=False)
