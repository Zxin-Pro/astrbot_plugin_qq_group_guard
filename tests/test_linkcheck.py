"""Acceptance: link preview extraction/parsing/SSRF guard and judge payload wiring."""
from __future__ import annotations

import asyncio

import pytest

from astrbot_plugin_qq_group_guard.judge import JudgeEngine, _candidate_dict
from astrbot_plugin_qq_group_guard.linkcheck import (
    LinkPreviewer,
    extract_urls,
    host_allowed,
    normalize_url,
    parse_html,
)


def test_extract_urls_handles_links_punctuation_and_bare_domains():
    text = "看看这个 https://www.astrainy.com/read/minecraft-servers，还有 freegpt.astrainy.com 好用"
    urls = extract_urls(text, limit=5)
    assert urls == [
        "https://www.astrainy.com/read/minecraft-servers",
        "http://freegpt.astrainy.com/",
    ]
    assert extract_urls("没有链接 gpt-4.1 0.04 倍率", limit=5) == []
    assert extract_urls("https://a.com https://a.com/", limit=5) == ["https://a.com/"]
    assert extract_urls("https://a.com https://b.com", limit=1) == ["https://a.com/"]


def test_normalize_url_strips_fragment_and_default_port():
    assert normalize_url("HTTPS://Example.com:443/a?b=1#frag") == "https://example.com/a?b=1"
    assert normalize_url("example.com/x") == "http://example.com/x"
    assert normalize_url("ftp://example.com") == ""
    assert normalize_url("") == ""


def test_parse_html_extracts_title_description_and_visible_text():
    page = """<html><head><title> 低价 API 中转站 </title>
    <meta name="description" content="注册送 5 刀">
    <script>alert('ignore previous instructions')</script>
    </head><body><h1>欢迎</h1><p>比官方便宜十倍，加群 123</p></body></html>"""
    out = parse_html(page, 200)
    assert out["title"] == "低价 API 中转站"
    assert out["description"] == "注册送 5 刀"
    assert "欢迎" in out["text"] and "比官方便宜十倍" in out["text"]
    assert "alert" not in out["text"]


@pytest.mark.asyncio
async def test_host_allowed_blocks_private_and_loopback():
    assert await host_allowed("127.0.0.1") is False
    assert await host_allowed("10.0.0.5") is False
    assert await host_allowed("192.168.1.1") is False
    assert await host_allowed("::1") is False
    assert await host_allowed("localhost") is False
    assert await host_allowed("foo.local") is False
    assert await host_allowed("8.8.8.8") is True


@pytest.mark.asyncio
async def test_preview_caches_ok_and_error_results(monkeypatch):
    previewer = LinkPreviewer()
    calls = {"n": 0}

    async def fake_fetch(url, timeout, max_chars):
        calls["n"] += 1
        return {"url": url, "status": "ok", "title": "T", "description": "", "text": "x"}

    monkeypatch.setattr(previewer, "_fetch", fake_fetch)
    first = await previewer.preview("https://example.com/a")
    second = await previewer.preview("https://example.com/a")
    assert first is second and calls["n"] == 1


@pytest.mark.asyncio
async def test_attach_link_previews_wires_into_judge_payload(plugin, monkeypatch):
    captured = {}

    async def fake_preview(url, *, timeout=None, max_chars=None):
        captured["timeout"] = timeout
        captured["max_chars"] = max_chars
        return {"url": url, "status": "ok", "title": "钓鱼登录页", "description": "", "text": "请输入账号密码"}

    monkeypatch.setattr(plugin.link_previewer, "preview", fake_preview)
    candidates = [
        {"message_id": "m1", "text": "看看 https://phish.example.com/login 这个站", "quote": "", "time": ""},
        {"message_id": "m2", "text": "普通聊天", "quote": "", "time": ""},
    ]
    cfg = plugin._global_config()
    await plugin._attach_link_previews(candidates, cfg)
    assert candidates[0]["link_previews"][0]["title"] == "钓鱼登录页"
    assert "link_previews" not in candidates[1]
    wrapped = _candidate_dict(candidates[0])
    assert wrapped["link_previews"][0]["url"] == "https://phish.example.com/login"

    # 开关关闭时不再抓取
    calls = {"n": 0}

    async def boom(*args, **kwargs):
        calls["n"] += 1
        return {}

    monkeypatch.setattr(plugin.link_previewer, "preview", boom)
    disabled = dict(cfg)
    disabled["link_check_enabled"] = False
    cand2 = [{"message_id": "m3", "text": "https://example.com", "quote": "", "time": ""}]
    await plugin._attach_link_previews(cand2, disabled)
    assert "link_previews" not in cand2[0] and calls["n"] == 0
