"""Acceptance: LLM gate, JSON validation, evidence check, second review, votes, fail-open."""
from __future__ import annotations

import json

import pytest

from astrbot_plugin_qq_group_guard.defaults import default_config
from astrbot_plugin_qq_group_guard.judge import (
    STAGE1_SYSTEM_PROMPT,
    STAGE2_SYSTEM_PROMPT,
    JudgeEngine,
    JudgeParseFailure,
)

RULE = {
    "id": "insult",
    "name": "人身攻击/辱骂",
    "description": "使用侮辱性词汇攻击群成员",
    "include_examples": ["你是傻逼"],
    "exclude_examples": ["这游戏真傻逼"],
    "severity": "high",
    "enabled": True,
    "actions": {"warn": True, "recall": False, "mute_minutes": 0, "kick": False},
}


def _candidate(text="你是傻逼", mid="m1"):
    return {
        "message_id": mid,
        "nickname": "测试用户",
        "role": "member",
        "text": text,
        "quote": "",
        "time": "2026-01-01T12:00:00+08:00",
    }


def _stage1(verdict="violation", rule_id="insult", confidence=85, evidence="傻逼", mid="m1", reason="人身攻击"):
    return json.dumps(
        {
            "results": [
                {
                    "message_id": mid,
                    "verdict": verdict,
                    "rule_id": rule_id,
                    "confidence": confidence,
                    "evidence": evidence,
                    "reason": reason,
                    "suggested_action": "mute",
                    "mute_minutes": 9999,
                }
            ]
        },
        ensure_ascii=False,
    )


def _stage2(uphold=True, confidence=90, evidence="傻逼", mid="m1", reason="证据确凿"):
    return json.dumps(
        {
            "results": [
                {
                    "message_id": mid,
                    "uphold": uphold,
                    "confidence": confidence,
                    "evidence": evidence,
                    "reason": reason,
                }
            ]
        },
        ensure_ascii=False,
    )


def _config(**overrides):
    cfg = default_config()
    cfg.update(
        {
            "rules": [RULE],
            "review_threshold": 85,
            "second_review_threshold": 85,
            "second_review": True,
            "self_consistency_votes": 1,
            "max_llm_retries": 0,
            "judge_timeout_seconds": 5,
        }
    )
    cfg.update(overrides)
    return cfg


def _make_engine(stage1=None, stage2=None):
    """Queue stage1/stage2 raw responses; tests can inspect per-stage call counts."""
    calls = {"stage1": 0, "stage2": 0}
    stage1 = list(stage1 or [])
    stage2 = list(stage2 or [])

    async def generate(provider_id, system_prompt, user_prompt, temperature):
        if system_prompt == STAGE1_SYSTEM_PROMPT:
            calls["stage1"] += 1
            return stage1.pop(0) if stage1 else _stage1(verdict="normal", rule_id=None, confidence=0, evidence="")
        if system_prompt == STAGE2_SYSTEM_PROMPT:
            calls["stage2"] += 1
            if stage2:
                value = stage2.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
            return _stage2()
        raise AssertionError("unexpected system prompt")

    engine = JudgeEngine(generate, sleep_fn=_no_sleep)
    return engine, calls


async def _no_sleep(_seconds):
    return None


@pytest.mark.asyncio
async def test_confidence_84_is_below_threshold_and_skips_second_review():
    engine, calls = _make_engine([_stage1(confidence=84)])
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "below_threshold"
    assert result.confidence == 84
    assert calls == {"stage1": 1, "stage2": 0}
    # 模型给出的处罚建议不进入放行结果，处置只由阶梯/配置决定
    assert result.suggested_action == "none"
    assert result.mute_minutes == 0


@pytest.mark.asyncio
async def test_confidence_85_enters_second_review_and_both_evidence_required():
    engine, calls = _make_engine(
        [_stage1(confidence=85)], [_stage2(uphold=True, confidence=86)]
    )
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert calls == {"stage1": 1, "stage2": 1}
    assert result.is_violation is True
    assert result.reason_code == "violation"
    assert result.confidence == 85  # 两审取最小值
    assert result.stage2["uphold"] is True


@pytest.mark.asyncio
async def test_second_review_rejection_is_normal():
    engine, calls = _make_engine(
        [_stage1(confidence=90)], [_stage2(uphold=False, confidence=90, reason="引用他人发言")]
    )
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "second_review_rejected"
    assert "引用他人发言" in result.reason
    assert calls["stage2"] == 1


@pytest.mark.asyncio
async def test_fabricated_evidence_is_rejected_even_at_high_confidence():
    engine, calls = _make_engine([_stage1(confidence=99, evidence="完全不存在的原文")])
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "evidence_invalid"
    assert calls == {"stage1": 1, "stage2": 0}


@pytest.mark.asyncio
async def test_second_review_evidence_must_also_be_in_original():
    engine, calls = _make_engine(
        [_stage1(confidence=95, evidence="傻逼")],
        [_stage2(uphold=True, confidence=95, evidence="伪造证据")],
    )
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "second_review_evidence_invalid"
    assert calls["stage2"] == 1


@pytest.mark.asyncio
async def test_dirty_json_retried_once_then_fail_open_to_normal():
    engine, calls = _make_engine(
        ["这不是 JSON", _stage1(verdict="normal", rule_id=None, confidence=0, evidence="")]
    )
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert calls["stage1"] == 2
    assert calls["stage2"] == 0


@pytest.mark.asyncio
async def test_dirty_json_twice_raises_parse_failure_instead_of_crashing():
    engine, calls = _make_engine(["not json", "still not json"])
    with pytest.raises(JudgeParseFailure):
        await engine.evaluate_batch([_candidate()], [], [RULE], _config())
    assert calls["stage1"] == 2


@pytest.mark.asyncio
async def test_self_consistency_votes_disagree_is_normal():
    engine, calls = _make_engine(
        [
            _stage1(rule_id="insult", confidence=95),
            _stage1(rule_id="other_rule", confidence=95),
        ]
    )
    cfg = _config(self_consistency_votes=2, rules=[RULE, {**RULE, "id": "other_rule", "name": "其他"}])
    result = (await engine.evaluate_batch([_candidate()], [], cfg["rules"], cfg))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "votes_disagree"
    assert calls == {"stage1": 2, "stage2": 0}


@pytest.mark.asyncio
async def test_rule_not_enabled_is_normal():
    engine, calls = _make_engine([_stage1(rule_id="unknown", confidence=99)])
    result = (await engine.evaluate_batch([_candidate()], [], [RULE], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "rule_not_enabled"
    assert calls == {"stage1": 1, "stage2": 0}


@pytest.mark.asyncio
async def test_window_violations_format_only_flags_listed_message():
    window = [
        _candidate("今天天气不错", "m1"),
        _candidate("你是傻逼", "m2"),
        _candidate("好的", "m3"),
    ]
    engine, calls = _make_engine(
        [
            json.dumps(
                {
                    "violations": [
                        {
                            "message_id": "m2",
                            "rule_id": "insult",
                            "confidence": 95,
                            "evidence": "傻逼",
                            "reason": "辱骂",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        ],
        [_stage2(uphold=True, confidence=95, evidence="傻逼", mid="m2")],
    )
    results = await engine.evaluate_batch(window, [], [RULE], _config())
    assert results["m2"].is_violation is True
    assert results["m1"].is_violation is False
    assert results["m3"].is_violation is False
    assert calls == {"stage1": 1, "stage2": 1}


def test_window_prompt_puts_all_messages_in_one_transcript():
    from astrbot_plugin_qq_group_guard.judge import build_stage1_user_prompt

    window = [_candidate("第一句", "m1"), _candidate("第二句", "m2"), _candidate("第三句", "m3")]
    payload = json.loads(build_stage1_user_prompt([RULE], [], window))
    assert "candidates" not in payload
    assert payload["window"]["message_count"] == 3
    assert [m["message_id"] for m in payload["messages"]] == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_rule_min_confidence_overrides_global():
    engine, calls = _make_engine([_stage1(confidence=88)], [])
    rule = {**RULE, "min_confidence": 90}
    result = (await engine.evaluate_batch([_candidate()], [], [rule], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "below_threshold"
    assert calls["stage2"] == 0


@pytest.mark.asyncio
async def test_rule_match_types_filters_message_kind():
    engine, calls = _make_engine([_stage1(confidence=95)])
    rule = {**RULE, "match_types": ["image"]}
    result = (await engine.evaluate_batch([_candidate()], [], [rule], _config()))["m1"]
    assert result.is_violation is False
    assert result.reason_code == "rule_type_mismatch"
    assert calls["stage2"] == 0


@pytest.mark.asyncio
async def test_window_prompt_includes_attachments_hints_and_passes_image_urls():
    seen = {}

    async def generate(provider_id, system_prompt, user_prompt, temperature, image_urls=None):
        if system_prompt == STAGE1_SYSTEM_PROMPT:
            seen["images"] = image_urls
            seen["prompt"] = user_prompt
            return json.dumps({"violations": []})
        return _stage2()

    engine = JudgeEngine(generate, sleep_fn=_no_sleep)
    candidate = {
        **_candidate("看这张图", "m1"),
        "attachments": [
            {
                "content_type": "image/png",
                "filename": "ad.png",
                "url": "https://example.com/ad.png",
            },
            {"content_type": "application/pdf", "filename": "price.pdf"},
        ],
    }
    rule = {**RULE, "keywords": ["看这张图"]}
    results = await engine.evaluate_batch([candidate], [], [rule], _config())
    assert results["m1"].is_violation is False
    assert seen["images"] == ["https://example.com/ad.png"]
    payload = json.loads(seen["prompt"])
    msg = payload["messages"][0]
    assert msg["attachments"][0]["type"] == "image"
    assert msg["attachments"][1]["type"] == "file"
    assert msg["hint_rules"] == ["insult"]

@pytest.mark.asyncio
async def test_non_text_attachment_violation_accepts_descriptive_evidence():
    stage1 = json.dumps(
        {
            "violations": [
                {
                    "message_id": "m1",
                    "rule_id": "insult",
                    "confidence": 90,
                    "evidence": "图片里是赌博网站二维码",
                    "reason": "赌博广告",
                }
            ]
        },
        ensure_ascii=False,
    )
    stage2 = _stage2(uphold=True, confidence=91, evidence="截图写着赌博下注链接")
    engine, calls = _make_engine([stage1], [stage2])
    candidate = {
        **_candidate("[非文本消息：图片]", "m1"),
        "attachments": [
            {
                "content_type": "image/png",
                "filename": "ad.png",
                "url": "https://example.com/ad.png",
            }
        ],
    }
    result = (await engine.evaluate_batch([candidate], [], [RULE], _config()))["m1"]
    assert result.is_violation is True
    assert result.reason_code == "violation"
    assert result.confidence == 90
    assert calls["stage2"] == 1


@pytest.mark.asyncio
async def test_violations_format_unlisted_is_normal_not_missing_result():
    engine, _ = _make_engine([json.dumps({"violations": []})])
    result = (
        await engine.evaluate_batch([_candidate()], [], [RULE], _config(second_review=False))
    )["m1"]
    assert result.verdict == "normal"
    assert result.reason_code == "normal"
    assert result.reason == ""


@pytest.mark.asyncio
async def test_legacy_results_format_omitted_id_still_marks_missing_result():
    engine, _ = _make_engine([json.dumps({"results": []})])
    result = (
        await engine.evaluate_batch([_candidate()], [], [RULE], _config(second_review=False))
    )["m1"]
    assert result.verdict == "normal"
    assert result.reason_code == "missing_result"

@pytest.mark.asyncio
async def test_long_evidence_over_30_chars_is_accepted():
    """URL 等超过 30 字的逐字片段是合法证据，不应被判 evidence_invalid。"""
    url = "https://www.astrainy.com/read/minecraft-servers"
    text = "最新地址 " + url + " 快来看"
    engine, _ = _make_engine(
        [_stage1(confidence=90, evidence=url)],
        [_stage2(uphold=True, confidence=90, evidence=url)],
    )
    result = (await engine.evaluate_batch([_candidate(text=text)], [], [RULE], _config()))["m1"]
    assert result.is_violation is True


@pytest.mark.asyncio
async def test_evidence_whitespace_differences_are_folded():
    """模型把两个空格写成换行（空白差异）时仍应视为原文连续片段。"""
    text = "免费GPT\n\nhttps://freegpt.astrainy.com/"
    evidence = "免费GPT https://freegpt.astrainy.com/"
    engine, _ = _make_engine(
        [_stage1(confidence=90, evidence=evidence)],
        [_stage2(uphold=True, confidence=90, evidence=evidence)],
    )
    result = (await engine.evaluate_batch([_candidate(text=text)], [], [RULE], _config()))["m1"]
    assert result.is_violation is True

@pytest.mark.asyncio
async def test_evidence_from_quoted_message_is_accepted():
    url = "https://100adults.com/zh/sundome"
    cand = _candidate(text="@长夜漫漫 我服了")
    cand["quote"] = "原消息 " + url
    engine, _ = _make_engine(
        [_stage1(confidence=90, evidence=url)],
        [_stage2(uphold=True, confidence=90, evidence=url)],
    )
    result = (await engine.evaluate_batch([cand], [], [RULE], _config()))["m1"]
    assert result.is_violation is True

def test_evidence_helper_rules():
    ok = JudgeEngine._evidence_ok
    assert ok("傻逼", "你是傻逼") is True
    assert ok("傻逼" * 20, "x") is False
    assert ok("", "你是傻逼") is False
    assert ok("任意描述", "[非文本消息：图片]") is True
    assert ok("不存在的原文", "你是傻逼") is False
