# -*- coding: utf-8 -*-
"""Отчёты: стандартные реквизиты из выгрузки, слова-объекты, вызовы процедур. Без базы и Qdrant."""

import tools.proc_index as pi
from tools.object_detail import _standard_attributes
from tools.report_intent import detect_report_intent
from tools.uni.reports import _object_words


def test_document_date_and_number_come_from_platform():
    names = [a["name"] for a in _standard_attributes("Документ", "Тест", "<NumberLength>11</NumberLength>")]
    assert {"Дата", "Номер", "Проведен", "Ссылка"} <= set(names)


def test_object_words_drop_period_measures_and_breakdown():
    assert _object_words("сумма заказов поставщикам за 2026 по контрагентам", "за 2026") == "заказов поставщикам"
    assert _object_words("топ 10 покупателей за 2025", "за 2025") == "покупателей"
    assert _object_words("документы по контрагенту Ромашка за 2026", "за 2026", "ромашка") == ""


def test_last_n_is_a_list_and_number_is_not_an_object():
    last = detect_report_intent("последние 5 реализаций")
    assert last["last_n"] == 5 and last["list_existing"]
    assert detect_report_intent("продажи за последние 3 месяца")["last_n"] == 0
    assert "10" not in detect_report_intent("топ 10 покупателей за 2025")["search_query"].split()


def _index(monkeypatch, path, text):
    row = {"source_path": path, "text": text, "proc_names": ["Считать"], "object_name": "Х"}
    monkeypatch.setattr("vector.catalog._scroll_payload", lambda *a, **k: [row])
    monkeypatch.setattr("vector.catalog.get_qdrant", lambda *a, **k: None)
    monkeypatch.setattr("vector.catalog.collection_name", lambda *a, **k: "code")


def test_calls_skip_comments_and_see_own_module(monkeypatch):
    text = "Функция Считать(А)\n Возврат 1;\nКонецФункции // Считать()\nБ = Считать(2); // тут\nВ = Другой.Считать(3);"
    _index(monkeypatch, "CommonModules/Учет/Ext/Module.bsl", text)
    sites, total = pi.find_call_sites("Считать", "Учет")
    assert total == 1 and sites[0]["snippet"].startswith("Б =")


def test_signature_after_blank_line_and_on_two_lines(monkeypatch):
    _index(monkeypatch, "CommonModules/Учет/Ext/Module.bsl", "\n\nФункция Считать(А,\n\tБ = \")\") Экспорт\n")
    d = pi.find_definitions("Считать", "Учет")[0]
    assert d["export"] and d["signature"].startswith("Функция Считать(А, Б") and d["line_in_chunk"] == 3
