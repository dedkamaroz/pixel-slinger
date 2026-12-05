// node test_fal_fields.js - offline check of the fal tabs' payload shaping.
// The shape() hooks are the only place a flat form turns into fal's nested schema
// (image_size's union type, bria's three [x,y] pairs), so they get a test; a wrong
// shape here is a 422 at best and a silently different render at worst.
const fs = require("fs"), assert = require("assert");

const html = fs.readFileSync(__dirname + "/index.html", "utf8");
// end anchor must be unique in the file - the nav's comment banner also appears in the CSS
const src = html.slice(html.indexOf("/* ---------- field spec"), html.indexOf("const GROUPS"));
const ARK = "https://ark.ap-southeast.bytepluses.com/api/v3";
const SERVICES = eval(src + "\nSERVICES");

const names = svc => svc.fields.map(f => f[0]);

// --- Seedream 5 Pro Edit -----------------------------------------------------
const sd = SERVICES.seedream5edit;
assert.strictEqual(sd.fal, "bytedance/seedream/v5/pro/edit", "endpoint id must match fal's");

// Every input fal's OpenAPI lists must be reachable from the form (sync_mode excluded
// on purpose - it returns a data URI and skips request history, breaking save-to-disk).
["image_urls", "prompt", "image_size", "num_images", "output_format"]
  .forEach(f => assert(names(sd).includes(f), `seedream is missing ${f}`));
// Safety checkers stay at fal's default (on) with no control on any fal form.
Object.values(SERVICES).filter(s => s.fal).forEach(s =>
  assert(!names(s).includes("enable_safety_checker"), `${s.title} must not offer a safety checker`));

// The size chips carry "WxH" and always send the union's object arm.
let b = { image_size: "1152x2048", prompt: "x" };
sd.shape(b);
assert.deepStrictEqual(b.image_size, { width: 1152, height: 2048 }, "chips become the object form");

// A value that is not WxH is left exactly as it is, rather than sent as {NaN, NaN}.
b = { image_size: "auto_2K" };
sd.shape(b);
assert.strictEqual(b.image_size, "auto_2K", "enum sizes pass straight through");
b = {};
sd.shape(b);
assert.strictEqual(b.image_size, undefined, "a missing size stays missing");

// Both Seedream tabs offer the same 12 documented sizes, so an A/B keeps one variable.
const chips = SERVICES.seedream5edit.fields.find(f => f[0] === "image_size")[3];
const dola  = SERVICES.sd5pro.fields.find(f => f[0] === "size")[3];
assert.strictEqual(chips.opts, dola.opts, "both tabs read the one size table");
assert.strictEqual(chips.def, "1152x2048"); assert.strictEqual(dola.def, "1152x2048");
assert.strictEqual(sd.fields.find(f => f[0] === "output_format")[3].def, "jpeg");

// fal's OpenAPI has no seed on either Seedream v5 Pro endpoint (checked 20/08/2026),
// so the form must not grow one - a field that is silently dropped would read as a
// matched seed in an A/B that is not actually matched.
assert(!names(sd).includes("seed"), "fal's seedream schema has no seed - do not invent one");

// matches SeedreamV5ProEditOutput: { images: [Image] }
assert.deepStrictEqual(sd.results({ images: [{ url: "a" }, { url: "b" }] }), ["a", "b"]);
assert.deepStrictEqual(sd.results({}), [], "a response with no images yields no saves");

// --- FLUX 3 Edit -------------------------------------------------------------
const fx = SERVICES.flux3edit;
assert.strictEqual(fx.fal, "blackforestlabs/flux-3/edit-image", "endpoint id must match fal's");
// Every input fal's OpenAPI lists must be reachable (sync_mode excluded on purpose, as above).
["image_urls", "prompt", "aspect_ratio", "resolution", "output_format"]
  .forEach(f => assert(names(fx).includes(f), `flux 3 edit is missing ${f}`));
["safety_tolerance", "enable_prompt_expansion"].forEach(f =>
  assert(!names(fx).includes(f), `${f} is pinned, not a control`));
assert(!names(fx).includes("sync_mode"), "sync_mode stays off the image editors");
// version is a const "latest" in fal's schema - the one legal value and the default - so the
// form must not offer a control that could only ever send something invalid.
assert(!names(fx).includes("version"), "version is const latest - do not expose it");
const fxDef = n => fx.fields.find(f => f[0] === n)[3].def;
assert.strictEqual(fxDef("resolution"), "2k");
assert.strictEqual(fxDef("aspect_ratio"), "auto");
{ const b = { prompt: "x" }; fx.shape(b);
  assert.strictEqual(b.safety_tolerance, 4, "safety_tolerance pinned at the old default");
  assert.strictEqual(b.enable_prompt_expansion, false, "LLM prompt rewrite pinned off"); }
// matches the images[] output shape, same as Seedream edit.
assert.deepStrictEqual(fx.results({ images: [{ url: "a" }, { url: "b" }] }), ["a", "b"]);
assert.deepStrictEqual(fx.results({}), []);

// --- Bria FIBO Expand 1.5 ----------------------------------------------------
const br = SERVICES.fiboexpand;
assert.strictEqual(br.fal, "bria/fibo-edit-1.5/expand", "endpoint id must match fal's");
["image_url", "orientation", "resolution", "prompt", "seed", "aspect_ratio",
 "retain_original_quality", "preserve_alpha"]
  .forEach(f => assert(names(br).includes(f), `fibo expand is missing ${f}`));
// fibo-1.5 refuses any request that includes negative_prompt, so the form must not offer one.
assert(!names(br).includes("negative_prompt"), "fibo-1.5 rejects negative_prompt - do not offer it");
// The two freehand canvas boxes are gone, replaced by orientation + resolution radios whose
// 2K-portrait default reproduces the old 1080x1920 canvas.
["canvas_w", "canvas_h"].forEach(f =>
  assert(!names(br).includes(f), `${f} was replaced by the orientation/resolution radios`));
const rspec = n => br.fields.find(f => f[0] === n)[3];
assert.strictEqual(br.fields.find(f => f[0] === "orientation")[1], "radio");
assert.deepStrictEqual(rspec("orientation").opts, ["Portrait", "Landscape"]);
assert.strictEqual(rspec("orientation").def, "Portrait");
assert.strictEqual(br.fields.find(f => f[0] === "resolution")[1], "radio");
assert.deepStrictEqual(rspec("resolution").opts, ["2K", "4K"]);
assert.strictEqual(rspec("resolution").def, "2K");

// Every select's default has to be one of its own options, or the field renders blank - on
// both new image tabs, so a later field with a stray default fails here rather than silently.
[fx, br].forEach(svc => svc.fields.forEach(([n, t, , o]) => {
  if (t === "select") assert(o.opts.includes(o.def), `${svc.title}: ${n} default is not an option`);
}));

// canvas_size now comes from the orientation + resolution radios, not two freehand boxes.
b = { image_url: "u", orientation: "Portrait", resolution: "2K" };
br.shape(b);
assert.deepStrictEqual(b.canvas_size, [1080, 1920], "2K portrait reproduces the old 1080x1920 canvas");
assert(!("original_image_size" in b), "an unset pair must not be sent");
assert(!("original_image_location" in b));
["orientation", "resolution"].forEach(k => assert(!(k in b), `${k} is form-only`));

b = { image_url: "u", orientation: "Landscape", resolution: "4K" };
br.shape(b);
assert.deepStrictEqual(b.canvas_size, [3840, 2160], "4K landscape is 3840x2160");

b = { image_url: "u", orientation: "Portrait", resolution: "2K",
      orig_w: 600, orig_h: 400, orig_x: 0, orig_y: 0 };
br.shape(b);
assert.deepStrictEqual(b.original_image_size, [600, 400]);
// 0,0 is a real corner. It has to survive - which is why a blank number field stays ""
// rather than being coerced through Number("") to 0.
assert.deepStrictEqual(b.original_image_location, [0, 0]);

// The send loop drops "" before shape() runs, so a blanked field arrives as absent.
b = { image_url: "u", orientation: "Portrait", resolution: "2K", orig_w: 5 };
br.shape(b);
assert(!("original_image_size" in b), "width without height must not be sent");

// matches BriaExpandOutput: { image: Image, seed: int }
assert.deepStrictEqual(br.results({ image: { url: "z" }, seed: 1 }), ["z"]);
assert.deepStrictEqual(br.results({}), []);

// fit() contain-fits the source inside the radio-selected canvas: scaled to 75% of whichever
// axis binds, centred, and - the bug this fixes - never past an edge. orig_x/orig_y stay >= 0
// for every source shape, so the whole source always sits inside the canvas.
const fit = (orientation, resolution, w, h) => {
  const b = { orientation, resolution }; br.fit(b, w, h);
  return [b.orig_w, b.orig_h, b.orig_x, b.orig_y];
};
// Portrait 2K canvas (1080x1920).
assert.deepStrictEqual(fit("Portrait", "2K", 500, 1000), [720, 1440, 180, 240],
  "tall source: height binds at 75% (1440), width follows, centred");
assert.deepStrictEqual(fit("Portrait", "2K", 600, 400), [810, 540, 135, 690],
  "wide source on a portrait canvas: width binds at 75% (810), centred");
// The regression this fixes: a source tall but less elongated than the canvas. The old rule
// scaled the source's own long side (height) and overflowed the width to 1200 > 1080, placing
// orig_x at -60 and cropping the left/right of the source. Contain keeps the whole source in.
assert.deepStrictEqual(fit("Portrait", "2K", 1000, 1200), [810, 972, 135, 474],
  "mildly-tall source: width binds, orig_x stays positive (was -60 before the fix)");
// Landscape 4K canvas (3840x2160). A square source overflowed the height under the old rule
// (orig_h scaled off width), giving a negative orig_y; contain keeps it inside.
assert.deepStrictEqual(fit("Landscape", "4K", 1000, 1000), [1620, 1620, 1110, 270],
  "square source on a landscape canvas: height binds at 75% (1620), orig_y positive");

// Invariant across every canvas and a spread of source shapes: the placement is non-negative,
// sits fully inside the canvas, and preserves the source's aspect ratio.
[["Portrait", "2K", 1080, 1920], ["Landscape", "2K", 1920, 1080],
 ["Portrait", "4K", 2160, 3840], ["Landscape", "4K", 3840, 2160]].forEach(([ori, res, cw, ch]) => {
  [[500, 1000], [1000, 500], [1000, 1000], [1000, 1200], [1600, 900], [300, 1900], [1900, 300]]
    .forEach(([w, h]) => {
      const [ow, oh, ox, oy] = fit(ori, res, w, h);
      assert(ox >= 0 && oy >= 0, `${ori} ${res} ${w}x${h}: origin must be >= 0, got ${ox},${oy}`);
      assert(ox + ow <= cw && oy + oh <= ch, `${ori} ${res} ${w}x${h}: source must sit inside the canvas`);
      assert(Math.abs((ow / oh) / (w / h) - 1) < 0.02, `${ori} ${res} ${w}x${h}: aspect ratio preserved`);
    });
});

// --- FLUX 2 Pro Outpaint -----------------------------------------------------
const fo = SERVICES.fluxoutpaint;
assert.strictEqual(fo.fal, "fal-ai/flux-2-pro/outpaint", "endpoint id must match fal's");
["image_url", "expand_top", "expand_bottom", "expand_left", "expand_right",
 "mode", "auto_crop", "output_format"]
  .forEach(f => assert(names(fo).includes(f), `flux 2 outpaint is missing ${f}`));
assert(!names(fo).includes("sync_mode"), "sync_mode stays off the image editors");
assert.deepStrictEqual(fo.results({ images: [{ url: "a" }] }), ["a"]);
assert.deepStrictEqual(fo.results({}), []);
// fit() seats the source at 75% of the canvas on both axes, centred - each side expands by
// 1/6 of that axis, so source / (source + 2*source/6) = 3/4.
{ const b = {}; fo.fit(b, 3000, 1800);
  assert.strictEqual(b.expand_left, 500); assert.strictEqual(b.expand_right, 500);
  assert.strictEqual(b.expand_top, 300);  assert.strictEqual(b.expand_bottom, 300);
  assert.strictEqual(3000 / (3000 + b.expand_left + b.expand_right), 0.75, "width at 75%");
  assert.strictEqual(1800 / (1800 + b.expand_top + b.expand_bottom), 0.75, "height at 75%"); }

// --- bfl.ai: FLUX.1 Kontext [pro] + FLUX.1 Expand [pro] ----------------------
const bk = SERVICES.bflkontext, be = SERVICES.bflexpand;
assert.strictEqual(bk.bfl, "flux-kontext-pro", "kontext endpoint id must match bfl's");
assert.strictEqual(be.bfl, "flux-pro-1.0-expand", "expand endpoint id must match bfl's");
["input_image", "prompt", "aspect_ratio", "output_format", "seed"]
  .forEach(f => assert(names(bk).includes(f), `bfl kontext is missing ${f}`));
["image", "top", "bottom", "left", "right", "prompt", "steps", "guidance", "output_format"]
  .forEach(f => assert(names(be).includes(f), `bfl expand is missing ${f}`));
[bk, be].forEach(svc => {
  ["safety_tolerance", "prompt_upsampling"].forEach(f => assert(!names(svc).includes(f), `${f} is pinned`));
  const b = { prompt: "x" }; svc.shape(b);
  assert.strictEqual(b.safety_tolerance, 2); assert.strictEqual(b.prompt_upsampling, false);
});
// Both read the result from the status poll's result.sample (bfl's shape, not fal's images[]).
assert.deepStrictEqual(bk.results({ result: { sample: "a" } }), ["a"]);
assert.deepStrictEqual(be.results({ result: { sample: "a" } }), ["a"]);
assert.deepStrictEqual(be.results({ status: "Pending" }), [], "no sample yet means nothing to save");
// Expand seats the source at 75% of the canvas, same 1/6-per-side rule as the fal outpaint,
// capped at bfl's 2048px-per-side ceiling.
{ const b = {}; be.fit(b, 3000, 1800);
  assert.strictEqual(b.left, 500); assert.strictEqual(b.right, 500);
  assert.strictEqual(b.top, 300);  assert.strictEqual(b.bottom, 300);
  assert.strictEqual(3000 / (3000 + b.left + b.right), 0.75, "width at 75%"); }
{ const b = {}; be.fit(b, 30000, 1800);   // a very wide source hits the 2048 cap, not 1/6
  assert.strictEqual(b.left, 2048, "per-side expand is capped at 2048"); }
assert(typeof be.prep === "function", "expand inlines its image to base64 via prep");
assert(!bk.prep, "kontext sends the image as a URL, so it needs no prep");

// --- bria.ai image editors ---------------------------------------------------
// All four are synchronous (sync:true is added in the dispatch, not the form) and read the
// one result shape { result: { image_url } }. Endpoint ids must match the pasted routes.
const bRel = SERVICES.briarelight,
      bEnh = SERVICES.briaenhance, bUp = SERVICES.briaupres;
const bopt = (svc, name) => svc.fields.find(f => f[0] === name)[3];
assert.strictEqual(bRel.bria, "relight");
assert.strictEqual(bEnh.bria, "enhance");
assert.strictEqual(bUp.bria, "increase_resolution");

// Every one of them nests the URL at result.image_url and yields nothing on an empty body.
[bRel, bEnh, bUp].forEach(svc => {
  assert.deepStrictEqual(svc.results({ result: { image_url: "z" }, request_id: "r" }), ["z"]);
  assert.deepStrictEqual(svc.results({}), [], `${svc.title}: no result means nothing to save`);
});

// Bria's image input field is `image` (URL or base64), not fal's `image_url`.
[bRel, bEnh, bUp].forEach(svc =>
  assert(names(svc).includes("image"), `${svc.title} must take \`image\``));

// relight's required fields both default to a real enum value. light_direction is marked
// optional in the OpenAPI but the live API 422s without it, so the form must always send one.
assert.strictEqual(bopt(bRel, "light_type").def, "midday");
assert(bopt(bRel, "light_type").opts.includes("midday"));
assert.strictEqual(bopt(bRel, "light_direction").def, "front");
assert(!bopt(bRel, "light_direction").opts.includes(""), "direction is required - no blank option that the send loop would drop");

// Every select default on every bria tab must be one of its own options, or it renders blank.
[bRel, bEnh, bUp].forEach(svc => svc.fields.forEach(([n, t, , o]) => {
  if (t === "select") assert(o.opts.includes(o.def), `${svc.title}: ${n} default is not an option`);
}));

// increase_resolution's multiplier is a numeric select (2 or 4), not a free number box.
const incr = bopt(bUp, "desired_increase");
assert.deepStrictEqual(incr.opts, [2, 4]);
assert.strictEqual(incr.num, true, "the multiplier must cast back to a number for Bria");
assert.strictEqual(incr.def, 2);
// increase_resolution defaults to preserving the source colours.
assert.strictEqual(bopt(bUp, "preserve_color").def, true);

// --- bria.ai automotive v1 (sync, result at top-level url) -------------------
const bRef = SERVICES.briareflections, bHar = SERVICES.briaharmonize;
assert.strictEqual(bRef.briav1, "generate_reflections");
assert.strictEqual(bHar.briav1, "harmonize");
// v1 result is a bare { url }, not { result: { image_url } }.
assert.deepStrictEqual(bRef.results({ url: "u", seed: 1 }), ["u"]);
assert.deepStrictEqual(bHar.results({ url: "u" }), ["u"]);
[bRef, bHar].forEach(svc => assert.deepStrictEqual(svc.results({}), [], `${svc.title}: no url, nothing to save`));
// v1 image field is image_url, not image.
[bRef, bHar].forEach(svc => assert(names(svc).includes("image_url"), `${svc.title} must take image_url`));

// reflections folds the five region fields into a `masks` object; blanks are dropped by the
// send loop first, so only supplied regions appear, and the helper keys never leak through.
let rb = { image_url: "u", windshield: "w.png", body: "b.png" };
bRef.shape(rb);
assert.deepStrictEqual(rb.masks, { windshield: "w.png", body: "b.png" });
["windshield", "rear_window", "side_windows", "body", "wheels"].forEach(k =>
  assert(!(k in rb), `${k} is form-only - it belongs inside masks`));
rb = { image_url: "u" };            // no masks supplied
bRef.shape(rb);
assert(!("masks" in rb), "an empty masks object must not be sent");

// harmonize's preset enum is space-form at the API ("cold day"), not the docs' hyphen form.
const preset = bopt(bHar, "preset");
assert.deepStrictEqual(preset.opts, ["warm day", "cold day", "warm night", "cold night"]);
assert.strictEqual(preset.def, "warm day");
assert(preset.opts.includes(preset.def), "preset default must be one of its options");

// --- Seedance 1.5 Pro i2v / Kling 2.6 Pro i2v / Kling 2.5 Turbo i2v ----------
// Flat bodies (shape() only pins audio off). What can break is the duration field:
// fal types it as a string enum on all three, so a "number" field would send 5 and 422.
const spec = (svc, name) => svc.fields.find(f => f[0] === name);

const s15 = SERVICES.seedance15fal;
assert.strictEqual(s15.fal, "fal-ai/bytedance/seedance/v1.5/pro/image-to-video");
["image_url", "prompt", "end_image_url", "duration", "resolution", "aspect_ratio",
 "camera_fixed", "seed"]
  .forEach(f => assert(names(s15).includes(f), `seedance 1.5 is missing ${f}`));

// This tab is run back to back against the ModelArk tab of the same model, so its
// defaults are pinned to ModelArk's rather than to fal's own (16:9, audio on, camera
// free). Drift here reads as a model difference in the comparison.
const o15 = n => spec(s15, n)[3];
assert.strictEqual(o15("aspect_ratio").def, "9:16");
{ const b = {}; s15.shape(b); assert.strictEqual(b.generate_audio, false, "audio pinned off"); }
assert.strictEqual(o15("camera_fixed").def, true);
assert.strictEqual(o15("resolution").def, "720p");
// The seed is the point of the A/B: present, blank by default, and -1 reachable.
assert.strictEqual(o15("seed").def, "");
assert.strictEqual(o15("seed").max, 2147483647);

const k26 = SERVICES.kling26fal;
assert.strictEqual(k26.fal, "fal-ai/kling-video/v2.6/pro/image-to-video");
["start_image_url", "prompt", "end_image_url", "duration", "negative_prompt"]
  .forEach(f => assert(names(k26).includes(f), `kling 2.6 is missing ${f}`));
// This endpoint has none of these in its schema; offering them would 422 the request.
["aspect_ratio", "seed", "resolution"].forEach(f =>
  assert(!names(k26).includes(f), `kling 2.6 has no ${f} in fal's schema`));
// House defaults on the Kling tab: 10s and silent, with no audio or voice controls.
["generate_audio", "voice_ids"].forEach(f => assert(!names(k26).includes(f), `${f} is not a control`));
{ const b = {}; k26.shape(b); assert.strictEqual(b.generate_audio, false); }


const k25 = SERVICES.kling25tfal;
assert.strictEqual(k25.fal, "fal-ai/kling-video/v2.5-turbo/pro/image-to-video");
// The complete input schema, read off fal's OpenAPI document on 02/09/2026 - and nothing
// beyond it: no resolution, aspect ratio, audio, voices or seed on this endpoint.
assert.deepStrictEqual(names(k25).sort(),
  ["cfg_scale", "duration", "image_url", "negative_prompt", "prompt", "tail_image_url"]);
const cfg = spec(k25, "cfg_scale")[3];
assert.deepStrictEqual([cfg.def, cfg.min, cfg.max], [0.5, 0, 1], "cfg_scale is 0-1, fal default 0.5");
assert.strictEqual(spec(k25, "negative_prompt")[3].def, "blur, distort, and low quality");
assert.deepStrictEqual([s15.abbr, k26.abbr, k25.abbr], ["sd15", "k26-fal", "k25t-fal"]);

[[s15, ["4","5","6","7","8","9","10","11","12"], "5"], [k26, ["5","10"], "10"], [k25, ["5","10"], "10"]]
  .forEach(([svc, opts, def]) => {
  const [, type, , o] = spec(svc, "duration");
  assert.strictEqual(type, "select", `${svc.title}: duration must be a select, not a number`);
  assert.deepStrictEqual(o.opts, opts, `${svc.title}: duration enum must match fal's`);
  o.opts.forEach(v => assert.strictEqual(typeof v, "string", "durations are strings to fal"));
  assert.strictEqual(o.def, def, `${svc.title}: duration default`);
});

// Every select's default has to be one of its own options, or the field renders blank.
[s15, k26, k25].forEach(svc => svc.fields.forEach(([n, t, , o]) => {
  if (t === "select") assert(o.opts.includes(o.def), `${svc.title}: ${n} default is not an option`);
}));

// all three outputs are { video: File }, unlike the image tabs' images[] / image
[s15, k26, k25].forEach(svc => {
  assert.deepStrictEqual(svc.results({ video: { url: "v.mp4" } }), ["v.mp4"]);
  assert.deepStrictEqual(svc.results({}), [], "no video means nothing to save");
});

// --- transport separation ----------------------------------------------------
// Every service rides exactly one transport: fal, BytePlus (ark/arkImage), Kling,
// QwenCloud (qwen/qwenImage), Gemini (omni/geminiImage), Bria, or BFL.
Object.entries(SERVICES).forEach(([id, s]) =>
  assert([s.fal, s.ark, s.arkImage, s.kling, s.qwen, s.qwenImage, s.omni, s.geminiImage, s.bria, s.briav1, s.bfl].filter(Boolean).length === 1,
    `${id} must have exactly one of fal/ark/arkImage/kling/qwen/qwenImage/omni/geminiImage/bria/briav1/bfl`));

// --- nav wiring --------------------------------------------------------------
// A nav id with no matching service latches the switch and renders an empty pane - no
// error, no tab, nothing to notice until someone goes looking for the model. A nav id may
// now also name a publisher page, in which case what has to resolve is the models behind
// its drop-down.
const navSrc = html.slice(html.indexOf("/* ---------- publisher pages ---------- */"),
                          html.indexOf("const SWITCH"));
const { GROUPS, PUBLISHERS } = eval(navSrc + "\n({ GROUPS, PUBLISHERS })");
GROUPS.forEach(g => g.items.forEach(([id, label]) =>
  assert(SERVICES[id] || PUBLISHERS[id], `nav "${label}" points at unknown target ${id}`)));
Object.entries(PUBLISHERS).forEach(([pid, p]) => p.models.forEach(([id, label]) =>
  assert(SERVICES[id], `${pid} lists unknown model ${id} ("${label}")`)));
// Reachable = a nav id, or a model on a page some nav id opens.
const reachable = new Set(GROUPS.flatMap(g => g.items.flatMap(([id]) =>
  PUBLISHERS[id] ? PUBLISHERS[id].models.map(([m]) => m) : [id])));
["seedance15fal", "kling26fal", "kling25tfal",
 "flux3edit", "fiboexpand", "seedream5edit",
 "bflkontext", "bflexpand"].forEach(id =>
  assert(reachable.has(id), `${id} is not reachable from the nav`));
// The three fal video tabs sit behind the one fal video page - a first visit opens on Kling 2.5 Turbo.
assert.deepStrictEqual(PUBLISHERS.pubFal.models.map(m => m[0]), ["kling25tfal", "seedance15fal", "kling26fal"]);
// The fal image editors sit behind their own page in the image group - a first visit opens on FLUX 3 Edit.
assert.deepStrictEqual(PUBLISHERS.pubFalImage.models.map(m => m[0]), ["flux3edit", "fiboexpand", "fluxoutpaint", "seedream5edit"]);
// bfl.ai's own page in the image group - a first visit opens on FLUX.1 Kontext [pro].
assert.deepStrictEqual(PUBLISHERS.pubBflImage.models.map(m => m[0]), ["bflkontext", "bflexpand"]);

console.log("ok - fal field shaping");

// An optional prompt left blank must stay off the wire on the outpaint/expand tabs.
for (const id of ["fiboexpand", "bflexpand"]) {
  const b = { image: "https://x/a.png" }; SERVICES[id].shape(b);
  assert(!("prompt" in b), `${id}: a blank optional prompt must not be sent as ""`);
}
console.log("ok - blank optional prompts stay absent");
