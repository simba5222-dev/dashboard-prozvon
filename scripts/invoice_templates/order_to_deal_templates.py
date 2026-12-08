"""Договоры-заявки CRM: поля заявки → поля сделки (07.12.2026). Файлы шаблонов скачиваются из CRM, правится только текст полей,
остальное (вёрстка, реквизиты, печать) не трогаем.
  python3 order_to_deal_templates.py ВХОД.docx ВЫХОД.docx
Поле, разбитое Word по нескольким кускам текста, склеивается в первый кусок; остальные куски обрезаются."""
import re, sys, zipfile

MAP = {
    "{{Заявка:ID}}": "{{Сделка:№}}",
    "{{Заявка:Дата создания}}": "{{Сделка:Дата создания}}",
    "{{Заявка:Адрес объекта}}": "{{Сделка:Адрес объекта}}",
    "{{Заявка:Начало работ}}": "{{Сделка:Начало работ}}",
    "{{Заявка:Тип транспорта}}": "{{Сделка:Тип транспорта}}",
    "{{Заявка:Ц наша}}": "{{Сделка:Ставка З}}",
}
T = re.compile(r"(<w:t(?: [^>]*)?>)([^<]*)(</w:t>)")


def fix_paragraph(p: str) -> str:
    ts = list(T.finditer(p))
    texts = [m.group(2) for m in ts]
    full = "".join(texts)
    if "{{Заявка:" not in full:
        return p
    starts, pos = [], 0
    for t in texts:
        starts.append(pos); pos += len(t)
    # простой надёжный путь: пересобираем текст каждого run по символам с пометкой, какому полю принадлежит символ
    owner = [None] * len(full)
    for m in re.finditer(r"\{\{[^{}]+\}\}", full):
        if m.group(0) in MAP:
            for k in range(*m.span()):
                owner[k] = m.span()
    out_texts = []
    done = set()
    for i, t in enumerate(texts):
        buf = []
        for j, ch in enumerate(t):
            o = owner[starts[i] + j]
            if o is None:
                buf.append(ch)
            elif o not in done:
                done.add(o)
                buf.append(MAP[full[o[0]:o[1]]])
        out_texts.append("".join(buf))
    res, last = [], 0
    for m, nt in zip(ts, out_texts):
        res.append(p[last:m.start()]); res.append(m.group(1) + nt + m.group(3)); last = m.end()
    res.append(p[last:])
    return "".join(res)


def convert(src: str, dst: str) -> list[str]:
    zin = zipfile.ZipFile(src)
    left = []
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                x = data.decode("utf-8")
                x = re.sub(r"<w:p[ >].*?</w:p>", lambda m: fix_paragraph(m.group(0)), x, flags=re.S)
                data = x.encode("utf-8")
                plain = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", x))
                left = sorted(set(re.findall(r"\{\{Заявка:[^{}]+\}\}", plain)))
            zout.writestr(item, data)
    return left


if __name__ == "__main__":
    print("осталось полей заявки:", convert(sys.argv[1], sys.argv[2]) or "нет")
