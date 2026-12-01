const fs = require("fs");
const L = require("./lib");
const { D, FONT, C } = L;
const { Document, Packer, Paragraph, TextRun, Header, Footer, PageNumber, AlignmentType, LevelFormat, BorderStyle } = D;
const a = require("./s1"), b = require("./s2"), c = require("./s3"), d = require("./s4");

const children = [
  ...a.title, ...a.minute, ...a.toc, ...a.s1, ...a.s2, ...a.s3,
  ...b.s4, ...b.s5, ...b.s6,
  ...c.s7, ...c.s8, ...c.s9, ...c.s10,
  ...d.s11, ...d.s12, ...d.s13, ...d.s14, ...d.s15, ...d.s16, ...d.apx,
];

const doc = new Document({
  creator: "Проект УАТ-Тест", title: "УАТ-Тест, CRM, дашборд и 1С: инструкция для защиты", description: "Подробная инструкция по расчёту сдельной оплаты менеджеров",
  styles: { default: { document: { run: { font: FONT, size: 20 } } } },
  numbering: { config: [{ reference: "bul", levels: [
    { level: 0, format: LevelFormat.BULLET, text: "•", alignment: AlignmentType.LEFT, style: { paragraph: { indent: { left: 540, hanging: 270 } } } },
    { level: 1, format: LevelFormat.BULLET, text: "–", alignment: AlignmentType.LEFT, style: { paragraph: { indent: { left: 1000, hanging: 270 } } } }] }] },
  sections: [{
    properties: { page: { size: { width: 11906, height: 16838 }, margin: { top: 1134, bottom: 1134, left: 1134, right: 1134 } }, titlePage: true },
    headers: { default: new Header({ children: [new Paragraph({ alignment: AlignmentType.RIGHT, children: [new TextRun({ text: "УАТ-Тест · инструкция для защиты проекта", size: 16, color: "8A97A8", font: FONT })] })] }), first: new Header({ children: [new Paragraph({ children: [] })] }) },
    footers: { default: new Footer({ children: [new Paragraph({ alignment: AlignmentType.CENTER, border: { top: { style: BorderStyle.SINGLE, size: 4, color: C.line, space: 4 } }, children: [new TextRun({ text: "Страница ", size: 16, color: "8A97A8", font: FONT }), new TextRun({ children: [PageNumber.CURRENT], size: 16, color: "8A97A8", font: FONT }), new TextRun({ text: " из ", size: 16, color: "8A97A8", font: FONT }), new TextRun({ children: [PageNumber.TOTAL_PAGES], size: 16, color: "8A97A8", font: FONT })] })] }), first: new Footer({ children: [new Paragraph({ children: [] })] }) },
    children,
  }],
});
Packer.toBuffer(doc).then((buf) => { fs.writeFileSync(process.argv[2] || "out.docx", buf); console.log("docx", buf.length); });
