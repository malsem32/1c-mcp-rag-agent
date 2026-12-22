"""MCP-инструмент code_graph: ответы из графа связей (те же данные, что в веб-интерфейсе «Анализатор 1С»)."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from typing import Any

KINDS = {
    "usage": "где в коде используется реквизит объекта",
    "impact": "что затронет изменение процедуры или объекта",
    "callers": "кто вызывает процедуру, цепочки до точек входа",
    "rights": "какие роли имеют права на объект (с RLS)",
    "events": "подписки на события и регламентные задания",
    "forms": "список форм объекта",
    "unused": "кандидаты в неиспользуемые процедуры",
    "problems": "проблемные запросы в коде",
    "passport": "сводка по объекту",
}

_RIGHT_WORDS = (("удал", "Delete"), ("измен", "Update"), ("редактир", "Update"), ("распровод", "UndoPosting"),
                ("провод", "Posting"), ("добавл", "Insert"), ("созда", "Insert"), ("чит", "Read"), ("чтен", "Read"), ("видет", "View"))


def guess_kind(phrase: str) -> str:
    pl = (phrase or "").lower().replace("ё", "е")
    if re.search(r"где\s[^?]{0,40}(?:использу|заполня|чита|обраща)\w*\s[^?]{0,20}реквизит|использовани\w+\s+реквизит|реквизит\w*\s[^?]{0,60}(?:где|в\s+каком\s+коде)\s+использу", pl):
        return "usage"
    if re.search(r"что\s+(?:сломается|затронет|затронется|пострадает)|на\s+что\s+(?:по)?влия\w+\s+(?:изменени|правк)|влияни\w+\s+(?:правки|изменени)|если\s+(?:изменить|поменять|переписать)\s+(?:функци|процедур|метод)", pl):
        return "impact"
    if re.search(r"неиспольз\w+\s+(?:код|процедур|функци)|мертв\w+\s+код|(?:процедур|функци)\w*[^?]{0,20}(?:нигде\s+)?не\s+(?:вызыва|используют)", pl):
        return "unused"
    if re.search(r"проблемн\w+\s+запрос|плох\w+\s+запрос", pl):
        return "problems"
    if re.search(r"(?:какие|каких|у\s+каких|кто)\s[^?]{0,30}(?:рол\w+|может|могут)[^?]{0,40}(?:удал|измен|редактир|чит|чтен|провод|добавл|созда)", pl) or re.search(r"рол\w+[^?]{0,30}прав\w*\s+на\s", pl):
        return "rights"
    if re.search(r"(?:покажи|список)\s+(?:все\s+)?форм\w*\s+(?:у\s+|есть\s+у\s+)?(?:документ|справочник|обработк|отчет|регистр|объект)", pl) and not re.search(r"команд|кнопк|обработчик|печатн", pl):
        return "forms"
    return ""


_FOLDERS = {"Документ": "Documents", "Справочник": "Catalogs", "РегистрСведений": "InformationRegisters",
            "РегистрНакопления": "AccumulationRegisters", "РегистрБухгалтерии": "AccountingRegisters",
            "РегистрРасчета": "CalculationRegisters", "ПланВидовХарактеристик": "ChartsOfCharacteristicTypes",
            "ПланСчетов": "ChartsOfAccounts", "ПланОбмена": "ExchangePlans", "БизнесПроцесс": "BusinessProcesses",
            "Задача": "Tasks", "Отчет": "Reports", "Обработка": "DataProcessors", "Перечисление": "Enums",
            "Константа": "Constants", "ОбщийМодуль": "CommonModules", "Роль": "Roles"}


def resolve_object(phrase: str) -> tuple[str, str]:
    """(full_name, id узла графа) — только уверенное совпадение из каталога этой выгрузки."""
    from tools.name_match import resolve_object_full_name

    full = resolve_object_full_name(phrase, strict=True)
    if "." not in full:
        return "", ""
    cls, name = full.split(".", 1)
    folder = _FOLDERS.get(cls)
    return (full, f"object:{folder}:{name}") if folder else (full, "")


def _procedures(cfg: dict, phrase: str, full_name: str = "") -> list[dict]:
    """Процедуры графа, имя которых названо во фразе."""
    from vector.graph import graph_path

    names = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]{3,}", phrase or "") if re.search(r"[a-zа-яё_][A-ZА-ЯЁ]|_", w)]
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        for name in sorted(names, key=len, reverse=True):
            rows = con.execute("SELECT id,label,path,line FROM nodes WHERE kind='procedure' AND label=? ORDER BY path", (name,)).fetchall()
            if rows:
                obj = (full_name or resolve_object(phrase)[0]).split(".", 1)[-1]
                own = [r for r in rows if obj and f"/{obj}/" in r[2]]
                return [dict(zip(("id", "name", "path", "line"), r)) for r in (own or rows)[:12]]
    return []


def _need(what: str, options: list | None = None) -> dict:
    out: dict[str, Any] = {"ok": False, "need_clarification": True, "error": what}
    if options:
        out["options"] = options
    return out


def code_graph(request: str = "", kind: str = "", full_name: str = "", procedure: str = "", attribute: str = "", limit: int = 30) -> dict:
    """Единая точка для вопросов по связям конфигурации."""
    from config import load_config
    from vector import graph as G
    from vector import graph_views as V

    cfg = load_config()
    if not G.graph_path(cfg).is_file():
        return {"ok": False, "error": "Граф связей ещё не построен: веб-интерфейс /graph → «Перестроить индекс»."}
    phrase = (request or "").strip()
    kind = (kind or "").strip().lower() or guess_kind(phrase)
    if kind not in KINDS:
        return _need("Не понял, что показать. Передай kind.", [f"{k} — {v}" for k, v in KINDS.items()])
    limit = min(max(int(limit or 30), 1), 200)

    if kind == "unused":
        r = G.findings(cfg, "unused", 0, limit)
        return {**r, "note": "Кандидаты: имя нигде не вызывается и не передаётся строкой. Формы и команды не проверялись; вызовы через Выполнить()/Вычислить() не видны. Перед удалением проверь."}
    if kind == "problems":
        return G.findings(cfg, "heavy_queries", 0, limit)

    full, oid = resolve_object(full_name or phrase)

    if kind in ("impact", "callers"):
        procs = _procedures(cfg, procedure or phrase, full_name)
        if len(procs) > 1:
            return _need("Процедура с таким именем есть в нескольких модулях — уточни объект или модуль.", procs)
        if procs:
            target = procs[0]
            if kind == "callers":
                return {**G.lockchains(cfg, target["id"], limit=limit), "procedure": target}
            r = G.impact(cfg, target["id"], limit=limit)
            r.pop("origin", None)
            return {**r, "procedure": target}
        if kind == "impact" and oid:
            r = G.impact(cfg, oid, limit=limit)
            r.pop("origin", None)
            return {**r, "full_name": full}
        return _need("Назови процедуру (точное имя) или объект.")

    if not oid:
        return _need("Не нашёл объект по фразе. Передай full_name (Документ.Имя) из resolve_object.")

    if kind == "usage":
        attrs = V.attrs_list(cfg, oid).get("attrs") or []
        if attribute:
            found = [a["name"] for a in attrs if a["name"].casefold() == attribute.casefold()]
        else:
            words = {w.casefold() for w in re.findall(r"[\wА-Яа-яЁё]+", phrase)}
            found = [a["name"] for a in attrs if a["name"].casefold() in words]
        name = max(found, key=len) if found else attribute
        if not name:
            return _need(f"Какой реквизит объекта {full}?", [a["name"] for a in attrs[:80]])
        r = V.attr_usage(cfg, oid, name, limit)
        return {**r, "full_name": full, "attribute": name, "declared": bool(found)}
    if kind == "rights":
        r = G.rights(cfg, oid, "", 0, 500)
        if not r.get("ok"):
            return r
        pl = phrase.lower().replace("ё", "е")
        right = next((v for k, v in _RIGHT_WORDS if k in pl), "")
        items = [{"role": i["label"], "rights": i["rights"], **({"rls": i["rls"]} if i["rls"] else {})}
                 for i in r["items"] if not right or right in i["rights"]]
        return {"ok": True, "full_name": full, "right": right or "любое", "total": len(items), "roles": items[:max(limit, 100)],
                "note": "Права из ролей выгрузки. Какие роли назначены конкретному пользователю, по выгрузке не видно."}
    if kind == "events":
        return {**G.events(cfg, oid), "full_name": full}
    if kind == "forms":
        return {**V.forms(cfg, oid), "full_name": full,
                "prefer": "Состав конкретной формы: describe_object(full_name=…, form_name=…)."}
    return {**V.passport(cfg, oid), "full_name": full}
