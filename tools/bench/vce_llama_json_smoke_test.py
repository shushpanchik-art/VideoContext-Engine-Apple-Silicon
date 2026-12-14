#!/usr/bin/env python3
"""Short real llama.cpp/Metal JSON-format smoke test for Qwen3.5 GGUF."""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path

MODEL_REVISION = "dc40af5d4666acd6ce1c1dd71ec61cee2f1c966e"
MODEL_FILENAME = "qwen3.5-9b-Q4_K_M.gguf"

def find_model() -> Path:
    home = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")).expanduser()
    hub = Path(os.environ.get("HF_HUB_CACHE", home / "hub")).expanduser()
    model = hub / "models--gguf--Qwen3.5-9B-GGUF" / "snapshots" / MODEL_REVISION / MODEL_FILENAME
    if not model.is_file():
        raise FileNotFoundError(f"В локальном кэше отсутствует закреплённый GGUF: {model}")
    return model


def strict_result(raw: str, finish_reason: str) -> None:
    if finish_reason != "stop":
        raise ValueError(f"Недопустимый finish_reason: {finish_reason!r}")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Дублирующийся ключ JSON: {key}")
            result[key] = value
        return result

    payload = json.loads(raw, object_pairs_hook=unique_object)
    if (not isinstance(payload, dict) or payload.keys() != {"ok", "backend"}
            or payload["ok"] is not True or payload["backend"] != "llama.cpp"):
        raise ValueError("Несоответствие полей и типов JSON.")

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-tokens", type=int, default=256)
    args = parser.parse_args()
    if not 64 <= args.max_tokens <= 512:
        parser.error("--max-tokens должен быть в диапазоне 64..512")
    model_path = find_model()
    print("SMOKE_MODEL=" + str(model_path), flush=True)
    print("SMOKE_MAX_TOKENS=" + str(args.max_tokens), flush=True)
    from llama_cpp import Llama
    llm = Llama(model_path=str(model_path), n_gpu_layers=-1, n_ctx=4096, verbose=False)
    try:
        response = llm.create_chat_completion(
            messages=[
                {"role": "system", "content": "Ты — генератор строгого JSON. Верни один полный JSON-объект. Не пиши пояснений, рассуждений или Markdown."},
                {"role": "user", "content": 'Верни ровно объект {"ok":true,"backend":"llama.cpp"}. Не добавляй другие поля.'},
            ],
            max_tokens=args.max_tokens,
            temperature=0.0,
            stream=False,
        )
        choices = response.get("choices") or []
        choice = choices[0] if choices else {}
        raw = str((choice.get("message") or {}).get("content") or "")
        print("SMOKE_FINISH_REASON=" + str(choice.get("finish_reason")), flush=True)
        print("SMOKE_RAW_LENGTH=" + str(len(raw)), flush=True)
        print("SMOKE_FIRST_BRACE_OFFSET=" + str(raw.find("{")), flush=True)
        print("SMOKE_RAW_HEAD=" + raw[:1200], flush=True)
        print("SMOKE_RAW_TAIL=" + raw[-800:], flush=True)
        try:
            strict_result(raw, choice.get("finish_reason"))
        except ValueError as error:
            print(f"SMOKE_JSON=FAILED: {error}", file=sys.stderr, flush=True)
            return 3
        print("SMOKE_JSON=PASSED", flush=True)
        print("SMOKE_USAGE=" + json.dumps(response.get("usage"), ensure_ascii=False), flush=True)
        return 0
    finally:
        llm.close()

if __name__ == "__main__":
    raise SystemExit(main())
