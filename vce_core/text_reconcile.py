"""Model-free, source-grounded post-processing for the generic analysis report."""

import re
import unicodedata
from typing import Any, Dict, List

def _is_standard_name(name):
    return re.search(r"(?:\bГОСТ\b|\bСП\s*\d|\bSP\s*\d|\bСНиП\b|\bISO\s*\d|\bIEC\s*\d|\bEN\s*\d|\bASTM\b|\bANSI\b)", name, re.I) is not None


def postprocess_text_llm_payload(payload, segments, original_summary=""):
    """Run the full deterministic post-processing chain in engine order."""
    parsed = reconcile_text_llm_result(payload, segments, original_summary)
    parsed = _finalize_analysis_payload(parsed, segments, original_summary)
    return parsed


def format_text_llm_scene_timestamp(seconds: Any) -> str:
    """Return HH:MM:SS based on engine scene timing, never on LLM-generated strings."""
    try:
        total = max(0, int(round(float(seconds or 0))))
    except (TypeError, ValueError):
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}"

def _text_llm_normalize_list(value: Any, item_limit: int = 24) -> List[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:item_limit]:
        if isinstance(item, str) and item.strip():
            out.append(item.strip()[:500])
    return out


def _statement_key(text: str) -> str:
    return " ".join(text.split()).rstrip(".")


def _speech_context_key(text: str) -> str:
    # Normalize typography only to detect omitted context. Evidence and displayed text stay exact.
    value = " ".join(text.split()).casefold()
    glyphs = str.maketrans({
        "«": '"', "»": '"', "„": '"', "“": '"', "”": '"',
        "‘": "'", "’": "'", "–": "—", "―": "—",
    })
    for mark in set(value):
        if not mark.isascii() and unicodedata.category(mark) == "Po":
            # Fold punctuation forms only, leaving digits, signs and lexical text intact.
            equivalent = unicodedata.normalize("NFKC", mark).replace("。", ".")
            if equivalent and all(char in ".!?" for char in equivalent):
                glyphs[ord(mark)] = equivalent
    value = value.translate(glyphs)
    value = re.sub(r"(?<=[^\W\d_])(?: *— *| +- +)(?=[^\W\d_])", " — ", value)
    # Question marks stay question marks. A run after a digit can be a numeric expression.
    value = re.sub(r"""(?<=[^\W\d_]|["')\]]) *[.!]+(?=["')\]]?(?: |$))""", ".", value)
    final_stop = re.compile(r"""(?<=[\w"')\]])\.$""")
    value = final_stop.sub("", value)
    if len(value) > 1 and value[0] == value[-1] == '"':
        return final_stop.sub("", value[1:-1].strip())
    return value


def _is_speech_excerpt(text: str, speech: str) -> bool:
    """Identify a literal part of a scene's speech despite neutral typographic edits."""
    excerpt = _speech_context_key(text)
    utterance = _speech_context_key(speech)
    if not excerpt or not utterance or excerpt == utterance:
        return False
    left = r"(?<![\w+−±—-])(?<![+−±—-] )" if excerpt[0].isdigit() else r"(?<!\w)"
    right = r"""(?!\w|[.!"')\] ]*[?؟])"""
    if excerpt[-1].isdigit():
        right += r"(?![.,:/]\d| ?!)"
    return re.search(left + re.escape(excerpt) + right, utterance) is not None


def reconcile_text_llm_result(payload: Dict[str, Any], segments: List[Dict[str, Any]], original_summary: str) -> Dict[str, Any]:
    """Reconcile claims with evidence, keep support strict, and avoid duplicate key points."""
    import difflib

    key_point_limit = 260
    transcript_note = "Полная реплика сохранена в исходном транскрипте."

    def _norm(value: Any) -> str:
        return re.sub(r"\W+", " ", str(value or "").casefold(), flags=re.UNICODE).strip()

    def _compact(value: Any, limit: int = 260) -> str:
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if len(value) <= limit:
            return value
        return value[:limit - 1].rstrip(" ,;:.") + "…"

    def _complete_speech(speech: str) -> str:
        statement = " ".join(speech.split())
        return statement if len(statement) <= key_point_limit else ""

    def _speech_quote(speech: str, attribution: str) -> str:
        statement = _complete_speech(speech).removesuffix(".")
        if not statement:
            return ""
        quote = f"«{statement}»"
        if len(quote) > key_point_limit:
            return ""
        attributed = f"{attribution}: {quote}."
        return attributed if len(attributed) <= key_point_limit else quote

    def _source_text(seg: Dict[str, Any]) -> str:
        tags = seg.get("visual_tags") if isinstance(seg.get("visual_tags"), dict) else {}
        parts = [seg.get("audio_transcript", ""), seg.get("ocr_text", ""), seg.get("visual_description", "")]
        parts.extend(f"{k}: {v}" for k, v in list(tags.items())[:16])
        return " ".join(str(p or "") for p in parts).strip()

    def _tag_text(seg: Dict[str, Any]) -> str:
        tags = seg.get("visual_tags") if isinstance(seg.get("visual_tags"), dict) else {}
        return " ".join(f"{k}: {v}" for k, v in list(tags.items())[:16] if str(v or "").strip())

    def _field_sources(seg: Dict[str, Any]) -> Dict[str, str]:
        return {
            "speech": str(seg.get("audio_transcript", "") or "").strip(),
            "ocr": str(seg.get("ocr_text", "") or "").strip(),
            "visual": str(seg.get("visual_description", "") or "").strip(),
            "tags": _tag_text(seg).strip(),
        }

    _STOP = set(
        (
        "и в во на по к ко с со у о об от до для из за как что это этот эта эти тот там где при ли же а но не ни да или если чтобы также можно должен "
        "должна должны было были быть есть уже ещё еще всего более менее например именно сразу затем потом который которая которые между "
        "через один одна одни свой свои их его ее её она они он мы вы я мне нам вам вас их под что бы то all the a an is are was were be "
        "been of in on at to from and or for with this that it as into by then than shows shown use using user system video scene screen "
        "result said says says that"
        ).split()
    )

    def _tokens(value: Any) -> List[str]:
        raw = re.findall(r"[^\W_]+", str(value or "").casefold(), flags=re.UNICODE)
        aliases = {
            "соответствует": "соответств", "соответствуют": "соответств", "соответствовал": "соответств",
            "соответствие": "соответств", "соответствия": "соответств", "соответствии": "соответств",
            "несоответствие": "несоответств", "несоответствия": "несоответств",
            "уклона": "уклон", "уклоне": "уклон", "уклону": "уклон", "уклоны": "уклон",
            "требования": "требован", "требованию": "требован", "требований": "требован",
            "нормативу": "норматив", "нормативом": "норматив", "нормативные": "норматив",
            "проверки": "провер", "проверку": "провер", "проверка": "провер", "проверке": "провер",
            "генерации": "генерац", "генерация": "генерац", "калькуляторов": "калькулятор",
            "загружается": "загруз", "выгрузка": "выгруз", "выгрузить": "выгруз",
            "коллизий": "коллиз", "коллизии": "коллиз", "атрибутивным": "атрибут", "атрибутам": "атрибут",
            "объектов": "объект", "объекта": "объект", "объект": "объект",
        }
        output = []
        for token in raw:
            if token in _STOP or len(token) < 2:
                continue
            token = aliases.get(token, token)
            if token not in output:
                output.append(token)
        return output

    result_cues = re.compile(r"не\s*соответ|несоответ|не\s*соответств|нарушен|нарушени|не\s*пройден|ошибк|неверн|не\s*выполн|fail(?:ed)?|error|warning", re.I)
    result_topic_cues = re.compile(
        r"не\s*соответ|несоответ|нарушен|нарушени|результат|итог|вывод|заключен|ошибк|предупрежден|warning|error|failed|\bfail\b", re.I
    )
    technical_cues = re.compile(
        r"\\bxml\\b|экспорт|выгруз|интеграц|импорт|\\bbim\\b|\\bcad\\b|модел|сценар|калькулят|"
        r"провер|функц|продукт|поиск|стандарт|норматив|данн|интерфейс|api\\b|атрибут|классифик|требован",
        re.I,
    )

    source_by_id: Dict[int, Dict[str, Any]] = {}
    ordered_ids: List[int] = []
    for seg in segments:
        try:
            sid = int(seg.get("scene_id", 0))
        except (TypeError, ValueError):
            continue
        if sid > 0:
            source_by_id[sid] = seg
            if sid not in ordered_ids:
                ordered_ids.append(sid)
    ordered_ids.sort(key=lambda sid: (float(source_by_id[sid].get("start", 0) or 0), sid))
    if not ordered_ids:
        return payload

    payload = dict(payload)

    # Scene enrichment: drop foreign/duplicate scene IDs, keep concise descriptions, add missing scenes.
    raw_enrichment = payload.get("scene_enrichment", [])
    enrich_by_id: Dict[int, Dict[str, Any]] = {}
    for item in raw_enrichment if isinstance(raw_enrichment, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            sid = int(item.get("scene_id"))
        except (TypeError, ValueError):
            continue
        if sid not in source_by_id or sid in enrich_by_id:
            continue
        speech = str(source_by_id[sid].get("audio_transcript") or "")
        description = str(item.get("improved_description") or "")
        if _is_speech_excerpt(description, speech):
            description = _speech_quote(speech, "В речи говорится") or transcript_note
        points = []
        for entry in _text_llm_normalize_list(item.get("key_points"), 8):
            point = " ".join(entry.split())
            if _is_speech_excerpt(point, speech):
                point = _speech_quote(speech, "В речи говорится")
            if point and len(point) <= 180 and point not in points:
                points.append(point)
        enrich_by_id[sid] = {
            "scene_id": sid,
            "topic": _compact(item.get("topic", ""), 180),
            "improved_description": _compact(description, 1200),
            "key_points": points,
        }

    def _fallback_enrichment(sid: int) -> Dict[str, Any]:
        seg = source_by_id[sid]
        src = _field_sources(seg)
        evidence = " ".join(src.values())
        if result_topic_cues.search(evidence):
            topic = "Результат проверки"
        elif technical_cues.search(evidence):
            topic = "Технический этап"
        elif src["speech"]:
            topic = _compact(re.split(r"[.!?\n]", src["speech"], maxsplit=1)[0], 100) or "Речь в сцене"
        elif src["ocr"]:
            topic = "Текст на экране"
        else:
            topic = "Визуальное содержание"
        desc_parts = []
        if src["visual"]: desc_parts.append("Визуально: " + _compact(src["visual"], 360))
        if src["speech"]:
            spoken = _complete_speech(src["speech"])
            desc_parts.append("Речь: " + spoken if spoken else transcript_note)
        if src["ocr"]: desc_parts.append("Текст на экране: " + _compact(src["ocr"], 220))
        points = []
        if result_topic_cues.search(evidence):
            points.append("Сцена содержит результат проверки или итоговый вывод.")
        elif technical_cues.search(evidence):
            points.append("Сцена показывает технический этап или работу с данными.")
        elif src["speech"]:
            points.append("Сцена содержит речевое пояснение.")
        elif src["ocr"]:
            points.append("Сцена содержит текстовую информацию на экране.")
        return {
            "scene_id": sid,
            "topic": topic,
            "improved_description": " ".join(desc_parts) or "В исходных данных недостаточно описательного материала.",
            "key_points": points,
        }

    missing = [sid for sid in ordered_ids if sid not in enrich_by_id]
    if len(ordered_ids) <= 80:
        for sid in missing:
            enrich_by_id[sid] = _fallback_enrichment(sid)
    else:
        for sid in (ordered_ids[0], ordered_ids[-1]):
            if sid not in enrich_by_id:
                enrich_by_id[sid] = _fallback_enrichment(sid)

    # Keep verbose multimodal dumps (OCR/transcript/frame labels) leak into improved_description.
    description_dump_markers = re.compile(r"\[Кадр\s*\d|Текст на экране\s*:|\bВизуально\s*:|\bРечь\s*:", re.I)
    for sid, item in enrich_by_id.items():
        desc = str(item.get("improved_description", "") or "").strip()
        if not (description_dump_markers.search(desc) or len(desc) > 480 or desc.count("\n") >= 2):
            continue
        seg = source_by_id[sid]
        src = _field_sources(seg)
        visual = re.sub(r"\[Кадр\s+[^\]]+\]\s*", "", src["visual"], flags=re.I).strip()
        speech = src["speech"]
        if visual:
            desc = _compact(visual, 340)
        elif speech and len(speech.split()) >= 8:
            spoken = _complete_speech(speech)
            desc = "Диктор говорит: " + spoken.rstrip(" .;:") + "." if spoken else transcript_note
        elif src["ocr"]:
            desc = "Сцена показывает интерфейс с техническими подписями; подробный OCR сохранён в исходном поле."
        else:
            desc = "В исходных материалах недостаточно сведений для более подробного описания сцены."
        item["improved_description"] = _compact(desc, 430)
        # Scene-level points should summarize meaning, not contain frame/OCR dumps or generic placeholders.
        points = item.get("key_points", []) if isinstance(item.get("key_points"), list) else []
        points = [str(p).strip() for p in points if str(p).strip()]
        if any(description_dump_markers.search(p) for p in points):
            points = []
        item["key_points"] = [_compact(p, 180) for p in points[:3]]

    payload["scene_enrichment"] = [enrich_by_id[sid] for sid in ordered_ids if sid in enrich_by_id]

    # Lexical overlap can suggest a rewrite but cannot substantiate a claim.
    # Bind generated wording to exact source text within a single modality.
    def _supports(claim: str, source_text: str) -> bool:
        key = _statement_key(claim)
        if not key or not source_text:
            return False
        source = re.sub(r"(?m)^\[Кадр\s+[^\]]+\]\s*", "", source_text)
        if key == _statement_key(source):
            return True
        statements = re.split(r"(?<=[.!?。！？])\s+|\n+", source)
        return any(key == _statement_key(statement) for statement in statements)

    source_kinds = ("speech", "ocr", "visual", "tags")
    value_pattern = re.compile(
        r"(?<!\w)([+−-]?\d+(?:[.,]\d+)*)(?:\s*(мм|см|км|мпа|кпа|па|кн|н|кг|м|%)(?!\w))?",
        re.IGNORECASE,
    )

    def _values(text: str):
        return {(number.replace(",", ".").replace("−", "-"), unit.casefold())
                for number, unit in value_pattern.findall(text)}

    def _get_supported_sources(claim: str, seg: Dict[str, Any]) -> List[str]:
        sources = _field_sources(seg)
        # A screen echo does not remove the surrounding spoken context.
        if _is_speech_excerpt(claim, sources["speech"]):
            return []
        return [kind for kind in source_kinds if _supports(claim, sources[kind])]

    def _specific_evidence(point):
        required = _values(point["text"])
        sources = _field_sources(source_by_id[point["scene_id"]])
        verified = []
        for kind in point["evidence"]:
            observed = _values(sources.get(kind, ""))
            if all((number, unit) in observed if unit else any(value == number for value, _ in observed)
                   for number, unit in required):
                verified.append(kind)
        return verified

    point_records = payload.get("key_points", []) if isinstance(payload.get("key_points"), list) else []
    clean_points: Dict[int, Dict[str, Any]] = {}
    other_points = []
    seen_by_scene = set()
    rejected_by_scene: Dict[int, set[str]] = {}
    for point in point_records:
        if not isinstance(point, dict):
            continue
        try:
            sid = int(point.get("scene_id"))
        except (TypeError, ValueError):
            continue
        seg = source_by_id.get(sid)
        if seg is None:
            continue
        text_value = re.sub(r"\s+", " ", str(point.get("text", "") or "")).strip()
        if not text_value:
            continue

        text_key = _norm(text_value)
        claim_key = (sid, text_key, frozenset(_values(text_value)))
        if not text_key or claim_key in seen_by_scene:
            continue
        seen_by_scene.add(claim_key)
        evidence = _get_supported_sources(text_value, seg)
        # When a claim cannot stand on its own, keep the complete spoken quote.
        if not evidence:
            rejected_by_scene.setdefault(sid, set()).add(_statement_key(text_value))
            src = _field_sources(seg)
            speech = src["speech"]
            if speech:
                text_value = _speech_quote(speech, "В речи говорится")
                evidence = ["speech"]
            else:
                kind = "ocr" if src["ocr"] else "visual"
                if kind == "ocr":
                    # Punctuation can be part of a measured value or version.
                    # Preserve an entire source row, or do not derive a fact.
                    ocr = re.sub(r"(?mi)^\[Кадр[ \t]+[^\]\n]+\][ \t]*", "", src[kind])
                    compact_source = next((line.strip() for line in ocr.splitlines() if line.strip()), "")
                    if "ocr" not in _get_supported_sources(compact_source, seg):
                        continue
                else:
                    compact_source = re.sub(r"\[Кадр\s+[^\]]+\]\s*", "", src[kind], flags=re.I)
                    compact_source = re.split(r"[\n!?]+|(?<!\d)\.|\.(?!\d)", compact_source, maxsplit=1)[0].strip()
                if not compact_source or len(compact_source) > 220:
                    continue
                text_value = _compact(compact_source, 220)
                evidence = [kind]
        elif "speech" not in evidence:
            # Prefer concise source-backed enrichment when a model repeats a long source dump.
            norm_source = _norm(_source_text(seg))
            norm_point = _norm(text_value)
            if len(norm_point) >= 70 and (norm_point in norm_source or difflib.SequenceMatcher(None, norm_point, norm_source).ratio() >= 0.80):
                enrichment = enrich_by_id.get(sid, {})
                alternatives = enrichment.get("key_points", []) if isinstance(enrichment.get("key_points"), list) else []
                replacement = next(
                    (str(candidate).strip() for candidate in alternatives if str(candidate).strip() and _get_supported_sources(str(candidate), seg)), ""
                )
                if replacement:
                    text_value = replacement
                    evidence = _get_supported_sources(text_value, seg)
        if not text_value or len(text_value) > key_point_limit:
            continue
        if sid in clean_points:
            other_points.append(clean_points[sid])
        clean_points[sid] = {
            "scene_id": sid,
            "time": format_text_llm_scene_timestamp(seg.get("start", 0)),
            "text": text_value,
            "evidence": evidence,
        }

    # If the model omitted a final/technical beat, recover it with a claim directly grounded in a source.
    for sid in ordered_ids:
        if sid in clean_points:
            continue
        seg = source_by_id[sid]
        src = _field_sources(seg)
        enrich = enrich_by_id.get(sid, {})
        candidate = ""
        spoken_result = result_cues.search(src["speech"]) is not None
        if spoken_result:
            candidate = _speech_quote(src["speech"], "В речи сообщается")
        elif src["speech"] and technical_cues.search(src["speech"]) and len(src["speech"]) <= 220:
            candidate = _compact(src["speech"].rstrip(" .;:—–"), 220)
        else:
            alt = next((str(p).strip() for p in enrich.get("key_points", []) if str(p).strip() and _get_supported_sources(str(p), seg)), "")
            candidate = alt or ""
        if candidate:
            # The wrapper is ours. Its quoted text comes straight from this scene's speech.
            supported = ["speech"] if spoken_result else _get_supported_sources(candidate, seg)
            if supported:
                clean_points[sid] = {"scene_id": sid, "time": format_text_llm_scene_timestamp(seg.get("start", 0)), "text": candidate, "evidence": supported}

    # Remove repeated or near-repeated key-point wording across different scenes. Prefer a
    # scene-enrichment alternative only when the alternative is supported by that scene's own sources.
    def _near_duplicate_claim(a: str, b: str) -> bool:
        na, nb = _norm(a), _norm(b)
        if not na or not nb:
            return False
        if _values(a) != _values(b):
            return False
        if na == nb or difflib.SequenceMatcher(None, na, nb).ratio() >= 0.80:
            return True
        ta, tb = set(_tokens(a)), set(_tokens(b))
        if len(ta) >= 4 and len(tb) >= 4:
            overlap = len(ta & tb) / max(1, min(len(ta), len(tb)))
            if overlap >= 0.86:
                return True
        return False

    accepted = []
    for sid in ordered_ids:
        point = clean_points.get(sid)
        if not point:
            continue
        # A shorter related statement may omit an explicit correction in the speech.
        if "speech" in point["evidence"] or not any(
            _near_duplicate_claim(point["text"], previous["text"]) for previous in accepted
        ):
            accepted.append(point)
            continue
        seg = source_by_id[sid]
        enrichment = enrich_by_id.get(sid, {})
        candidates = []
        for candidate in enrichment.get("key_points", []) if isinstance(enrichment.get("key_points"), list) else []:
            candidate = _compact(candidate, 240)
            if not candidate or _near_duplicate_claim(candidate, point["text"]):
                continue
            if any(_near_duplicate_claim(candidate, previous["text"]) for previous in accepted):
                continue
            supported = _get_supported_sources(candidate, seg)
            if supported:
                candidates.append((candidate, supported))
        if candidates:
            candidate, supported = max(candidates, key=lambda item: (len(_tokens(item[0])), len(item[1])))
            point["text"] = candidate
            point["evidence"] = supported
        # If no grounded alternative exists, keep the original claim rather than inventing facts;
        # a content-preserving duplicate is preferable to an unsupported paraphrase.
        accepted.append(point)

    # Verify entity references against the source scenes.
    fixed_entities: Dict[tuple[str, str], Dict[str, Any]] = {}
    raw_entities = payload.get("entities", []) if isinstance(payload.get("entities"), list) else []
    for entity in raw_entities:
        if not isinstance(entity, dict) or not str(entity.get("name", "")).strip():
            continue
        name = re.sub(r"\s+", " ", str(entity["name"])).strip()[:200]
        n = _norm(name)
        compact_name = n.replace(" ", "")
        is_standard = _is_standard_name(name)
        if re.fullmatch(r"(?:ai)?иипомощник|иипомощник|aиипомощник|aiиипомощник", compact_name, re.I):
            continue  # Generic UI label, not a named entity.
        try:
            input_ids = entity.get("scene_ids", [])
            input_ids = input_ids if isinstance(input_ids, list) else []
        except Exception:
            input_ids = []
        literal = _report_entity_name_pattern(name) if is_standard else None

        def entity_present(seg):
            if literal is not None:
                return any(literal.search(source) is not None for source in _field_sources(seg).values())
            return compact_name in _norm(_source_text(seg)).replace(" ", "")

        ids = []
        for raw_id in input_ids:
            try: sid = int(raw_id)
            except (TypeError, ValueError): continue
            if sid not in source_by_id: continue
            if entity_present(source_by_id[sid]):
                if sid not in ids:
                    ids.append(sid)
        if not ids:
            for sid in ordered_ids:
                if entity_present(source_by_id[sid]):
                    ids.append(sid)
        # No source-backed scene reference means this entity is not supported by the supplied evidence.
        if not ids:
            continue
        entity_type = str(entity.get("type", "other") or "other").strip().lower()[:80]
        if is_standard:
            entity_type = "standard"
        elif entity_type in {"regulatory document", "regulation document", "normative document", "нормативный документ"}:
            entity_type = "standard"
        key = ("standard", " ".join(name.split()).casefold()) if is_standard else ("legacy", _norm(name))
        if key not in fixed_entities:
            fixed_entities[key] = {"name": name, "type": entity_type, "scene_ids": sorted(set(ids))[:30]}
        else:
            current = fixed_entities[key]
            current["scene_ids"] = sorted(set(current["scene_ids"] + ids))[:30]
            if entity_type == "standard" or entity_type == "classification_system":
                current["type"] = entity_type

    payload["entities"] = list(fixed_entities.values())[:60]

    # Keep grounded source-quality notes and actual cross-source disagreements; drop speculative architecture inferences.
    uncertainties = _text_llm_normalize_list(payload.get("uncertainties"), 30)
    channel = re.compile(
        r"аудио|\bреч\w*\b|расшифров\w*|транскрип\w*|субтитр\w*|на экран\w*|экранн\w*|\bocr\b|"
        r"визуальн\w*|\bкадр\w*\b|\baudio\b|\bspeech\b|\btranscript\b|on.screen|\bvisual\b",
        re.I,
    )
    conflict = re.compile(
        r"не совп|противореч|расход|отлича|звучит как|указан\w*|показан\w*|распознан\w* как|"
        r"может быть ошиб\w* распозн|неясн\w*|неч[её]тк|неразборч|unclear|contradict|differs|mismatch|heard as|shown as|read as|однако|тогда как|а на экран",
        re.I,
    )
    quality_only = re.compile(
        r"неразборч|неч[её]тк|нечитаем|обрезан\w*|плох\w* качеств\w*|не удалось различ|неуверенн\w* распознан|искаж[её]н\w* звук|unclear|unreadable|cut off",
        re.I,
    )
    weak_port_inference = re.compile(r"localhost|127\.0\.0\.1|postgres(?:ql)?|:\s*\d{2,5}|порт|database|баз\w* данн", re.I)
    inference_words = re.compile(
        r"может указывать|указывает на|говорит о том|предполагает|возможно означает|вероятно означает|implies|suggests|indicates|could mean", re.I
    )
    clean_uncertainties = []
    for item in uncertainties:
        supported_conflict = bool(channel.search(item) and conflict.search(item))
        if weak_port_inference.search(item) and inference_words.search(item) and not supported_conflict:
            continue
        if quality_only.search(item) or supported_conflict:
            clean_uncertainties.append(item)
    payload["uncertainties"] = list(dict.fromkeys(clean_uncertainties))[:20]

    # for the summary is not an implicit one-item limit for the full report.
    additional = []
    for point in other_points:
        evidence = _specific_evidence(point)
        if evidence:
            additional.append({**point, "evidence": evidence})
    all_points = [*additional, *clean_points.values()]
    ordered = sorted(
        all_points, key=lambda p: (float(source_by_id[p["scene_id"]].get("start", 0) or 0), p["scene_id"])
    )
    unique = {}
    for point in ordered:
        unique.setdefault((_norm(point["text"]), frozenset(_values(point["text"]))), point)
    payload["key_points"] = list(unique.values())
    _append_ocr_observations(payload["key_points"], source_by_id, ordered_ids)

    # A claim rejected by the existing key-point evidence gate must not
    # reappear verbatim as a fact in a different derived report field.
    # Do not apply a new literal-only rule to ordinary summaries/paraphrases.
    def _without_rejected(value, rejected):
        if not isinstance(value, str) or not rejected:
            return value
        if _statement_key(value) in rejected:
            return ""
        parts = re.split(r"(?<=[.!?。！？])\s+|\n+", value)
        kept = [part for part in parts if _statement_key(part) not in rejected]
        return value if len(kept) == len(parts) else " ".join(kept).strip()

    def _accepted_text(sid=None):
        for point in payload["key_points"]:
            point_sid = point["scene_id"]
            if sid is not None and point_sid != sid:
                continue
            if _get_supported_sources(point["text"], source_by_id[point_sid]):
                return point["text"]
        return ""

    def _filtered_items(items, rejected):
        result = []
        for original in items:
            kept = _without_rejected(original, rejected)
            if kept == original or kept:
                result.append(kept)
        return result

    for sid, rejected in rejected_by_scene.items():
        scene = enrich_by_id.get(sid)
        if scene is None:
            continue
        for field in ("topic", "improved_description"):
            original = scene[field]
            kept = _without_rejected(original, rejected)
            if kept != original:
                scene[field] = kept or _accepted_text(sid)
        scene["key_points"] = _filtered_items(scene["key_points"], rejected)

    rejected_globally = {
        claim for claims in rejected_by_scene.values() for claim in claims
        if not any(_get_supported_sources(claim, seg) for seg in source_by_id.values())
    }
    summary = payload.get("executive_summary")
    kept_summary = _without_rejected(summary, rejected_globally)
    if kept_summary != summary:
        payload["executive_summary"] = kept_summary or _accepted_text()
    if rejected_globally and isinstance(payload.get("topics"), list):
        payload["topics"] = _filtered_items(payload["topics"], rejected_globally)
    return payload

def _append_ocr_observations(points, source_by_id, ordered_ids):
    """Keep complete, structured OCR rows whose scopes can be lost in a paraphrase."""
    field = re.compile(r'[^\W\d_]\s*["»”)]?\s*[:=]\s+[+−-]?\d+(?![\d:/-]|\.\d)')
    scoped = re.compile(r'["«“][^"»”\n]{1,100}["»”]\s*[:=]\s+[+−-]?\d+\s*[.]?$')
    existing = {(point["scene_id"], point["text"]) for point in points}
    for sid in ordered_ids:
        source = source_by_id[sid]
        speech = str(source.get("audio_transcript") or "")
        # Secondary OCR is still visible in the raw source; these excerpts
        # come from the ordered primary OCR lines of this scene.
        primary = str(source.get("ocr_text") or "").partition("[FFmpeg/Tesseract OCR]")[0]
        added = []
        for raw in primary.splitlines():
            row = raw.strip()
            if not row or len(row) > 240 or (sid, row) in existing:
                continue
            fields = list(field.finditer(row))
            if not fields or not (scoped.search(row) or (len(fields) > 1 and fields[-1].end() == len(row.rstrip(".")))):
                continue
            if _is_speech_excerpt(row, speech):
                continue
            added.append({
                "scene_id": sid,
                "time": format_text_llm_scene_timestamp(source.get("start", 0)),
                "text": row,
                "evidence": ["ocr"],
            })
            existing.add((sid, row))
            if len(added) == 3:
                break
        points.extend(added)
    points.sort(key=lambda point: (float(source_by_id[point["scene_id"]].get("start", 0) or 0), point["scene_id"]))


def _report_entity_name_pattern(name):
    """Build a case-insensitive OCR literal matcher while allowing line-wrap whitespace."""
    import re as _report_re
    if not isinstance(name, str) or not name.strip():
        return None
    _report_tokens = name.strip().split()
    if not _report_tokens:
        return None
    pattern = r"(?i)(?<![\w])" + r"\s+".join(_report_re.escape(_report_t) for _report_t in _report_tokens) + r"(?![\w])"
    if _is_standard_name(name) and name.strip()[-1:].isdigit():
        pattern += r"(?!\.\d)"
    return _report_re.compile(pattern)

def _link_entities_to_source_scenes(payload, segments):
    """Add scene IDs only when an entity's literal name is visible in that scene's OCR."""
    if not isinstance(payload, dict) or not isinstance(payload.get("entities"), list) or not isinstance(segments, list):
        return 0
    _report_valid_ids = set()
    for _report_seg in segments:
        if isinstance(_report_seg, dict):
            _report_id = _report_seg.get("scene_id")
            if isinstance(_report_id, int) and not isinstance(_report_id, bool):
                _report_valid_ids.add(_report_id)
    _report_changes = 0
    for _report_entity in payload.get("entities", []):
        if not isinstance(_report_entity, dict):
            continue
        _report_name = _report_entity.get("name")
        _report_pattern = _report_entity_name_pattern(_report_name)
        if _report_pattern is None:
            continue
        _report_old = _report_entity.get("scene_ids")
        _report_current = []
        if isinstance(_report_old, list):
            for _report_id in _report_old:
                if isinstance(_report_id, int) and not isinstance(_report_id, bool) and _report_id in _report_valid_ids:
                    if _report_id not in _report_current:
                        _report_current.append(_report_id)
        _report_added = []
        # Avoid broad OCR associations for short acronyms.
        if len(str(_report_name).strip()) >= 4:
            for _report_seg in segments:
                if not isinstance(_report_seg, dict):
                    continue
                _report_id = _report_seg.get("scene_id")
                _report_ocr = str(_report_seg.get("ocr_text", "") or "")
                if isinstance(_report_id, int) and not isinstance(_report_id, bool) and _report_id in _report_valid_ids and _report_pattern.search(_report_ocr):
                    if _report_id not in _report_current:
                        _report_current.append(_report_id)
                        _report_added.append(_report_id)
        _report_current.sort()
        if _report_old != _report_current:
            _report_entity["scene_ids"] = _report_current
            _report_changes += 1
    return _report_changes

def _validate_analysis_payload(payload, segments, global_summary=""):
    """Validate the derived analysis JSON contract; warn rather than abort a video run."""
    _report_issues = []
    if not isinstance(payload, dict):
        print("⚠️ [JSON integrity V4] enhanced_analysis — ожидался JSON-объект.")
        return payload
    if not isinstance(segments, list):
        _report_issues.append("segments не является массивом")
        segments = []
    _report_valid_ids = {
        _report_seg.get("scene_id") for _report_seg in segments
        if isinstance(_report_seg, dict) and isinstance(_report_seg.get("scene_id"), int) and not isinstance(_report_seg.get("scene_id"), bool)
    }
    _report_contract = {
        "executive_summary": str,
        "topics": list,
        "key_points": list,
        "entities": list,
        "scene_enrichment": list,
    }
    for _report_key, _report_type in _report_contract.items():
        if _report_key not in payload:
            _report_issues.append(f"отсутствует поле { _report_key }")
        elif not isinstance(payload[_report_key], _report_type):
            _report_issues.append(f"{_report_key} имеет тип {type(payload[_report_key]).__name__}, ожидался {_report_type.__name__}")
    for _report_key in ("topics",):
        if isinstance(payload.get(_report_key), list) and any(not isinstance(_report_item, str) for _report_item in payload[_report_key]):
            _report_issues.append(f"{_report_key} содержит элементы не-строки")
    for _report_key in ("key_points", "scene_enrichment"):
        _report_value = payload.get(_report_key)
        if isinstance(_report_value, list):
            for _report_idx, _report_item in enumerate(_report_value):
                if not isinstance(_report_item, dict):
                    _report_issues.append(f"{_report_key}[{_report_idx}] не является объектом")
                    continue
                _report_id = _report_item.get("scene_id")
                if _report_id is not None and _report_id not in _report_valid_ids:
                    _report_issues.append(f"{_report_key}[{_report_idx}] ссылается на неизвестную сцену {_report_id!r}")
    _report_scenes = len(_report_valid_ids)
    if _report_issues:
        print("⚠️ [JSON integrity V4] Проверка аналитического JSON нашла замечания:")
        for _report_issue in _report_issues:
            print("   - " + _report_issue)
    else:
        print(f"✅ [JSON integrity V4] Структура аналитики проверена; доступно {_report_scenes} scene_id, ссылки сущностей сверены с OCR.")
    return payload

def _finalize_analysis_payload(payload, segments, global_summary=""):
    """Apply evidence-grounded consistency repairs, then validate the derived analysis payload."""
    if not isinstance(payload, dict):
        return payload
    _report_entity_changes = _link_entities_to_source_scenes(payload, segments)
    if _report_entity_changes:
        print(f"🧭 [JSON integrity V4] Обновлены связи сущностей со сценами: {_report_entity_changes} сущностей.")
    return _validate_analysis_payload(payload, segments, global_summary)
