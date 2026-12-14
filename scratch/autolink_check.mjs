// Scratch rig: bare-URL auto-linking in miniagent/web/markdown.js, without a
// browser. A minimal DOM shim backs the handful of APIs markdown.js uses
// (createElement, textContent, className, href/target/rel/src/alt, append,
// replaceChildren, classList), then the file is loaded with
// globalThis.window = globalThis and exercised through the public
// MarkdownView.render / .create().update() entry points.
//
// Run:  node scratch/autolink_check.mjs

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

// -- minimal DOM shim ------------------------------------------------------ //

class Node {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this._text = "";
    this.className = "";
  }
  append(...kids) {
    for (const k of kids) this.children.push(k);
  }
  replaceChildren() {
    this.children = [];
    this._text = "";
  }
  get classList() {
    const self = this;
    return {
      toggle(name, on) {
        const set = new Set(self.className.split(/\s+/).filter(Boolean));
        if (on) set.add(name);
        else set.delete(name);
        self.className = [...set].join(" ");
      },
      add(name) {
        const set = new Set(self.className.split(/\s+/).filter(Boolean));
        set.add(name);
        self.className = [...set].join(" ");
      },
      remove(name) {
        self.className = self.className
          .split(/\s+/)
          .filter((c) => c && c !== name)
          .join(" ");
      },
      contains(name) {
        return self.className.split(/\s+/).includes(name);
      },
    };
  }
  set textContent(value) {
    this._text = String(value);
    this.children = [];
  }
  get textContent() {
    return (
      this._text +
      this.children.map((c) => c.textContent || "").join("")
    );
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  addEventListener() {}
  get href() { return this.attributes.href; }
  set href(v) { this.attributes.href = v; }
  get src() { return this.attributes.src; }
  set src(v) { this.attributes.src = v; }
  get target() { return this.attributes.target; }
  set target(v) { this.attributes.target = v; }
  get rel() { return this.attributes.rel; }
  set rel(v) { this.attributes.rel = v; }
}

class TextNode {
  constructor(text) { this.text = String(text); }
  get textContent() { return this.text; }
}

globalThis.document = {
  createElement: (tag) => new Node(tag),
  createTextNode: (text) => new TextNode(text),
  body: new Node("body"),
  execCommand: () => false,
};
globalThis.window = globalThis;

// -- load markdown.js ------------------------------------------------------ //

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const src = readFileSync(path.join(root, "miniagent/web/markdown.js"), "utf8");
new Function(src)();

const MarkdownView = globalThis.MarkdownView;
if (!MarkdownView) {
  console.error("markdown.js did not expose window.MarkdownView");
  process.exit(2);
}

// -- helpers --------------------------------------------------------------- //

function render(text) {
  const host = new Node("div");
  MarkdownView.render(host, text);
  return host;
}

function anchorsOf(host) {
  const found = [];
  (function walk(node) {
    for (const child of node.children || []) {
      if (child instanceof TextNode) continue;
      if (child.tag === "a") found.push(child);
      walk(child);
    }
  })(host);
  return found;
}

function textNodesOf(host) {
  const found = [];
  (function walk(node) {
    for (const child of node.children || []) {
      if (child instanceof TextNode) found.push(child.text);
      else walk(child);
    }
  })(host);
  return found;
}

// -- the checks ------------------------------------------------------------ //

let pass = 0;
let fail = 0;
function check(name, ok, detail) {
  if (ok) {
    pass++;
    console.log(`  ok   ${name}`);
  } else {
    fail++;
    console.log(`  FAIL ${name}${detail ? " — " + detail : ""}`);
  }
}

// (a) mid-text URL becomes one anchor with the URL as href and text
{
  const host = render("see https://example.com/page for more");
  const as = anchorsOf(host);
  check("a: one anchor", as.length === 1, `got ${as.length}`);
  check(
    "a: href/text/class/target/rel",
    as[0] &&
      as[0].href === "https://example.com/page" &&
      as[0].textContent === "https://example.com/page" &&
      as[0].className === "md-link" &&
      as[0].target === "_blank" &&
      as[0].rel === "noopener noreferrer",
    as[0] && JSON.stringify({ href: as[0].href, t: as[0].textContent, c: as[0].className, tg: as[0].target, r: as[0].rel })
  );
  check(
    "a: surrounding text preserved",
    host.textContent === "see https://example.com/page for more",
    host.textContent
  );
}

// (b) URL at the very end of the buffer is NOT linked yet
{
  const host = render("see https://example.com/page");
  check("b: end-of-buffer URL not linked", anchorsOf(host).length === 0);
  check(
    "b: end-of-buffer URL stays plain text",
    host.textContent === "see https://example.com/page",
    host.textContent
  );
}

// (c) after update() appends more words, the URL is now linked
{
  const blob = MarkdownView.create("see https://example.com/page");
  check("c: not linked before update", anchorsOf(blob.node).length === 0);
  blob.update("see https://example.com/page more words");
  const as = anchorsOf(blob.node);
  check("c: linked after update", as.length === 1 && as[0].href === "https://example.com/page");
  // blob.node also holds the copy bar (whose button label reads "copy");
  // check the message body itself.
  const body = blob.node.children.find((c) => c.classList.contains("md-body"));
  check(
    "c: text preserved after update",
    body && body.textContent === "see https://example.com/page more words",
    body && body.textContent
  );
}

// (d) URL inside a code span is not linked
{
  const host = render("try `https://x.com` now");
  check("d: code-span URL not linked", anchorsOf(host).length === 0);
  check("d: code text preserved", host.textContent === "try https://x.com now", host.textContent);
}

// (d2) URL inside a fenced code block is not linked
{
  const host = render("```\nhttps://x.com\n```");
  check("d2: code-block URL not linked", anchorsOf(host).length === 0);
}

// (e) explicit [label](url): exactly one anchor, no double-linking
{
  const host = render("see [label](https://x.com) here");
  const as = anchorsOf(host);
  check("e: exactly one anchor", as.length === 1, `got ${as.length}`);
  check(
    "e: anchor is the explicit link",
    as[0] &&
      as[0].href === "https://x.com" &&
      as[0].textContent === "label" &&
      as[0].className === "md-link",
    as[0] && as[0].textContent
  );
}

// (e2) URL inside an explicit link label is not re-linked inside the anchor
{
  const host = render("[go https://x.com](https://y.com)");
  const as = anchorsOf(host);
  check("e2: exactly one anchor for URL-in-label", as.length === 1, `got ${as.length}`);
}

// (f) http and https both linked; ftp/javascript not
{
  const host = render("http://a.com and https://b.com end");
  const as = anchorsOf(host);
  check(
    "f: both http and https linked",
    as.length === 2 &&
      as[0].href === "http://a.com" &&
      as[1].href === "https://b.com",
    JSON.stringify(anchorsOf(host).map((a) => a.href))
  );
}
{
  const host = render("ftp://x.com and javascript:alert(1) end");
  check("f: ftp/javascript not linked", anchorsOf(host).length === 0);
  check(
    "f: ftp/javascript text preserved",
    host.textContent === "ftp://x.com and javascript:alert(1) end",
    host.textContent
  );
}

// (g) two URLs in one paragraph -> two anchors
{
  const host = render("first https://one.com then https://two.com stop");
  const as = anchorsOf(host);
  check(
    "g: two anchors",
    as.length === 2 &&
      as[0].href === "https://one.com" &&
      as[1].href === "https://two.com",
    JSON.stringify(anchorsOf(host).map((a) => a.href))
  );
}

// extras: sentence punctuation is trimmed off the link
{
  const host = render("visit https://example.com. Done");
  const as = anchorsOf(host);
  check(
    "x: trailing sentence period trimmed",
    as.length === 1 && as[0].href === "https://example.com" &&
      host.textContent === "visit https://example.com. Done",
    JSON.stringify(anchorsOf(host).map((a) => a.href)) + " | " + host.textContent
  );
}

// extras: markdown inside the same paragraph still works alongside links
{
  const host = render("**bold** and https://example.com/x *em*");
  const as = anchorsOf(host);
  check(
    "x: bold/em unaffected next to a link",
    as.length === 1 && as[0].href === "https://example.com/x" &&
      host.textContent.includes("**") === false &&
      host.textContent === "bold and https://example.com/x em",
    host.textContent
  );
}

// doc: a bare viewer path becomes an anchor to /doc/<path>
{
  const path = "/projects/franky/statusUpdate/2026-12-12-cron.md";
  const host = render(`see ${path}`);
  const as = anchorsOf(host);
  check("doc: one anchor", as.length === 1, `got ${as.length}`);
  check(
    "doc: href/text",
    as[0] && as[0].href === "/doc" + path && as[0].textContent === path,
    as[0] && JSON.stringify({ href: as[0].href, t: as[0].textContent })
  );
  check("doc: surrounding text", host.textContent === `see ${path}`, host.textContent);
}
{
  const host = render("/documents/bin/file.md");
  const as = anchorsOf(host);
  check(
    "doc: at end of buffer linked",
    as.length === 1 && as[0].href === "/doc/documents/bin/file.md",
    as[0] && as[0].href
  );
}
{
  const host = render("the folder /projects/franky/statusUpdate/ has files");
  check("doc: folder not linked", anchorsOf(host).length === 0);
}
{
  const host = render("open /projects/a/b.md. Then stop");
  const as = anchorsOf(host);
  check(
    "doc: sentence period trimmed",
    as.length === 1 && as[0].href === "/doc/projects/a/b.md" &&
      host.textContent === "open /projects/a/b.md. Then stop",
    host.textContent
  );
}
{
  const host = render("try `/projects/a/b.md` now");
  check("doc: code span not linked", anchorsOf(host).length === 0);
}
{
  const host = render("**/projects/a/b.md** and more");
  const as = anchorsOf(host);
  check(
    "doc: linked inside bold",
    as.length === 1 && as[0].href === "/doc/projects/a/b.md" &&
      host.textContent === "/projects/a/b.md and more",
    JSON.stringify(anchorsOf(host).map((a) => a.href)) + " | " + host.textContent
  );
}
{
  const host = render("see https://example.com/projects/a/b.md here");
  const as = anchorsOf(host);
  check(
    "doc: path inside a URL not linked twice",
    as.length === 1 && as[0].href === "https://example.com/projects/a/b.md",
    JSON.stringify(anchorsOf(host).map((a) => a.href))
  );
}

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);