import sqlite3

from app.invoice_max import match_managers, phone_of_contact

VCF = "BEGIN:VCARD\nVERSION:3.0\nTEL;TYPE=cell:79213846380\nFN:Ульяна\nEND:VCARD"


def att(uid=15, vcf=VCF):
    return {"type": "contact", "payload": {"vcf_info": vcf, "max_info": {"user_id": uid, "first_name": "Ульяна"}}}


def test_own_contact_gives_last_10_digits():
    assert phone_of_contact(att(15), 15) == ("9213846380", "")
    assert phone_of_contact(att(15, "TEL:+7 (921) 384-63-80"), 15)[0] == "9213846380"


def test_foreign_or_unverifiable_contact_rejected():
    assert phone_of_contact(att(99), 15)[0] is None                 # пересланный чужой контакт
    assert phone_of_contact({"type": "contact", "payload": {"vcf_info": VCF}}, 15)[0] is None   # нет max_info
    assert phone_of_contact(att(15, "FN:без номера"), 15)[0] is None


def make_db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE managers (vats_login TEXT, display_name TEXT, phone TEXT, active INT, is_demo INT)")
    c.executemany("INSERT INTO managers VALUES (?,?,?,?,0)", [
        ("плотникова", "Плотникова Ульяна", "9213846380", 1), ("воронков", "Воронков Е", "9210926799", 1),
        ("мущенко", "Мущенко О", "+7 921 092-67-99", 1), ("ладкин", "Ладкин А", "9991177700", 0)])
    return c


def test_match_unique_ambiguous_missing_and_inactive():
    c = make_db()
    assert match_managers(c, "9213846380") == [("плотникова", "Плотникова Ульяна")]
    assert len(match_managers(c, "9210926799")) == 2               # один номер у двоих — автоматически не подключаем
    assert match_managers(c, "9000000000") == []
    assert match_managers(c, "9991177700") == []                    # уволенный не подключается
