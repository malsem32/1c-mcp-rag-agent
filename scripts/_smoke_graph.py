"""Проверка точных связей графа на маленькой синтетической конфигурации."""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import vector.graph as graph  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        graph.ROOT = Path(tmp)
        source = Path(tmp) / "chunks.jsonl"
        catalog = Path(tmp) / "object_catalog.jsonl"
        objects = [
            {"folder": "Documents", "name": "TestDoc", "full_name": "Документ.TestDoc", "synonym": "Тестовый документ"},
            {"folder": "AccumulationRegisters", "name": "TestReg", "full_name": "РегистрНакопления.TestReg"},
        ]
        catalog.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in objects), encoding="utf-8")
        path = "Documents/TestDoc/Ext/ObjectModule.bsl"
        body = 'Процедура Alpha() Экспорт\nЗапрос.Текст = "ВЫБРАТЬ X ИЗ РегистрНакопления.TestReg КАК X";\nКонецПроцедуры'
        chunks = [
            {"id": "m", "text": "// --- КОНЕЦ КОНТЕКСТА ---\n" + body,
             "payload": {"content_type": "Модуль 1С", "source_path": path, "object_name": "TestDoc", "part": 0}},
            {"id": "q", "text": "ВЫБРАТЬ X ИЗ Документ.TestDoc КАК X",
             "payload": {"content_type": "Запрос 1С", "source_path": "Documents/TestDoc/Forms/F/Ext/Form.xml"}},
            {"id": "a", "text": "Процедура Foo() Экспорт\nЕсли Истина Тогда\nB.Bar();\nКонецЕсли;\nКонецПроцедуры",
             "payload": {"content_type": "Модуль 1С", "source_path": "CommonModules/A/Ext/Module.bsl", "object_name": "A", "part": 0}},
            {"id": "b", "text": "Процедура Bar() Экспорт\nA.Foo();\nКонецПроцедуры",
             "payload": {"content_type": "Модуль 1С", "source_path": "CommonModules/B/Ext/Module.bsl", "object_name": "B", "part": 0}},
        ]
        source.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in chunks), encoding="utf-8")
        cfg = {"qdrant": {"collection_code": "smoke_graph"}}
        result = graph.build_graph(cfg, source=source)
        assert result["nodes"] >= 5, result
        reg = graph.neighbors(cfg, "object:AccumulationRegisters:TestReg")
        assert any(e["kind"] == "reads" for e in reg["edges"]), reg
        doc = graph.neighbors(cfg, "object:Documents:TestDoc")
        assert any(e["kind"] == "has_query" for e in doc["edges"]), doc
        assert graph.search(cfg, "Тестовый документ")
        assert not graph.search(cfg, "NoSuchObjectZZZ")
        assert graph.cycles(cfg)["total"] == 1
        foo = next(n for n in graph.search(cfg, "Foo") if n["kind"] == "procedure")
        assert graph.metrics(cfg, foo["id"])["metrics"]["branches"] == 1
        assert any(n["label"] == "Bar" for n in graph.impact(cfg, foo["id"])["items"])
        print("OK graph", result["nodes"], result["edges"])


if __name__ == "__main__":
    main()
