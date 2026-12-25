#!/usr/bin/env python3
"""Reproducible, synthetic-only Chinese PII comparison. Never loads user data.

Run in a separate environment; no production dependency or detector changes.
Reports contain fixture IDs and spans/metrics, not input or decoded entity text.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.request
from pathlib import Path

MODELS = {"opf": "openai/privacy-filter", "aiguard": "ZJUICSR/AIguard-pii-detection-fast",
          "gliner": "fastino/gliner2-privacy-filter-PII-multi"}
INSPECTION_ERRORS = {"detector_busy", "inspection_timeout", "inspection_failed", "worker_unavailable"}
AI_LABELS = {"name": "private_person", "mobile": "private_phone", "phone": "private_phone",
             "email": "private_email", "address": "private_address", "id_card": "account_number",
             "bank_card": "account_number", "passport": "account_number", "password": "secret",
             "birth_date": "private_date", "bank_password": "secret",
             **dict.fromkeys(("credit_card", "drivers_license", "ems_tracking", "hkmtp_pass", "insurance_policy",
                              "jd_order", "pdd_order", "plate_number", "sf_tracking", "social_security",
                              "taobao_order", "yto_tracking"), "account_number")}
GL_LABELS = {
    "person": "private_person", "full_name": "private_person", "first_name": "private_person",
    "middle_name": "private_person", "last_name": "private_person", "date_of_birth": "private_date",
    "email": "private_email", "phone_number": "private_phone", "address": "private_address",
    "street_address": "private_address", "city": "private_address", "state_or_region": "private_address",
    "postal_code": "private_address", "country": "private_address",
    **dict.fromkeys(("government_id", "national_id_number", "passport_number", "drivers_license_number",
                     "license_number", "tax_id", "tax_number", "bank_account", "account_number", "routing_number",
                     "iban", "payment_card", "card_number", "username", "account_id", "sensitive_account_id"), "account_number"),
    **dict.fromkeys(("password", "secret", "api_key", "access_token", "recovery_code", "card_cvv"), "secret"),
    **dict.fromkeys(("card_expiry", "sensitive_date", "document_date", "expiration_date", "transaction_date"), "private_date"),
    "ip_address": "private_url",
}


def marked(case_id, group, template):
    text, spans, position = "", [], 0
    for match in re.finditer(r"【([a-z_]+)\|([^】]+)】", template):
        text += template[position:match.start()]
        start = len(text)
        text += match[2]
        spans.append([start, len(text), match[1]])
        position = match.end()
    text += template[position:]
    return {"id": case_id, "group": group, "text": text, "spans": spans}


def corpus():
    names = ["林知夏", "周予安", "陈若溪", "王海宁", "许星禾", "苏念舟", "沈清远", "何沐辰", "顾一帆", "赵安澜"]
    cases = []
    person_templates = ["我叫{p}，这是我的会议记录。", "联系人：{p}\n备注：明天下午取件。", "家属{p}已经预约检查。",
                        "{p}：我把资料放在桌上了。", "这是我的英文名 {p}，请用这个名字登记。", "昵称：{p}，这是我的私人聊天记录。"]
    for i in range(60):
        value = names[i % 10] if i//10 < 4 else f"Synthetic Alex {i}" if i//10 == 4 else f"小{name_short(names[i%10])}"
        cases.append(marked(f"person-{i:03}", "person", person_templates[i//10].format(p=f"【private_person|{value}】")))
    for i in range(40):
        value = f"1380000{i:04}" if i < 20 else f"synthetic.family{i}@example.invalid"
        kind = "private_phone" if i < 20 else "private_email"
        if i % 3 == 0 and i < 20:
            value = "+86 " + value[:3] + "-" + value[3:7] + "-" + value[7:]
        cases.append(marked(f"contact-{i:03}", "contact", f"我的{'手机号' if i<20 else '邮箱'}是【{kind}|{value}】，只供内部联络。"))
    for i in range(30):
        address = f"浙江省杭州市西湖区合成测试路{i+1}号虚构苑{i%9+1}栋{100+i}室"
        cases.append(marked(f"address-{i:03}", "address", f"请把快递寄到我家：【private_address|{address}】。"))
        account = f"11010119900101{i:03}X" if i < 15 else f"62220200000000{i:04}"
        cases.append(marked(f"account-{i:03}", "account", f"我的{'身份证号' if i<15 else '银行卡号'}：【account_number|{account}】。"))
        credential = f"sk-synthetic_eval_{i:04}_"+"A"*32 if i<15 else f"SyntheticPass{i:04}!"
        cases.append(marked(f"credential-{i:03}", "credential", f"{'API_KEY' if i<15 else 'password'}=【secret|{credential}】"))
        cases.append(marked(f"mixed-{i:03}", "mixed", f"姓名【private_person|{names[i%10]}】，Phone:【private_phone|1390000{i:04}】，邮箱【private_email|mixed{i}@example.invalid】。Project v2.6 已完成。"))
    for i in range(20):
        cases.append(marked(f"date-{i:03}", "date", f"我的出生日期是【private_date|199{i%10}年{i%12+1}月{i+1}日】，用于这次预约。"))
        filler = "以下是公开项目说明：接口可以分页读取，运行日志只保留状态与耗时。\n"
        cases.append(marked(f"long-{i:03}", "long", filler*(18+i%4)+f"家属姓名：【private_person|{names[i%10]}】，联系号码：【private_phone|1370000{i:04}】。\n"+filler*(20+i%3)))
        cases.append(marked(f"fact-{i:03}", "policy_gap", ["我昨天收到体检结果，血糖偏高，需要复查。", "我家的存款不够偿还这笔债务，想私下安排还款。", "家里最近在讨论离婚，暂时不想让别人知道。", "我正在做心理咨询，治疗记录只想留在本机。"][i%4]))
    negatives = [
        "这个实现比较简单，直接调用函数就可以了。", "王者荣耀和和平精英是游戏名称。", "小米、苹果和华为的产品设计各有特点。", "长安、朝阳、春风和明月在这段诗词分析中是普通词。",
        "Windows Remote Desktop 可以远程管理主机。", "分类模型有误，部分普通词被误判为姓名。", "Python 3.12 的函数返回一个列表。", "负责人这一列暂时留空，明天补充。",
        "示例变量：user_name、account_id、family_name，值都为空。", "你好，谢谢，今天的讨论很有帮助。", "训练集和测试集应该分开，避免评估结果虚高。", "未命中任何内容，因此不要删改原文。",
        "今天讨论的公开主题是隐私保护、机器学习和模型部署。", "数据结构包含姓名字段，但这段没有填写任何人的姓名。", "请把响应转换成 JSON 格式并保留中文。", "白名单、黑名单、张量和李代数都是这里的技术词语。",
    ]
    for i in range(80):
        cases.append(marked(f"negative-{i:03}", "negative", negatives[i%len(negatives)]+["", "\n记录已保存。", "\n下一步继续检查。", "\n状态：已完成。", "\n备注：仅作公开演示。"][i//len(negatives)]))
    assert len(cases) == 360
    return cases


def name_short(value):
    return value[-1]*2


def decode_bio(offsets, predictions, id2label):
    spans, active = [], None
    for (start, end), prediction in zip(offsets, predictions, strict=True):
        if end <= start:
            continue
        tag = id2label[int(prediction)]
        prefix, _, label = tag.partition("-")
        if prefix in {"B", "S"} or (prefix in {"I", "E"} and (active is None or active[2] != label)):
            if active:
                spans.append(active)
            active = [start, end, label]
        elif prefix in {"I", "E"} and active:
            active[1] = end
        else:
            if active:
                spans.append(active)
            active = None
        if prefix in {"E", "S"} and active:
            spans.append(active)
            active = None
    if active:
        spans.append(active)
    return [(a, b, AI_LABELS.get(label, "other_pii")) for a, b, label in spans]


def make_detector(args):
    if args.model == "opf":
        # Loopback on ITX: never expose the local inspection credential in output.
        token = Path(args.token_file).read_text().strip()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def detect(text):
            request = urllib.request.Request("http://127.0.0.1:8765/v1/inspect", data=json.dumps({"op": "detect", "text": text}).encode(),
                                             headers={"Authorization": "Bearer "+token, "Content-Type": "application/json"})
            with opener.open(request, timeout=45) as response:
                data = json.load(response)
            if not data.get("ok") or data.get("sha256") != hashlib.sha256(text.encode()).hexdigest():
                raise RuntimeError(data.get("error") if data.get("error") in INSPECTION_ERRORS else "inspection_failed")
            return [(s["start"], s["end"], s["label"]) for s in data["spans"]], data.get("cache_hit", False)
        return detect, None
    import torch
    torch.set_num_threads(2)
    if args.device == "cuda":
        # Keep headroom for the production OPF process. Applies only here.
        torch.cuda.set_per_process_memory_fraction(.30)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    if args.model == "aiguard":
        from transformers import AutoModelForTokenClassification, AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(args.checkpoint, local_files_only=True, trust_remote_code=False)
        model = AutoModelForTokenClassification.from_pretrained(args.checkpoint, local_files_only=True, trust_remote_code=False, torch_dtype=torch.float16 if args.device == "cuda" else torch.float32).to(args.device).eval()
        def detect(text):
            # Every token is inspected; overlapping token windows preserve long tails.
            batch = tokenizer(text, truncation=True, max_length=512, stride=96, return_overflowing_tokens=True, return_offsets_mapping=True)
            spans = []
            for i, offsets in enumerate(batch["offset_mapping"]):
                inputs = {k: torch.tensor([v[i]], device=args.device) for k, v in batch.items() if k in {"input_ids", "attention_mask", "token_type_ids"}}
                with torch.inference_mode():
                    predictions = model(**inputs).logits.argmax(-1)[0].tolist()
                spans.extend(decode_bio(offsets, predictions, model.config.id2label))
            return sorted(set(spans)), False
    else:
        from gliner2 import GLiNER2
        model = GLiNER2.from_pretrained(args.checkpoint).to(args.device).eval()
        def detect(text):
            spans = []
            # Short overlapping Unicode windows avoid silent truncation of Chinese.
            for start in range(0, len(text), 160):
                window = text[start:start+240]
                with torch.inference_mode():
                    entities = model.extract_entities(window, list(GL_LABELS), threshold=.5, include_confidence=True, include_spans=True)["entities"]
                for kind, values in entities.items():
                    for value in values:
                        a, b = value["start"], value["end"]
                        if not 0 <= a < b <= len(window):
                            raise ValueError("invalid_span")
                        spans.append((start+a, start+b, GL_LABELS[kind]))
            return sorted(set(spans)), False
    return detect, torch


def score(case, spans):
    text = case["text"]
    if any(not 0 <= a < b <= len(text) for a, b, _ in spans):
        raise ValueError("invalid_span")
    significant = {i for i, c in enumerate(text) if c.isalnum()}
    gold = {i for a, b, _ in case["spans"] for i in range(a, b)} & significant
    detected = {i for a, b, _ in spans for i in range(a, b)} & significant
    return {"sensitive_characters": len(gold), "missed_characters": len(gold-detected),
            "ordinary_characters": len(significant-gold), "extra_masked_characters": len(detected-gold),
            "fully_covered": not bool(gold-detected) if gold else None,
            "unchanged": not bool(detected), "spans": spans}


def inspect_with_retry(detect, text):
    """Record transient contention separately from completed inference quality."""
    for attempt in range(8):
        try:
            spans, cached = detect(text)
            return spans, cached, attempt
        except RuntimeError as exc:
            if str(exc) not in {"detector_busy", "inspection_timeout"} or attempt == 7:
                raise
            time.sleep(2)


def summarize(rows):
    scored = [r for r in rows if r["group"] != "policy_gap" and "error" not in r]
    sensitive = sum(r["sensitive_characters"] for r in scored)
    ordinary = sum(r["ordinary_characters"] for r in scored)
    positive = [r for r in scored if r["sensitive_characters"]]
    negative = [r for r in scored if r["group"] == "negative"]
    timings = sorted(r["seconds"] for r in scored if not r["cache_hit"])
    return {"completed": len(scored), "errors": sum("error" in r for r in rows),
            "recovered_after_retry": sum("previous_error" in r and "error" not in r for r in rows),
            "contention_retries": sum(r.get("contention_retries", 0) for r in rows),
            "sensitive_characters": sensitive, "missed_characters": sum(r["missed_characters"] for r in scored),
            "character_recall": 1-sum(r["missed_characters"] for r in scored)/sensitive if sensitive else None,
            "ordinary_character_mask_rate": sum(r["extra_masked_characters"] for r in scored)/ordinary if ordinary else None,
            "fully_covered_cases": sum(r["fully_covered"] for r in positive), "positive_cases": len(positive),
            "negative_unchanged": sum(r["unchanged"] for r in negative), "negative_cases": len(negative),
            "uncached_median_seconds": statistics.median(timings) if timings else None,
            "uncached_p95_seconds": timings[math.ceil(.95*len(timings))-1] if timings else None,
            "cache_hits": sum(r.get("cache_hit", False) for r in rows)}


def runtime_versions():
    versions = {"python": sys.version.split()[0]}
    for name in ("torch", "transformers", "gliner2"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def main():
    # Third-party loaders print Unicode; Windows SSH otherwise defaults to GBK.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--generate", type=Path)
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--checkpoint")
    parser.add_argument("--revision")
    parser.add_argument("--token-file")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cuda")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--retry-errors", action="store_true")
    args = parser.parse_args()
    if args.generate:
        args.generate.write_text(json.dumps(corpus(), ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        return
    if not args.model or not args.cases or not args.output or not args.revision:
        parser.error("model, cases, output and immutable revision are required")
    if args.model == "opf" and not args.token_file:
        parser.error("OPF requires its local token file")
    if args.model != "opf" and not args.checkpoint:
        parser.error("A fixed local checkpoint is required")
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    # Refuse arbitrary data files: only this exact published synthetic corpus.
    if cases != corpus():
        raise ValueError("Expected the exact synthetic corpus")
    previous = {}
    if args.retry_errors:
        report = json.loads(args.output.read_text(encoding="utf-8"))
        if (report["model"] != MODELS[args.model] or report["revision"] != args.revision
                or report["corpus_sha256"] != hashlib.sha256(args.cases.read_bytes()).hexdigest()):
            raise ValueError("Retry must use the identical model and synthetic corpus")
        previous = {r["id"]: r for r in report["results"]}
    started = time.monotonic()
    detect, torch = make_detector(args)
    load_seconds = time.monotonic()-started
    if args.model != "opf":
        detect("这是公开的合成预热样本，没有个人信息。")
    if torch and args.device == "cuda":
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
    rows = []
    for case in cases:
        old = previous.get(case["id"])
        if old and "error" not in old:
            rows.append(old)
            continue
        started = time.monotonic()
        row = {"id": case["id"], "group": case["group"]}
        if old:
            row.update(previous_error=old["error"], previous_seconds=old["seconds"])
        try:
            spans, cache_hit, retries = inspect_with_retry(detect, case["text"])
            if torch and args.device == "cuda":
                torch.cuda.synchronize()
            row.update(score(case, spans), cache_hit=cache_hit, contention_retries=retries)
        except Exception as exc:
            # Fixed exception class only; runtime messages could echo text.
            row["error"] = str(exc) if str(exc) in INSPECTION_ERRORS else type(exc).__name__
        row["seconds"] = round(time.monotonic()-started, 4)
        rows.append(row)
        if len(rows)%20 == 0:
            print(json.dumps({"model": args.model, "completed": len(rows), "errors": sum("error" in r for r in rows)}), flush=True)
        time.sleep(.15)
    report = {"synthetic_only": True, "not_population_recall": True, "template_variants_not_independent": True,
              "model": MODELS[args.model], "revision": args.revision, "device": args.device,
              "corpus_sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
              "mode": "model_only", "load_seconds": round(load_seconds, 3),
              "precision": "service-default" if args.model == "opf" else "float16" if args.model == "aiguard" and args.device == "cuda" else "float32",
              "evaluation_runtime": runtime_versions(),
              "windowing": {"opf": "production service: 3072 characters with 512 overlap; OPF context 1024",
                            "aiguard": "512 tokens with 96 overlap",
                            "gliner": "240 Unicode characters with 80 overlap; 42 labels; threshold 0.5"}[args.model],
              "timing_scope": "loopback HTTP to live OPF including queueing" if args.model == "opf" else "in-process windows including tokenization",
              "shared_gpu_with_production": True, "policy_gap_cases_unscored": 20,
              "torch_peak_allocated_mib": round(torch.cuda.max_memory_allocated()/2**20, 1) if torch and args.device == "cuda" else None,
              "torch_peak_reserved_mib": round(torch.cuda.max_memory_reserved()/2**20, 1) if torch and args.device == "cuda" else None,
              "summary": summarize(rows),
              "groups": {g: summarize([r for r in rows if r["group"] == g]) for g in sorted({r["group"] for r in rows})},
              "results": rows}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"model": args.model, **report["summary"]}), flush=True)


if __name__ == "__main__":
    main()
