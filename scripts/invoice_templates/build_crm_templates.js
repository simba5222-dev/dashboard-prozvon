// Шаблоны счёта на оплату (.docx) для раздела «Шаблоны документов» CRM Synergy (07.12.2026).
// Реквизиты наших организаций — из 1С (data/invoice_assets/orgs_1c.json: КПП, ОГРН, адрес, телефон, основной р/с и банк).
// Подписанты — из orgs.json (в OData 1С регистра ответственных лиц нет). Данные сделки — поля CRM {{Сделка:…}} / {{Компания:…}}.
// Запуск: NODE_PATH=$(npm root -g) node scripts/invoice_templates/build_crm_templates.js
const fs = require("fs"), path = require("path");
const D = require("docx");
const { Document, Packer, Paragraph, TextRun, Table, TableRow, TableCell, WidthType, ImageRun, AlignmentType, BorderStyle, ShadingType } = D;
const root = path.resolve(__dirname, "../..");
const ASSETS = path.join(root, "data/invoice_assets"), OUT = path.join(root, "data/invoice_templates");
const orgs = JSON.parse(fs.readFileSync(path.join(ASSETS, "orgs_1c.json"), "utf8"));
const FONT = "Arial", W = 10200; // ширина рабочей части, DXA (A4, поля 1 см)
const f = (n) => "{{Сделка:" + n + "}}";
const F = { num: f("№ счета"), date: f("Дата счета"), qty: f("кол-во ед, Счет"), unit: f("ед. Счет"), rate: f("Ставка З"), name: f("Наименование услуги счета"),
  sum: f("Сумма услуги счета"), dName: f("Доставка в счете"), dQty: f("Кол-во рейсов"), dRate: f("Цена рейса"), dSum: f("Сумма доставки счета"),
  total: f("Итого к оплате счета"), vat: f("НДС счета"), words: f("Сумма прописью счета"), count: f("Позиций в счете"), basis: f("Основание счета") };
const B = { style: BorderStyle.SINGLE, size: 4, color: "000000" }, borders = { top: B, bottom: B, left: B, right: B };
const none = { style: BorderStyle.NONE, size: 0, color: "FFFFFF" }, noBorders = { top: none, bottom: none, left: none, right: none };
const run = (t, o = {}) => new TextRun({ text: t, font: FONT, size: 18, ...o });
const para = (t, o = {}, po = {}) => new Paragraph({ children: Array.isArray(t) ? t : [run(t, o)], spacing: { after: 40 }, ...po });
function cell(children, w, o = {}) {
  return new TableCell({ children: Array.isArray(children) ? children : [children], width: { size: w, type: WidthType.DXA }, borders: o.borders || borders,
    margins: { top: 40, bottom: 40, left: 80, right: 80 }, columnSpan: o.span, rowSpan: o.rowSpan, shading: o.fill ? { type: ShadingType.CLEAR, fill: o.fill } : undefined });
}
const img = (file, w) => { const b = fs.readFileSync(file); const dim = require("child_process").execSync(`python3 -c "from PIL import Image;print(*Image.open('${file}').size)"`).toString().trim().split(" ").map(Number);
  return new ImageRun({ type: "png", data: b, transformation: { width: w, height: Math.round(w * dim[1] / dim[0]) } }); };

function build(o) {
  const hasImg = o.dir && fs.existsSync(path.join(ASSETS, o.dir, "image2.png"));
  const bankTbl = new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: [3700, 2900, 700, 2900], rows: [
    new TableRow({ children: [cell([para(o.bank), para("Банк получателя", { size: 14 })], 6600, { span: 2 }), cell(para("БИК"), 700), cell(para(o.bik), 2900)] }),
    new TableRow({ children: [cell(para("ИНН " + o.inn), 3700), cell(para("КПП " + o.kpp), 2900), cell(para("Сч. №"), 700, { rowSpan: 2 }), cell(para(o.account), 2900, { rowSpan: 2 })] }),
    new TableRow({ children: [cell([para(o.short), para("Получатель", { size: 14 })], 6600, { span: 2 })] }),
  ] });
  // в строке БИК справа должен быть ещё «Сч. №» корр. счёта: добавляем отдельной строкой ниже, чтобы не ломать объединения
  const corr = new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: [6600, 700, 2900], rows: [new TableRow({ children: [cell(para("Корреспондентский счёт банка получателя"), 6600), cell(para("Сч. №"), 700), cell(para(o.corr), 2900)] })] });
  const th = (t, w) => cell(para(t, { bold: true }, { alignment: AlignmentType.CENTER }), w, { fill: "F2F2F2" });
  const cw = [450, 4000, 1250, 1050, 1750, 1700];
  const row = (n, a, b, c, d, e) => new TableRow({ children: [cell(para(n), cw[0]), cell(para(a), cw[1]), cell(para(b, {}, { alignment: AlignmentType.RIGHT }), cw[2]), cell(para(c), cw[3]),
    cell(para(d, {}, { alignment: AlignmentType.RIGHT }), cw[4]), cell(para(e, {}, { alignment: AlignmentType.RIGHT }), cw[5])] });
  const items = new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: cw, rows: [
    new TableRow({ children: [th("№", cw[0]), th("Товары (работы, услуги)", cw[1]), th("Кол-во", cw[2]), th("Ед.", cw[3]), th("Цена", cw[4]), th("Сумма", cw[5])] }),
    row("1", F.name, F.qty, F.unit, F.rate, F.sum),
    row("2", F.dName, F.dQty, "рейс", F.dRate, F.dSum),
  ] });
  const tot = (a, b) => new Paragraph({ alignment: AlignmentType.RIGHT, spacing: { after: 20 }, children: [run(a + " ", { bold: true }), run(b, { bold: true })] });
  const vatLine = o.vat === "none" ? "Без налога (НДС)" : f("НДС счета");
  const sign = (label, who, imgFile) => new TableCell({ borders: noBorders, width: { size: 5100, type: WidthType.DXA }, children: [
    new Paragraph({ children: [run(label + "  ", { bold: true }), ...(hasImg && imgFile ? [img(imgFile, 90)] : []), run("   " + who)] }),
    new Paragraph({ border: { bottom: B }, children: [run("")] })] });
  const head = fs.existsSync(path.join(ASSETS, "banner.png")) ? [new Paragraph({ children: [img(path.join(ASSETS, "banner.png"), 700)], spacing: { after: 100 } })] : [];
  const children = [...head, bankTbl, corr,
    new Paragraph({ spacing: { before: 200, after: 120 }, border: { bottom: { style: BorderStyle.SINGLE, size: 8, color: "000000" } }, children: [run("Счет на оплату № " + F.num + " от " + F.date, { bold: true, size: 26 })] }),
    para([run("Поставщик (Исполнитель):  ", {}), run(`${o.short}, ИНН ${o.inn}, КПП ${o.kpp}, ${o.address}, тел.: ${o.phone}`, { bold: true })]),
    para([run("Покупатель (Заказчик):  ", {}), run("{{Компания:Название}}, ИНН {{Компания:ИНН}}, КПП {{Компания:КПП}}, {{Компания:Адрес}}", { bold: true })]),
    para("Основание:  " + F.basis), para(""), items, para(""),
    tot("Итого:", F.total), tot(o.vat === "none" ? "" : "В том числе НДС 22%:", vatLine), tot("Всего к оплате:", F.total),
    para(["Всего наименований " + F.count + ", на сумму " + F.total + " руб."].map((t) => run(t))),
    new Paragraph({ border: { bottom: B }, spacing: { after: 240 }, children: [run(F.words, { bold: true })] }),
    new Table({ width: { size: W, type: WidthType.DXA }, columnWidths: [5100, 5100], rows: [new TableRow({ children: [
      sign("Руководитель", o.director, hasImg && path.join(ASSETS, o.dir, "image3.png")), sign("Бухгалтер", o.accountant, hasImg && path.join(ASSETS, o.dir, "image3.png"))] })] }),
    ...(hasImg ? [new Paragraph({ children: [img(path.join(ASSETS, o.dir, "image2.png"), 130)] })] : [para("(печать и подписи — нет образца, добавить вручную)", { italics: true })]),
  ];
  return new Document({ styles: { default: { document: { run: { font: FONT, size: 18 } } } },
    sections: [{ properties: { page: { size: { width: 11906, height: 16838 }, margin: { top: 567, bottom: 567, left: 850, right: 850 } } }, children }] });
}
(async () => { for (const o of orgs) { const p = path.join(OUT, `Счет_шаблон_${o.file}.docx`); fs.writeFileSync(p, await Packer.toBuffer(build(o))); console.log("готов", path.basename(p)); } })();
