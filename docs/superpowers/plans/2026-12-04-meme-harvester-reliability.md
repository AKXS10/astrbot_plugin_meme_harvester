# 梗采集器审查问题 Implementation Plan

> **For agentic workers:** Use test-driven-development and complete each task with a failing regression test, a minimal fix, and a passing test run.

**Goal:** 修复 2026-12-04 审查中确认的高优先级缺陷，再处理用户可见的配置与解析边界。

**Architecture:** 沿用现有模块。优先在链接解析、HTTP 传输和业务入口限制不可信输入，在存储事务中保持审核与保留状态一致；前端只承载必要的输入与反馈。

**Tech Stack:** Python 3.10+、unittest、SQLite、AstrBot 4.x、原生 JavaScript。

**Spec:** `docs/superpowers/specs/2026-12-04-meme-harvester-reliability-design.md`

## Global Constraints

- 保留现有数据库和公开插件命令；对旧数据保持兼容。
- 不增加运行时必需依赖；网络测试使用假传输，不请求外部服务。
- 每个非平凡行为先写失败回归测试，再做最小实现。

## Review Focus

- 带 URL userinfo 的 B 站短链不能发出携带 Cookie 的请求。
- 公网站点跨域跳转或 DNS 变化不能访问内网，网页 Cookie 不越域。
- 审核采纳必须同时修改词条；失败不能误报已采纳。
- 无效模型输出、取消排队任务及不同分 P 必须保留正确的可重试状态。
- 旧账号、旧字幕与已有 SQLite 记录在修复后仍可读取。

## 阶段一：凭证与出站安全

### Task 1: B 站短链域名与 Cookie

- [x] 在 `tests/test_bili_urls.py` 与 `tests/test_bili_client.py` 加拒绝 userinfo、短链零 Cookie 的失败测试。
- [x] 修复 `harvester/bili/urls.py` 和 `harvester/bili/client.py`；运行目标测试及完整 unittest。

### Task 2: 网页 Cookie、重定向与媒体出站

- [x] 在 `tests/test_sources.py` 加跨域 Cookie、私网重定向、禁用网页、媒体私网的失败测试。
- [x] 修复 `harvester/sources/webpage.py`、`harvester/bili/http.py`、相关设置与界面；运行目标测试及完整 unittest。

### Task 3: 登录态原子切换

- [x] 在 `tests/test_auth.py` 加失败登录保留旧会话、多账号退出不恢复旧账号的失败测试。
- [x] 修复 `harvester/auth.py`；运行目标测试及完整 unittest。

## 阶段二：核心数据流程

### Task 4: 原始字幕保留期限

- [x] 在 `tests/test_plugin_boot.py` 与 `tests/test_storage.py` 加启动清理及清理后重新抓取的失败测试。
- [x] 接入 `main.py` 与 `harvester/storage.py`；运行目标测试及完整 unittest。

### Task 5: 抽取失败与审核

- [x] 在 `tests/test_extractor.py`、`tests/test_pipeline.py`、`tests/test_storage.py` 和 `tests/test_api.py` 加无效输出、审核展示与采纳的失败测试。
- [x] 修复 `harvester/extractor.py`、`harvester/pipeline.py`、`harvester/storage.py`、`harvester/api.py`、审核页；运行目标测试及完整 unittest。

### Task 6: 聊天检索与同步门槛

- [x] 在 `tests/test_search.py`、`tests/test_plugin_boot.py`、`tests/test_memewiki.py` 加群/私聊作用域、发布状态、同步开关和置信度测试。
- [x] 修复 `main.py`、`harvester/search.py` 与同步入口；运行目标测试及完整 unittest。

## 阶段三：入口与配置收尾

### Task 7: 分 P 与任务状态

- [x] 在 `tests/test_pipeline_url.py`、`tests/test_tasks.py` 加 URL 分 P、不同分 P 并存、排队取消和替换失败的测试。
- [x] 修复流水线、任务队列、WebAPI 与页面默认页码；运行目标测试及完整 unittest。

### Task 8: 字幕、网页预算与自动解析

- [x] 在 `tests/test_sources.py`、`tests/test_text.py` 加 CRLF 多段字幕、ASS 策略和网页字数预算测试。
- [x] 修复解析器与网页分段；使 `auto_parse_on_link` 有真实消息入口或移除误导性设置；运行目标测试及完整 unittest。

### Task 9: CI、文档和全量验证

- [x] 让 CI 执行 API/装配测试，更新 README 的测试说明及真实保留、恢复语义。
- [x] 运行完整 unittest、静态检查、`git diff --check`；复核全部审查问题与改动范围。
