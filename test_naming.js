// node test_naming.js - output naming: every reachable model has a unique code, and a model
// whose image input is a multi-file field is still named after its first input image.
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html", "utf8");
const ARK = "";
const { SERVICES, GROUPS, PUBLISHERS } = eval(html.slice(html.indexOf("/* ---------- field spec"),
  html.indexOf("const SWITCH")) + "\n({SERVICES, GROUPS, PUBLISHERS})");
const { outAbbr, inputName, firstImageInput } = new Function(
  html.slice(html.indexOf("function firstImageInput"), html.indexOf("async function finishImageAttempt")) +
  html.slice(html.indexOf("/* ---------- output naming"), html.indexOf("/* ---------- fal polling")) +
  "\nreturn {outAbbr, inputName, firstImageInput};")();

const ids = GROUPS.flatMap(g => g.items.flatMap(([id]) => PUBLISHERS[id] ? PUBLISHERS[id].models.map(m => m[0]) : [id]));
const codes = ids.flatMap(id => {
  const a = SERVICES[id].abbr;
  return typeof a === "function" ? [a({}), a({ mode: "motion-control" })] : [a];
});
codes.forEach(c => assert.match(c, /^[a-z0-9-]+$/, `${c}: lower-case letters, digits and - only`));
assert.strictEqual(new Set(codes).size, codes.length, "every output code is unique");

const up = "https://tunnel.example/files/1a2b3c4d_portrait01.png";
for (const [id, form] of [["sd55pro", { image: [up] }], ["qwenimg30pro", { image: [up] }],
  ["flux3edit", { image_urls: [up] }], ["omni12", { image: [up] }], ["k30", { first_frame: up }],
  ["bpsd20", { images: [up] }], ["nbpro", { images: [up] }]])
  assert.strictEqual(inputName(SERVICES[id], form), "portrait01", `${id} names after its input`);
assert.strictEqual(inputName(SERVICES.wan30, { mode: "text-to-video" }), "", "no image input -> no name");
assert.strictEqual(inputName(SERVICES.k26, { last_frame: up }), "", "a last frame alone is not the input");
assert.strictEqual(inputName(SERVICES.flux3edit, { image_urls: ["https://x/100%portrait.png"] }), "100%portrait", "malformed escape falls back to the raw name (sanitised later by srcName / _out_name)");
console.log(`ok - output naming (${codes.length} unique codes)`);
