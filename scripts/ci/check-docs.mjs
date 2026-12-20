import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { posix as path, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const markdownFile = /\.md$/iu;
const skillFile = /^\.agents\/skills\/.+\/SKILL\.md$/u;
const codeSpan = /(?<![\\`])(`+)(?!`)(.+?)(?<!`)\1(?!`)/gu;
const linkDestination = /\(\s*(?:<([^<>\n]*)>|((?:\\.|\([^()\s]*\)|[^()\s\\])*))(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)/uy;
const codePlaceholder = "\0";
const linkDefinition = /^ {0,3}\[(?!\^)[^\]]+\]:\s*(?:<([^<>\n]*)>|(\S+))/u;

function parseSkill(lines, file, report) {
  const end = lines[0]?.trimEnd() === "---"
    ? lines.findIndex((line, index) => index > 0 && line.trimEnd() === "---")
    : -1;
  if (end === -1) {
    report(1, "SKILL.md must start with YAML front matter containing name and description");
    return 0;
  }
  const fields = new Map();
  for (let index = 1; index < end; index++) {
    const field = /^(name|description):\s*(.*)$/u.exec(lines[index]);
    if (!field) continue;
    const [, key, raw] = field;
    if (fields.has(key)) report(index + 1, `duplicate SKILL.md field '${key}'`);
    fields.set(key, { value: skillValue(raw, lines.slice(index + 1, end)), line: index + 1 });
  }
  const name = fields.get("name");
  const directory = path.basename(path.dirname(file));
  if (!name || name.value !== directory || name.value.length > 64 ||
      !/^[a-z0-9]+(?:-[a-z0-9]+)*$/u.test(name.value)) {
    report(name?.line ?? 1, `SKILL.md name must match directory '${directory}' and use 1–64 lowercase letters, digits or single hyphens`);
  }
  const description = fields.get("description");
  if (!description?.value.trim() || Array.from(description.value).length > 1024) {
    report(description?.line ?? 1, "SKILL.md description must be a non-empty string of at most 1024 characters");
  }
  return end + 1;
}

// Only the project's scalar forms are needed here. Optional YAML fields are left alone.
function skillValue(raw, followingLines) {
  const block = /^([>|])(?:([1-9])[+-]?|[+-]([1-9])?)?(?:\s+#.*)?$/u.exec(raw.trim());
  if (block) {
    const indent = Number(block[2] ?? block[3] ?? 1);
    const value = [];
    for (const line of followingLines) {
      if (/^\S/u.test(line)) break;
      if (line.trim() && !line.startsWith(" ".repeat(indent))) return "";
      value.push(line.trim());
    }
    return value.join(block[1] === ">" ? " " : "\n").trim();
  }
  const doubleQuoted = /^("(?:\\.|[^"\\])*")(?:\s+#.*)?\s*$/u.exec(raw);
  if (doubleQuoted) {
    try {
      return JSON.parse(doubleQuoted[1]);
    } catch {
      return "";
    }
  }
  const singleQuoted = /^'((?:''|[^'])*)'(?:\s+#.*)?\s*$/u.exec(raw);
  if (singleQuoted) return singleQuoted[1].replace(/''/gu, "'");
  const plain = raw.replace(/(?:^|\s+)#.*$/u, "").trim();
  return /^(?:["'\[\]{}&*!>|]|null$|~$|true$|false$|[+-]?\d+(?:\.\d+)?$)|:(?:\s|$)/iu.test(plain)
    ? ""
    : plain;
}

function* inlineLinks(line) {
  const brackets = [];
  for (let index = 0; index < line.length; index++) {
    if (line[index] === "\\") {
      index++;
    } else if (line[index] === "[") {
      brackets.push(index);
    } else if (line[index] === "]" && brackets.length) {
      const start = brackets.pop();
      linkDestination.lastIndex = index + 1;
      const match = linkDestination.exec(line);
      if (match) {
        const end = linkDestination.lastIndex;
        yield { start, labelEnd: index, end, target: match[1] ?? match[2] };
        index = end - 1;
      }
    }
  }
}

function headingSlug(heading) {
  const code = [];
  const text = heading.replace(codeSpan, (span, delimiter, value) => {
    code.push(value);
    return codePlaceholder;
  });
  const letters = text.split("");
  for (const { start, labelEnd, end } of inlineLinks(text)) {
    letters[start] = "";
    letters.fill("", labelEnd, end);
  }
  return letters.join("")
    .replace(/<[^<>]+>|&(?:amp|lt|gt|quot|apos);/gu, "")
    .replace(/(?<![\p{L}\p{N}])(_{1,3})(\S(?:.*?\S)?)\1(?![\p{L}\p{N}])/gu, "$2")
    .replaceAll(codePlaceholder, () => code.shift())
    .toLowerCase().trim().replace(/ /gu, "-").replace(/[^\p{L}\p{N}\p{M}_-]/gu, "");
}

const quotePrefix = /^ {0,3}> ?/u;
// Five or more spaces leave an indented code block after the one-space list padding.
const itemPrefix = /^ {0,3}(?:[-+*]|\d{1,9}[.)])(?: {1,4}(?! )| )/u;
const thematicBreak = /^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/u;

function openContainers(source, containers) {
  for (;;) {
    const quote = quotePrefix.exec(source);
    if (quote) {
      containers.push(">");
      source = source.slice(quote[0].length);
      continue;
    }
    const item = !thematicBreak.test(source) && itemPrefix.exec(source);
    if (!item) break;
    containers.push(item[0].length);
    source = source.slice(item[0].length);
  }

  return source;
}

function continueContainers(source, containers) {
  let matched = 0;
  // Quote markers remain visible on continued lines. List markers become indentation.
  for (const container of containers) {
    if (container === ">") {
      const quote = quotePrefix.exec(source);
      if (!quote) break;
      source = source.slice(quote[0].length);
    } else {
      if (source.trim() && !source.startsWith(" ".repeat(container))) break;
      source = source.slice(container);
    }
    matched++;
  }
  return { source, matched };
}

function readMarkdown(text, file, report) {
  const lines = text.split(/\r?\n/u);
  const firstLine = skillFile.test(file) ? parseSkill(lines, file, report) : 0;
  const anchors = new Set();
  const headingAnchors = new Set();
  const links = [];
  const containers = [];
  let fence;
  let previous;
  let inComment = false;
  function addHeading(heading) {
    const slug = headingSlug(heading);
    let anchor = slug;
    for (let suffix = 1; headingAnchors.has(anchor); suffix++) anchor = `${slug}-${suffix}`;
    headingAnchors.add(anchor);
    anchors.add(anchor);
  }

  for (let index = firstLine; index < lines.length; index++) {
    const { source, matched } = continueContainers(lines[index], containers);
    if (fence && matched === containers.length) {
      const close = /^ {0,3}(`+|~+)[ \t]*$/u.exec(source);
      if (close && close[1][0] === fence[0] && close[1].length >= fence.length) {
        fence = undefined;
      }
      continue;
    }
    if (matched < containers.length) {
      // Keep any outer containers still present after leaving an inner quote or list.
      containers.length = matched;
      fence = undefined;
      previous = undefined;
    }

    const raw = inComment ? source : openContainers(source, containers);
    if (matched !== containers.length) previous = undefined;
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/u.exec(raw);
    if (!inComment && marker && (marker[1][0] === "~" || !marker[2].includes("`"))) {
      fence = marker[1];
      previous = undefined;
      continue;
    }
    if (!inComment && /^(?: {4}|\t)/u.test(raw)) {
      previous = undefined;
      continue;
    }
    // Hide code spans before scanning prose while retaining explicit path literals.
    const paths = [];
    const hidden = raw.replace(codeSpan, (span, delimiter, value, offset) => {
      if (/^\.\/\S+$/u.test(value)) {
        paths.push({ target: value, offset });
      }
      return codePlaceholder.repeat(span.length);
    });
    let line = hidden;
    if (inComment) {
      const end = line.indexOf("-->");
      if (end === -1) continue;
      line = " ".repeat(end + 3) + line.slice(end + 3);
      inComment = false;
    }
    line = line.replace(/<!--[\s\S]*?-->/gu, (comment) => " ".repeat(comment.length));
    const commentStart = line.indexOf("<!--");
    if (commentStart !== -1) {
      line = line.slice(0, commentStart);
      inComment = true;
    }

    const heading = /^ {0,3}#{1,6}(?=[ \t]|$)/u.exec(line);
    if (heading) {
      addHeading(raw.slice(heading[0].length, line.length).replace(/[ \t]+#+[ \t]*$/u, ""));
    } else if (previous && /^ {0,3}(?:=+|-+)[ \t]*$/u.test(line)) {
      addHeading(previous);
      previous = undefined;
      continue;
    }
    previous = !heading && /^ {0,3}\S/u.test(line) &&
      !/^ {0,3}(?:[-+*][ \t]|\d+[.)][ \t]|[|[<])/u.test(line) ? raw.slice(0, line.length) : undefined;

    for (const match of line.matchAll(/<a\b[^>]*\s(?:id|name)\s*=\s*["']([^"']+)["']/giu)) {
      anchors.add(match[1]);
    }
    const definition = linkDefinition.exec(line);
    if (definition) links.push({ target: definition[1] ?? definition[2], line: index + 1 });
    for (const { target } of inlineLinks(line)) {
      links.push({ target, line: index + 1 });
    }
    for (const { target, offset } of paths) {
      if (line[offset] === codePlaceholder) links.push({ target, line: index + 1, rootRelative: true });
    }
  }
  return { anchors, links };
}

export function checkDocs(files, documents) {
  const entries = new Set([...files, "."]);
  for (const file of files) {
    for (let parent = path.dirname(file); !entries.has(parent); parent = path.dirname(parent)) {
      entries.add(parent);
    }
  }
  const errors = [];
  const parsed = new Map();
  const report = (file, line, message) => errors.push(`${file}:${line}: ${message}`);
  for (const [file, text] of documents) {
    parsed.set(file, readMarkdown(text, file, (line, message) => report(file, line, message)));
  }
  for (const [file, { links }] of parsed) {
    for (const { target, line, rootRelative } of links) {
      if (/^(?:[a-z][a-z\d+.-]*:|\/\/)/iu.test(target)) continue;
      const link = target.replace(/\\([()])/gu, "$1");
      const hash = link.indexOf("#");
      const encodedPath = (hash < 0 ? link : link.slice(0, hash)).split("?")[0];
      try {
        const pathname = decodeURIComponent(encodedPath);
        const fragment = hash < 0 ? "" : decodeURIComponent(link.slice(hash + 1));
        const destination = rootRelative || pathname.startsWith("/")
          ? path.normalize(pathname.replace(/^\//u, ""))
          : pathname ? path.join(path.dirname(file), pathname) : file;
        if (!entries.has(destination.replace(/\/$/u, ""))) {
          report(file, line, `missing repository path '${target}'`);
        } else if (fragment && parsed.has(destination) && !parsed.get(destination).anchors.has(fragment)) {
          report(file, line, `missing Markdown anchor '#${fragment}' in '${destination}'`);
        }
      } catch (error) {
        if (!(error instanceof URIError)) throw error;
        report(file, line, `invalid URL encoding in '${target}'`);
      }
    }
  }
  return errors;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const index = execFileSync("git", ["ls-files", "-z", "--stage"]).toString("utf8")
    .split("\0").filter(Boolean);
  const files = new Set();
  const documents = new Map();
  for (const entry of index) {
    const tab = entry.indexOf("\t");
    const file = entry.slice(tab + 1);
    files.add(file);
    if (entry.startsWith("100") && markdownFile.test(file)) {
      documents.set(file, readFileSync(file, "utf8"));
    }
  }
  const errors = checkDocs(files, documents);
  for (const error of errors) console.error(error);
  if (errors.length) process.exitCode = 1;
  else console.log(`Checked links and paths in ${documents.size} Markdown files and Agent Skills metadata.`);
}
