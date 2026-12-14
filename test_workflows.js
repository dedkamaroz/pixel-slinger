// node test_workflows.js - offline check of workflows: image -> video, image -> image, and
// video -> video step 2 form building, post-gen profile picks, and same-category step-1 post-gen suppression.
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html", "utf8");

const ARK = "https://ark.example", API = "";
const SERVICES = eval(html.slice(html.indexOf("/* ---------- field spec"), html.indexOf("const GROUPS")) + "\nSERVICES");
const store = {};
global.localStorage = { getItem: k => (k in store ? store[k] : null) };
global.CFG = {
  postgenVideo: [{key: "POSTVIDGEN_1", label: "rppg"}, {key: "POSTVIDGEN_2", label: "deai"}],
  postgenImage: [{key: "POSTIMGGEN_1", label: "compare_faces"}, {key: "POSTIMGGEN_2", label: "renoise"}],
};
const { wfVideoForm, wfStepForm, wfVideoPg, wfStepPg, wfSameCategory, wfFirstPg, cfg } = eval("(function(){" +
  html.slice(html.indexOf("let USERCFG"), html.indexOf("function renderService(")) +
  "\nreturn { wfVideoForm, wfStepForm, wfVideoPg, wfStepPg, wfSameCategory, wfFirstPg, cfg: ()=> USERCFG };})")();

const img = "https://tunnel.example/files/ab12cd34_face_sd55.png";
const vid = "https://tunnel.example/files/ab12cd34_clip_k30.mp4";
const rec = (params, video) => ({id: 1, title: "t", body: "walk in", params, ...(video ? {video} : {})});

// HappyWan's default mode is reference-to-video: the image is a reference, the saved
// reference video rides along, and the saved settings replace the defaults.
let s = wfVideoForm(SERVICES.happywanprime,
  rec({mode: "reference-to-video", resolution: "720P"}, {name: "1.mp4", field: "reference_video", mode: {mode: "reference-to-video"}}), img);
assert.deepStrictEqual(s.reference_image, [img]);
assert.deepStrictEqual(s.reference_video, ["/video_reference/1.mp4"]);
assert.strictEqual(s.prompt, "walk in");
assert.strictEqual(s.resolution, "720P");
assert.strictEqual(s.first_frame, undefined, "hidden fields are dropped");

// frame-to-video: the image becomes the first frame.
s = wfVideoForm(SERVICES.happywanprime, rec({mode: "frame-to-video"}), img);
assert.strictEqual(s.first_frame, img);
assert.strictEqual(s.reference_image, undefined);

// Kling image-to-video takes a single file, not a list.
s = wfVideoForm(SERVICES.k30, rec({mode: "image-to-video"}), img);
assert.strictEqual(s.first_frame, img);

// Image -> Image: step 1's image lands in step 2's image input (single file or files list).
s = wfStepForm(SERVICES.sd55pro, rec({size: "2K"}), img, "image");
assert.deepStrictEqual(s.image, [img]);
assert.strictEqual(s.prompt, "walk in");
s = wfStepForm(SERVICES.briaenhance, rec({}), img, "image");
assert.strictEqual(s.image, img);
s = wfStepForm(SERVICES.nbpro, rec({aspectRatio: "9:16"}), img, "image");
assert.strictEqual(s.image, img);
assert.strictEqual(s.aspectRatio, "9:16");

// Video -> Video: Kling Omni prefers base_video (keeping any saved feature_video),
// Wan reference-to-video places it in reference_video, and a model with no video input throws.
s = wfStepForm(SERVICES.k30omni,
  rec({resolution: "1080p"}, {name: "2.mp4", field: "feature_video", mode: {}}), vid, "video");
assert.strictEqual(s.base_video, vid);
assert.strictEqual(s.feature_video, "/video_reference/2.mp4");
s = wfStepForm(SERVICES.happywanprime, rec({mode: "reference-to-video"}), vid, "video");
assert.deepStrictEqual(s.reference_video, [vid]);
assert.throws(() => wfStepForm(SERVICES.k25t, rec({}), vid, "video"), /takes no video/);

// A saved choice the model no longer offers goes back to its default, as on the tab.
s = wfVideoForm(SERVICES.happywanprime, rec({mode: "frame-to-video", resolution: "retired-value"}), img);
assert.strictEqual(s.resolution, "1080P");

// A prompt saved in a mode with no image input cannot take the generated image.
assert.throws(() => wfVideoForm(SERVICES.happywanprime, rec({mode: "text-to-video"}), img), /takes no image/);

// Post-gen: the model's profile wins; without one the global picks; unknown keys dropped.
Object.assign(store, {
  postvidgen1: "POSTVIDGEN_2", postvidgen2: "POSTVIDGEN_9", postvidgenchain: "1",
  postimggen1: "POSTIMGGEN_2", postimggen2: "POSTIMGGEN_9", postimggenchain: "1",
});
assert.deepStrictEqual(wfVideoPg("k30"), {true: [["POSTVIDGEN_2"], true], false: [[], false]});
cfg().postgenProfiles.k30 = {scripts: ["POSTVIDGEN_1", "", "POSTVIDGEN_7"], chain: false};
assert.deepStrictEqual(wfVideoPg("k30"), {true: [["POSTVIDGEN_1"], false], false: [[], false]});
// Image step 2 post-gen profile / global fallback.
assert.deepStrictEqual(wfStepPg("sd55pro", false), {true: [[], false], false: [["POSTIMGGEN_2"], true]});
cfg().postgenProfiles.sd55pro = {scripts: ["POSTIMGGEN_1", "POSTIMGGEN_2"], chain: true};
assert.deepStrictEqual(wfStepPg("sd55pro", false), {true: [[], false], false: [["POSTIMGGEN_1", "POSTIMGGEN_2"], true]});

// Same-category workflows suppress post-gen on step 1; cross-category workflows keep step 1's picks.
const snap = {true: [["POSTVIDGEN_1"], true], false: [["POSTIMGGEN_1", "POSTIMGGEN_2"], true]};
const imgImg = {id: 1, name: "i2i", first: {kind: "image", svc: "nbpro"}, second: {kind: "image", svc: "sd55pro"}};
const vidVid = {id: 2, name: "v2v", first: {kind: "video", svc: "k30"}, second: {kind: "video", svc: "k30omni"}};
const imgVid = {id: 3, name: "i2v", first: {kind: "image", svc: "nbpro"}, second: {kind: "video", svc: "k30omni"}};
assert.strictEqual(wfSameCategory(imgImg), true);
assert.strictEqual(wfSameCategory(vidVid), true);
assert.strictEqual(wfSameCategory(imgVid), false);
assert.deepStrictEqual(wfFirstPg(imgImg, snap), {true: [[], false], false: [[], false]});
assert.deepStrictEqual(wfFirstPg(vidVid, snap), {true: [[], false], false: [[], false]});
assert.deepStrictEqual(wfFirstPg(imgVid, snap), snap);
assert.deepStrictEqual(wfFirstPg(null, snap), snap);

// queueRun honors pg[false] for compare_faces (not DOM postGen), so step 1 of image -> image
// never triggers compare_faces even when the tab has it selected, while step 2 uses its own profile.
(async () => {
  const seen = [];
  const queueSrc = html.slice(html.indexOf("async function queueRun("), html.indexOf("/* ---------- output naming"));
  const firstImgSrc = html.slice(html.indexOf("function firstImageInput("), html.indexOf("async function finishImageAttempt("));
  const { queueRun } = new Function("CFG", "location", "local", "postGen", "pgChain", "outDir",
    "pVideoFields", "pPrepareVideos", "jobStart", "outAbbr", "inputName", "callApi",
    "finishImageAttempt", "renderJobsUI", "pgImgEl",
    firstImgSrc + "\n" + queueSrc + "\nreturn { queueRun };")(
    global.CFG,
    { hostname: "127.0.0.1" },
    () => {},
    () => ["POSTIMGGEN_1", "POSTIMGGEN_2"], // DOM has compare_faces enabled
    () => true,
    () => "D:\\out",
    () => [],
    async () => {},
    (svc, st, pg) => ({ pg }),
    () => "sd55",
    () => "portrait",
    async () => ({ ok: true, json: { data: [{ url: "https://cdn.example/out.png" }] } }),
    async (urls, id, ctx) => { seen.push({ faceGate: ctx.run.faceGate, scripts: ctx.run.scripts, chain: ctx.run.chain, pg: ctx.job.pg }); },
    () => {},
    { querySelector: () => null, style: {} },   // the AI loop checkbox stays off in these tests
  );
  const svc = SERVICES.sd55pro;
  // Step 1 of image -> image: empty pg suppresses faceGate despite DOM selection.
  await queueRun(svc, { prompt: "p", image: [img], size: "2K", outlier_guard: false }, {
    send: {}, status: {}, out: {}, video: false, pg: wfFirstPg(imgImg, snap),
  });
  assert.strictEqual(seen[0].faceGate, undefined, "step 1 of image->image must skip compare_faces");
  assert.deepStrictEqual(seen[0].pg, { true: [[], false], false: [[], false] });

  // Step 2 of image -> image: runs step 2's own profile (including compare_faces).
  await queueRun(svc, { prompt: "p", image: [img], size: "2K", outlier_guard: false }, {
    send: {}, status: {}, out: {}, video: false, pg: wfStepPg("sd55pro", false),
  });
  assert.strictEqual(seen[1].faceGate, "POSTIMGGEN_1", "step 2 of image->image runs its own compare_faces");
  assert.deepStrictEqual(seen[1].scripts, ["POSTIMGGEN_1", "POSTIMGGEN_2"]);
  assert.strictEqual(seen[1].chain, true);

  console.log("ok - workflows: image->video, image->image, video->video forms, post-gen profiles and step-2-only post-gen");
})().catch(e => { console.error(e); process.exit(1); });
