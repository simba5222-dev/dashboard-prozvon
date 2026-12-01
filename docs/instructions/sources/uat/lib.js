// Помощники сборки docx: заголовки, абзацы с **жирным** и ~кодом~, таблицы, врезки, картинки.
const fs = require("fs");
const D = require("docx");
const { Paragraph, TextRun, Table, TableRow, TableCell, WidthType, ShadingType, AlignmentType, HeadingLevel, ImageRun, BorderStyle, PageBreak } = D;

const W = 9638;                       // ширина текста A4 при полях 2 см, DXA
const FONT = "Arial";
const C = { head: "1F3A5F", acc: "1D5FD6", line: "C9D2DF", soft: "EEF2F8", okbg: "E3F5EA", warnbg: "FFF1DC", errbg: "FDE8E6", infobg: "E8F0FE" };

function runs(text, base = {}) {
  const out = [];
  String(text).split(/(\*\*[^*]+\*\*|~[^~]+~)/).forEach((s) => {
    if (!s) return;
    if (s.startsWith("**")) out.push(new TextRun({ text: s.slice(2, -2), bold: true, font: FONT, ...base }));
    else if (s.startsWith("~")) out.push(new TextRun({ text: s.slice(1, -1), font: "Consolas", size: (base.size || 20) - 2, color: "7A2E0E", ...base, ...{ font: "Consolas" } }));
    else out.push(new TextRun({ text: s, font: FONT, ...base }));
  });
  return out;
}
const para = (text, o = {}) => new Paragraph({ children: runs(text, o.run || {}), spacing: { after: o.after ?? 100, before: o.before ?? 0, line: 276 }, alignment: o.align, indent: o.indent, keepNext: o.keepNext, shading: o.shading, border: o.border });

const h1 = (t, newPage = true) => new Paragraph({ heading: HeadingLevel.HEADING_1, pageBreakBefore: newPage, spacing: { before: 0, after: 200 }, children: [new TextRun({ text: t, bold: true, size: 32, color: C.head, font: FONT })], border: { bottom: { style: BorderStyle.SINGLE, size: 8, color: C.acc, space: 4 } } });
const h2 = (t) => new Paragraph({ heading: HeadingLevel.HEADING_2, spacing: { before: 260, after: 120 }, keepNext: true, children: [new TextRun({ text: t, bold: true, size: 26, color: C.head, font: FONT })] });
const h3 = (t) => new Paragraph({ heading: HeadingLevel.HEADING_3, spacing: { before: 180, after: 80 }, keepNext: true, children: [new TextRun({ text: t, bold: true, size: 22, color: C.acc, font: FONT })] });
const p = (t, o) => para(t, o);
const bl = (items, lvl = 0) => items.map((t) => new Paragraph({ children: runs(t), numbering: { reference: "bul", level: lvl }, spacing: { after: 60, line: 270 } }));
const nl = (items) => items.map((t, i) => new Paragraph({ children: runs(`${i + 1}.  ` + t), indent: { left: 420, hanging: 320 }, spacing: { after: 70, line: 270 } }));
const pb = () => new Paragraph({ children: [new PageBreak()] });

const thin = { style: BorderStyle.SINGLE, size: 4, color: C.line };
const borders = { top: thin, bottom: thin, left: thin, right: thin };

function cell(text, w, o = {}) {
  const lines = String(text).split("\n");
  return new TableCell({
    width: { size: w, type: WidthType.DXA }, borders,
    shading: o.fill ? { type: ShadingType.CLEAR, fill: o.fill, color: "auto" } : undefined,
    margins: { top: 60, bottom: 60, left: 100, right: 100 },
    verticalAlign: D.VerticalAlign.TOP,
    children: lines.map((l) => new Paragraph({ children: runs(l, { size: o.size || 17, bold: o.bold, color: o.color }), spacing: { after: 30, line: 250 }, alignment: o.align })),
  });
}
// widths — доли, сумма любая; приводим к W
function tbl(headers, rows, widths, o = {}) {
  const sum = widths.reduce((a, b) => a + b, 0);
  const ws = widths.map((x) => Math.round((x / sum) * W));
  ws[ws.length - 1] += W - ws.reduce((a, b) => a + b, 0);
  const trs = [];
  if (headers) trs.push(new TableRow({ tableHeader: true, cantSplit: true, children: headers.map((h, i) => cell(h, ws[i], { fill: C.head, bold: true, color: "FFFFFF", size: 17 })) }));
  rows.forEach((r, ri) => trs.push(new TableRow({ cantSplit: true, children: r.map((c, i) => cell(c, ws[i], { fill: ri % 2 ? C.soft : undefined, size: o.size })) })));
  return new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: ws, rows: trs });
}
function note(text, kind = "info") {
  const fill = { info: C.infobg, ok: C.okbg, warn: C.warnbg, err: C.errbg }[kind];
  const bar = { info: C.acc, ok: "0B6B3F", warn: "C77700", err: "B42318" }[kind];
  const b = { style: BorderStyle.SINGLE, size: 4, color: fill };
  return new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: [W], rows: [new TableRow({ cantSplit: true, children: [new TableCell({
    width: { size: W, type: WidthType.DXA }, shading: { type: ShadingType.CLEAR, fill, color: "auto" }, margins: { top: 100, bottom: 100, left: 160, right: 160 },
    borders: { top: b, bottom: b, right: b, left: { style: BorderStyle.SINGLE, size: 24, color: bar } },
    children: String(text).split("\n").map((l) => new Paragraph({ children: runs(l, { size: 19 }), spacing: { after: 40, line: 260 } })) })] })] });
}
function code(lines) {
  return new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: [W], rows: [new TableRow({ cantSplit: true, children: [new TableCell({
    width: { size: W, type: WidthType.DXA }, shading: { type: ShadingType.CLEAR, fill: "F4F1EC", color: "auto" }, margins: { top: 100, bottom: 100, left: 160, right: 160 },
    borders: { top: thin, bottom: thin, left: thin, right: thin },
    children: lines.map((l) => new Paragraph({ children: [new TextRun({ text: l, font: "Consolas", size: 17 })], spacing: { after: 0, line: 240 } })) })] })] });
}
function img(file, caption, widthPx = 600) {
  const buf = fs.readFileSync(file);
  const w = buf.readUInt32BE(16), h = buf.readUInt32BE(20);
  return [
    new Paragraph({ alignment: AlignmentType.CENTER, spacing: { before: 100, after: 40 }, keepNext: true, children: [new ImageRun({ type: "png", data: buf, transformation: { width: widthPx, height: Math.round((widthPx * h) / w) } })] }),
    new Paragraph({ alignment: AlignmentType.CENTER, spacing: { after: 160 }, children: [new TextRun({ text: caption, italics: true, size: 17, color: "5F6C80", font: FONT })] }),
  ];
}
const sp = (n = 120) => new Paragraph({ spacing: { after: n }, children: [] });

module.exports = { D, W, C, FONT, runs, para, h1, h2, h3, p, bl, nl, pb, tbl, note, code, img, sp, cell };
