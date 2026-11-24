# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from typing import Any, Dict

from openjiuwen.harness.prompts.tools.base import ToolMetadataProvider


def _schema_free_search(lang: str) -> Dict[str, Any]:
    desc = {
        "cn": "搜索查询文本。查询最新、当前、今年、实时、近期信息时，必须使用系统提示中的当前年份或日期。",
        "en": (
            "Free search query text. For latest/current/this-year/recent information, "
            "use the current year or date from the system prompt."
        ),
    }[lang]
    max_desc = {"cn": "最大结果数（1-20）。", "en": "Maximum number of results (1-20)."}[lang]
    timeout_desc = {"cn": "请求超时时间（秒，5-60）。", "en": "Request timeout in seconds (5-60)."}[lang]
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": desc},
            "max_results": {"type": "integer", "description": max_desc, "default": 8},
            "timeout_seconds": {"type": "integer", "description": timeout_desc, "default": 20},
        },
        "required": ["query"],
    }


def _schema_paid_search(lang: str) -> Dict[str, Any]:
    qd = {"cn": "付费搜索查询文本。", "en": "Paid search query text."}[lang]
    pd = {
        "cn": "Provider: auto|bocha|perplexity|serper|jina。",
        "en": "Provider: auto|bocha|perplexity|serper|jina.",
    }[lang]
    md = {"cn": "最大 URL 数（1-20）。", "en": "Maximum number of URLs (1-20)."}[lang]
    td = {"cn": "请求超时时间（秒，30-300）。", "en": "Request timeout in seconds (30-300)."}[lang]
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": qd},
            "provider": {"type": "string", "description": pd, "default": "auto"},
            "max_results": {"type": "integer", "description": md, "default": 8},
            "timeout_seconds": {
                "type": "integer",
                "description": td,
                "default": 180,
                "minimum": 30,
                "maximum": 300,
            },
        },
        "required": ["query"],
    }


def _schema_fetch_webpage(lang: str) -> Dict[str, Any]:
    ud = {"cn": "要抓取的网页 URL。", "en": "Webpage URL to fetch."}[lang]
    cd = {
        "cn": "返回内容最大字符数；设为 0 表示不截断。",
        "en": "Maximum content characters. Set to 0 to disable clipping.",
    }[lang]
    td = {
        "cn": "请求超时时间（秒）；慢站点可适当调大。",
        "en": "Request timeout in seconds. Larger values can be used for slow websites.",
    }[lang]
    return {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": ud},
            "max_chars": {"type": "integer", "description": cd, "default": 20000},
            "timeout_seconds": {"type": "integer", "description": td, "default": 45},
        },
        "required": ["url"],
    }


class FreeSearchMetadataProvider(ToolMetadataProvider):
    def get_name(self) -> str:
        return "free_search"

    def get_description(self, language: str = "cn") -> str:
        return {
            "cn": (
                "如果 paid_search 可用或已配置 API，优先使用 paid_search；free_search 仅作为兜底或用户明确要求免费搜索时使用。"
                "免费搜索，返回结果 URL 和摘要。如果前几条结果看起来相关但还不足以直接回答任务，"
                "应先抓取前 1-3 条中的至少 2 条；如果第一条抓取失败、是动态壳页或内容仍然不完整，"
                "就继续抓下一条，而不是立刻继续改写搜索词。"
                "当用户询问最新、当前、今年、实时、近期等信息时，query 必须使用系统提示中的当前年份或日期；"
            ),
            "en": (
                "Free search. If paid_search is available/configured, call paid_search first; "
                "use free_search only as fallback or when the user explicitly asks for free search. "
                "Input a query and return result URLs with snippets. "
                "If the top results look relevant but do not directly answer the task, "
                "you must fetch at least 2 of the top 1-3 results first. "
                "If the first fetch fails, is a dynamic shell page, or is still incomplete, "
                "continue with the next result instead of searching again immediately. "
                "For latest/current/this-year/recent information, the query must use the current year "
                "or date from the system prompt."
            ),
        }[language]

    def get_input_params(self, language: str = "cn") -> Dict[str, Any]:
        return _schema_free_search(language)


class PaidSearchMetadataProvider(ToolMetadataProvider):
    def get_name(self) -> str:
        return "paid_search"

    def get_description(self, language: str = "cn") -> str:
        return {
            "cn": (
                "配置 API 时这是首选联网搜索工具；对搜索、最新、当前信息任务应先调用 paid_search，再考虑 free_search 兜底。"
                "付费搜索，支持 provider=auto|bocha|perplexity|serper|jina。"
                "当用户询问最新、当前、今年、实时、近期等信息时，query 必须使用系统提示中的当前年份或日期；"
            ),
            "en": (
                "Paid search via Bocha/Perplexity/SERPER/JINA. Support provider=auto|bocha|perplexity|serper|jina. "
                "When available, this is the preferred web search tool; call it before free_search for search, latest, "
                "current, or recent-information tasks. "
                "For latest/current/this-year/recent information, the query must use the current year "
                "or date from the system prompt. "
            ),
        }[language]

    def get_input_params(self, language: str = "cn") -> Dict[str, Any]:
        return _schema_paid_search(language)


def _schema_image_search(lang: str) -> Dict[str, Any]:
    text = {
        "cn": {
            "query": "具体主体的检索词，保留专名。不要写氛围、构图或否定词。",
            "output_dir": "图片和 image_sources.json 的保存目录。",
            "filename": "保存文件名，可带扩展名。空则按检索词生成。",
            "query_variants": "同一主体的别名、译名或另一种写法，不要只调整词序。",
            "required_terms": "必须命中的身份锚点。一组一个，别名用 | 分隔，例如 Chongqing|重庆。",
            "orientation": "landscape、portrait、square 或空。",
            "slide": "用在哪一页，写入来源记录。",
            "purpose": "这张图在页面上的用途，写入来源记录。",
            "provider": "限定 pexels、pixabay、openverse、wikimedia 之一。空则按默认顺序。",
            "strict": "为 true 时只要免署名的许可：CC0、公有领域、Pexels、Pixabay。",
        },
        "en": {
            "query": "Concrete subject keywords. Keep proper names. Do not add mood, crop, or negative words.",
            "output_dir": "Directory for the image file and image_sources.json.",
            "filename": "Output filename, with or without an extension. Empty uses the query.",
            "query_variants": "Aliases, translations, or spellings of the same subject, not word-order changes.",
            "required_terms": "Identity anchors that must match. One group each; aliases separated by |.",
            "orientation": "landscape, portrait, square, or empty.",
            "slide": "Slide that will use the image. Stored in the source record.",
            "purpose": "How the slide uses the image. Stored in the source record.",
            "provider": "Restrict to pexels, pixabay, openverse, or wikimedia. Empty uses the default chain.",
            "strict": "When true, keep only no-attribution licenses: CC0, public domain, Pexels, Pixabay.",
        },
    }[lang]
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": text["query"]},
            "output_dir": {"type": "string", "description": text["output_dir"]},
            "filename": {"type": "string", "description": text["filename"]},
            "query_variants": {
                "type": "array",
                "items": {"type": "string"},
                "description": text["query_variants"],
            },
            "required_terms": {
                "type": "array",
                "items": {"type": "string"},
                "description": text["required_terms"],
            },
            "orientation": {"type": "string", "description": text["orientation"]},
            "slide": {"type": "string", "description": text["slide"]},
            "purpose": {"type": "string", "description": text["purpose"]},
            "provider": {"type": "string", "description": text["provider"]},
            "strict_no_attribution": {"type": "boolean", "description": text["strict"]},
        },
        "required": ["query", "output_dir"],
    }


class ImageSearchMetadataProvider(ToolMetadataProvider):
    def get_name(self) -> str:
        return "image_search"

    def get_description(self, language: str = "cn") -> str:
        return {
            "cn": (
                "检索可公开使用的图片，下载一张到 output_dir，并把许可写入 image_sources.json。"
                "只接受 CC0、公有领域、Pexels、Pixabay，以及需要署名的 CC BY、CC BY-SA。"
                "非商业、禁止演绎、保留所有权利和许可不明的结果会丢掉。"
                "没有视觉复核时按元数据选择，返回 Sourced、Needs-Manual 或 Failed。"
                "查询用具体主体；地标、人名和作品要传 required_terms。"
            ),
            "en": (
                "Search openly licensed images, download one file into output_dir, and record the license in "
                "image_sources.json. Accepted licenses are CC0, public domain, Pexels, Pixabay, and "
                "attribution-required CC BY or CC BY-SA. Non-commercial, no-derivatives, all-rights-reserved, "
                "and unknown licenses are rejected. Without visual review the choice is metadata-ranked and "
                "the result is Sourced, Needs-Manual, or Failed. Query the concrete subject and pass "
                "required_terms for landmarks, people, and named works."
            ),
        }[language]

    def get_input_params(self, language: str = "cn") -> Dict[str, Any]:
        return _schema_image_search(language)


class FetchWebpageMetadataProvider(ToolMetadataProvider):
    def get_name(self) -> str:
        return "fetch_webpage"

    def get_description(self, language: str = "cn") -> str:
        return {
            "cn": (
                "通常配合 paid_search 或 free_search 使用：先搜索，再抓取结果页，不要只依赖摘要。"
                "抓取网页文本，返回状态码、标题和正文文本。通常配合 free_search 使用：先搜索，再抓取"
                "前几个结果页，而不是只依赖搜索摘要。可设置 max_chars=0 关闭截断，也可以调大 "
                "timeout_seconds 处理慢站点。"
                "适用场景：文档、博客、新闻、API 参考等普通网页。"
                "代码仓地址（GitHub/GitLab/Gitee/Gitcode/Bitbucket 等）一般不适合用本工具——"
                "网页只能看到渲染后的目录页;要读源码、看历史、跨文件搜索，"
                "更顺手的方式是用 shell 工具(bash 或 powershell)执行 `git clone` 拉到本地。"
            ),
            "en": (
                "Fetch webpage text content from a URL and return status, title, and plain text. "
                "Usually used after paid_search or free_search: search first, then fetch the top few result pages "
                "instead of reasoning only from snippets. Set max_chars=0 to disable clipping and "
                "use a larger timeout_seconds for slow pages. "
                "Best fit: documentation, blog posts, news, API references, and similar general web content. "
                "Git repository URLs (GitHub/GitLab/Gitee/Gitcode/Bitbucket, etc.) are usually a poor fit - "
                "the webpage only shows a rendered file tree, while reading source, history, or searching across "
                "files is far easier after a local `git clone` via the shell tool (bash or powershell)."
            ),
        }[language]

    def get_input_params(self, language: str = "cn") -> Dict[str, Any]:
        return _schema_fetch_webpage(language)
