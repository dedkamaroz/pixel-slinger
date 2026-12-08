// node test_workflows.js - offline check of a workflow's video step: the form it builds from a
// saved prompt record plus the generated image, and the post-gen picks it runs with.
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html", "utf8");

const ARK = "https://ark.example", API = "";
const SERVICES = eval(html.slice(html.indexOf("/* ---------- field spec"), html.indexOf("const GROUPS")) + "\nSERVICES");
const store = {};
global.localStorage = { getItem: k => (k in store ? store[k] : null) };
global.CFG = { postgenVideo: [{key: "POSTVIDGEN_1"}, {key: "POSTVIDGEN_2"}] };
const { wfVideoForm, wfVideoPg, cfg } = eval("(function(){" +
  html.slice(html.indexOf("let USERCFG"), html.indexOf("function renderService(")) +
  "\nreturn { wfVideoForm, wfVideoPg, cfg: ()=> USERCFG };})")();

const img = "https://tunnel.example/files/ab12cd34_face_sd55.png";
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

// A saved choice the model no longer offers goes back to its default, as on the tab.
s = wfVideoForm(SERVICES.happywanprime, rec({mode: "frame-to-video", resolution: "retired-value"}), img);
assert.strictEqual(s.resolution, "1080P");

// A prompt saved in a mode with no image input cannot take the generated image.
assert.throws(() => wfVideoForm(SERVICES.happywanprime, rec({mode: "text-to-video"}), img), /takes no image/);

// Post-gen: the model's profile wins; without one the global picks; unknown keys dropped.
Object.assign(store, {postvidgen1: "POSTVIDGEN_2", postvidgen2: "POSTVIDGEN_9", postvidgenchain: "1"});
assert.deepStrictEqual(wfVideoPg("k30"), {true: [["POSTVIDGEN_2"], true], false: [[], false]});
cfg().postgenProfiles.k30 = {scripts: ["POSTVIDGEN_1", "", "POSTVIDGEN_7"], chain: false};
assert.deepStrictEqual(wfVideoPg("k30"), {true: [["POSTVIDGEN_1"], false], false: [[], false]});

console.log("ok - workflow video step: image placement per mode, saved settings and video, post-gen picks");
