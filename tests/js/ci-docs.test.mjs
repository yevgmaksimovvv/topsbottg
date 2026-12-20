import assert from "node:assert/strict";
import { test } from "node:test";
import { checkDocs } from "../../scripts/ci/check-docs.mjs";

function check(entries, otherFiles = []) {
  const documents = new Map(Object.entries(entries));
  return checkDocs(new Set([...documents.keys(), ...otherFiles]), documents);
}

test("relative links and repository paths resolve with GitHub heading anchors", () => {
  const entries = {
    "README.md": "# Заголовок\n\n## Повтор\n\n## Повтор-1\n\n## Повтор\n\n## _Формат_ и `_API_` + D&D!\n",
    "docs/Другой файл.md": "Первый раздел\n----\n\n<a name=\"own-link\"></a>\n",
    "docs/usage.md": [
      "[root](/README.md#заголовок)",
      "[relative](../README.md#повтор-2)",
      "[first](../README.md#повтор)",
      "[suffix explicitly taken](../README.md#повтор-1)",
      "[formatted heading](../README.md#формат-и-_api_--dd)",
      "[query before anchor](../README.md?plain=1#заголовок)",
      "[encoded](Другой%20файл.md#%D0%BF%D0%B5%D1%80%D0%B2%D1%8B%D0%B9-%D1%80%D0%B0%D0%B7%D0%B4%D0%B5%D0%BB)",
      '[custom anchor](<Другой файл.md#own-link> "local document")',
      "[directory](../src/)",
      "[root directory](/)",
      "![image](image.svg)",
      "[brackets](<file(1).txt>) and [plain](file(1).txt)",
      "[reference][config]",
      "[config]: /settings.yml",
      "Run `./scripts/tool.sh` from the repository root.",
      "[remote](https://example.test/gone#missing) [mail](mailto:docs@example.test)",
      "[protocol relative](//example.test/missing)",
    ].join("\n"),
  };
  assert.deepEqual(check(entries, [
    "src/app.py", "docs/image.svg", "docs/file(1).txt", "settings.yml", "scripts/tool.sh",
  ]), []);
});

test("broken path, document anchor, encoding and path literal report source lines", () => {
  assert.deepEqual(check({
    "docs/check.md": [
      "# Напоминание",
      "[missing](missing.md)",
      "[broken anchor](#напоминание-1)",
      "[case matters](/readme.md)",
      "[outside](../../private.md)",
      "Run `./scripts/removed.sh`.",
      "[bad encoding](wrong%xy.md)",
      "[reference]: /unknown.yml",
    ].join("\n"),
    "README.md": "# Example\n",
  }), [
    "docs/check.md:2: missing repository path 'missing.md'",
    "docs/check.md:3: missing Markdown anchor '#напоминание-1' in 'docs/check.md'",
    "docs/check.md:4: missing repository path '/readme.md'",
    "docs/check.md:5: missing repository path '../../private.md'",
    "docs/check.md:6: missing repository path './scripts/removed.sh'",
    "docs/check.md:7: invalid URL encoding in 'wrong%xy.md'",
    "docs/check.md:8: missing repository path '/unknown.yml'",
  ]);
});

test("ignores examples, HTML comments and headings inside fenced and indented code", () => {
  const markdown = [
    "# Настоящий заголовок",
    "",
    "````markdown",
    "```",
    "# Скрытый заголовок",
    "[missing](example-only.md)",
    "`./missing.sh`",
    "````",
    "",
    "   ~~~md",
    "[missing](other-example.md)",
    "   ~~~",
    "",
    "    [missing](indented.md)",
    "> ```",
    "> [missing](quoted-code.md)",
    "> ```",
    "",
    "Example: ``[missing](inline.md)``.",
    "<!-- Sample `./comment.sh` [missing](comment.md) -->",
    "<!--",
    "Commented `./hidden.sh` and [link](hidden.md).",
    "--> [real](#настоящий-заголовок)",
    "[hidden heading](#скрытый-заголовок)",
  ].join("\n");
  assert.deepEqual(check({ "README.md": markdown }), [
    "README.md:24: missing Markdown anchor '#скрытый-заголовок' in 'README.md'",
  ]);
});

test("skill metadata requires a valid directory-matching name and meaningful description field", () => {
  assert.deepEqual(check({
    ".agents/skills/working/SKILL.md": [
      "---", "name: 'working' # optional comment", "description: >-",
      "  Использовать при проверке [примеров](example.md).", "---", "# Шаги",
    ].join("\n"),
    ".agents/skills/no-description/SKILL.md": "---\nname: no-description\ndescription: ' ' # empty\n---\n",
    ".agents/skills/wrong-name/SKILL.md": "---\nname: NAME\ndescription: Good description\n---\n",
    ".agents/skills/duplicate/SKILL.md": "---\nname: duplicate\ndescription: First\ndescription: Second\n---\n",
    ".agents/skills/no-header/SKILL.md": "# name and description in prose\n",
  }), [
    ".agents/skills/no-description/SKILL.md:3: SKILL.md description must be a non-empty string of at most 1024 characters",
    ".agents/skills/wrong-name/SKILL.md:2: SKILL.md name must match directory 'wrong-name' and use 1–64 lowercase letters, digits or single hyphens",
    ".agents/skills/duplicate/SKILL.md:4: duplicate SKILL.md field 'description'",
    ".agents/skills/no-header/SKILL.md:1: SKILL.md must start with YAML front matter containing name and description",
  ]);
});

test("fences inside list items and block quotes stop at the enclosing container", () => {
  const markdown = [
    "1. ```md",
    "   [example](list-example.md)",
    "   ```",
    "",
    "2. ~~~md",
    "   [example](unclosed-list-example.md)",
    "",
    "[real](after-list.md)",
    "",
    "> ```md",
    "> [example](quote-example.md)",
    "",
    "[real](after-quote.md)",
    "",
    "```md",
    "> ```",
    "[example](quote-is-code.md)",
    "```",
    "[real](after-root-fence.md)",
  ].join("\n");
  assert.deepEqual(check({ "README.md": markdown }), [
    "README.md:8: missing repository path 'after-list.md'",
    "README.md:13: missing repository path 'after-quote.md'",
    "README.md:19: missing repository path 'after-root-fence.md'",
  ]);
});

test("validates links with bracketed text and checks both targets of a linked image", () => {
  const markdown = [
    "# [Версия [v2]](release.md)",
    "[heading](#версия-v2)",
    "[Версия [v2]](missing.md)",
    "[![badge](local.svg)](missing-outer.md)",
    "[![badge](missing-inner.svg)](release.md)",
    String.raw`[escaped \[brackets\]](release.md)`,
  ].join("\n");
  assert.deepEqual(check({ "README.md": markdown }, ["release.md", "local.svg"]), [
    "README.md:3: missing repository path 'missing.md'",
    "README.md:4: missing repository path 'missing-outer.md'",
    "README.md:5: missing repository path 'missing-inner.svg'",
  ]);
});

test("allows spaces around HTML anchor assignments and explicit YAML block indentation", () => {
  assert.deepEqual(check({
    "README.md": '<a name = "start"></a>\n<a id= "other"></a>\n[one](#start) [two](#other)',
    ".agents/skills/folded/SKILL.md": "---\nname: folded\ndescription: >2\n  Valid description.\n---\n",
    ".agents/skills/literal/SKILL.md": "---\nname: literal\ndescription: |-2\n  Valid description.\n---\n",
  }), []);
});

test("fences keep the order of enclosing list items and block quotes", () => {
  const markdown = [
    "1. > ```md",
    "   > [example](list-quote-example.md)",
    "   > ```",
    "",
    "[real](after-list-quote.md)",
    "",
    "10. > ~~~md",
    "    > [example](unclosed-list-quote-example.md)",
    "    [real](still-in-list.md)",
    "",
    "> 1. ```md",
    ">    [example](quote-list-example.md)",
    ">    ```",
    "> [real](still-in-quote.md)",
    "",
    "> 1. ~~~md",
    ">    [example](unclosed-quote-list-example.md)",
    "[real](after-quote-list.md)",
  ].join("\n");
  assert.deepEqual(check({ "README.md": markdown }), [
    "README.md:5: missing repository path 'after-list-quote.md'",
    "README.md:9: missing repository path 'still-in-list.md'",
    "README.md:14: missing repository path 'still-in-quote.md'",
    "README.md:18: missing repository path 'after-quote-list.md'",
  ]);
});

test("fences within a continued list item use its indentation and preserve following prose", () => {
  const cases = [
    [
      "1. Example", "", "   ```md", "   [example](ignored.md)", "", "[real](missing.md)",
    ],
    [
      "> 1. Example", ">", ">    ```md", ">    [example](ignored.md)", ">", "> [real](missing.md)",
    ],
    [
      "10. Example", "", "    ```md", "    [example](ignored.md)", "    ```", "    [real](missing.md)",
    ],
    [
      "> 10. Example", ">", ">    ```md", ">    [example](ignored.md)", ">    ```", ">    [real](missing.md)",
    ],
    [
      "1. > Example", "   >", "   > ```md", "   > [example](ignored.md)", "", "[real](missing.md)",
    ],
  ];
  for (const lines of cases) {
    assert.deepEqual(check({ "README.md": lines.join("\n") }), [
      "README.md:6: missing repository path 'missing.md'",
    ], lines[0]);
  }
});

test("indentation deeper than a list item still starts indented code", () => {
  const markdown = [
    "- Example",
    "",
    "      [example](list-indented.md)",
    "",
    "    [real](list-prose.md)",
    "",
    "> 1. Example",
    ">",
    ">        [example](quoted-list-indented.md)",
    "",
    "- - -",
    "",
    "    [example](root-indented.md)",
    "",
    "[real](root-prose.md)",
  ].join("\n");
  assert.deepEqual(check({ "README.md": markdown }), [
    "README.md:5: missing repository path 'list-prose.md'",
    "README.md:15: missing repository path 'root-prose.md'",
  ]);
});

test("list padding of one to four spaces starts prose and five or more starts indented code", () => {
  for (const prefix of ["-", "> -", "10."]) {
    const lines = [
      ...[1, 2, 3, 4, 5, 6].map((spaces) =>
        `${prefix}${" ".repeat(spaces)}[link](padding-${spaces}.md)`),
      "",
      "[real](after-list.md)",
    ];
    assert.deepEqual(check({ "README.md": lines.join("\n") }), [
      ...[1, 2, 3, 4].map((spaces) =>
        `README.md:${spaces}: missing repository path 'padding-${spaces}.md'`),
      "README.md:8: missing repository path 'after-list.md'",
    ], prefix);
  }
});
