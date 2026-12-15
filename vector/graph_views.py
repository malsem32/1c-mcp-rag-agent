"""Статическое представление форм из выгрузки текущей конфигурации."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from vector.graph import graph_path


def _object_dir(cfg: dict, object_id: str) -> Path | None:
    parts = object_id.split(":", 2)
    if len(parts) != 3 or parts[0] != "object":
        return None
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        if not con.execute("SELECT 1 FROM nodes WHERE id=? AND kind='object'", (object_id,)).fetchone():
            return None
    raw = (cfg.get("paths") or {}).get("code_dir") or ""
    root = Path(raw)
    if not raw or not root.is_dir():
        return None
    obj = (root / parts[1] / parts[2]).resolve()
    if not obj.is_relative_to(root.resolve()) or not obj.is_dir():
        return None
    return obj


def forms(cfg: dict, object_id: str, name: str = "") -> dict:
    obj = _object_dir(cfg, object_id)
    if obj is None:
        return {"ok": False, "error": "Объект не найден в графе или выгрузке"}
    folder = obj / "Forms"
    names = sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []
    if not name:
        return {"ok": True, "forms": names}
    if name not in names:
        return {"ok": False, "error": "Форма не найдена"}
    from tools.form_info import load_form_layout

    layout = load_form_layout(obj, name, with_geometry=True)
    if layout.get("error"):
        return {"ok": False, **layout}
    return {"ok": True, "name": name, "title": layout.get("title") or name,
            "kind": layout.get("kind") or "",
            "elements": (layout.get("elements") or [])[:1000],
            "pages": (layout.get("pages") or [])[:80],
            "buttons": (layout.get("buttons") or [])[:100],
            "truncated": len(layout.get("elements") or []) > 1000}


_REG_FOLDER = {"AccumulationRegister": "AccumulationRegisters", "InformationRegister": "InformationRegisters",
               "AccountingRegister": "AccountingRegisters", "CalculationRegister": "CalculationRegisters"}
_REG_REF = re.compile(r"<(?:xr:)?Item[^>]*>\s*(AccumulationRegister|InformationRegister|AccountingRegister|CalculationRegister)\.([^<\s]+)\s*</(?:xr:)?Item>")
_MOVE_REF = re.compile(r"(?i)\bДвижения\s*\.\s*([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)")


def _dump_root(cfg: dict) -> Path | None:
    raw = (cfg.get("paths") or {}).get("code_dir") or ""
    root = Path(raw)
    return root if raw and root.is_dir() else None


def movements(cfg: dict, node_id: str) -> dict:
    """Документ → регистры из RegisterRecords и их упоминание в модуле объекта; регистр → документы, которые в него пишут."""
    parts = node_id.split(":", 2)
    root = _dump_root(cfg)
    if len(parts) != 3 or parts[0] != "object" or root is None:
        return {"ok": False, "error": "Объект не найден в выгрузке"}
    folder, name = parts[1], parts[2]
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        has = lambda i: con.execute("SELECT 1 FROM nodes WHERE id=?", (i,)).fetchone() is not None
        if folder == "Documents":
            xml = root / "Documents" / f"{name}.xml"
            if not xml.is_file():
                return {"ok": False, "error": "Файл документа не найден в выгрузке"}
            declared = list(dict.fromkeys(_REG_REF.findall(xml.read_text(encoding="utf-8", errors="replace"))))
            code: dict[str, tuple[int, int]] = {}
            mod = root / "Documents" / name / "Ext" / "ObjectModule.bsl"
            if mod.is_file():
                for no, line in enumerate(mod.read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
                    if line.lstrip().startswith("//"):
                        continue
                    for m in _MOVE_REF.finditer(line):
                        cnt, first = code.get(m.group(1).casefold(), (0, no))
                        code[m.group(1).casefold()] = (cnt + 1, first)
            items = []
            for kind, reg in declared:
                cnt, first = code.get(reg.casefold(), (0, 0))
                rid = f"object:{_REG_FOLDER[kind]}:{reg}"
                items.append({"id": rid if has(rid) else "", "label": reg, "kind": _REG_FOLDER[kind], "in_module": cnt, "line": first})
            return {"ok": True, "mode": "document", "items": items, "module": mod.is_file(),
                    "note": "«Заполняется в модуле» считается по тексту модуля объекта; движения, которые формируются в других модулях (общие модули проведения, менеджер), здесь не видны."}
        if folder in _REG_FOLDER.values():
            kind = next(k for k, v in _REG_FOLDER.items() if v == folder)
            items = []
            ddir = root / "Documents"
            for xml in sorted(ddir.glob("*.xml")) if ddir.is_dir() else ():
                if any(k == kind and r == name for k, r in _REG_REF.findall(xml.read_text(encoding="utf-8", errors="replace"))):
                    did = f"object:Documents:{xml.stem}"
                    items.append({"id": did if has(did) else "", "label": xml.stem, "kind": "Documents"})
            return {"ok": True, "mode": "register", "items": items}
    return {"ok": True, "mode": "none", "items": []}


# платформенные имена: папка выгрузки → тип в Rights.xml, стандартные реквизиты → русские имена
_RIGHTS_TYPE = {"Documents": "Document", "Catalogs": "Catalog", "InformationRegisters": "InformationRegister",
                "AccumulationRegisters": "AccumulationRegister", "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
                "ChartsOfAccounts": "ChartOfAccounts", "ExchangePlans": "ExchangePlan", "Tasks": "Task",
                "BusinessProcesses": "BusinessProcess", "DataProcessors": "DataProcessor", "Reports": "Report"}
_STD_ATTR = {"Number": "Номер", "Date": "Дата", "Posted": "Проведен", "Ref": "Ссылка", "DeletionMark": "ПометкаУдаления",
             "Description": "Наименование", "Code": "Код", "Owner": "Владелец", "Parent": "Родитель", "IsFolder": "ЭтоГруппа"}


def form_role(cfg: dict, object_id: str, role_id: str) -> dict:
    """Явные права роли на объект, реквизиты и табличные части (в Rights.xml записаны только отклонения)."""
    op, rp = object_id.split(":", 2), role_id.split(":", 2)
    root = _dump_root(cfg)
    if len(op) != 3 or len(rp) != 3 or rp[1] != "Roles" or root is None or op[1] not in _RIGHTS_TYPE:
        return {"ok": False, "error": "Для этого объекта права по реквизитам не определяются"}
    rf = root / "Roles" / rp[2] / "Ext" / "Rights.xml"
    if not rf.is_file():
        return {"ok": False, "error": "У роли нет файла прав в выгрузке"}
    base = f"{_RIGHTS_TYPE[op[1]]}.{op[2]}"
    obj: dict[str, bool] = {}
    attrs: dict[str, dict[str, bool]] = {}
    tsec: dict[str, dict[str, bool]] = {}
    text = rf.read_text(encoding="utf-8-sig", errors="replace")
    for m in re.finditer(r"<object>\s*<name>([^<]+)</name>(.*?)</object>", text, re.S):
        name = m.group(1)
        if name != base and not name.startswith(base + "."):
            continue
        rights = {r: v.lower() == "true" for r, v in re.findall(r"<right>\s*<name>([^<]+)</name>\s*<value>([^<]+)</value>", m.group(2))}
        rest = name[len(base):].lstrip(".").split(".")
        if rest == [""]:
            obj = rights
        elif rest[0] in ("Attribute", "StandardAttribute") and len(rest) == 2:
            key = _STD_ATTR.get(rest[1], rest[1]) if rest[0] == "StandardAttribute" else rest[1]
            attrs.setdefault(key, {}).update(rights)
        elif rest[0] == "TabularSection" and len(rest) == 2:
            tsec.setdefault(rest[1], {}).update(rights)
    return {"ok": True, "role": rp[2], "object": obj, "has_block": bool(obj), "attrs": attrs, "tsec": tsec}


_FOLDER_RU_PLURAL = {"Documents": "Документы", "Catalogs": "Справочники", "InformationRegisters": "РегистрыСведений",
                     "AccumulationRegisters": "РегистрыНакопления", "ChartsOfCharacteristicTypes": "ПланыВидовХарактеристик",
                     "ChartsOfAccounts": "ПланыСчетов", "ExchangePlans": "ПланыОбмена", "BusinessProcesses": "БизнесПроцессы", "Tasks": "Задачи"}
_ATTR_FOLDERS = ("Documents", "Catalogs", "ChartsOfCharacteristicTypes", "ChartsOfAccounts", "ExchangePlans", "BusinessProcesses", "Tasks")
_USAGE_FILES: dict[tuple[str, str], list[Path]] = {}
_PROC_DECL = re.compile(r"(?i)^\s*(?:&\S+\s+)?(?:Процедура|Функция)\s+([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)")


def attrs_list(cfg: dict, object_id: str) -> dict:
    parts = object_id.split(":", 2)
    obj = _object_dir(cfg, object_id)
    if obj is None or parts[1] not in _ATTR_FOLDERS:
        return {"ok": True, "attrs": []}
    from tools.form_info import object_attributes

    # object_attributes добавляет стандартные реквизиты всех видов объектов — оставляем только свои
    own = {"Documents": {"Номер", "Дата", "Проведен", "ПометкаУдаления", "Ссылка"},
           "Catalogs": {"Код", "Наименование", "Родитель", "Владелец", "ЭтоГруппа", "ПометкаУдаления", "Ссылка"}}.get(parts[1])
    every = {"Номер", "Дата", "Проведен", "ПометкаУдаления", "Ссылка", "Код", "Наименование", "Родитель", "Владелец", "ЭтоГруппа"}
    return {"ok": True, "attrs": [{"name": k, "synonym": (v or {}).get("synonym", "")} for k, v in object_attributes(obj).items()
                                  if own is None or k not in every or k in own]}


def _usage_files(cfg: dict, object_id: str, root: Path) -> list[Path]:
    key = (str(root), object_id)
    if key in _USAGE_FILES:
        return _USAGE_FILES[key]
    _, folder, name = object_id.split(":", 2)
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        row = con.execute("SELECT label FROM nodes WHERE id=?", (object_id,)).fetchone()
    ru_kind = (row[0] if row else "").split(".", 1)[0]
    tokens = [t.casefold() for t in (f"{ru_kind}.{name}", f"{_FOLDER_RU_PLURAL.get(folder, folder)}.{name}", f"{folder[:-1]}.{name}") if t and not t.startswith(".")]
    own = root / folder / name
    files = [f for f in own.rglob("*.bsl")] if own.is_dir() else []
    seen = {f.resolve() for f in files}
    for f in root.rglob("*.bsl"):
        if f.resolve() in seen:
            continue
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace").casefold()
        except OSError:
            continue
        if any(t in text for t in tokens):
            files.append(f)
    _USAGE_FILES[key] = files
    return files


def attr_usage(cfg: dict, object_id: str, attr: str, limit: int = 200) -> dict:
    """Где в коде встречается обращение «.Реквизит» — в модулях самого объекта и в модулях, которые ссылаются на объект."""
    root = _dump_root(cfg)
    obj = _object_dir(cfg, object_id)
    if root is None or obj is None or not re.fullmatch(r"[\wА-Яа-яЁё]+", attr or ""):
        return {"ok": False, "error": "Объект или реквизит не найден"}
    pat = re.compile(r"\.\s*" + re.escape(attr) + r"(?![\wА-Яа-яЁё])", re.I)
    hits, scanned = [], 0
    for f in _usage_files(cfg, object_id, root):
        try:
            lines = f.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        scanned += 1
        proc = ""
        for no, line in enumerate(lines, 1):
            m = _PROC_DECL.match(line)
            if m:
                proc = m.group(1)
            code = line.split("//", 1)[0]
            if pat.search(code):
                hits.append({"file": f.relative_to(root).as_posix(), "line": no, "proc": proc, "text": line.strip()[:160]})
                if len(hits) >= limit:
                    return {"ok": True, "hits": hits, "scanned": scanned, "truncated": True, "note": _USAGE_NOTE}
    return {"ok": True, "hits": hits, "scanned": scanned, "truncated": False, "note": _USAGE_NOTE}


_USAGE_NOTE = ("Поиск по тексту «.Имя» в модулях объекта и в модулях, где упомянут сам объект. Обычные формы из Form.bin не просматриваются; "
               "для распространённых имён возможны лишние совпадения с другими объектами.")


def passport(cfg: dict, object_id: str) -> dict:
    """Паспорт объекта в Markdown: реквизиты, формы, роли, события, движения, крупные функции."""
    from vector.graph import events as _events, rights as _rights

    parts = object_id.split(":", 2)
    obj = _object_dir(cfg, object_id)
    if obj is None:
        return {"ok": False, "error": "Объект не найден в графе или выгрузке"}
    folder, name = parts[1], parts[2]
    out: list[str] = []
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        label = (con.execute("SELECT label FROM nodes WHERE id=?", (object_id,)).fetchone() or [name])[0]
        edges = con.execute("SELECT count(*) FROM edges WHERE src=? OR dst=?", (object_id, object_id)).fetchone()[0]
        big = con.execute("SELECT n.label,n.path,n.line,m.code_lines,m.queries,m.loop_queries FROM nodes n JOIN procedure_metrics m ON m.id=n.id "
                          "WHERE n.kind='procedure' AND n.path LIKE ? ORDER BY m.code_lines DESC LIMIT 8", (f"{folder}/{name}/%",)).fetchall()
    out += [f"# {label}", "", f"Связей в графе: {edges}", ""]
    attrs = attrs_list(cfg, object_id)["attrs"]
    if attrs:
        out += ["## Реквизиты", ""] + [f"- {a['name']}" + (f" — {a['synonym']}" if a["synonym"] else "") for a in attrs[:60]]
        out += ([f"- … и ещё {len(attrs) - 60}"] if len(attrs) > 60 else []) + [""]
    fl = forms(cfg, object_id)
    if fl.get("ok") and fl.get("forms"):
        out += ["## Формы", ""] + [f"- {n}" for n in fl["forms"]] + [""]
    r = _rights(cfg, object_id, "", 0, 500)
    if r.get("ok") and r.get("mode") == "object" and r.get("items"):
        out += ["## Роли с правами на объект", ""]
        for it in r["items"][:40]:
            rls = f" (RLS: {', '.join(sorted(it['rls']))})" if it.get("rls") else ""
            out.append(f"- {it['label']}: {len(it['rights'])} прав{rls}")
        out.append("")
    ev = _events(cfg, object_id)
    if ev.get("ok") and ev.get("mode") == "object" and ev.get("items"):
        out += ["## Подписки на события", ""] + [f"- {e['event']}: {e['label'].split(' · ')[0]} → {e['handler'] or 'обработчик не найден'}" for e in ev["items"]] + [""]
    mv = movements(cfg, object_id)
    if mv.get("ok") and mv.get("mode") in ("document", "register") and mv.get("items"):
        out += ["## " + ("Движения по регистрам" if mv["mode"] == "document" else "Документы, пишущие в регистр"), ""]
        for it in mv["items"]:
            out.append(f"- {it['label']}" + (f" (в модуле: {it['in_module']})" if mv["mode"] == "document" and it.get("in_module") else ""))
        out.append("")
    if big:
        out += ["## Крупные функции в модулях объекта", ""]
        for lbl, pth, ln, cl, q, lq in big:
            out.append(f"- {lbl} — {cl} строк кода, запросов {q}" + (f", запрос в цикле ×{lq}" if lq else "") + f" ({pth}:{ln})")
        out.append("")
    out.append("_Составлено анализатором 1С по выгрузке конфигурации; данные статические._")
    return {"ok": True, "name": f"{name}.md", "text": "\n".join(out)}
