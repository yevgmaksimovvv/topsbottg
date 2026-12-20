# Agent Skills

Repository-scoped skills in the [Agent Skills format](https://agentskills.io/specification). [Codex discovery](https://developers.openai.com/codex/skills) uses .agents/skills; other clients can read the referenced SKILL.md files directly.

| Skill | Origin |
| --- | --- |
| topsbot-issue-design | TOPSBOT, GitHub Issues documentation |
| topsbot-pr-review | TOPSBOT |
| topsbot-postgres | TOPSBOT, PostgreSQL/SQLAlchemy/Alembic/FastAPI documentation |
| topsbot-telegram-delivery | TOPSBOT, aiogram/Telegram Bot API documentation |
| topsbot-miniapp | Adapted [playwright](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431/skills/.curated/playwright), Apache-2.0 |
| topsbot-security | Adapted [security-threat-model](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431/skills/.curated/security-threat-model), Apache-2.0 |
| topsbot-ci | Adapted [gh-fix-ci](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431/skills/.curated/gh-fix-ci), Apache-2.0 |
| topsbot-operations | TOPSBOT, PostgreSQL/Docker/Nginx documentation |

The three adapted workflows are pinned to upstream commit 49f948faa9258a0c61caceaf225e179651397431. Their original license and attribution are included in each directory; no upstream executables are installed. Other skills are original repository guidance under the repository MIT license. Keep each skill aligned with actual source, dependencies and tests; do not copy changing task status into skills. [AGENTS.md](../../AGENTS.md) contains cross-cutting rules. [Local checks](../../docs/ci.md#запуск-проверок-локально) lists the shared commands.

