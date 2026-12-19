"""默认警告文案：Markdown 新模板、{reason} 占位符、纯文本回退。"""
from __future__ import annotations

from astrbot_plugin_qq_group_guard.defaults import default_config
from test_ladder import _punisher

RULE_NAME = "色情低俗"


def _render(tmp_path, violation, *, cfg=None, rule_name=RULE_NAME, action_desc="撤回 + 警告", n=1):
    punisher, *_ = _punisher(tmp_path)
    cfg = cfg or default_config()
    return punisher._render_warning(violation, cfg, rule_name, action_desc, n, 0)


def test_default_template_is_markdown_with_reason(tmp_path):
    md, _text = _render(
        tmp_path,
        {
            "nickname": "　冷色　",
            "sender_openid": "U1",
            "reason": "推荐含 hentai 字样的色情站点",
            "text": "github上搜hentaipark",
        },
    )
    assert md.startswith('<qqbot-at-user id="U1" />')
    assert "# ⚠️ 发言提醒" in md
    assert "**你的消息违规，请文明发言。**" in md
    assert "> 原因：推荐含 hentai 字样的色情站点" in md
    assert "\n***\n" in md
    assert "有异议请联系群主或管理员。" in md
    assert RULE_NAME not in md  # 规则名不再出现在文案里
    assert "github上搜hentaipark" not in md  # 原文也不再出现


def test_plain_text_fallback_strips_markdown(tmp_path):
    _md, text = _render(
        tmp_path,
        {"nickname": "冷色", "sender_openid": "U1", "reason": "推荐色情站点"},
    )
    assert text.startswith("@冷色")
    assert "**" not in text and "#" not in text and ">" not in text and "***" not in text
    assert "你的消息违规，请文明发言。" in text
    assert "原因：推荐色情站点" in text
    assert "有异议请联系群主或管理员。" in text


def test_reason_is_escaped_and_single_line(tmp_path):
    md, _text = _render(
        tmp_path,
        {
            "nickname": "a",
            "sender_openid": "U1",
            "reason": "第一行\n第二行 *重点* " + "长" * 200,
        },
    )
    line = [ln for ln in md.splitlines() if ln.startswith("> 原因：")][0]
    assert "*重点*" not in line
    assert "＊重点＊" in line
    assert "第一行 第二行" in line
    assert line.endswith("…")
    assert len(line) < 160


def test_reason_falls_back_to_rule_name_when_missing(tmp_path):
    md, _text = _render(tmp_path, {"nickname": "a", "sender_openid": "U1", "reason": ""})
    assert "> 原因：消息内容涉及「色情低俗」" in md


def test_legacy_template_still_supported(tmp_path):
    cfg = default_config()
    cfg["warn_template"] = '<qqbot-at-user id="{member_openid}" /> 你的消息违规，请文明发言。'
    md, text = _render(
        tmp_path, {"nickname": "冷色", "sender_openid": "U1", "reason": "x"}, cfg=cfg
    )
    assert md == '<qqbot-at-user id="U1" /> 你的消息违规，请文明发言。'
    assert text == "@冷色 你的消息违规，请文明发言。"
