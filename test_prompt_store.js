// node test_prompt_store.js - offline check of the per-model prompt library.
// The store is the only thing in the page that persists user data, so a wrong id match in
// edit/delete silently overwrites or removes the wrong prompt. Ordering matters too: the
// picker's top entry is what a tab loads on open.
const fs = require("fs"), assert = require("assert");

const html = fs.readFileSync(__dirname + "/index.html", "utf8");
// The dispatch handler now registers each job for the badges/gallery; stub those globals so
// the sliced handler can run outside the page.
Object.assign(globalThis,{jobStart:()=>({}),jobThumb:()=>{},renderJobsUI:()=>{},svcProvider:()=>null,JOBS:[]});

// The store lives in USERCFG (user_config.json on the server). Every write is sent as one
// keyed op through post(); record them, so the ops the server receives are checked too.
const ops = [];
global.post = async (path, data) => { ops.push([path, data]); return {ok:true}; };
global.alert = m => { throw new Error("unexpected alert: " + m); };
// localStorage only matters now as the source of the one-off migration.
const store = {};
global.localStorage = {
  getItem: k => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  key: i => Object.keys(store)[i],
  get length(){ return Object.keys(store).length; },
};

// wrapped in a function, or eval's declarations land in this scope and collide
const { pList, pAdd, pSet, pDel, pDefault, pFirst, cfgState, migrateBrowserPrompts, pVideo, pLoadVideo, pVideoFields, pPrepareVideos, promptBar, pParams, pLoadParams } =
  eval("(function(){" + html.slice(html.indexOf("let USERCFG"), html.indexOf("/* ---------- service form")) +
    "\nreturn { pList, pAdd, pSet, pDel, pDefault, pFirst, cfgState: ()=> USERCFG, migrateBrowserPrompts, pVideo, pLoadVideo, pVideoFields, pPrepareVideos, promptBar, pParams, pLoadParams };})")();

// --- ordering ----------------------------------------------------------------
assert.deepStrictEqual(pList("skin"), [], "an untouched model has no prompts");

const a = pAdd("kora", "First", "body one");
const b = pAdd("kora", "Second", "body two");
assert.notStrictEqual(a, b, "two prompts saved in the same millisecond must not share an id");
assert.deepStrictEqual(pList("kora").map(p => p.title), ["Second", "First"],
  "newest first - the top entry is what the tab loads on open");

// --- isolation between models ------------------------------------------------
pAdd("seedance", "Video prompt", "v");
assert.deepStrictEqual(pList("seedance").map(p => p.title), ["Video prompt"]);
assert.strictEqual(pList("kora").length, 2, "one model's prompts must not leak into another");

// --- edit --------------------------------------------------------------------
pSet("kora", a, "First renamed", "body one edited");
const edited = pList("kora").find(p => p.id === a);
assert.strictEqual(edited.title, "First renamed");
assert.strictEqual(edited.body, "body one edited");
assert.strictEqual(pList("kora").find(p => p.id === b).body, "body two",
  "editing one prompt must leave its siblings alone");

// --- delete ------------------------------------------------------------------
pDel("kora", a);
assert.deepStrictEqual(pList("kora").map(p => p.id), [b], "only the named prompt is removed");
pDel("kora", b);
assert.deepStrictEqual(pList("kora"), []);

// --- default prompt: what a fresh tab opens on --------------------------------
const d1 = pAdd("def", "Older", "o"), d2 = pAdd("def", "Newer", "n");
assert.strictEqual(pFirst("def").id, d2, "no default: newest first, as before");
pDefault("def", d1);
assert.strictEqual(pFirst("def").id, d1, "a default wins over the newest");
pDel("def", d1);
assert.strictEqual(pFirst("def").id, d2, "deleting the default falls back to the newest");
assert(!("def" in cfgState().defaultPrompts), "a deleted default is not left dangling");
pDefault("def", d2); pDefault("def", null);

// --- coverage: the library is keyed on the field, not on a list of models -----
// renderService attaches the picker and the counter to any field literally named `prompt`,
// so a model added later inherits both. Guard that hook and the field name together.
assert(/if \(name === "prompt"\)\{/.test(html),
  "the prompt library must stay hooked on the field name, or new models miss out");

const ARK = "https://ark.ap-southeast.bytepluses.com/api/v3";
const SERVICES = eval(html.slice(html.indexOf("/* ---------- field spec"), html.indexOf("const GROUPS")) + "\nSERVICES");
const withPrompt = Object.entries(SERVICES)
  .filter(([, s]) => s.fields.some(([n, t]) => n === "prompt" && t === "textarea"))
  .map(([id]) => id);
["seedream5edit", "flux3edit", "fiboexpand", "seedance15fal", "kling26fal", "kling25tfal",
 "k30", "k30omni", "ko1", "k26", "k25t"]
  .forEach(id => assert(withPrompt.includes(id), `${id} should get the prompt library`));
// A prompt field typed as anything but textarea would render without the bar.
Object.entries(SERVICES).forEach(([id, s]) => s.fields.forEach(([n, t]) => {
  if (n === "prompt") assert.strictEqual(t, "textarea", `${id}: prompt must be a textarea`);
}));

console.log(`ok - prompt store (${withPrompt.length} models carry a prompt library)`);

const svc = SERVICES.k30;
const state = {mode:"motion-control", video:"/video_reference/1.mp4"};
const video = pVideo(svc, state);
assert.deepStrictEqual(video, {name:"1.mp4", field:"video", mode:{mode:"motion-control"}});
const pid = pAdd("k30", "Motion", "move", "negative", video);
assert.deepStrictEqual(pList("k30")[0].video, video);
const loaded = {mode:"image-to-video"};
pLoadVideo(svc, loaded, pList("k30")[0]);
assert.strictEqual(loaded.mode, "motion-control");
assert.strictEqual(loaded.video, "/video_reference/1.mp4");
assert.strictEqual(pVideoFields(svc, loaded).length, 1);
assert.strictEqual(pVideoFields(svc, {mode:"image-to-video"}).length, 0);
pSet("k30", pid, "No video", "text", "negative");
assert(!("video" in pList("k30")[0]), "Edit can remove the optional video");
pLoadVideo(svc, loaded, pList("k30")[0]);
assert(!loaded.video, "loading a text-only preset clears a previous library video");
assert.strictEqual(pVideo(svc, {mode:"motion-control", video:"https://example.com/1.mp4"}), undefined);
const plural = {videos:["/video_reference/2.mov"]};
const pluralVideo = pVideo(SERVICES.bpsd20, plural);
assert(pluralVideo, "multi-video inputs support a saved file");
assert.strictEqual(pVideo(SERVICES.bpsd20, {videos:["https://cdn.example/manual.mp4", ...plural.videos]}).name,
  "2.mov", "manual URL ordering must not lose the saved-video association");
const restored = {};
pLoadVideo(SERVICES.bpsd20, restored, {video:pluralVideo});
assert.deepStrictEqual(restored.videos, plural.videos);
assert(!pVideoFields(SERVICES.flux3edit, {}).length, "image editors have no saved-video picker");
pLoadVideo(svc, loaded, {video:{name:"../secret",field:"video",mode:{mode:"motion-control"}}});
assert(!loaded.video, "invalid filenames are ignored");
let videoModes=0;
for (const model of Object.values(SERVICES)){
  let variants=[Object.fromEntries(model.fields.filter(f=>f[3].def!==undefined).map(f=>[f[0],f[3].def]))];
  for (const [key,type,,o] of model.fields){
    if (type==="select" && ["type","mode","task"].includes(key) && o.opts)
      variants=variants.flatMap(s=>o.opts.map(value=>({...s,[key]:value})));
  }
  for (const variant of variants) for (const [field,type] of pVideoFields(model,variant)){
    const selected={...variant,[field]:type==="files"?["/video_reference/1.mp4"]:"/video_reference/1.mp4"};
    const record=pVideo(model,selected), target={};
    assert(record, `${model.title}: video profile should be detectable`);
    pLoadVideo(model,target,{video:record});
    assert.deepStrictEqual(target[field],selected[field],`${model.title}: mode and video round trip`);
    videoModes++;
  }
}
console.log(`ok - video field/mode round trips (${videoModes} combinations across all services)`);
console.log("ok - optional video presets, modes, plural fields and legacy prompts");

(async () => {
  // --- server ops: one keyed op per change, sent in the order made (the write queue drains
  // asynchronously, so check once it has) -----------------------------------------------
  await new Promise(r => setImmediate(r));
  const opsFor = svc => ops.filter(([, d]) => d.svc === svc).map(([path, d]) =>
    [path, d.op, d.prompt ? d.prompt.id : d.id]);
  assert.deepStrictEqual(opsFor("kora"), [
    ["/api/user-config", "prompt-add", a], ["/api/user-config", "prompt-add", b],
    ["/api/user-config", "prompt-put", a], ["/api/user-config", "prompt-del", a],
    ["/api/user-config", "prompt-del", b]], "create, replace and delete, in click order");
  assert.deepStrictEqual(opsFor("def").map(x => x[1]),
    ["prompt-add", "prompt-add", "default", "prompt-del", "default", "default"]);
  assert.strictEqual(opsFor("def").at(-1)[2], null, "clearing a default sends null");
  console.log("ok - config ops: create/replace/delete/default sent in order");

  const calls = [];
  global.post = async (path, data) => {
    calls.push([path,data]);
    return {url:"https://tunnel.example/files/staged_" + data.name, reachable:true};
  };
  const form = {videos:["/video_reference/2.mov", "https://cdn.example/other.mp4"]};
  const body = {...form};
  await pPrepareVideos(SERVICES.bpsd20, body);
  assert.deepStrictEqual(calls, [["/api/video-reference", {name:"2.mov"}]]);
  assert.deepStrictEqual(body.videos, ["https://tunnel.example/files/staged_2.mov", "https://cdn.example/other.mp4"]);
  assert.strictEqual(form.videos[0], "/video_reference/2.mov", "queuing must retain the form's saved-file association");
  const motion = {mode:"motion-control", video:"/video_reference/1.mp4"};
  await pPrepareVideos(svc, motion);
  assert.strictEqual(motion.video, "https://tunnel.example/files/staged_1.mp4");
  global.post = async () => ({error:"reference video not found"});
  await assert.rejects(pPrepareVideos(svc, {mode:"motion-control", video:"/video_reference/9.mp4"}), /not found/);
  console.log("ok - saved video staging, manual URLs preserved, missing file blocks generation");

  // Minimal DOM exercises the real prompt-bar handlers without a browser dependency.
  class Element {
    constructor(tag){ this.tagName=tag; this.children=[]; this.value=""; }
    appendChild(el){ this.children.push(el); return el; }
    setAttribute(name,value){ this[name]=value; }
    set innerHTML(value){
      this.children=[];
      for (const m of value.matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)){
        const opt=new Element("option"); opt.value=m[1]; opt.textContent=m[2]; this.appendChild(opt);
      }
      this.value=this.children[0]?.value || "";
    }
  }
  global.document={createElement:tag=>new Element(tag)};
  global.esc=s=>s;
  global.local=()=>{};
  global.LOCAL_TOKEN="test";
  global.post=async()=>({ok:true});   // prompt-bar writes go to the config store
  global.fetch=async()=>({ok:true,json:async()=>["1.mp4","2.mov"]});
  const titles=["UI motion","UI no video"];
  global.window={prompt:()=>titles.shift()};
  const uiState={mode:"motion-control"}, ta={value:"UI body"};
  const ctx={svc,state:uiState,redraw:()=>{}};
  const bar=promptBar("ui",ta,()=>{},false,ctx);
  await new Promise(resolve=>setImmediate(resolve));
  const videoSel=bar.children.find(el=>el["aria-label"]==="Saved reference video (optional)");
  assert(videoSel && !videoSel.disabled);
  assert.deepStrictEqual(videoSel.children.map(el=>el.textContent), ["No saved reference video","1.mp4","2.mov"]);
  videoSel.value="video:1.mp4"; videoSel.onchange();
  assert.strictEqual(uiState.video,"/video_reference/1.mp4");
  bar.children.find(el=>el.className==="p-new").onclick();
  assert.strictEqual(pList("ui")[0].video.name,"1.mp4");
  uiState.mode="image-to-video"; delete uiState.video;
  bar.children.find(el=>el.className==="p-load").onclick();
  assert.strictEqual(uiState.mode,"motion-control");
  assert.strictEqual(uiState.video,"/video_reference/1.mp4");
  videoSel.value=""; videoSel.onchange();
  bar.children.find(el=>el.className==="p-edit").onclick();
  assert(!pList("ui")[0].video);
  console.log("ok - prompt dropdown selection, New, Load with mode restore, None and Edit handlers");

  const page=html.replace(/\r\n/g,"\n");
  new Function(page.match(/<script>([\s\S]*?)<\/script>/)[1]);
  const handler=page.slice(page.indexOf("async function queueRun("),page.indexOf("/* ---------- output naming"));
  const AsyncFunction=Object.getPrototypeOf(async function(){}).constructor;
  const run=new AsyncFunction("svc","state","send","status","out","local","callApi","KLING",
    "pVideoFields","pPrepareVideos",`const CUR_KIND = "video";
    const jobStart = ()=> ({}), outAbbr = ()=> "", inputName = ()=> "", renderJobsUI = ()=> {}, pgSnap = ()=> ({});
    ${handler}
    await queueRun(svc, state, {send, status, out, video: CUR_KIND === "video", pg: pgSnap()});`);
  const queued=[];
  const api=async(url,body)=>{queued.push({url,body});return {ok:false,status:400};};
  await new Promise(r => setImmediate(r));   // let the prompt-bar writes drain first
  global.post=async()=>({url:"https://tunnel.example/files/clip.mp4",reachable:true});
  const motionForm={mode:"motion-control",prompt:"move",video:"/video_reference/1.mp4"};
  await run(svc,motionForm,{}, {},{},()=>{},api,"https://api.example",pVideoFields,pPrepareVideos);
  assert.match(queued[0].url,/motion-control/);
  assert(queued[0].body.contents.some(part=>part.type==="video" && part.url==="https://tunnel.example/files/clip.mp4"));
  assert.strictEqual(motionForm.video,"/video_reference/1.mp4");
  global.post=async()=>({error:"missing video"});
  const status={}, send={};
  await run(svc,motionForm,send,status,{},()=>{},api,"https://api.example",pVideoFields,pPrepareVideos);
  assert.strictEqual(queued.length,1,"missing video must stop before a provider call");
  assert.strictEqual(status.textContent,"input prep failed");
  assert.strictEqual(send.disabled,false);
  console.log("ok - real queue handler stages before shaping; missing files stop dispatch; page syntax valid");

  await new Promise(r => setImmediate(r));   // let the prompt-bar writes drain first
  // --- one-off migration of browser prompts (client half) -------------------------
  // The flag is only set after the server confirms; a failure leaves it unset (so the next
  // load retries) and never touches the browser's own copy.
  for (const k of Object.keys(store)) delete store[k];
  store["prompts:kora"] = JSON.stringify([{id:1,title:"Old",body:"b"}]);
  store["outDir"] = "D:/x";
  global.location = {origin:"http://127.0.0.1:8787"};
  global.post = async () => ({error:"disk full"});
  await assert.rejects(migrateBrowserPrompts(), /disk full/);
  assert.strictEqual(store.promptsMigratedToConfig, undefined, "failed move must retry next load");
  assert(store["prompts:kora"], "browser copy kept after a failure");
  let sent;
  global.post = async (path, data) => { sent = [path, data]; return {ok:true, prompts:1, unparsed:[], backup:"b.json"}; };
  await migrateBrowserPrompts();
  assert.strictEqual(sent[0], "/api/migrate-prompts");
  assert.deepStrictEqual(sent[1].items, {kora: store["prompts:kora"]}, "raw strings for prompts:* keys only");
  assert(store.promptsMigratedToConfig, "flag set once the server confirms");
  assert(store["prompts:kora"], "browser copy kept after success too");
  sent = null; await migrateBrowserPrompts();
  assert.strictEqual(sent, null, "runs once per browser origin");
  console.log("ok - browser prompt migration: retries on failure, raw data sent, never deletes the browser copy");

  // --- writes go out one at a time, in click order -------------------------------
  const order = [];
  let release;
  global.post = async (path, data) => {
    order.push("start " + data.op);
    if (data.op === "prompt-add") await new Promise(r => release = r);
    order.push("end " + data.op);
    return {ok:true};
  };
  const q = pAdd("queue", "Q", "q");
  pDel("queue", q);
  await new Promise(r => setImmediate(r));
  assert.deepStrictEqual(order, ["start prompt-add"], "the delete waits for the add to finish");
  release(); await new Promise(r => setImmediate(r));
  assert.deepStrictEqual(order, ["start prompt-add", "end prompt-add", "start prompt-del", "end prompt-del"]);
  console.log("ok - config writes are serialised in the order they were made");
})().catch(e => { console.error(e); process.exitCode = 1; });

// --- saved settings ------------------------------------------------------------
{
  const svc = {fields:[["prompt","textarea","Prompt",{}],["negative_prompt","textarea","Neg",{}],
    ["image","file","Image",{}],["images","files","Refs",{}],["mode","select","Mode",{opts:["a","b"]}],
    ["seed","number","Seed",{}],["hd","bool","HD",{}],["time_of_day","select","Time",{opts:["","Random","night"]}]]};
  const state = {prompt:"p", negative_prompt:"n", image:"u", images:["u"], mode:"b", seed:7, hd:true, time_of_day:"night"};
  assert.deepStrictEqual(pParams(svc, state), {mode:"b", seed:7, hd:true, time_of_day:"night"},
    "settings exclude the prompt, the negative prompt and the media inputs");
  // A record from before settings were saved leaves the form alone.
  const s1 = {...state, mode:"a"}; pLoadParams(svc, s1, {id:1, body:"x"});
  assert.strictEqual(s1.mode, "a");
  // A record with settings replaces them all: missing ones go back to default (deleted, the
  // render reseeds), keys that are not settings and non-plain values are ignored.
  const s2 = {...state};
  pLoadParams(svc, s2, {params:{mode:"a", hd:{x:1}, image:"evil", prompt:"evil", bogus:1}});
  assert.deepStrictEqual(s2, {prompt:"p", negative_prompt:"n", image:"u", images:["u"], mode:"a"});
  console.log("ok - saved settings: what is stored, legacy records, replace-not-merge, key filter");
}

