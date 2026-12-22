# -*- coding: utf-8 -*-
"""Коллекция onec_procs: 1 точка = 1 процедура/функция (имя, сигнатура, комментарий, тело).

Строится из config_chunks.jsonl (чанки модуля склеиваются обратно и режутся по процедурам),
в Qdrant кладётся в ОТДЕЛЬНУЮ коллекцию — onec_code/onec_help не трогаются.
"""

from __future__ import annotations

import json
import re
import zlib
import uuid
from pathlib import Path
from typing import Any, Iterator

from qdrant_client.http import models as qm

from ingest.chunking import _split_by_procedures
from vector.client import get_qdrant, reset_qdrant_cache
from vector.embed import Embedder
from vector.index import _check_vectors, _retry, _verify_written, count_zero_vectors, proc_words

_CONTEXT_END = "// --- КОНЕЦ КОНТЕКСТА ---"
_DECL = re.compile(
    r"^[ \t]*(Процедура|Функция|Procedure|Function)[ \t]+([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)[ \t]*\(([^)]*)\)?([^\n]*)",
    re.I | re.M,
)
_CALL = re.compile(r"(?<![\wА-Яа-яЁё.])(?:([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]*)\s*\.\s*)?([A-Za-zА-Яа-яЁё_][\wА-Яа-яЁё]{2,})\s*\(")
_SKIP = {"если", "пока", "для", "новый", "возврат", "не", "и", "или", "строка", "число", "запрос", "цел", "формат"}
_BRANCH = re.compile(r"(?i)^\s*(?:Если|ИначеЕсли|Для|Пока|Попытка|Исключение|If|ElsIf|For|While|Try|Except)\b")
_OPEN = re.compile(r"(?i)^\s*(?:Если|Для|Пока|Попытка|If|For|While|Try)\b")
_END_PROC = re.compile(r"(?im)^[ \t]*(?:КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b")
_LOOP_OPEN = re.compile(r"(?i)^\s*(?:Для|Пока|For|While)\b")
_LOOP_CLOSE = re.compile(r"(?i)^\s*(?:КонецЦикла|EndDo)\b")
_EXEC = re.compile(r"(?i)(?<!ФоновыеЗадания)\.\s*(?:Выполнить|ВыполнитьПакет|Execute|ExecuteBatch)\s*\(")
_SMELL_STAR = re.compile(r"(?i)\bВЫБРАТЬ\s+(?:РАЗРЕШЕННЫЕ\s+|РАЗЛИЧНЫЕ\s+|ПЕРВЫЕ\s+\d+\s+)*\*(?!\s*(?:ПОМЕСТИТЬ\s+\S+\s+)?ИЗ\s+&)")  # не считаем выборку из временной таблицы-параметра
_SMELL_NESTED = re.compile(r"(?i)\(\s*(?:\|\s*)?ВЫБРАТЬ\b")  # подзапрос в скобках: (ВЫБРАТЬ …)
_SMELL_VIRT = re.compile(r"(?i)\.\s*(?:Остатки|Обороты|ОстаткиИОбороты|СрезПоследних|СрезПервых)\s*\(\s*\)")
# --- риск блокировок (статическая эвристика, подтверждается только технологическим журналом) ---
_TX_BEGIN = re.compile(r"(?i)\bНачатьТранзакцию\s*\(|\bBeginTransaction\s*\(")
_TX_END = re.compile(r"(?i)\b(?:ЗафиксироватьТранзакцию|ОтменитьТранзакцию|CommitTransaction|RollbackTransaction)\s*\(")
_LOCK_NEW = re.compile(r"(?i)\bНовый\s+БлокировкаДанных\b|\bNew\s+DataLock\b")
_LOCK_DO = re.compile(r"(?i)\.\s*(?:Заблокировать|Lock)\s*\(")
_LOCK_ADD = re.compile(r"(?i)\.\s*(?:Добавить|Add)\s*\(\s*\"(?:Регистр|Документ|Справочник|Константа|Перечисление|План|Register|Document|Catalog|Constant)")
_LOCK_KEYS = re.compile(r"(?i)\.\s*(?:УстановитьЗначение|ИсточникДанных|SetValue|DataSource)\b")
_LOCK_EXCL = re.compile(r"(?i)(?:РежимБлокировкиДанных|DataLockMode)\s*\.\s*(?:Исключительный|Exclusive)|УстановитьМонопольныйРежим\s*\(\s*(?:Истина|True)")
# --- проблемы внутри текста запроса (эвристика по строкам запроса в коде) ---
_Q_START = re.compile(r'(?i)"\s*(?:ВЫБРАТЬ|SELECT)\b')
_Q_WHERE = re.compile(r"(?i)\bГДЕ\b|\bСОЕДИНЕНИЕ\b.*\bПО\b|^\s*\|?\s*ПО\b")
_Q_RESET = re.compile(r"(?i)\b(?:СГРУППИРОВАТЬ|УПОРЯДОЧИТЬ|ИТОГИ|ВЫБРАТЬ|ОБЪЕДИНИТЬ|ИМЕЮЩИЕ)\b")
_Q_OR = re.compile(r"(?i)\bИЛИ\b")
_Q_LIKE = re.compile(r'(?i)\bПОДОБНО\s+"{1,2}%')
_Q_UNION = re.compile(r"(?i)\bОБЪЕДИНИТЬ\b(?!\s+ВСЕ\b)")
_Q_FROMLINE = re.compile(r"(?i)^\s*\|?\s*(?:ИЗ|(?:ЛЕВОЕ|ПРАВОЕ|ВНУТРЕННЕЕ|ПОЛНОЕ)?\s*СОЕДИНЕНИЕ)\b")
_Q_DOTS = re.compile(r"\b[A-Za-zА-Яа-яЁё_]\w*(?:\.[A-Za-zА-Яа-яЁё_]\w*){3,}")


def query_smells(body_nc: str) -> tuple[int, int, int, int]:
    """(ИЛИ в условии, ПОДОБНО с % в начале, ОБЪЕДИНИТЬ без ВСЕ, разыменование через 2+ ссылки) по строкам запросов."""
    in_query = where = False
    n_or = n_like = n_union = n_dots = 0
    for line in body_nc.splitlines():
        if _Q_START.search(line):
            in_query, where = True, False
        elif in_query and not line.lstrip().startswith("|"):
            in_query = False
        if not in_query:
            continue
        if _Q_RESET.search(line):
            where = False
        if _Q_WHERE.search(line):
            where = True
        if where and _Q_OR.search(line) and not re.search(r"(?i)\bКОГДА\b", line):
            n_or += 1
        n_like += len(_Q_LIKE.findall(line))
        n_union += len(_Q_UNION.findall(line))
        if not _Q_FROMLINE.match(line):
            n_dots += len(_Q_DOTS.findall(line))
    return n_or, n_like, n_union, n_dots


GRAPH_ONLY = {"full_text", "module_body", "smell_or", "smell_like", "smell_union", "smell_dots", "body_crc", "lock_loop", "lock_wide", "lock_excl", "tx_loop", "tx_query_loop", "sketch", "body_hash", "approx", "comment_lines", "smell_star", "smell_virtual", "smell_nested"}  # только для графа, в Qdrant не пишем
SKETCH_K = 32  # размер bottom-k сигнатуры для поиска клонов
CLONE_MIN_LINES = 25
_CLOSE = re.compile(r"(?i)^\s*(?:КонецЕсли|КонецЦикла|КонецПопытки|EndIf|EndDo|EndTry)\b")
_OUTSIDE_PROC = re.compile(r"(?ims)^[ \t]*(?:Процедура|Функция|Procedure|Function)\b.*?^[ \t]*(?:КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b")
BODY_MAX = 6000  # полный текст в payload; больше — обрезаем (эмбеддинг всё равно видит начало)
VERSION = "procs-v1"


def collection_procs(cfg: dict[str, Any] | None = None) -> str:
    from vector.client import _qdrant_section

    return _qdrant_section(cfg).get("collection_procs") or "onec_procs"


def _stitch(parts: list[str]) -> str:
    """Склейка чанков одного модуля: у чанков, разрезанных по размеру, есть overlap — срезаем его."""
    out = ""
    for p in parts:
        if not out:
            out = p
            continue
        k = 0
        for n in range(min(len(out), len(p), 220), 20, -1):
            if out.endswith(p[:n]):
                k = n
                break
        out += ("" if k else "\n") + p[k:]
    return out


def _module_role(path: str) -> str:
    low = path.lower().replace("\\", "/")
    name = low.rsplit("/", 1)[-1]
    if "managermodule" in name:
        return "manager"
    if "objectmodule" in name:
        return "object"
    if "commandmodule" in name:
        return "command"
    if "/forms/" in low:
        return "form"
    return "module"


def _fix_order(parts: list[tuple[int, str]]) -> list[str]:
    return [b for _, b in sorted(parts, key=lambda x: x[0])]


def _iter_modules_sorted(chunks_jsonl: Path) -> Iterator[tuple[dict[str, Any], str]]:
    cur_path, cur_pl, parts = None, None, []
    with chunks_jsonl.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            pl = d.get("payload") or {}
            if pl.get("content_type") != "Модуль 1С" or not d.get("text"):
                continue
            sp = pl.get("source_path") or ""
            if sp != cur_path:
                if parts:
                    yield cur_pl, _stitch(_fix_order(parts))
                cur_path, cur_pl, parts = sp, pl, []
            parts.append((pl.get("part") or 0, d["text"].split(_CONTEXT_END, 1)[-1].strip("\n")))
    if parts:
        yield cur_pl, _stitch(_fix_order(parts))


def _leading_comment(block: str) -> str:
    """(описание из // над процедурой, без директив)."""
    doc: list[str] = []
    for ln in block.split("\n"):
        s = ln.strip()
        if s.startswith("//"):
            doc.append(s.lstrip("/").strip())
        elif s.startswith("&") or not s:
            continue
        else:
            break
    return " ".join(x for x in doc if x)[:600]


def _read_source(code_dir: Path | None, rel: str) -> str | None:
    """Исходник модуля из выгрузки: точные длина и строки (склейка чанков теряет куски)."""
    if not code_dir or not rel:
        return None
    try:
        f = Path(code_dir) / rel
        if f.is_file():
            return f.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    except OSError:
        pass
    return None


def iter_procs(chunks_jsonl: Path, code_dir: Path | str | None = None) -> Iterator[dict[str, Any]]:
    for pl0, code in _iter_modules_sorted(chunks_jsonl):
        path = str(pl0.get("source_path") or "")
        src_text = _read_source(Path(code_dir) if code_dir else None, path)
        approx = src_text is None  # нет текстового файла (обычная форма): строки и длина приблизительные
        code = src_text or code
        role = _module_role(path)
        form = None
        mm = re.search(r"/Forms/([^/]+)/", path.replace("\\", "/"))
        if mm:
            form = mm.group(1)
        # код вне процедур (инициализация модуля): вызовы оттуда тоже вызовы
        module_body = _OUTSIDE_PROC.sub("", code)
        offset = 0
        for block in _split_by_procedures(code):
            line_start = code.count("\n", 0, max(code.find(block), 0)) + 1
            m = _DECL.search(block)
            if not m:
                continue  # шапка модуля без процедур (переменные, #Область) — не процедура
            line_start += block.count("\n", 0, m.start())  # строка самого объявления, а не комментария/директивы над ним
            kind, name, params, tail = m.group(1), m.group(2), m.group(3), m.group(4)
            sig = f"{kind} {name}({params.strip()}){(' ' + tail.strip()) if tail.strip() else ''}".strip()[:300]
            export = bool(re.search(r"\bЭкспорт\b|\bExport\b", sig, re.I))
            directive = ""
            for ln in block[: m.start()].split("\n"):
                if ln.strip().startswith("&"):
                    directive = ln.strip()
            doc = _leading_comment(block[: m.start()])
            body = block[m.start():]
            em = _END_PROC.search(body, m.end())
            if em:  # склейка чанков могла примешать соседей: считаем только до собственного конца
                body = body[:em.end()]
            callees: list[str] = []
            for pref, nm in _CALL.findall(body[len(m.group(0)):]):
                if nm.lower() in _SKIP:
                    continue
                callees.append(f"{pref}.{nm}" if pref else nm)
            callees = list(dict.fromkeys(callees))[:400]  # индекс «кто кого вызывает»: 40 теряли вызовы у крупных процедур
            selects = len(re.findall(r"\bВЫБРАТЬ\b|\bSELECT\b", body, re.I))
            # «запрос» = объект Новый Запрос; ВЫБРАТЬ — части пакета/объединения, их десятки в одном запросе
            queries = len(re.findall(r"\bНовый\s+Запрос\b|\bNew\s+Query\b", body, re.I)) or (1 if selects else 0)
            branches = nesting = depth = loop_depth = loop_queries = 0
            tx_open = 0
            lock_loop = tx_loop = tx_query_loop = 0
            body_nc = "\n".join(x for x in body.splitlines() if not x.lstrip().startswith("//"))
            code_lines = comment_lines = 0
            line_hashes: set[int] = set()
            line_seq: list[int] = []
            for source_line in body.splitlines():
                line = source_line.split("//", 1)[0]
                if source_line.lstrip().startswith("//"):
                    comment_lines += 1
                if line.strip():
                    code_lines += 1  # без пустых строк и комментариев
                    h = zlib.crc32(" ".join(line.lower().split()).encode("utf-8"))
                    line_hashes.add(h)
                    line_seq.append(h)
                if _CLOSE.match(line):
                    depth = max(0, depth - 1)
                if _LOOP_CLOSE.match(line):
                    loop_depth = max(0, loop_depth - 1)
                if _LOOP_OPEN.match(line):
                    loop_depth += 1
                if loop_depth and _EXEC.search(line):
                    loop_queries += 1
                    if tx_open:
                        tx_query_loop += 1  # запрос в цикле внутри транзакции — блокировки держатся всё время цикла
                if loop_depth and _LOCK_DO.search(line):
                    lock_loop += 1
                if _TX_BEGIN.search(line):
                    if loop_depth:
                        tx_loop += 1
                    tx_open += 1
                if _TX_END.search(line):
                    tx_open = max(0, tx_open - 1)
                if _BRANCH.match(line):
                    branches += 1
                if _OPEN.match(line):
                    depth += 1
                    nesting = max(nesting, depth)
            ident = f"{path}::{name}::{line_start}"
            yield {
                "id": ident,
                "proc_name": name,
                "kind": "function" if kind.lower() in ("функция", "function") else "procedure",
                "signature": sig,
                "export": export,
                "directive": directive,
                "doc": doc,
                "text": body[:BODY_MAX],
                "full_text": body,  # графу нужен весь текст: вызовы и чтения таблиц бывают дальше BODY_MAX
                "module_body": module_body,
                "truncated": len(body) > BODY_MAX,
                "lines": body.count("\n") + 1,
                "code_lines": code_lines,
                "comment_lines": comment_lines,
                "approx": approx,
                "smell_star": len(_SMELL_STAR.findall(body_nc)),
                "smell_virtual": len(_SMELL_VIRT.findall(body_nc)),
                "smell_nested": len(_SMELL_NESTED.findall(body_nc)),
                **dict(zip(("smell_or", "smell_like", "smell_union", "smell_dots"), query_smells(body_nc))),
                "body_crc": zlib.crc32(",".join(map(str, line_seq)).encode()),  # отпечаток текста без комментариев и пробелов — для сравнения сборок
                "lock_loop": lock_loop,
                "tx_loop": tx_loop,
                "tx_query_loop": tx_query_loop,
                # блокировка таблицы целиком: Добавить("Регистр…") без УстановитьЗначение/ИсточникДанных
                "lock_wide": 1 if (_LOCK_NEW.search(body_nc) and _LOCK_ADD.search(body_nc) and not _LOCK_KEYS.search(body_nc)) else 0,
                "lock_excl": len(_LOCK_EXCL.findall(body_nc)),
                "sketch": tuple(sorted(line_hashes)[:SKETCH_K]) if code_lines >= CLONE_MIN_LINES else (),
                "body_hash": zlib.crc32(("\n".join(sorted(map(str, line_hashes)))).encode()) if code_lines >= CLONE_MIN_LINES else 0,
                "queries": queries,
                "branches": branches,
                "loop_queries": loop_queries,
                "nesting": nesting,
                "callees": callees,
                "words": proc_words([name]),
                "source_path": path,
                "object_name": pl0.get("object_name"),
                "metadata_class": pl0.get("metadata_class"),
                "module_role": role,
                "form_name": form,
                "line_start": line_start,
            }


def embed_text(p: dict[str, Any]) -> str:
    head = f"{p['signature']}"
    ctx = f"объект={p.get('object_name') or ''}; {p.get('module_role') or ''}"
    parts = [head, ctx]
    if p.get("doc"):
        parts.append(p["doc"])
    parts.append(p["text"][len(p["signature"]):][:700])
    return "\n".join(parts)


def _pid(ident: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"1c-rag-proc:{ident}"))


def ensure_procs_collection(client: Any, name: str, dim: int, *, recreate: bool = False) -> None:
    names = {c.name for c in client.get_collections().collections}
    if name in names and recreate:
        client.delete_collection(name)
        names.discard(name)
    if name in names:
        return
    client.create_collection(collection_name=name, vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE))
    for field, schema in (
        ("proc_name", qm.PayloadSchemaType.KEYWORD),
        ("object_name", qm.PayloadSchemaType.KEYWORD),
        ("module_role", qm.PayloadSchemaType.KEYWORD),
        ("metadata_class", qm.PayloadSchemaType.KEYWORD),
        ("export", qm.PayloadSchemaType.BOOL),
        ("source_path", qm.PayloadSchemaType.TEXT),
        ("words", qm.PayloadSchemaType.TEXT),
        ("doc", qm.PayloadSchemaType.TEXT),
        ("text", qm.PayloadSchemaType.TEXT),
    ):
        try:
            client.create_payload_index(collection_name=name, field_name=field, field_schema=schema)
        except Exception:  # noqa: BLE001
            pass


def index_procs(cfg: dict[str, Any], chunks_jsonl: Path | str, *, recreate: bool = False, batch_size: int = 64,
                log: Any = None, limit: int = 0) -> dict[str, Any]:
    path = Path(chunks_jsonl)
    if not path.is_file():
        return {"ok": False, "error": f"Нет файла: {path}"}
    reset_qdrant_cache()
    client = get_qdrant(cfg)
    emb = Embedder(cfg)
    col = collection_procs(cfg)
    ensure_procs_collection(client, col, emb.vector_size, recreate=recreate)

    batch: list[dict[str, Any]] = []
    total = upserted = skipped = 0

    def flush() -> None:
        nonlocal batch, upserted, skipped
        if not batch:
            return
        ids = [_pid(p["id"]) for p in batch]
        have: dict[str, Any] = {}
        if not recreate:
            try:
                got = _retry(lambda: client.retrieve(collection_name=col, ids=ids, with_payload=["ver", "text_len"], with_vectors=False), log=log)
                have = {str(r.id): r.payload or {} for r in got}
            except Exception:  # noqa: BLE001
                have = {}
        todo = [p for p, i in zip(batch, ids) if have.get(i, {}).get("ver") != VERSION + str(len(p["text"]))]
        skipped += len(batch) - len(todo)
        if todo:
            vecs = emb.embed_batch([emb.prepare_passage(embed_text(p), max_chars=1100) for p in todo])
            _check_vectors(vecs)
            pts = [
                qm.PointStruct(id=_pid(p["id"]), vector=v, payload={**{k: v for k, v in p.items() if k not in GRAPH_ONLY}, "ver": VERSION + str(len(p["text"]))})
                for p, v in zip(todo, vecs)
            ]
            _retry(lambda: client.upsert(collection_name=col, points=pts), log=log)
            _verify_written(client, col, pts, log=log)
            upserted += len(pts)
        batch = []

    for p in iter_procs(path):
        total += 1
        batch.append(p)
        if len(batch) >= batch_size:
            flush()
            if log and total % (batch_size * 20) < batch_size:
                log(f"  … процедур {total}, записано {upserted}, без изменений {skipped}")
        if limit and total >= limit:
            break
    flush()
    zero, n = count_zero_vectors(client, col)
    return {"ok": zero == 0, "collection": col, "procs_read": total, "upserted": upserted, "skipped": skipped,
            "points": n, "zero_vectors": zero}


def search_procs(query: str, *, limit: int = 10, cfg: dict[str, Any] | None = None, export_only: bool = False,
                 object_name: str = "") -> list[dict[str, Any]]:
    """Смысловой поиск по процедурам + лексика по имени/описанию (RRF)."""
    from config import load_config

    cfg = cfg or load_config()
    client = get_qdrant(cfg)
    col = collection_procs(cfg)
    must = []
    if export_only:
        must.append(qm.FieldCondition(key="export", match=qm.MatchValue(value=True)))
    if object_name:
        must.append(qm.FieldCondition(key="object_name", match=qm.MatchValue(value=object_name)))
    flt = qm.Filter(must=must) if must else None
    vec = Embedder(cfg).embed_query(query)
    sem = client.query_points(collection_name=col, query=vec, limit=limit * 3, query_filter=flt, with_payload=True).points
    words = [w for w in re.findall(r"[А-Яа-яЁёA-Za-z0-9]{4,}", query.lower())][:6]
    lex: list[Any] = []
    for w in words:
        for field in ("words", "doc"):
            try:
                pts, _ = client.scroll(
                    collection_name=col,
                    scroll_filter=qm.Filter(must=must + [qm.FieldCondition(key=field, match=qm.MatchText(text=w[:6]))]),
                    limit=limit * 2, with_payload=True, with_vectors=False,
                )
                lex.extend(pts)
            except Exception:  # noqa: BLE001
                pass
    score: dict[str, float] = {}
    byid: dict[str, Any] = {}
    for rank, p in enumerate(sem):
        score[str(p.id)] = score.get(str(p.id), 0) + 1 / (60 + rank)
        byid[str(p.id)] = p
    seen_lex: dict[str, int] = {}
    for p in lex:
        seen_lex[str(p.id)] = seen_lex.get(str(p.id), 0) + 1
        byid.setdefault(str(p.id), p)
    for rank, (pid, _) in enumerate(sorted(seen_lex.items(), key=lambda x: -x[1])):
        score[pid] = score.get(pid, 0) + 1 / (60 + rank)
    out = []
    for pid, s in sorted(score.items(), key=lambda x: -x[1])[:limit]:
        pl = dict(byid[pid].payload or {})
        pl.pop("text", None)
        pl["score"] = round(s, 4)
        out.append(pl)
    return out
