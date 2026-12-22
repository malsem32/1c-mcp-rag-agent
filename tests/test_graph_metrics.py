"""Метрики процедур и клоны графа: регрессия на ошибки, найденные при ручной сверке с выгрузкой."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vector.graph import _build_clones, _iter_rls  # noqa: E402
from vector.procs import iter_procs  # noqa: E402


def _chunks(tmp: Path, code: str, path: str = "CommonModules/М/Ext/Module.bsl") -> Path:
    f = tmp / "chunks.jsonl"
    rec = {"payload": {"content_type": "Модуль 1С", "source_path": path, "part": 0}, "text": code}
    f.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    return f


def _procs(code: str, files: dict[str, str] | None = None, path: str = "CommonModules/М/Ext/Module.bsl"):
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        code_dir = tmp / "src"
        for rel, text in (files or {}).items():
            fp = code_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(text, encoding="utf-8")
        got = list(iter_procs(_chunks(tmp, code, path), code_dir if files else None))
    return {p["proc_name"]: p for p in got}


def test_length_stops_at_own_end():
    """Тело не должно захватывать соседние процедуры, даже если склейка потеряла границу."""
    code = "Процедура А()\n\tВозврат;\nКонецПроцедуры\n\n// Б\nПроцедура Б()\n\tСообщить(1);\nКонецПроцедуры\n"
    p = _procs(code)
    assert p["А"]["lines"] == 3
    assert p["Б"]["lines"] == 3


def test_code_lines_exclude_comments_and_blank():
    code = "Процедура А()\n\t// комментарий\n\n\tСообщить(1);\n\t//Сообщить(2);\nКонецПроцедуры\n"
    p = _procs(code)["А"]
    assert p["lines"] == 6
    assert p["code_lines"] == 3  # Процедура, Сообщить, КонецПроцедуры
    assert p["comment_lines"] == 2


def test_queries_count_objects_not_select_keywords():
    q = 'Запрос = Новый Запрос;\nЗапрос.Текст = "ВЫБРАТЬ 1 ПОМЕСТИТЬ А;\n|ВЫБРАТЬ 2 ИЗ А ОБЪЕДИНИТЬ ВСЕ ВЫБРАТЬ 3";\n'
    p = _procs("Процедура А()\n" + q + "КонецПроцедуры\n")["А"]
    assert p["queries"] == 1


def test_query_in_loop_detected_and_background_jobs_ignored():
    code = (
        "Процедура А()\n\tДля Каждого х Из у Цикл\n\t\tРезультат = Запрос.Выполнить();\n\tКонецЦикла;\n"
        "\tЗапрос.Выполнить();\nКонецПроцедуры\n"
        "Процедура Б()\n\tДля Каждого х Из у Цикл\n\t\tФоновыеЗадания.Выполнить(\"М.П\");\n\tКонецЦикла;\nКонецПроцедуры\n"
    )
    p = _procs(code)
    assert p["А"]["loop_queries"] == 1
    assert p["Б"]["loop_queries"] == 0


def test_line_start_points_to_declaration_not_comment_or_directive():
    code = "Перем Х;\n\n// Описание\n&НаСервере\nПроцедура А()\nКонецПроцедуры\n"
    assert _procs(code)["А"]["line_start"] == 5


def test_source_file_preferred_over_chunks_and_approx_flag():
    real = "// шапка\n// ещё\nПроцедура А()\n\tВозврат;\nКонецПроцедуры\n"
    path = "CommonModules/М/Ext/Module.bsl"
    with_file = _procs("Процедура А()\n\tВозврат;\nКонецПроцедуры\n", {path: real}, path)["А"]
    assert with_file["line_start"] == 3 and with_file["approx"] is False
    no_file = _procs("Процедура А()\n\tВозврат;\nКонецПроцедуры\n")["А"]
    assert no_file["approx"] is True


def test_query_smells():
    body = ('Запрос.Текст = "ВЫБРАТЬ *\n|ИЗ Справочник.А КАК А\n|ВНУТРЕННЕЕ СОЕДИНЕНИЕ РегистрНакопления.Р.Остатки() КАК О";\n'
            '// ВЫБРАТЬ * ИЗ закомментировано\n')
    p = _procs("Процедура А()\n" + body + "КонецПроцедуры\n")["А"]
    assert p["smell_star"] == 1 and p["smell_virtual"] == 1


def _lines(n: int, tag: str) -> str:
    return "".join(f"\tПерем{tag}{i} = {i};\n" for i in range(n))


def test_clones_near_duplicates_grouped_and_unrelated_not():
    common = _lines(40, "Общ")
    code = (
        "Процедура Один()\n" + common + "\tСообщить(\"а\");\nКонецПроцедуры\n"
        "Процедура Два()\n" + common + "\tСообщить(\"б\");\nКонецПроцедуры\n"
        "Процедура Чужая()\n" + _lines(40, "Др") + "КонецПроцедуры\n"
    )
    ps = _procs(code)
    sk = {n: (p["sketch"], p["body_hash"], p["code_lines"]) for n, p in ps.items()}
    assert all(v[0] for v in sk.values())
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE clone_groups(group_id INTEGER PRIMARY KEY,size INTEGER,similarity REAL,code_lines INTEGER);"
                      "CREATE TABLE clone_members(group_id INTEGER,proc_id TEXT);")
    _build_clones(con, sk)
    groups = con.execute("SELECT group_id,size FROM clone_groups").fetchall()
    assert len(groups) == 1 and groups[0][1] == 2
    members = {r[0] for r in con.execute("SELECT proc_id FROM clone_members")}
    assert members == {"Один", "Два"}


def test_select_star_from_parameter_table_is_not_a_smell():
    body = 'Запрос.Текст = "Выбрать * Поместить вт Из &ТЗ Как ТЗ;\n|Выбрать * Из Справочник.А";\n'
    p = _procs("Процедура А()\n" + body + "КонецПроцедуры\n")["А"]
    assert p["smell_star"] == 1


def test_nested_subquery_is_detected():
    body = ('Запрос.Текст = "ВЫБРАТЬ А.Ссылка ИЗ Справочник.А КАК А\n'
            '|ГДЕ А.Ссылка В (ВЫБРАТЬ Б.Ссылка ИЗ Справочник.Б КАК Б)\n'
            '|И А.Код В\n|(\n|ВЫБРАТЬ В.Код ИЗ Справочник.В КАК В)";\n// (ВЫБРАТЬ закомментировано\n')
    p = _procs("Процедура А()\n" + body + "КонецПроцедуры\n")["А"]
    assert p["smell_nested"] == 2


def test_rls_conditions_parsed_from_rights_xml():
    xml = (
        "<Rights><object><name>Document.Событие</name>"
        "<right><name>Read</name><value>true</value><restrictionByCondition><condition>"
        "Док ИЗ Документ.Событие КАК Док ГДЕ Док.Ответственный = &amp;ТекущийПользователь</condition></restrictionByCondition></right>"
        "<right><name>Insert</name><value>true</value></right></object>"
        "<object><name>Catalog.А</name><right><name>Read</name><value>false</value>"
        "<restrictionByCondition><condition>X</condition></restrictionByCondition></right></object></Rights>"
    )
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "Rights.xml"
        f.write_text(xml, encoding="utf-8")
        got = list(_iter_rls(f))
    assert len(got) == 1  # право со значением false не в счёт
    obj, right, cond = got[0]
    assert (obj, right) == ("Document.Событие", "Read")
    assert "&ТекущийПользователь" in cond and "&amp;" not in cond


def test_lock_smells():
    code = (
        "Процедура Плохо(Список)\n"
        "\tНачатьТранзакцию();\n"
        "\tДля Каждого С Из Список Цикл\n"
        "\t\tЗапрос = Новый Запрос;\n"
        "\t\tРезультат = Запрос.Выполнить();\n"
        "\t\tБлокировка = Новый БлокировкаДанных;\n"
        "\t\tЭл = Блокировка.Добавить(\"РегистрНакопления.Остатки\");\n"
        "\t\tБлокировка.Заблокировать();\n"
        "\t\tНачатьТранзакцию();\n"
        "\tКонецЦикла;\n"
        "\tЗафиксироватьТранзакцию();\n"
        "\tУстановитьМонопольныйРежим(Истина);\n"
        "КонецПроцедуры\n\n"
        "Процедура Хорошо(Отбор)\n"
        "\tНачатьТранзакцию();\n"
        "\tБлокировка = Новый БлокировкаДанных;\n"
        "\tЭл = Блокировка.Добавить(\"РегистрНакопления.Остатки\");\n"
        "\tЭл.УстановитьЗначение(\"Номенклатура\", Отбор);\n"
        "\tБлокировка.Заблокировать();\n"
        "\tЗафиксироватьТранзакцию();\n"
        "КонецПроцедуры\n"
    )
    p = _procs(code)
    bad, good = p["Плохо"], p["Хорошо"]
    assert bad["lock_loop"] == 1 and bad["tx_loop"] == 1 and bad["tx_query_loop"] == 1
    assert bad["lock_wide"] == 1 and bad["lock_excl"] == 1
    # блокировка с ключом и транзакция вне цикла — не риск
    assert not any(good[k] for k in ("lock_loop", "tx_loop", "tx_query_loop", "lock_wide", "lock_excl"))


def test_store_event_subscription_and_job():
    from vector.graph import _store_event

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE nodes(id TEXT PRIMARY KEY, kind TEXT, label TEXT, path TEXT, line INTEGER)")
    con.execute("CREATE TABLE events(id TEXT PRIMARY KEY, kind TEXT, event TEXT, sources TEXT, handler TEXT, handler_id TEXT, active INTEGER, info TEXT)")
    con.execute("INSERT INTO nodes VALUES('proc:1','procedure','Обраб','CommonModules/Мод/Ext/Module.bsl',5)")
    sub = "<Source><v8:TypeSet>cfg:DocumentObject</v8:TypeSet></Source><Event>BeforeWrite</Event>"
    assert _store_event(con, "s1", "subscription", sub, "Мод", "Обраб") == "proc:1"
    row = con.execute("SELECT event,sources,active FROM events WHERE id='s1'").fetchone()
    assert row == ("BeforeWrite", "DocumentObject", 1)
    job = "<Use>false</Use><RestartCountOnFailure>3</RestartCountOnFailure><RestartIntervalOnFailure>10</RestartIntervalOnFailure>"
    _store_event(con, "j1", "job", job, "Нет", "Такой")
    row = con.execute("SELECT active,handler_id,info FROM events WHERE id='j1'").fetchone()
    assert row[0] == 0 and row[1] is None and "3 раз" in row[2]


def test_diff_builds():
    from vector.graph import _diff_builds

    def make(path, procs, objs):
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE nodes(id TEXT PRIMARY KEY, kind TEXT, label TEXT, path TEXT, line INTEGER)")
        c.execute("CREATE TABLE proc_hash(id TEXT PRIMARY KEY, h INTEGER)")
        for pid, name, line, h in procs:
            c.execute("INSERT INTO nodes VALUES(?,?,?,?,?)", (pid, "procedure", name, "CommonModules/М/Ext/Module.bsl", line))
            c.execute("INSERT INTO proc_hash VALUES(?,?)", (pid, h))
        for o in objs:
            c.execute("INSERT INTO nodes VALUES(?,?,?,?,?)", (f"object:Documents:{o}", "object", o, "", 0))
        c.commit()
        return c

    with tempfile.TemporaryDirectory() as d:
        prev_p, cur_p = Path(d) / "prev.sqlite", Path(d) / "cur.sqlite"
        make(prev_p, [("a1", "А", 1, 10), ("b1", "Б", 20, 5), ("s1", "Своя", 40, 7)], ["Дока"]).close()
        cur = make(cur_p, [("a2", "А", 3, 11), ("c1", "В", 30, 1), ("s2", "Своя", 60, 7)], ["Дока", "Новая"])
        out = _diff_builds(cur, prev_p)
        # А изменилась (хэш разный, строка сдвинулась), Своя только сдвинулась — не изменение
        assert [x["label"] for x in out["procs"]["changed"]] == ["А"]
        assert [x["label"] for x in out["procs"]["added"]] == ["В"] and [x["label"] for x in out["procs"]["removed"]] == ["Б"]
        assert [x["label"] for x in out["objects"]["added"]] == ["Новая"] and out["objects"]["removed_total"] == 0
        cur.close()


def test_query_text_smells():
    from vector.procs import query_smells

    bad = (
        'Запрос.Текст = "ВЫБРАТЬ\n'
        "|\tТ.Ссылка.Контрагент.Родитель.Наименование КАК Х\n"
        "|ИЗ Документ.Д КАК Т\n"
        "|ГДЕ Т.А = 1 ИЛИ Т.Б = 2\n"
        '|\tИ Т.Имя ПОДОБНО ""%аб%""\n'
        "|ОБЪЕДИНИТЬ\n"
        '|ВЫБРАТЬ 1";'
    )
    n_or, n_like, n_union, n_dots = query_smells(bad)
    assert n_or == 1 and n_like == 1 and n_union == 1 and n_dots == 1
    good = (
        'Запрос.Текст = "ВЫБРАТЬ\n'
        "|\tВЫБОР КОГДА Т.А = 1 ИЛИ Т.Б = 2 ТОГДА 1 ИНАЧЕ 0 КОНЕЦ КАК Х,\n"
        "|\tТ.Ссылка.Контрагент КАК К\n"
        "|ИЗ Документ.Д.Товары КАК Т\n"
        "|ГДЕ Т.А = 1\n"
        "|ОБЪЕДИНИТЬ ВСЕ\n"
        '|ВЫБРАТЬ 1";\n'
        "// ВЫБРАТЬ ... ИЛИ"
    )
    assert query_smells(good) == (0, 0, 0, 0)


def test_unused_detection_helpers():
    from vector.graph import _DECL, _STR_IDENT

    assert _DECL.match("Процедура Имя(А) Экспорт") and _DECL.match("&НаСервере Функция Ф()")
    assert not _DECL.match("\tРезультат = Имя(1);")
    assert _STR_IDENT.findall('Оп = Новый ОписаниеОповещения("ОбработатьОтвет", ЭтотОбъект);') == ["ОбработатьОтвет"]


def test_role_findings_and_lockchains():
    from vector.graph import _role_findings

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE nodes(id TEXT PRIMARY KEY, kind TEXT, label TEXT, path TEXT, line INTEGER)")
    con.execute("CREATE TABLE permissions(role_id TEXT, object_id TEXT, right_name TEXT)")
    for i in ("object:Roles:А", "object:Roles:Б", "object:Roles:В"):
        con.execute("INSERT INTO nodes VALUES(?,?,?,?,0)", (i, "object", i.split(":")[2], ""))
    for o in ("Видим", "Сирота"):
        con.execute("INSERT INTO nodes VALUES(?,?,?,?,0)", (f"object:Catalogs:{o}", "object", f"Справочник.{o}", ""))
    for role in ("А", "Б"):  # одинаковые наборы
        con.execute("INSERT INTO permissions VALUES(?,?,?)", (f"object:Roles:{role}", "object:Catalogs:Видим", "Read"))
    con.execute("INSERT INTO permissions VALUES(?,?,?)", ("object:Roles:В", "object:Catalogs:Видим", "Update"))
    r = _role_findings(con, 10)
    assert [d["size"] for d in r["duplicates"]] == [2]
    assert [o["label"] for o in r["orphans"]] == ["Справочник.Сирота"] and r["orphans_total"] == 1
    assert r["broad"][0]["objects"] == 1


def test_full_text_and_module_body_reach_graph():
    """Вызовы дальше BODY_MAX и из кода вне процедур не должны теряться (раньше такие функции считались неиспользуемыми)."""
    long = "".join(f"\tПеременная{i} = {i};\n" for i in range(600))
    code = ("Процедура Длинная()\n" + long + "\tДальняя();\nКонецПроцедуры\n\n"
            "Функция Дальняя()\n\tВозврат 1;\nКонецФункции\n\n"
            "Значение = ИзИнициализации();\n")
    p = _procs(code)["Длинная"]
    assert p["truncated"] and "Дальняя();" not in p["text"]
    assert "Дальняя();" in p["full_text"]
    assert "ИзИнициализации()" in p["module_body"] and "Дальняя();" not in p["module_body"]


@pytest.mark.parametrize("phrase,kind", [
    ("где в коде используется реквизит Ответственный документа Х", "usage"),
    ("что сломается если изменить функцию ПолучитьЧтоТо", "impact"),
    ("какие роли могут удалять документ Х", "rights"),
    ("покажи формы документа Событие", "forms"),
    ("найди неиспользуемые процедуры", "unused"),
    ("продажи по клиентам за 2016", ""),
    ("какие реквизиты у документа Х", ""),
    ("почему не заполнился склад", ""),
    ("пользователи ждут при проведении", ""),
    ("покажи события формы документа Х", ""),
    ("как заполняется реквизит Организация в документе Х", ""),
    ("какие формы у справочника Х", ""),
])
def test_guess_graph_kind(phrase, kind):
    from tools.graph_tools import guess_kind

    assert guess_kind(phrase) == kind


def test_analyzer_access_helpers():
    import base64

    from main import _auth_ok, _host_allowed

    assert _host_allowed("127.0.0.1:8100") and _host_allowed("192.168.1.5:8100") and _host_allowed("localhost") and _host_allowed("[::1]:8100")
    assert not _host_allowed("evil.example:8100")
    basic = "Basic " + base64.b64encode("x:секрет".encode()).decode()
    assert _auth_ok(basic, "секрет") and _auth_ok("Bearer abc", "abc")
    assert not _auth_ok("Bearer abd", "abc") and not _auth_ok("", "abc") and not _auth_ok("Basic ???", "abc")


def test_search_order_overlap_and_tool_errors():
    from fastmcp.exceptions import ToolError

    from main import _raise_if_failed
    from vector.catalog import _overlap_len, code_matches_first

    got = [m["path"] for m in code_matches_first([{"path": "Subsystems/П.xml"}, {"path": "A/Module.bsl"}, {"path": "B/Module.bsl"}])]
    assert got == ["A/Module.bsl", "B/Module.bsl", "Subsystems/П.xml"]
    tail = "\tЗначениеПеременной = Истина;"
    assert _overlap_len("x\n" * 5000 + tail, tail + "\n\tДальше();") == len(tail)
    for bad in ({"ok": False, "error": "x"}, {"error": "x"}):
        with pytest.raises(ToolError):
            _raise_if_failed(bad, bad)
    for fine in ({"ok": True}, {"ok": False, "need_clarification": True, "error": "что именно?"}, {"matches": []}):
        _raise_if_failed(fine, fine)


def test_slim_tabular_sections():
    from tools.uni.structure import slim_tabular

    cols = [{"name": "Номенклатура", "synonym": "Номенклатура", "type": "СправочникСсылка.Номенклатура"}]
    res = {"full_name": "Документ.Х", "tabular_sections": [{"name": "Товары", "attributes": cols}, {"name": "Услуги", "attributes": cols}]}
    short = slim_tabular(res)
    assert short["tabular_sections"][0]["columns"] == "Номенклатура" and "tabular_sections_note" in short
    named = slim_tabular(res, phrase="типы колонок табличной части услуги документа Х")["tabular_sections"]
    assert "columns" in named[0] and named[1]["attributes"][0].endswith("СправочникСсылка.Номенклатура")
    assert [t["name"] for t in slim_tabular(res, section="товары")["tabular_sections"]] == ["Товары"]
    assert "нет" in slim_tabular(res, section="Х")["tabular_sections_note"]


def test_manager_and_method_call_patterns():
    from vector.graph import _MANAGER_CALL, _MANAGERS, _METHOD

    code = "А = Документы.ЗаказПокупателя.ПолучитьСумму(Ссылка); Объект.Пересчитать(); Х = Модуль.Свойство.Добавить();"
    calls = [c for c in _MANAGER_CALL.findall(code) if c[0].casefold() in _MANAGERS]
    assert calls == [("Документы", "ЗаказПокупателя", "ПолучитьСумму")]
    assert _METHOD.findall(code) == ["ПолучитьСумму", "Пересчитать", "Добавить"]


def test_outdated_warning(tmp_path):
    import os

    from vector.graph import graph_path, outdated

    dump, chunks = tmp_path / "Configuration.xml", tmp_path / "chunks.jsonl"
    dump.write_text("x")
    chunks.write_text("x")
    cfg = {"paths": {"code_dir": str(tmp_path), "knowledge_dir": str(tmp_path)}, "qdrant": {"chunks_jsonl": str(chunks)}}
    os.utime(dump, (1000, 1000))
    os.utime(chunks, (2000, 2000))
    assert outdated(cfg) == "" or graph_path(cfg).is_file()
    os.utime(dump, (3000, 3000))
    assert "переиндексируйте" in outdated(cfg)
    assert outdated({}) == ""
