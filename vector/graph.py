"""Локальный граф связей выгрузки 1С. Источник — JSONL текущей конфигурации."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import html
import json
from contextlib import closing
from pathlib import Path

from vector.procs import iter_procs
from tools.object_catalog import _FOLDER_PREFIX
from tools.roles_access import _RIGHTS_TYPE_RU, _iter_object_blocks
from tools.event_subscriptions import _parse_subscription

ROOT = Path(__file__).resolve().parents[1]
_IDENT = re.compile(r"^[A-Za-z0-9_]+$")
_CALL = re.compile(r"(?<![\wА-Яа-яЁё.])(?:([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)\s*\.\s*)?([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]{2,})\s*\(")
_QUERY_REF = re.compile(r"(?i)\b(?:ИЗ|СОЕДИНЕНИЕ|FROM|JOIN)\s+([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*\.[A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)")
_DECL = re.compile(r"(?i)^\s*(?:&\S+\s+)?(?:Процедура|Функция|Procedure|Function)\b")
# Документы.Имя.Метод() — вызов из модуля менеджера; имя коллекции в языке → папка выгрузки
_MANAGERS = {"документы": "Documents", "справочники": "Catalogs", "регистрысведений": "InformationRegisters",
             "регистрынакопления": "AccumulationRegisters", "регистрыбухгалтерии": "AccountingRegisters",
             "регистрырасчета": "CalculationRegisters", "отчеты": "Reports", "обработки": "DataProcessors",
             "планывидовхарактеристик": "ChartsOfCharacteristicTypes", "планысчетов": "ChartsOfAccounts",
             "планывидоврасчета": "ChartsOfCalculationTypes", "планыобмена": "ExchangePlans", "перечисления": "Enums",
             "бизнеспроцессы": "BusinessProcesses", "задачи": "Tasks", "журналыдокументов": "DocumentJournals",
             "константы": "Constants"}
_NAME = r"[A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*"
_MANAGER_CALL = re.compile(rf"(?<![\wА-Яа-яЁё.])({_NAME})\s*\.\s*({_NAME})\s*\.\s*({_NAME})\s*\(")
_METHOD = re.compile(rf"\.\s*({_NAME})\s*\(")  # любой вызов через точку: цель не определить, но имя используется
_STR_IDENT = re.compile(r'"([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)"')  # имя процедуры, переданное строкой (ОписаниеОповещения, обработчик ожидания)
# стандартные события, которые платформа вызывает по имени
_PLATFORM_HANDLERS = {n.casefold() for n in (
    "ОбработкаПроведения", "ОбработкаУдаленияПроведения", "ПередЗаписью", "ПриЗаписи", "ПередУдалением", "ПриКопировании",
    "ПриУстановкеНовогоНомера", "ПриУстановкеНовогоКода", "ОбработкаЗаполнения", "ОбработкаПроверкиЗаполнения",
    "ОбработкаПолученияДанныхВыбора", "ОбработкаПолученияПредставления", "ОбработкаПолученияПолейПредставления",
    "ОбработкаПолученияФормы", "ПередНачаломРаботыСистемы", "ПриНачалеРаботыСистемы", "ПередЗавершениемРаботыСистемы",
    "ПриЗавершенииРаботыСистемы", "УстановкаПараметровСеанса", "ПриУстановкеПараметровСеанса", "ОбработкаВнешнегоСоединения",
    "ПриЧтенииНаСервере", "ОбработкаЗаписиНовогоОбъекта", "ПриПолученииДанныхВыбора", "ПередЗаписьюГруппы")}
_QUERY_WORD = re.compile(r"(?i)\b(?:ВЫБРАТЬ|SELECT)\b")


def _catalog(src: Path) -> list[dict]:
    p = src.with_name("object_catalog.jsonl")
    if not p.is_file():
        return []
    out = []
    with p.open(encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("folder") and row.get("name"):
                out.append(row)
    return out


def _object_id(folder: str, name: str) -> str:
    return f"object:{folder}:{name}"


def _query_refs(text: str, catalog_ids: dict[str, str]) -> set[str]:
    return {catalog_ids[m.group(1).casefold()] for m in _QUERY_REF.finditer(text) if m.group(1).casefold() in catalog_ids}


def graph_path(cfg: dict) -> Path:
    name = str((cfg.get("qdrant") or {}).get("collection_code") or "onec_code")
    if not _IDENT.fullmatch(name):
        raise ValueError("Некорректное имя коллекции для графа")
    return ROOT / "knowledge" / "graph" / f"{name}.sqlite"


def source_path(cfg: dict) -> Path:
    raw = (cfg.get("qdrant") or {}).get("chunks_jsonl") or (cfg.get("paths") or {}).get("chunks_jsonl")
    if not raw:
        raise ValueError("Не указан файл чанков конфигурации")
    p = Path(raw)
    return p if p.is_absolute() else ROOT / p


def _iter_rls(rights_file: Path) -> Iterator[tuple[str, str, str]]:
    """(объект, право, условие RLS) из Rights.xml: <right>…<restrictionByCondition><condition>…"""
    try:
        text = rights_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if "restrictionByCondition" not in text:
        return
    for om in re.finditer(r"<object>\s*<name>([^<]+)</name>(.*?)</object>", text, re.S | re.I):
        for rm in re.finditer(r"<right>\s*<name>([^<]+)</name>\s*<value>true</value>(.*?)</right>", om.group(2), re.S | re.I):
            cm = re.search(r"<condition>(.*?)</condition>", rm.group(2), re.S | re.I)
            if cm and cm.group(1).strip():
                yield om.group(1).strip(), rm.group(1).strip(), html.unescape(cm.group(1)).strip()



def _build_clones(con: sqlite3.Connection, sketches: dict[str, tuple[tuple[int, ...], int, int]],
                  min_sim: float = 0.75, stop_df: int = 40) -> None:
    """Группы похожих процедур: bottom-k сигнатура множества строк кода, оценка Jaccard, union-find.
    Строки, встречающиеся у многих процедур («Возврат;», «КонецЕсли;»), в поиске кандидатов не участвуют."""
    ids = list(sketches)
    index: dict[int, list[int]] = {}
    for i, pid in enumerate(ids):
        for h in sketches[pid][0]:
            index.setdefault(h, []).append(i)
    parent = list(range(len(ids)))
    sim_sum: dict[int, list[float]] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pair_sim: dict[tuple[int, int], float] = {}
    for i, pid in enumerate(ids):
        sk_i = sketches[pid][0]
        cand: dict[int, int] = {}
        for h in sk_i:
            lst = index[h]
            if len(lst) > stop_df:
                continue
            for j in lst:
                if j > i:
                    cand[j] = cand.get(j, 0) + 1
        for j, shared in cand.items():
            if shared < 3:
                continue
            sk_j = sketches[ids[j]][0]
            k = min(len(sk_i), len(sk_j))
            union_k = sorted(set(sk_i) | set(sk_j))[:k]
            both = set(sk_i) & set(sk_j)
            est = sum(1 for h in union_k if h in both) / k if k else 0.0
            if sketches[pid][1] and sketches[pid][1] == sketches[ids[j]][1]:
                est = 1.0  # идентичный набор строк
            if est >= min_sim:
                pair_sim[(i, j)] = est
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    for (i, _j), v in pair_sim.items():
        sim_sum.setdefault(find(i), []).append(v)
    groups: dict[int, list[int]] = {}
    for i in range(len(ids)):
        groups.setdefault(find(i), []).append(i)
    gid = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        gid += 1
        sims = sim_sum.get(find(members[0]), [])
        avg = sum(sims) / len(sims) if sims else min_sim
        lines = max(sketches[ids[m]][2] for m in members)
        con.execute("INSERT INTO clone_groups VALUES (?,?,?,?)", (gid, len(members), round(avg, 3), lines))
        con.executemany("INSERT INTO clone_members VALUES (?,?)", [(gid, ids[m]) for m in members])



def build_graph(cfg: dict, *, source: Path | None = None, target: Path | None = None) -> dict:
    src = source or source_path(cfg)
    dst = target or graph_path(cfg)
    if not src.is_file():
        raise FileNotFoundError(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    total_est = 0  # число процедур прошлой сборки — для строки прогресса панели
    if dst.is_file():
        try:
            with closing(sqlite3.connect(f"file:{dst.as_posix()}?mode=ro", uri=True)) as old:
                total_est = old.execute("SELECT count(*) FROM procedure_metrics").fetchone()[0]
        except sqlite3.Error:
            total_est = 0
    con = sqlite3.connect(tmp)
    try:
        con.executescript("""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE nodes(id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL,
              path TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE edges(src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL,
              path TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(src,dst,kind,path,line));
            CREATE INDEX nodes_label ON nodes(label COLLATE NOCASE);
            CREATE INDEX edges_dst ON edges(dst);
            CREATE TABLE permissions(role_id TEXT NOT NULL, object_id TEXT NOT NULL,
              right_name TEXT NOT NULL, PRIMARY KEY(role_id,object_id,right_name));
            CREATE TABLE procedure_metrics(id TEXT PRIMARY KEY, lines INTEGER NOT NULL,
              queries INTEGER NOT NULL, calls INTEGER NOT NULL,
              branches INTEGER NOT NULL, nesting INTEGER NOT NULL, loop_queries INTEGER NOT NULL DEFAULT 0, code_lines INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE procedure_extra(id TEXT PRIMARY KEY, approx INTEGER NOT NULL DEFAULT 0,
              comment_lines INTEGER NOT NULL DEFAULT 0, smell_star INTEGER NOT NULL DEFAULT 0,
              smell_virtual INTEGER NOT NULL DEFAULT 0, smell_nested INTEGER NOT NULL DEFAULT 0,
              smell_or INTEGER NOT NULL DEFAULT 0, smell_like INTEGER NOT NULL DEFAULT 0,
              smell_union INTEGER NOT NULL DEFAULT 0, smell_dots INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE unused(id TEXT PRIMARY KEY, export INTEGER NOT NULL);
            CREATE TABLE locks(id TEXT PRIMARY KEY, lock_loop INTEGER NOT NULL, lock_wide INTEGER NOT NULL,
              lock_excl INTEGER NOT NULL, tx_loop INTEGER NOT NULL, tx_query_loop INTEGER NOT NULL);
            CREATE TABLE proc_hash(id TEXT PRIMARY KEY, h INTEGER NOT NULL);
            CREATE TABLE events(id TEXT PRIMARY KEY, kind TEXT NOT NULL, event TEXT NOT NULL, sources TEXT NOT NULL,
              handler TEXT NOT NULL, handler_id TEXT, active INTEGER NOT NULL DEFAULT 1, info TEXT NOT NULL DEFAULT '');
            CREATE TABLE rls(role_id TEXT NOT NULL, object_id TEXT NOT NULL, right_name TEXT NOT NULL, condition TEXT NOT NULL,
              PRIMARY KEY(role_id,object_id,right_name));
            CREATE TABLE clone_groups(group_id INTEGER PRIMARY KEY, size INTEGER NOT NULL, similarity REAL NOT NULL, code_lines INTEGER NOT NULL);
            CREATE TABLE clone_members(group_id INTEGER NOT NULL, proc_id TEXT NOT NULL, PRIMARY KEY(group_id,proc_id));
            CREATE TABLE cycles(cycle_id INTEGER NOT NULL, module_path TEXT NOT NULL,
              PRIMARY KEY(cycle_id,module_path));
        """)
        catalog = _catalog(src)
        catalog_ids: dict[str, str] = {}
        for row in catalog:
            folder, name = str(row["folder"]), str(row["name"])
            oid = _object_id(folder, name)
            full = str(row.get("full_name") or f"{_FOLDER_PREFIX.get(folder, folder)}.{name}")
            label = full + (f" · {row['synonym']}" if row.get("synonym") else "")
            con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (oid, "object", label, "", 0))
            catalog_ids[full.casefold()] = oid
            # Имена в query и RegisterRecords могут быть записаны по-английски.
            if folder.endswith("s"):
                catalog_ids[f"{folder[:-1]}.{name}".casefold()] = oid
            for english, russian in _RIGHTS_TYPE_RU.items():
                if str(row.get("class")) == russian:
                    catalog_ids[f"{english}.{name}".casefold()] = oid
        con.commit()
        nodes = edges = 0
        sketches: dict[str, tuple[tuple[int, ...], int, int]] = {}
        exported: set[str] = set()
        called_names: set[str] = set()  # все имена, которые где-либо вызываются или названы строкой
        for p in iter_procs(src, cfg.get("code_dir")):
            path = str(p["source_path"])
            obj = str(p.get("object_name") or "")
            folder = path.replace("\\", "/").split("/", 1)[0]
            module_id = "module:" + path
            proc_id = "proc:" + str(p["id"])
            if obj:
                obj_id = _object_id(folder, obj)
                con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (obj_id, "object", f"{_FOLDER_PREFIX.get(folder, folder)}.{obj}", "", 0))
                con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (obj_id, module_id, "contains", path, 0))
            module_label = path.replace("\\", "/")
            con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (module_id, "module", module_label, path, 0))
            con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (proc_id, "procedure", str(p["proc_name"]), path, int(p["line_start"])))
            con.execute("INSERT OR REPLACE INTO procedure_metrics VALUES (?,?,?,?,?,?,?,?)",
                        (proc_id, int(p.get("lines") or 0), int(p.get("queries") or 0),
                         len(p.get("callees") or []), int(p.get("branches") or 0), int(p.get("nesting") or 0),
                         int(p.get("loop_queries") or 0), int(p.get("code_lines") or 0)))
            con.execute("INSERT OR REPLACE INTO procedure_extra VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (proc_id, 1 if p.get("approx") else 0, int(p.get("comment_lines") or 0),
                         int(p.get("smell_star") or 0), int(p.get("smell_virtual") or 0), int(p.get("smell_nested") or 0),
                         int(p.get("smell_or") or 0), int(p.get("smell_like") or 0), int(p.get("smell_union") or 0), int(p.get("smell_dots") or 0)))
            if p.get("export"):
                exported.add(proc_id)
            con.execute("INSERT OR REPLACE INTO proc_hash VALUES (?,?)", (proc_id, int(p.get("body_crc") or 0)))
            if any(p.get(k) for k in ("lock_loop", "lock_wide", "lock_excl", "tx_loop", "tx_query_loop")):
                con.execute("INSERT OR REPLACE INTO locks VALUES (?,?,?,?,?,?)",
                            (proc_id, int(p.get("lock_loop") or 0), int(p.get("lock_wide") or 0), int(p.get("lock_excl") or 0),
                             int(p.get("tx_loop") or 0), int(p.get("tx_query_loop") or 0)))
            if p.get("sketch"):
                sketches[proc_id] = (tuple(p["sketch"]), int(p.get("body_hash") or 0), int(p.get("code_lines") or 0))
            con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (module_id, proc_id, "defines", path, int(p["line_start"])))
            nodes += 1
            if nodes % 2000 == 0:
                print(f"@@PROGRESS {nodes} {max(total_est, nodes + 1)} Процедуры и модули", flush=True)
            if nodes % 5000 == 0:
                con.commit()
        con.execute("CREATE INDEX proc_lookup ON nodes(kind,label COLLATE NOCASE,path)")
        con.commit()
        print("Поиск клонов кода…", flush=True)
        _build_clones(con, sketches)
        con.commit()
        # Второй проход: связываем лишь однозначные вызовы внутри модуля и
        # вызовы явно названного общего модуля. Неоднозначности не выдумываем.
        # имена в 1С регистронезависимы, а COLLATE NOCASE в SQLite не понимает кириллицу — ищем по своему словарю
        by_path: dict[tuple[str, str], list[str]] = {}
        by_common: dict[tuple[str, str], list[str]] = {}
        for pid, label, ppath in con.execute("SELECT id,label,path FROM nodes WHERE kind='procedure'"):
            low = ppath.replace("\\", "/").casefold()
            by_path.setdefault((low, label.casefold()), []).append(pid)
            if low.startswith("commonmodules/"):
                by_common.setdefault((low.split("/")[1], label.casefold()), []).append(pid)

        def one(ids: list[str] | None) -> str | None:
            return ids[0] if ids and len(ids) == 1 else None

        def resolve(path: str, prefix: str, name: str) -> str | None:
            if prefix:
                return one(by_common.get((prefix.casefold(), name.casefold())))
            return one(by_path.get((path.replace("\\", "/").casefold(), name.casefold())))

        def manager_proc(collection: str, obj: str, name: str) -> str | None:
            folder = _MANAGERS.get(collection.casefold().replace("ё", "е"))
            return one(by_path.get((f"{folder}/{obj}/Ext/ManagerModule.bsl".casefold(), name.casefold()))) if folder else None

        seen_modules: set[str] = set()
        for p in iter_procs(src, cfg.get("code_dir")):
            path = str(p["source_path"])
            caller = "proc:" + str(p["id"])
            body = str(p.get("full_text") or p.get("text") or "")
            if path not in seen_modules:
                seen_modules.add(path)
                for line in str(p.get("module_body") or "").splitlines():
                    code = line.split("//", 1)[0]
                    called_names.update(n.casefold() for n in _STR_IDENT.findall(code))
                    called_names.update(name.casefold() for _, name in _CALL.findall(code))
                    called_names.update(name.casefold() for name in _METHOD.findall(code))
            if _QUERY_WORD.search(body):
                refs = _query_refs(body, catalog_ids)
                if refs:
                    qid = "query:" + str(p["id"])
                    con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (qid, "query", f"Запрос в {p['proc_name']}", path, int(p["line_start"])))
                    con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (caller, qid, "uses_query", path, int(p["line_start"])))
                    for target_id in refs:
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (qid, target_id, "reads", path, int(p["line_start"])))
            for i, line in enumerate(body.splitlines(), int(p["line_start"])):
                code = line.split("//", 1)[0]
                if _DECL.match(code):
                    continue  # строка объявления не считается вызовом самой себя
                called_names.update(n.casefold() for n in _STR_IDENT.findall(code))
                called_names.update(n.casefold() for n in _METHOD.findall(code))
                for collection, obj, name in _MANAGER_CALL.findall(code):
                    callee = manager_proc(collection, obj, name)
                    if callee and callee != caller:
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (caller, callee, "calls", path, i))
                        edges += 1
                for prefix, name in _CALL.findall(code):
                    called_names.add(name.casefold())
                    callee = resolve(path, prefix, name)
                    if callee and callee != caller:
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (caller, callee, "calls", path, i))
                        edges += 1
            if edges and edges % 5000 == 0:
                con.commit()
        # Кандидаты в неиспользуемые: имя нигде не вызывается и не названо строкой, не обработчик подписки/задания и не событие платформы.
        # Формы, команды и сервисы исключены: их обработчики привязаны по имени вне текста модулей.
        handled = {r[0] for r in con.execute("SELECT dst FROM edges WHERE kind='handles'")}
        for pid, label, ppath in con.execute("SELECT id,label,path FROM nodes WHERE kind='procedure'").fetchall():
            low = ppath.replace("\\", "/").lower()
            if "/forms/" in low or low.startswith(("commonforms/", "commoncommands/", "httpservices/", "webservices/")) or "/commands/" in low or pid in handled:
                continue
            if label.casefold() in called_names or label.casefold() in _PLATFORM_HANDLERS:
                continue
            con.execute("INSERT OR IGNORE INTO unused VALUES (?,?)", (pid, 1 if pid in exported else 0))
        con.commit()
        # Запросы форм и макетов индексируются отдельными чанками, не процедурами.
        with src.open(encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                pl = d.get("payload") or {}
                if pl.get("content_type") != "Запрос 1С":
                    continue
                refs = _query_refs(str(d.get("text") or ""), catalog_ids)
                if not refs:
                    continue
                path = str(pl.get("source_path") or "")
                if not path or not d.get("id"):
                    continue
                qid = "query:" + str(d["id"])
                con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (qid, "query", "Запрос · " + path, path, 0))
                parts = path.replace("\\", "/").split("/")
                if len(parts) >= 2:
                    owner = _object_id(parts[0], parts[1])
                    if con.execute("SELECT 1 FROM nodes WHERE id=?", (owner,)).fetchone():
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (owner, qid, "has_query", path, 0))
                for target_id in refs:
                    con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (qid, target_id, "reads", path, 0))
        raw_dump = (cfg.get("paths") or {}).get("code_dir") or ""
        dump = Path(raw_dump) if raw_dump else None
        if dump and dump.is_dir():
            for role_dir in (dump / "Roles").glob("*") if (dump / "Roles").is_dir() else ():
                if not role_dir.is_dir():
                    continue
                role_id = _object_id("Roles", role_dir.name)
                if not con.execute("SELECT 1 FROM nodes WHERE id=?", (role_id,)).fetchone():
                    continue
                rights_file = role_dir / "Ext" / "Rights.xml"
                if not rights_file.is_file():
                    continue
                rel = rights_file.relative_to(dump).as_posix()
                for object_name, rights in _iter_object_blocks(rights_file):
                    target_id = catalog_ids.get(object_name.casefold())
                    if not target_id:
                        continue
                    granted = [right for right, value in rights if value]
                    if not granted:
                        continue
                    con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (role_id, target_id, "grants", rel, 0))
                    con.executemany("INSERT OR IGNORE INTO permissions VALUES (?,?,?)",
                                    [(role_id, target_id, right) for right in granted])
                for object_name, right, cond in _iter_rls(rights_file):
                    target_id = catalog_ids.get(object_name.casefold())
                    if target_id and cond:
                        con.execute("INSERT OR IGNORE INTO rls VALUES (?,?,?,?)", (role_id, target_id, right, cond))
            for xml in (dump / "Subsystems").glob("*.xml") if (dump / "Subsystems").is_dir() else ():
                sid = _object_id("Subsystems", xml.stem)
                if not con.execute("SELECT 1 FROM nodes WHERE id=?", (sid,)).fetchone():
                    continue
                text = xml.read_text(encoding="utf-8", errors="replace")
                content = text.split("<Content>", 1)[-1].split("</Content>", 1)[0] if "<Content>" in text else ""
                for ref in re.findall(r"<xr:Item[^>]*>([^<]+)</xr:Item>", content):
                    target_id = catalog_ids.get(ref.casefold())
                    if target_id:
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)",
                                    (sid, target_id, "includes", xml.relative_to(dump).as_posix(), 0))
            for xml in (dump / "EventSubscriptions").glob("*.xml") if (dump / "EventSubscriptions").is_dir() else ():
                sub = _parse_subscription(xml)
                if not sub:
                    continue
                sid = _object_id("EventSubscriptions", str(sub["name"]))
                if not con.execute("SELECT 1 FROM nodes WHERE id=?", (sid,)).fetchone():
                    continue
                rel = xml.relative_to(dump).as_posix()
                mod, proc = str(sub.get("handler_module") or ""), str(sub.get("handler_proc") or "")
                if mod and proc:
                    rows = con.execute("SELECT id FROM nodes WHERE kind='procedure' AND label=? COLLATE NOCASE AND path LIKE ? LIMIT 2",
                                       (proc, f"CommonModules/{mod}/%")).fetchall()
                    if len(rows) == 1:
                        con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (sid, rows[0][0], "handles", rel, 0))
                sub_text = xml.read_text(encoding="utf-8", errors="replace")
                _store_event(con, sid, "subscription", sub_text, mod, proc)
                for source_type in set(re.findall(r"<v8:Type(?:Set)?>([^<]+)</v8:Type(?:Set)?>", sub_text)):
                    raw = source_type.removeprefix("cfg:")
                    target_id = catalog_ids.get(raw.casefold())
                    if not target_id:
                        kind = raw.split(".", 1)[0]
                        target_id = "type:" + kind
                        con.execute("INSERT OR IGNORE INTO nodes VALUES (?,?,?,?,?)", (target_id, "type", kind, "", 0))
                    con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (sid, target_id, "subscribes", rel, 0))
            for xml in (dump / "ScheduledJobs").glob("*.xml") if (dump / "ScheduledJobs").is_dir() else ():
                jid = _object_id("ScheduledJobs", xml.stem)
                if not con.execute("SELECT 1 FROM nodes WHERE id=?", (jid,)).fetchone():
                    continue
                text = xml.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"<MethodName>\s*CommonModule\.([^.<]+)\.([^<\s]+)\s*</MethodName>", text)
                hid = _store_event(con, jid, "job", text, m.group(1) if m else "", m.group(2) if m else "")
                if hid:
                    con.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?)", (jid, hid, "handles", xml.relative_to(dump).as_posix(), 0))
        _store_cycles(con)
        con.commit()
        actual_nodes = con.execute("SELECT count(*) FROM nodes").fetchone()[0]
        actual_edges = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    except Exception:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    if dst.is_file():
        dst.replace(dst.with_name(dst.stem + ".prev.sqlite"))  # предыдущая сборка нужна для сравнения версий
    tmp.replace(dst)
    return {"ok": True, "nodes": actual_nodes, "edges": actual_edges, "path": str(dst)}


def _store_cycles(con: sqlite3.Connection) -> None:
    adjacency: dict[str, set[str]] = {}
    for src, dst in con.execute("SELECT DISTINCT a.path,b.path FROM edges e "
                                "JOIN nodes a ON a.id=e.src JOIN nodes b ON b.id=e.dst "
                                "WHERE e.kind='calls' AND a.path<>b.path"):
        adjacency.setdefault(src, set()).add(dst)
        adjacency.setdefault(dst, set())
    index = 0
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    active: set[str] = set()
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        active.add(node)
        for nxt in adjacency[node]:
            if nxt not in indices:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in active:
                low[node] = min(low[node], indices[nxt])
        if low[node] == indices[node]:
            group = []
            while True:
                item = stack.pop()
                active.remove(item)
                group.append(item)
                if item == node:
                    break
            if len(group) > 1:
                components.append(sorted(group))

    import sys
    sys.setrecursionlimit(max(sys.getrecursionlimit(), len(adjacency) + 100))
    for node in adjacency:
        if node not in indices:
            visit(node)
    components.sort(key=lambda c: (-len(c), c))
    con.executemany("INSERT INTO cycles VALUES (?,?)",
                    [(i, path) for i, group in enumerate(components, 1) for path in group])


def outdated(cfg: dict) -> str:
    """
    Предупреждение, если выгрузка новее индекса или индекс новее графа; "" — всё свежее или сравнить не с чем.
    Только по датам файлов: правка отдельного модуля без новой выгрузки (ConfigDumpInfo.xml) не видна.
    """
    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    raw = (cfg.get("paths") or {}).get("code_dir") or ""
    if not raw:
        return ""
    dump_dir = Path(raw) if Path(raw).is_absolute() else ROOT / raw
    dump = max(mtime(dump_dir / n) for n in ("ConfigDumpInfo.xml", "Configuration.xml"))
    try:
        chunks = mtime(source_path(cfg))
    except ValueError:
        return ""
    graph = mtime(graph_path(cfg))
    when = lambda t: time.strftime("%d.%m.%Y %H:%M", time.localtime(t))
    if dump and chunks and dump > chunks:
        return (f"Внимание: конфигурация выгружена {when(dump)}, а индекс собран {when(chunks)}. "
                "Код и связи в ответе могут быть старыми — переиндексируйте («Запуск и проверки» в анализаторе).")
    if graph and chunks > graph:
        return f"Внимание: граф связей ({when(graph)}) старше индекса ({when(chunks)}) — нажмите «Перестроить индекс» в анализаторе."
    return ""


def status(cfg: dict) -> dict:
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "built": False}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        src = source_path(cfg)
        return {"ok": True, "built": True, "collection": (cfg.get("qdrant") or {}).get("collection_code") or "onec_code",
                "stale": bool(outdated(cfg)), "stale_note": outdated(cfg),
                "schema_ok": bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='unused'").fetchone()),
                "built_at": p.stat().st_mtime,
                "nodes": con.execute("SELECT count(*) FROM nodes").fetchone()[0],
                "edges": con.execute("SELECT count(*) FROM edges").fetchone()[0]}


def _lc(con: sqlite3.Connection) -> None:
    """SQLite LIKE нечувствителен к регистру только для ASCII — кириллицу сворачиваем сами."""
    con.create_function("lc", 1, lambda v: (v or "").casefold(), deterministic=True)


def search(cfg: dict, query: str, limit: int = 30) -> list[dict]:
    q = query.strip()[:120]
    if not q or not graph_path(cfg).is_file():
        return []
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        _lc(con)
        esc = q.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = con.execute("SELECT * FROM nodes WHERE lc(label) LIKE ? ESCAPE '\\' ORDER BY CASE kind WHEN 'object' THEN 0 WHEN 'module' THEN 1 WHEN 'procedure' THEN 2 ELSE 3 END, CASE WHEN lc(label)=? THEN 0 WHEN lc(label) LIKE ? ESCAPE '\\' THEN 1 WHEN lc(label) LIKE ? ESCAPE '\\' THEN 2 ELSE 3 END, length(label) LIMIT ?",
                           ("%" + esc + "%", q.casefold(), esc + "%", "%." + esc + "%", min(max(limit, 1), 100))).fetchall()
        return [dict(r) for r in rows]


def catalog(cfg: dict, folder: str = "", query: str = "", offset: int = 0, limit: int = 80) -> dict:
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        _lc(con)
        if not folder:
            rows = con.execute("SELECT id FROM nodes WHERE kind='object'").fetchall()
            counts: dict[str, int] = {}
            for r in rows:
                f = r["id"].split(":", 2)[1]
                counts[f] = counts.get(f, 0) + 1
            return {"ok": True, "folders": [{"folder": f, "name": _FOLDER_PREFIX.get(f, f), "count": n}
                                           for f, n in sorted(counts.items(), key=lambda x: _FOLDER_PREFIX.get(x[0], x[0]))]}
        if folder not in _FOLDER_PREFIX:
            return {"ok": False, "error": "Неизвестный вид метаданных"}
        prefix = "object:" + folder + ":"
        escaped = query.strip()[:120].casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where = "kind='object' AND substr(id,1,?)=? AND lc(label) LIKE ? ESCAPE '\\'"
        args = [len(prefix), prefix, "%" + escaped + "%"]
        total = con.execute("SELECT count(*) FROM nodes WHERE " + where, args).fetchone()[0]
        rows = con.execute("SELECT * FROM nodes WHERE " + where + " ORDER BY label LIMIT ? OFFSET ?",
                           [*args, min(max(limit, 1), 200), max(offset, 0)]).fetchall()
        return {"ok": True, "nodes": [dict(r) for r in rows], "total": total, "offset": max(offset, 0)}


def neighbors(cfg: dict, node_id: str, limit: int = 80, *, direction: str = "all",
              edge_kind: str = "", offset: int = 0) -> dict:
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        center = con.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not center:
            return {"ok": False, "error": "Узел не найден"}
        where = {"in": "e.dst=?", "out": "e.src=?"}.get(direction, "(e.src=? OR e.dst=?)")
        params: list = [node_id] if direction in ("in", "out") else [node_id, node_id]
        if edge_kind:
            where += " AND e.kind=?"
            params.append(edge_kind)
        total = con.execute("SELECT count(*) FROM edges e WHERE " + where, params).fetchone()[0]
        rows = con.execute("SELECT e.*, n.id AS neighbor_id, n.kind AS neighbor_kind, n.label AS neighbor_label, n.path AS neighbor_path, n.line AS neighbor_line FROM edges e JOIN nodes n ON n.id=CASE WHEN e.src=? THEN e.dst ELSE e.src END WHERE " + where + " ORDER BY e.kind, n.label LIMIT ? OFFSET ?",
                           [node_id, *params, min(max(limit, 1), 200), max(offset, 0)]).fetchall()
        return {"ok": True, "center": dict(center),
                "total": total, "offset": max(offset, 0),
                "nodes": [dict(center)] + [{"id": r["neighbor_id"], "kind": r["neighbor_kind"], "label": r["neighbor_label"], "path": r["neighbor_path"], "line": r["neighbor_line"]} for r in rows],
                "edges": [{k: r[k] for k in ("src", "dst", "kind", "path", "line")} for r in rows]}


def permissions(cfg: dict, role_id: str, object_id: str) -> list[str]:
    p = graph_path(cfg)
    if not p.is_file():
        return []
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        return [r[0] for r in con.execute("SELECT right_name FROM permissions WHERE role_id=? AND object_id=? ORDER BY right_name",
                                          (role_id, object_id)).fetchall()]


def overview(cfg: dict) -> dict:
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        nodes = dict(con.execute("SELECT kind,count(*) FROM nodes GROUP BY kind").fetchall())
        edges = dict(con.execute("SELECT kind,count(*) FROM edges GROUP BY kind").fetchall())
        monsters = [dict(r) for r in con.execute("SELECT n.id,n.label,n.path,m.lines,m.queries,m.calls,m.branches,m.nesting FROM procedure_metrics m JOIN nodes n ON n.id=m.id ORDER BY m.lines DESC LIMIT 50").fetchall()]
        cycle_count = con.execute("SELECT count(DISTINCT cycle_id) FROM cycles").fetchone()[0]
        return {"ok": True, "nodes": nodes, "edges": edges, "monsters": monsters, "cycle_count": cycle_count}


_THRESH = {"lines": 500, "branches": 50, "nesting": 5, "queries": 5}


def monsters(cfg: dict, reason: str = "", offset: int = 0, limit: int = 50) -> dict:
    """Функции с признаками «тяжёлого» кода: размер, ветвления, вложенность, число запросов, запрос в цикле."""
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        cols = {r["name"] for r in con.execute("PRAGMA table_info(procedure_metrics)")}
        loop = "loop_queries" in cols
        has_code = "code_lines" in cols
        conds = {k: f"m.{k}>={v}" for k, v in _THRESH.items()}
        if has_code:  # размер — по строкам кода, без пустых и комментариев (закомментированные простыни не в счёт)
            conds["lines"] = f"m.code_lines>={_THRESH['lines']}"
        if loop:
            conds["loop_queries"] = "m.loop_queries>0"
        any_cond = "(" + " OR ".join(conds.values()) + ")"
        counts = {"all": con.execute(f"SELECT count(*) FROM procedure_metrics m WHERE {any_cond}").fetchone()[0]}
        for k, c in conds.items():
            counts[k] = con.execute(f"SELECT count(*) FROM procedure_metrics m WHERE {c}").fetchone()[0]
        where = conds.get(reason, any_cond)
        score = "(" + ("m.code_lines" if has_code else "m.lines") + "/500.0 + m.branches/50.0 + m.nesting/5.0 + m.queries/5.0" + (" + m.loop_queries*2.0" if loop else "") + ")"
        sel = "n.id,n.label,n.path,n.line,m.lines,m.queries,m.calls,m.branches,m.nesting" + (",m.loop_queries" if loop else "") + (",m.code_lines" if has_code else "")
        has_extra = bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='procedure_extra'").fetchone())
        join = " LEFT JOIN procedure_extra x ON x.id=m.id" if has_extra else ""
        if has_extra:
            sel += ",COALESCE(x.approx,0) AS approx,COALESCE(x.comment_lines,0) AS comment_lines"
        rows = con.execute(f"SELECT {sel} FROM procedure_metrics m JOIN nodes n ON n.id=m.id{join} WHERE {where} ORDER BY {score} DESC, m.lines DESC LIMIT ? OFFSET ?",
                           (min(max(limit, 1), 200), max(offset, 0))).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d.setdefault("loop_queries", 0)
            d.setdefault("code_lines", d["lines"])
            d["reasons"] = [k for k in conds if ((d["code_lines"] if k == "lines" else d[k]) >= _THRESH[k] if k in _THRESH else d["loop_queries"] > 0)]
            items.append(d)
        return {"ok": True, "total": counts["all" if reason not in conds else reason], "counts": counts, "items": items,
                "offset": max(offset, 0), "thresholds": _THRESH, "loop_available": loop}



FINDING_KINDS = ("heavy_queries", "commented", "clones", "locks", "unused", "roles")
_HEAVY_WHERE = "x.smell_star>0 OR x.smell_virtual>0 OR x.smell_nested>0 OR x.smell_or>0 OR x.smell_like>0 OR x.smell_union>0 OR x.smell_dots>0"


def findings(cfg: dict, kind: str, offset: int = 0, limit: int = 50, group: int = 0) -> dict:
    """Списки для обзора: тяжёлые запросы, закомментированный код, клоны."""
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    if kind not in FINDING_KINDS:
        return {"ok": False, "error": "Неизвестный вид списка"}
    limit, offset = min(max(limit, 1), 200), max(offset, 0)
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='unused'").fetchone():
            return {"ok": False, "error": "Нужно перестроить индекс графа: в нём ещё нет этих данных"}
        role_counts = _role_findings(con, 1)
        counts = {
            "heavy_queries": con.execute("SELECT count(*) FROM procedure_extra x WHERE " + _HEAVY_WHERE).fetchone()[0],
            "unused": con.execute("SELECT count(*) FROM unused").fetchone()[0],
            "roles": role_counts["total"],
            "commented": con.execute("SELECT count(*) FROM procedure_extra x JOIN procedure_metrics m ON m.id=x.id WHERE x.comment_lines>=30 AND x.comment_lines*2>=m.lines").fetchone()[0],
            "clones": con.execute("SELECT count(*) FROM clone_groups").fetchone()[0],
            "locks": con.execute("SELECT count(*) FROM locks").fetchone()[0] if con.execute("SELECT 1 FROM sqlite_master WHERE name='locks'").fetchone() else 0,
        }
        if kind == "heavy_queries":
            rows = con.execute("SELECT n.id,n.label,n.path,n.line,m.lines,m.code_lines,m.queries,x.smell_star,x.smell_virtual,x.smell_nested,x.smell_or,x.smell_like,x.smell_union,x.smell_dots,COALESCE(x.approx,0) AS approx "
                               "FROM procedure_extra x JOIN procedure_metrics m ON m.id=x.id JOIN nodes n ON n.id=x.id "
                               "WHERE " + _HEAVY_WHERE + " ORDER BY (x.smell_virtual*2+x.smell_nested*2+x.smell_like*2+x.smell_dots*2+x.smell_star+x.smell_or+x.smell_union) DESC, m.lines DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            items = [dict(r) for r in rows]
        elif kind == "unused":
            rows = con.execute("SELECT n.id,n.label,n.path,n.line,m.lines,m.code_lines,u.export,COALESCE(x.approx,0) AS approx "
                               "FROM unused u JOIN nodes n ON n.id=u.id JOIN procedure_metrics m ON m.id=u.id LEFT JOIN procedure_extra x ON x.id=u.id "
                               "ORDER BY u.export DESC, m.code_lines DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            items = [dict(r) for r in rows]
        elif kind == "roles":
            return {"ok": True, "kind": kind, "counts": counts, "total": role_counts["total"], **_role_findings(con, 50)}
        elif kind == "locks":
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='locks'").fetchone():
                return {"ok": False, "error": "Нужно перестроить индекс графа: в нём ещё нет этих данных"}
            rows = con.execute("SELECT n.id,n.label,n.path,n.line,m.lines,m.code_lines,l.lock_loop,l.lock_wide,l.lock_excl,l.tx_loop,l.tx_query_loop,COALESCE(x.approx,0) AS approx "
                               "FROM locks l JOIN nodes n ON n.id=l.id JOIN procedure_metrics m ON m.id=l.id LEFT JOIN procedure_extra x ON x.id=l.id "
                               "ORDER BY (l.lock_loop*3+l.tx_query_loop*3+l.tx_loop*2+l.lock_excl*2+l.lock_wide) DESC, m.lines DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            items = [dict(r) for r in rows]
        elif kind == "commented":
            rows = con.execute("SELECT n.id,n.label,n.path,n.line,m.lines,m.code_lines,x.comment_lines,COALESCE(x.approx,0) AS approx "
                               "FROM procedure_extra x JOIN procedure_metrics m ON m.id=x.id JOIN nodes n ON n.id=x.id "
                               "WHERE x.comment_lines>=30 AND x.comment_lines*2>=m.lines ORDER BY x.comment_lines DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            items = [dict(r) for r in rows]
        else:
            if group:
                rows = con.execute("SELECT n.id,n.label,n.path,n.line,m.lines,m.code_lines,COALESCE(x.approx,0) AS approx FROM clone_members c "
                                   "JOIN nodes n ON n.id=c.proc_id JOIN procedure_metrics m ON m.id=c.proc_id LEFT JOIN procedure_extra x ON x.id=c.proc_id "
                                   "WHERE c.group_id=? ORDER BY m.code_lines DESC", (group,)).fetchall()
                return {"ok": True, "kind": kind, "group": group, "counts": counts, "total": len(rows), "items": [dict(r) for r in rows]}
            rows = con.execute("SELECT g.group_id,g.size,g.similarity,g.code_lines FROM clone_groups g ORDER BY g.size*g.code_lines DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                d["members"] = [dict(x) for x in con.execute(
                    "SELECT n.id,n.label,n.path,n.line FROM clone_members c JOIN nodes n ON n.id=c.proc_id WHERE c.group_id=? ORDER BY n.path LIMIT 6", (r["group_id"],))]
                items.append(d)
        return {"ok": True, "kind": kind, "total": counts[kind], "counts": counts, "items": items, "offset": offset}



def _diff_builds(con: sqlite3.Connection, prev_path: Path, limit: int = 100) -> dict:
    """Сравнение текущей сборки с предыдущей: объекты и функции добавлены / удалены / изменены."""
    con.execute("ATTACH DATABASE ? AS prev", (str(prev_path),))  # только читаем
    has_hash = bool(con.execute("SELECT 1 FROM prev.sqlite_master WHERE name='proc_hash'").fetchone())
    out: dict = {"ok": True, "has_prev": True, "has_hash": has_hash}
    out["prev_nodes"] = con.execute("SELECT count(*) FROM prev.nodes").fetchone()[0]
    for key, kind in (("objects", "object"), ("modules", "module")):
        added = con.execute("SELECT label,id FROM nodes WHERE kind=? AND id NOT IN (SELECT id FROM prev.nodes) ORDER BY label LIMIT ?", (kind, limit)).fetchall()
        removed = con.execute("SELECT label,id FROM prev.nodes WHERE kind=? AND id NOT IN (SELECT id FROM nodes) ORDER BY label LIMIT ?", (kind, limit)).fetchall()
        out[key] = {"added": [{"label": r[0], "id": r[1]} for r in added], "removed": [{"label": r[0], "id": r[1]} for r in removed],
                    "added_total": con.execute("SELECT count(*) FROM nodes WHERE kind=? AND id NOT IN (SELECT id FROM prev.nodes)", (kind,)).fetchone()[0],
                    "removed_total": con.execute("SELECT count(*) FROM prev.nodes WHERE kind=? AND id NOT IN (SELECT id FROM nodes)", (kind,)).fetchone()[0]}
    # функции сопоставляем по (путь, имя): номер строки в идентификаторе меняется при любой правке выше
    con.execute("CREATE TEMP TABLE cur AS SELECT n.path||'::'||n.label AS k, n.id AS id, n.label AS label, n.path AS path, n.line AS line"
                + ", h.h AS h FROM nodes n LEFT JOIN proc_hash h ON h.id=n.id WHERE n.kind='procedure'")
    con.execute("CREATE TEMP TABLE old AS SELECT n.path||'::'||n.label AS k, n.id AS id, n.label AS label, n.path AS path"
                + (", h.h AS h" if has_hash else ", NULL AS h") + " FROM prev.nodes n " + ("LEFT JOIN prev.proc_hash h ON h.id=n.id " if has_hash else "") + "WHERE n.kind='procedure'")
    con.execute("CREATE INDEX cur_k ON cur(k)"); con.execute("CREATE INDEX old_k ON old(k)")
    out["procs"] = {
        "added_total": con.execute("SELECT count(*) FROM cur WHERE k NOT IN (SELECT k FROM old)").fetchone()[0],
        "removed_total": con.execute("SELECT count(*) FROM old WHERE k NOT IN (SELECT k FROM cur)").fetchone()[0],
        "added": [dict(zip(("id", "label", "path", "line"), r)) for r in con.execute("SELECT id,label,path,line FROM cur WHERE k NOT IN (SELECT k FROM old) ORDER BY path LIMIT ?", (limit,))],
        "removed": [{"label": r[0], "path": r[1]} for r in con.execute("SELECT label,path FROM old WHERE k NOT IN (SELECT k FROM cur) ORDER BY path LIMIT ?", (limit,))],
    }
    if has_hash:
        q = "FROM cur JOIN old ON old.k=cur.k WHERE cur.h IS NOT NULL AND old.h IS NOT NULL AND cur.h<>old.h"
        out["procs"]["changed_total"] = con.execute("SELECT count(*) " + q).fetchone()[0]
        out["procs"]["changed"] = [dict(zip(("id", "label", "path", "line"), r)) for r in con.execute("SELECT cur.id,cur.label,cur.path,cur.line " + q + " ORDER BY cur.path LIMIT ?", (limit,))]
    return out


def changes(cfg: dict) -> dict:
    p = graph_path(cfg)
    prev = p.with_name(p.stem + ".prev.sqlite")
    if not p.is_file() or not prev.is_file():
        return {"ok": True, "has_prev": False}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        return _diff_builds(con, prev)


def _store_event(con: sqlite3.Connection, oid: str, kind: str, text: str, mod: str, proc: str) -> str | None:
    """Подписка или регламентное задание → строка events (событие, источники, обработчик, активность)."""
    hid = None
    if mod and proc:
        rows = con.execute("SELECT id FROM nodes WHERE kind='procedure' AND label=? COLLATE NOCASE AND path LIKE ? LIMIT 2",
                           (proc, f"CommonModules/{mod}/%")).fetchall()
        hid = rows[0][0] if len(rows) == 1 else None
    ev = re.search(r"<Event>([^<]+)</Event>", text)
    src = ",".join(sorted(set(s.removeprefix("cfg:") for s in re.findall(r"<v8:Type(?:Set)?>([^<]+)</v8:Type(?:Set)?>", text))))
    use = re.search(r"<Use>([^<]+)</Use>", text)
    info = ""
    if kind == "job":
        rc, ri = re.search(r"<RestartCountOnFailure>(\d+)", text), re.search(r"<RestartIntervalOnFailure>(\d+)", text)
        info = f"повтор при ошибке: {rc.group(1)} раз через {ri.group(1)} с" if rc and ri and rc.group(1) != "0" else ""
    con.execute("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?)",
                (oid, kind, ev.group(1) if ev else "", src, f"{mod}.{proc}" if mod else "", hid,
                 0 if use and use.group(1).strip().lower() == "false" else 1, info))
    return hid


# тип источника подписки по папке выгрузки (платформенные имена, не конфигурация)
_EVENT_SRC = {"Documents": "DocumentObject", "Catalogs": "CatalogObject", "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypesObject",
              "ChartsOfAccounts": "ChartOfAccountsObject", "ChartsOfCalculationTypes": "ChartOfCalculationTypesObject",
              "BusinessProcesses": "BusinessProcessObject", "Tasks": "TaskObject", "ExchangePlans": "ExchangePlanObject",
              "InformationRegisters": "InformationRegisterRecordSet", "AccumulationRegisters": "AccumulationRegisterRecordSet",
              "AccountingRegisters": "AccountingRegisterRecordSet", "CalculationRegisters": "CalculationRegisterRecordSet",
              "Constants": "ConstantValueManager", "DocumentJournals": "DocumentJournalRecordSet"}


def events(cfg: dict, node_id: str) -> dict:
    """События объекта: подписки, которые на него срабатывают; для подписки/задания — его обработчик."""
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    parts = node_id.split(":", 2)
    if len(parts) != 3 or parts[0] != "object":
        return {"ok": True, "mode": "none", "items": []}
    folder, name = parts[1], parts[2]
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
            return {"ok": False, "error": "Нужно перестроить индекс графа: в нём ещё нет событий"}
        base = ("SELECT e.id,e.kind,e.event,e.sources,e.handler,e.handler_id,e.active,e.info,n.label AS label,h.path AS hpath,h.line AS hline "
                "FROM events e JOIN nodes n ON n.id=e.id LEFT JOIN nodes h ON h.id=e.handler_id ")
        if folder in ("EventSubscriptions", "ScheduledJobs"):
            rows = con.execute(base + "WHERE e.id=?", (node_id,)).fetchall()
            return {"ok": True, "mode": "self", "items": [dict(r) for r in rows]}
        t = _EVENT_SRC.get(folder)
        if not t:
            return {"ok": True, "mode": "object", "items": [], "note": "Для этого вида объектов подписки на события не применимы"}
        want = {t, f"{t}.{name}"}
        out = []
        for r in con.execute(base + "WHERE e.kind='subscription' ORDER BY e.event, n.label"):
            srcs = [s for s in (r["sources"] or "").split(",") if s]
            hit = [s for s in srcs if s in want or any(w.casefold() == s.casefold() for w in want)]
            if hit:
                d = dict(r)
                d["scope"] = "все объекты этого вида" if all(h == t for h in hit) else "этот объект"
                out.append(d)
        return {"ok": True, "mode": "object", "items": out}


_DATA_FOLDERS = ("Catalogs", "Documents", "InformationRegisters", "AccumulationRegisters", "AccountingRegisters", "CalculationRegisters",
                 "ChartsOfCharacteristicTypes", "ChartsOfAccounts", "ChartsOfCalculationTypes", "ExchangePlans", "BusinessProcesses", "Tasks", "DocumentJournals")


def _role_findings(con: sqlite3.Connection, limit: int) -> dict:
    """Роли и права: одинаковые по правам роли, объекты данных без права чтения ни у одной роли, самые «широкие» роли."""
    sigs: dict[str, list[str]] = {}
    per: dict[str, set[str]] = {}
    for role, obj, right in con.execute("SELECT role_id,object_id,right_name FROM permissions"):
        per.setdefault(role, set()).add(f"{obj}|{right}")
    for role, s in per.items():
        sigs.setdefault(hashlib.md5("\n".join(sorted(s)).encode()).hexdigest(), []).append(role)
    label = lambda i: (con.execute("SELECT label FROM nodes WHERE id=?", (i,)).fetchone() or [i])[0]
    dups = [{"size": len(v), "rights": len(per[v[0]]), "roles": [{"id": r, "label": label(r)} for r in sorted(v)]}
            for v in sigs.values() if len(v) > 1]
    dups.sort(key=lambda d: (-d["size"], -d["rights"]))
    marks = ",".join("?" * len(_DATA_FOLDERS))
    readable = "SELECT DISTINCT object_id FROM permissions WHERE right_name IN ('Read','View')"
    orphan_where = f"kind='object' AND substr(id,8,instr(substr(id,8),':')-1) IN ({marks}) AND id NOT IN ({readable})"
    orphan_total = con.execute(f"SELECT count(*) FROM nodes WHERE {orphan_where}", _DATA_FOLDERS).fetchone()[0]
    orphans = [{"id": r[0], "label": r[1]} for r in con.execute(f"SELECT id,label FROM nodes WHERE {orphan_where} ORDER BY label LIMIT ?", (*_DATA_FOLDERS, limit))]
    broad = [{"id": r[0], "label": label(r[0]), "objects": r[1]} for r in con.execute(
        "SELECT role_id,count(DISTINCT object_id) c FROM permissions WHERE right_name IN ('Insert','Update','Delete') GROUP BY role_id ORDER BY c DESC LIMIT ?", (limit,))]
    return {"duplicates": dups[:limit], "orphans": orphans, "orphans_total": orphan_total, "broad": broad[:15],
            "total": len(dups) + orphan_total}


def lockchains(cfg: dict, node_id: str, depth: int = 4, limit: int = 40) -> dict:
    """Кто может вызвать функцию (вверх по однозначно разрешённым вызовам): точки входа и пути до них."""
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        label = lambda i: (con.execute("SELECT label FROM nodes WHERE id=?", (i,)).fetchone() or [i])[0]
        handled = {r[0]: r[1] for r in con.execute("SELECT dst,src FROM edges WHERE kind='handles'")}
        parent: dict[str, str | None] = {node_id: None}
        level = [node_id]
        entries: list[str] = []
        for _ in range(depth):
            nxt = []
            for cur in level:
                callers = [r[0] for r in con.execute("SELECT DISTINCT src FROM edges WHERE kind='calls' AND dst=? LIMIT 30", (cur,))]
                if not callers and cur != node_id:
                    entries.append(cur)
                for c in callers:
                    if c not in parent:
                        parent[c] = cur
                        nxt.append(c)
            level = nxt[:200]
            if not level:
                break
        entries += level  # дошли до предела глубины — путь продолжается выше
        chains = []
        seen_sig: set[tuple[str, ...]] = set()
        for e in dict.fromkeys(entries):
            path, cur = [], e
            while cur is not None:
                path.append({"id": cur, "label": label(cur)})
                cur = parent[cur]
            sig = tuple(x["label"] for x in path)
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            ev = handled.get(e)
            kind = "задание/подписка: " + label(ev) if ev else ("стандартное событие" if label(e).casefold() in _PLATFORM_ENTRY else "")
            chains.append({"entry": kind, "path": path, "cut": e in level})
        chains.sort(key=lambda c: (not c["entry"], len(c["path"])))
        return {"ok": True, "chains": chains[:limit], "total": len(chains),
                "note": "Видны только вызовы, которые удалось однозначно сопоставить (внутри модуля и через общий модуль). Вызовы через переменные объектов (Объект.Метод()) сюда не попадают."}


_PLATFORM_ENTRY = {n.casefold() for n in ("ОбработкаПроведения", "ОбработкаУдаленияПроведения", "ПередЗаписью", "ПриЗаписи", "ОбработкаЗаполнения", "ОбработкаПроверкиЗаполнения", "ПередУдалением")}


def rights(cfg: dict, node_id: str, query: str = "", offset: int = 0, limit: int = 200) -> dict:
    """Матрица прав: для объекта — роли, у которых есть права; для роли — объекты. С условиями RLS."""
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    limit, offset = min(max(limit, 1), 500), max(offset, 0)
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        _lc(con)
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='rls'").fetchone():
            return {"ok": False, "error": "Нужно перестроить индекс графа: в нём ещё нет условий RLS"}
        node = con.execute("SELECT id,kind,label FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not node:
            return {"ok": False, "error": "Узел не найден"}
        is_role = node_id.startswith("object:Roles:")
        key, other = ("role_id", "object_id") if is_role else ("object_id", "role_id")
        like = f"%{query.strip().casefold()}%" if query.strip() else "%"
        total = con.execute(f"SELECT count(DISTINCT p.{other}) FROM permissions p JOIN nodes n ON n.id=p.{other} WHERE p.{key}=? AND lc(n.label) LIKE ?", (node_id, like)).fetchone()[0]
        rows = con.execute(f"SELECT p.{other} AS oid, n.label AS label, group_concat(p.right_name) AS rights FROM permissions p JOIN nodes n ON n.id=p.{other} "
                           f"WHERE p.{key}=? AND lc(n.label) LIKE ? GROUP BY p.{other} ORDER BY n.label LIMIT ? OFFSET ?", (node_id, like, limit, offset)).fetchall()
        items = []
        for r in rows:
            cond = {c["right_name"]: c["condition"] for c in con.execute(
                f"SELECT right_name,condition FROM rls WHERE {key}=? AND {other}=?", (node_id, r["oid"]))}
            items.append({"id": r["oid"], "label": r["label"], "rights": sorted(r["rights"].split(",")), "rls": cond})
        return {"ok": True, "mode": "role" if is_role else "object", "node": dict(node), "total": total, "offset": offset, "items": items}



def metrics(cfg: dict, node_id: str) -> dict:
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT n.id,n.label,n.path,n.line,m.* FROM procedure_metrics m JOIN nodes n ON n.id=m.id WHERE m.id=?", (node_id,)).fetchone()
        out = dict(row) if row else None
        if out and con.execute("SELECT 1 FROM sqlite_master WHERE name='procedure_extra'").fetchone():
            x = con.execute("SELECT approx,comment_lines,smell_star,smell_virtual,smell_nested FROM procedure_extra WHERE id=?", (node_id,)).fetchone()
            if x:
                out.update(dict(x))
            g = con.execute("SELECT g.group_id,g.size,g.similarity FROM clone_members c JOIN clone_groups g ON g.group_id=c.group_id WHERE c.proc_id=?", (node_id,)).fetchone()
            if g:
                out["clone_group"], out["clone_size"], out["clone_similarity"] = g["group_id"], g["size"], g["similarity"]
        return {"ok": bool(row), "metrics": out}


def cycles(cfg: dict, offset: int = 0, limit: int = 60) -> dict:
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        total = con.execute("SELECT count(DISTINCT cycle_id) FROM cycles").fetchone()[0]
        rows = con.execute("SELECT cycle_id,count(*) AS modules,group_concat(module_path,' | ') AS paths FROM cycles GROUP BY cycle_id ORDER BY modules DESC,cycle_id LIMIT ? OFFSET ?", (min(limit, 100), max(offset, 0))).fetchall()
        return {"ok": True, "total": total, "cycles": [dict(r) for r in rows]}


def cycle_detail(cfg: dict, cycle_id: int) -> dict:
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        paths = [r[0] for r in con.execute("SELECT module_path FROM cycles WHERE cycle_id=?", (cycle_id,))]
        if not paths:
            return {"ok": False, "error": "Цикл не найден"}
        path_set = set(paths)
        edges = [dict(r) for r in con.execute("SELECT a.path AS src,b.path AS dst,min(e.path) AS path,min(e.line) AS line,count(*) AS n FROM edges e JOIN nodes a ON a.id=e.src JOIN nodes b ON b.id=e.dst WHERE e.kind='calls' AND a.path<>b.path GROUP BY a.path,b.path") if r["src"] in path_set and r["dst"] in path_set]
        return {"ok": True, "modules": paths, "edges": edges[:3000], "truncated": len(edges) > 3000}


def impact(cfg: dict, node_id: str, depth: int = 3, limit: int = 100) -> dict:
    with closing(sqlite3.connect(f"file:{graph_path(cfg).as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        origin = con.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not origin:
            return {"ok": False, "error": "Узел не найден"}
        frontier = {node_id}
        seen = {node_id}
        results = []
        # Состав выбранного объекта входит в область правки; дальше идём по обратным зависимостям.
        if origin["kind"] == "object":
            for kind in ("contains", "defines"):
                next_ids = set()
                for src in frontier:
                    next_ids.update(r[0] for r in con.execute("SELECT dst FROM edges WHERE src=? AND kind=?", (src, kind)))
                seen.update(next_ids)
                frontier = next_ids
            frontier = frontier | {node_id}  # сам объект: на него ссылаются запросы (reads) и подписки
        else:
            frontier = {node_id}
        level = {x: 0 for x in frontier}
        kinds = ("calls", "reads", "uses_query", "has_query", "defines", "contains", "handles")
        for step in range(1, min(max(depth, 1), 5) + 1):
            next_ids = set()
            for target in frontier:
                for r in con.execute("SELECT src,kind,path,line FROM edges WHERE dst=?", (target,)):
                    if r["kind"] not in kinds or r["src"] in seen:
                        continue
                    seen.add(r["src"])
                    next_ids.add(r["src"])
                    level[r["src"]] = step
                    results.append({"id": r["src"], "via": target, "kind": r["kind"], "edge_kind": r["kind"], "path": r["path"], "line": r["line"], "depth": step})
                    if len(results) >= limit:
                        break
                if len(results) >= limit:
                    break
            frontier = next_ids
            if not frontier or len(results) >= limit:
                break
        for item in results:
            row = con.execute("SELECT kind,label,path,line FROM nodes WHERE id=?", (item["id"],)).fetchone()
            item.update(dict(row))
        return {"ok": True, "origin": dict(origin), "items": results, "truncated": len(results) >= limit,
                "note": "Статический анализ только однозначно разрешённых вызовов и найденных обращений к таблицам"}


def sections(cfg: dict, node_id: str, section: str, offset: int = 0, limit: int = 100) -> dict:
    if section not in ("functions", "queries"):
        return {"ok": False, "error": "Неизвестный раздел"}
    p = graph_path(cfg)
    if not p.is_file():
        return {"ok": False, "error": "Граф ещё не построен"}
    with closing(sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        center = con.execute("SELECT id,kind FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not center:
            return {"ok": False, "error": "Узел не найден"}
        if section == "functions":
            if center["kind"] == "object":
                sql = "SELECT DISTINCT n.* FROM edges a JOIN edges b ON b.src=a.dst AND b.kind='defines' JOIN nodes n ON n.id=b.dst WHERE a.src=? AND a.kind='contains'"
            elif center["kind"] == "module":
                sql = "SELECT DISTINCT n.* FROM edges b JOIN nodes n ON n.id=b.dst WHERE b.src=? AND b.kind='defines'"
            else:
                sql = "SELECT n.* FROM nodes n WHERE n.id=? AND n.kind='procedure'"
        else:
            if center["kind"] == "object":
                sql = "SELECT DISTINCT n.* FROM edges a JOIN nodes n ON n.id=a.dst WHERE a.src=? AND a.kind='has_query' UNION SELECT DISTINCT n.* FROM edges a JOIN edges b ON b.src=a.dst AND b.kind='defines' JOIN edges q ON q.src=b.dst AND q.kind='uses_query' JOIN nodes n ON n.id=q.dst WHERE a.src=? AND a.kind='contains'"
            elif center["kind"] == "module":
                sql = "SELECT DISTINCT n.* FROM edges b JOIN edges q ON q.src=b.dst AND q.kind='uses_query' JOIN nodes n ON n.id=q.dst WHERE b.src=? AND b.kind='defines'"
            else:
                sql = "SELECT DISTINCT n.* FROM edges q JOIN nodes n ON n.id=q.dst WHERE q.src=? AND q.kind='uses_query'"
        args = [node_id, node_id] if section == "queries" and center["kind"] == "object" else [node_id]
        total = con.execute("SELECT count(*) FROM (" + sql + ")", args).fetchone()[0]
        rows = con.execute("SELECT * FROM (" + sql + ") ORDER BY label LIMIT ? OFFSET ?",
                           [*args, min(max(limit, 1), 200), max(offset, 0)]).fetchall()
        return {"ok": True, "nodes": [dict(r) for r in rows], "total": total, "offset": max(offset, 0)}
