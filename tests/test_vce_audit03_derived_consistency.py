"""Model-free regression for consistency of already-rejected report claims.

The seven cases mirror the independently accepted synthetic R1 suite.
Only the real text postprocessor and the actual model-free formatter AST are
executed. The engine's runtime, models, prompts and media are not imported.
"""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Any, Dict
import unittest

from vce_core import text_reconcile as module


ROOT = Path(__file__).resolve().parents[1]


def require(value, reason):
    if not value:
        raise AssertionError(reason)


def _formatter():
    engine = ROOT / "VideoContextEngine_v3.19.py"
    tree = ast.parse(engine.read_text(encoding="utf-8"))
    selected = []
    for name in ("VCE_INFERENCE_BACKEND_MLX", "VCE_INFERENCE_BACKEND_LLAMA_CPP"):
        matches = [node for node in tree.body if isinstance(node, ast.Assign)
                   and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                   and node.targets[0].id == name]
        require(len(matches) == 1 and isinstance(matches[0].value, ast.Constant)
                and isinstance(matches[0].value.value, str), "formatter literal constant contract")
        selected.extend(matches)
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name == "format_text_llm_report"]
    require(len(nodes) == 1 and not nodes[0].decorator_list, "formatter identity")
    selected.extend(nodes)
    namespace = {"Dict": Dict, "Any": Any}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(engine), "exec"), namespace)
    return namespace["format_text_llm_report"]


def formatter(result):
    return _formatter()(result)


fixture = {
  "segments": [{"scene_id": 1, "start": 12, "ocr_text": "[Кадр 12.00 с]\nAgenda: budget discussion"}],
  "payload": {
    "executive_summary": "Бюджет единогласно утверждён.",
    "topics": ["Бюджет единогласно утверждён.", "Agenda: budget discussion"],
    "key_points": [{"scene_id": 1, "text": "Бюджет единогласно утверждён."}],
    "entities": [],
    "scene_enrichment": [{"scene_id": 1, "topic": "Бюджет единогласно утверждён.", "improved_description": "Бюджет единогласно утверждён.", "key_points": ["Бюджет единогласно утверждён.", "Agenda: budget discussion"]}],
    "uncertainties": []
  }
}
unsupported="Бюджет единогласно утверждён."
agenda="Agenda: budget discussion"
identifier="СП 1.13130.2020"
paraphrase="В повестке предусмотрено обсуждение бюджета."
require(set(fixture)=={"segments","payload"},"fixture shape")
require(fixture["segments"]==[{"scene_id":1,"start":12,"ocr_text":"[Кадр 12.00 с]\n"+agenda}],"source fixture identity")
require(fixture["payload"]=={
    "executive_summary":unsupported,"topics":[unsupported,agenda],
    "key_points":[{"scene_id":1,"text":unsupported}],"entities":[],
    "scene_enrichment":[{"scene_id":1,"topic":unsupported,"improved_description":unsupported,
                         "key_points":[unsupported,agenda]}],"uncertainties":[]},"payload fixture identity")

def original():
    return copy.deepcopy(fixture["segments"]),copy.deepcopy(fixture["payload"])
def model_point(sid,text):return dict(scene_id=sid,text=text)
def scene_item(sid,topic,description,points):
    return dict(scene_id=sid,topic=topic,improved_description=description,key_points=points)
def actual(name, segments, payload):
    before=copy.deepcopy(segments)
    result=module.postprocess_text_llm_payload(payload,segments)
    txt=formatter(result)
    require(segments==before,"source mutated")
    require(isinstance(result,dict) and isinstance(txt,str),"invalid output")
    # Deterministic real TXT rendering and source-derived scene/time consistency.
    require(formatter(result)==txt,"TXT inconsistent")
    times={s["scene_id"]:module.format_text_llm_scene_timestamp(s["start"]) for s in segments}
    ids=set(times)
    require(all(s["scene_id"] in ids for s in result["scene_enrichment"]),"foreign scene")
    require(all(x["scene_id"] in ids and x["time"]==times[x["scene_id"]] for x in result["key_points"]),"foreign point/time")
    return result,txt

def absent(result,txt,phrase):
    require(phrase not in json.dumps(result,ensure_ascii=False) and phrase not in txt,"unsupported claim escaped derived fields")
def check_point(result,sid,text,time,evidence):
    require(any(p==dict(scene_id=sid,time=time,text=text,evidence=evidence) for p in result["key_points"]),"grounded point missing")

def test_original_regression():
    segments,payload=original()
    result,txt=actual("test_original_regression",segments,payload)
    absent(result,txt,unsupported)
    check_point(result,1,agenda,"00:00:12",["ocr"])
    require(result["executive_summary"]==agenda and result["topics"]==[agenda],"exact report fallback")
    require(result["scene_enrichment"]==[scene_item(1,agenda,agenda,[agenda])],"exact scene fallback")
    require(agenda in txt and f"[00:00:12] {agenda}" in txt,"positive OCR lost")

def test_mixed_exact_sentences_and_identifier():
    segments,payload=original()
    version="Версия: 2.8.4."
    segments[0]["ocr_text"]+="\n"+identifier+"\n"+version
    combined=agenda+". "+unsupported+" "+identifier+"."
    expected=agenda+". "+identifier+"."
    payload["executive_summary"]=combined
    payload["topics"]=[unsupported,agenda,version+" "+unsupported,identifier]
    payload["scene_enrichment"]=[scene_item(1,combined,combined,[unsupported,agenda,version+" "+unsupported,identifier])]
    payload["key_points"].extend([model_point(1,identifier),model_point(1,version)])
    result,txt=actual("test_mixed_exact_sentences_and_identifier",segments,payload)
    absent(result,txt,unsupported)
    require(result["executive_summary"]==expected and result["topics"]==[agenda,version,identifier],"mixed report field lost")
    require(result["scene_enrichment"]==[scene_item(1,expected,expected,[agenda,version,identifier])],"mixed scene field lost")
    check_point(result,1,agenda,"00:00:12",["ocr"])
    check_point(result,1,identifier,"00:00:12",["ocr"])
    check_point(result,1,version,"00:00:12",["ocr"])
    require(identifier in txt and version in txt,"literal identifier/version lost")

def test_same_claim_supported_in_other_scene():
    segments,payload=original()
    segments.append(dict(scene_id=2,start=27,audio_transcript=unsupported))
    payload["key_points"].append(model_point(2,unsupported))
    payload["scene_enrichment"].append(scene_item(2,unsupported,unsupported,[unsupported]))
    result,txt=actual("test_same_claim_supported_in_other_scene",segments,payload)
    require(result["executive_summary"]==unsupported and result["topics"]==[unsupported,agenda],"actual report-level source ignored")
    require(result["scene_enrichment"]==[scene_item(1,agenda,agenda,[agenda]),scene_item(2,unsupported,unsupported,[unsupported])],"scene-specific attribution lost")
    check_point(result,1,agenda,"00:00:12",["ocr"])
    check_point(result,2,unsupported,"00:00:27",["speech"])
    require(unsupported in txt,"actual source lost")

def test_unknown_scene_does_not_filter_valid_content():
    segments,payload=original()
    payload["key_points"]=[model_point(99,paraphrase),model_point(1,agenda)]
    payload["executive_summary"]=paraphrase
    payload["topics"]=[paraphrase,agenda]
    payload["scene_enrichment"]=[scene_item(1,paraphrase,paraphrase,[paraphrase,agenda])]
    result,txt=actual("test_unknown_scene_does_not_filter_valid_content",segments,payload)
    require(result["executive_summary"]==paraphrase and result["topics"]==[paraphrase,agenda],"invalid scene contaminated report")
    require(result["scene_enrichment"]==[scene_item(1,paraphrase,paraphrase,[paraphrase,agenda])],"invalid scene contaminated valid scene")
    check_point(result,1,agenda,"00:00:12",["ocr"])
    require(paraphrase in txt,"legitimate unrelated paraphrase lost")

def test_empty_fallback_requires_real_evidence():
    segments,payload=original()
    segments[0]["ocr_text"]=" ".join(["Контрольный абзац"]*30)
    payload["topics"]=[unsupported]
    payload["scene_enrichment"]=[scene_item(1,unsupported,unsupported,[unsupported])]
    result,txt=actual("test_empty_fallback_requires_real_evidence",segments,payload)
    absent(result,txt,unsupported)
    require(result["key_points"]==[] and result["executive_summary"]=="" and result["topics"]==[],"invented fallback")
    require(result["scene_enrichment"]==[scene_item(1,"","",[])],"invented scene fallback")

def test_unrelated_paraphrase_survives_rejection():
    segments,payload=original()
    payload["executive_summary"]=paraphrase
    payload["topics"]=[paraphrase,unsupported,agenda]
    payload["scene_enrichment"]=[scene_item(1,paraphrase,paraphrase,[paraphrase,unsupported,agenda])]
    result,txt=actual("test_unrelated_paraphrase_survives_rejection",segments,payload)
    absent(result,txt,unsupported)
    require(result["executive_summary"]==paraphrase and result["topics"]==[paraphrase,agenda],"broad summary censorship")
    require(result["scene_enrichment"]==[scene_item(1,paraphrase,paraphrase,[paraphrase,agenda])],"unrelated scene paraphrase lost")
    check_point(result,1,agenda,"00:00:12",["ocr"])
    require(paraphrase in txt,"paraphrase absent from TXT")

def test_supported_fields_remain_exact():
    segments,payload=original()
    segments[0]["ocr_text"]+="\n"+identifier
    payload["executive_summary"]=agenda
    payload["topics"]=[agenda,identifier]
    payload["key_points"]=[model_point(1,agenda),model_point(1,identifier)]
    payload["scene_enrichment"]=[scene_item(1,agenda,identifier,[agenda,identifier])]
    result,txt=actual("test_supported_fields_remain_exact",segments,payload)
    expected={"executive_summary":agenda,"topics":[agenda,identifier],"entities":[],"uncertainties":[],
        "scene_enrichment":[scene_item(1,agenda,identifier,[agenda,identifier])],
        "key_points":[dict(scene_id=1,time="00:00:12",text=agenda,evidence=["ocr"]),
                      dict(scene_id=1,time="00:00:12",text=identifier,evidence=["ocr"])]}
    require(result==expected,"supported structured fields changed")
    # Formatter is original source AST, not reimplemented rendering.
    expected_txt="\n"+"="*56+"\nСМЫСЛОВОЙ АНАЛИЗ И СТРУКТУРИРОВАНИЕ\n"+"="*56+"\n\nКРАТКОЕ РЕЗЮМЕ\n"+agenda
    expected_txt+="\n\nОСНОВНЫЕ ТЕМЫ\n- "+agenda+"\n- "+identifier
    expected_txt+="\n\nКЛЮЧЕВЫЕ ТЕЗИСЫ\n- [00:00:12] "+agenda+"\n- [00:00:12] "+identifier
    expected_txt+="\n\nСТРУКТУРА ПО СЦЕНАМ\n- Сцена 1: "+agenda+"\n  "+identifier+"\n  • "+agenda+"\n  • "+identifier+"\n"
    require(txt==expected_txt,"supported exact TXT changed")


class Audit03DerivedConsistencyTests(unittest.TestCase):
    def test_original_regression(self):
        test_original_regression()

    def test_mixed_exact_sentences_and_identifier(self):
        test_mixed_exact_sentences_and_identifier()

    def test_same_claim_supported_in_other_scene(self):
        test_same_claim_supported_in_other_scene()

    def test_unknown_scene_does_not_filter_valid_content(self):
        test_unknown_scene_does_not_filter_valid_content()

    def test_empty_fallback_requires_real_evidence(self):
        test_empty_fallback_requires_real_evidence()

    def test_unrelated_paraphrase_survives_rejection(self):
        test_unrelated_paraphrase_survives_rejection()

    def test_supported_fields_remain_exact(self):
        test_supported_fields_remain_exact()


if __name__ == "__main__":
    unittest.main()
