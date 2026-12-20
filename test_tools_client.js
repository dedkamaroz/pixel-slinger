// node test_tools_client.js - condensed nav labels, TOOLS menu, session media flow tracking,
// manual script triggers (from any flow step), early SSE buffering, reconnect recovery,
// stale revision tracking (AI + face), in-place edits, and error handling.
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html", "utf8").replace(/\r\n/g, "\n");

// --- 1. Full script syntax check ----------------------------------------------
const scriptSrc = html.slice(html.indexOf("<script>") + 8, html.lastIndexOf("</script>"));
new Function(scriptSrc);

// --- 2. Condensed nav labels + TOOLS menu -------------------------------------
const navSrc = html.slice(html.indexOf("const GROUPS = ["), html.indexOf("const SWITCH"));
const { GROUPS } = eval(navSrc + "\n({ GROUPS })");
assert.deepStrictEqual(
  GROUPS.map(g => [g.label, g.code, g.page || null]),
  [
    ["IMAGE", "CH-01", null],
    ["VIDEO", "CH-02", null],
    ["GALLERY", "CH-03", "gallery"],
    ["TOOLS", "CH-04", "tools"],
    ["CONFIG", "CH-05", "config"],
  ],
  "nav must carry condensed titles IMAGE, VIDEO, GALLERY, TOOLS, CONFIG"
);

// --- 3. Tools state machine ---------------------------------------------------
const toolsSrc = html.slice(html.indexOf("/* TOOLSTEST-START"), html.indexOf("/* TOOLSTEST-END */"));
assert(toolsSrc.includes("function mediaRegister"), "slice lost mediaRegister");

function loadTools(postImpl, fetchImpl){
  const logs = [];
  let renders = 0;
  const CFG = {
    postgenImage: [
      { key: "POSTIMGGEN_1", label: "renoise" },
      { key: "POSTIMGGEN_2", label: "upscale" },
      { key: "POSTIMGGEN_3", label: "compare_faces" },
    ],
    postgenVideo: [
      { key: "POSTVIDGEN_1", label: "run_rppg" },
      { key: "POSTVIDGEN_2", label: "gpuvideo" },
    ],
    aiPath: "D:\\Tools\\ai-gen_detection",
    aiCheck: { resemble: 0.2, hiveAi: 0.5, hiveDf: 0.2 },
  };
  const PG_ENDED = new Set();
  const fn = new Function(
    "CFG", "LOCAL_TOKEN", "PG_ENDED", "TOOLS_OPEN", "fname", "post", "local", "renderTools", "fetch",
    toolsSrc + "\nreturn { MEDIA, TOOL_RUNS_UI, TOOL_RUN_BUF, PG_TO_MEDIA, mediaRegister, mediaApplyPgStep, " +
    "mediaApplyPgRemoved, mediaPgEnd, mediaPgReconcile, mediaHandleToolRun, runToolScript, runToolAiCheck, toolScriptsFor };"
  );
  const exports = fn(
    CFG, "tok", PG_ENDED, true,
    p => String(p).split(/[\\/]/).pop(),
    postImpl,
    (k, t) => logs.push(`${k}: ${t}`),
    () => { renders++; },
    fetchImpl || (async () => ({ ok: true, status: 200, json: async () => ({}) }))
  );
  return { ...exports, CFG, PG_ENDED, logs, getRenders: () => renders };
}

async function runAll(){
  // (a) Chained post-gen flow + early SSE step AND early pgEnd arriving BEFORE /api/save returns
  {
    const t = loadTools(async () => ({}));
    t.mediaApplyPgStep({
      pg: "pg1", step: 1, scriptKey: "POSTVIDGEN_1", label: "run_rppg",
      input: "D:\\out\\clip.mp4", output: "D:\\out\\clip_dm1.mp4", inPlace: false, chain: true,
    });
    // Simulate early pgEnd arriving before mediaRegister (even when pgTrack already consumed PG_ENDED)
    t.mediaPgEnd("pg1");
    const item = t.mediaRegister({
      job: { id: 1, model: "HappyWan-Prime" }, isVid: true,
      path: "D:\\out\\clip.mp4", previewUrl: "https://cdn/clip.mp4", pgIds: ["pg1"],
    });
    assert.strictEqual(item.files.length, 2, "buffered step 1 replayed on register");
    assert.strictEqual(item.pgIds.size, 0, "early pgEnd clears running state on register");
    assert.strictEqual(t.PG_TO_MEDIA.pg1, undefined, "PG_TO_MEDIA released after ended run");
    assert.strictEqual(item.files[0].stage, "Original");
    assert.strictEqual(item.files[1].stage, "Chain 1 · run_rppg");
    assert.strictEqual(item.files[1].parentName, "Original");

    // Active run receiving step 2 + chain cleanup
    const item2 = t.mediaRegister({
      job: { id: 11, model: "HappyWan-Prime" }, isVid: true,
      path: "D:\\out\\v2.mp4", previewUrl: "https://cdn/v2.mp4", pgIds: ["pg2"],
    });
    t.mediaApplyPgStep({
      pg: "pg2", step: 1, scriptKey: "POSTVIDGEN_1", label: "run_rppg",
      input: "D:\\out\\v2.mp4", output: "D:\\out\\v2_dm1.mp4", inPlace: false, chain: true,
    });
    t.mediaApplyPgStep({
      pg: "pg2", step: 2, scriptKey: "POSTVIDGEN_2", label: "gpuvideo",
      input: "D:\\out\\v2_dm1.mp4", output: "D:\\out\\v2_dm1_gpu.mp4", inPlace: false, chain: true,
    });
    assert.strictEqual(item2.files.length, 3);
    assert.strictEqual(item2.files[2].stage, "Chain 2 · gpuvideo");
    assert.strictEqual(item2.files[2].parentName, "v2_dm1.mp4");
    t.mediaApplyPgRemoved({ pg: "pg2", path: "D:\\out\\v2.mp4" });
    assert.strictEqual(item2.files[0].removed, true);
    assert.strictEqual(item2.files[2].removed, false);
    t.mediaPgEnd("pg2");
    assert.strictEqual(item2.pgIds.size, 0);

    // Media-type script filtering
    assert.deepStrictEqual(t.toolScriptsFor("video").map(s => s.key), ["POSTVIDGEN_1", "POSTVIDGEN_2"]);
    assert.deepStrictEqual(t.toolScriptsFor("image").map(s => s.key), ["POSTIMGGEN_1", "POSTIMGGEN_2", "POSTIMGGEN_3"]);
  }

  // (b) Trigger manual scripts on Original, intermediate, and final steps + early toolRun SSE
  //     + concurrent AI check stale detection + faceResult invalidation on in-place edit
  {
    const calls = [];
    let releaseAiCheck;
    const t = loadTools(async (url, body) => {
      calls.push({ url, body });
      if (url === "/api/tools/run-script"){
        const runId = "tr" + calls.length;
        if (body.key === "POSTIMGGEN_2"){
          t.mediaHandleToolRun({
            runId, status: "done", ok: true, input: body.path,
            output: body.path.replace(".png", "_up.png"), inPlace: false,
            scriptKey: body.key, label: "upscale",
          });
        }
        return { ok: true, runId, label: body.key === "POSTIMGGEN_1" ? "renoise" : body.key === "POSTIMGGEN_3" ? "compare_faces" : "upscale" };
      }
      if (url === "/api/tools/ai-check"){
        if (body.path.includes("slow")){
          await new Promise(r => { releaseAiCheck = r; });
        }
        return {
          scores: { resemble: 0.11, label: "AUTHENTIC", hiveAi: 0.05, hiveDf: 0.01 },
          pass: true, ratio: 0.55, thresholds: { resemble: 0.2, hiveAi: 0.5, hiveDf: 0.2 },
        };
      }
      throw new Error("unexpected " + url);
    });

    const item = t.mediaRegister({
      job: { id: 2, model: "Seedream 5.5 Pro", sourceImage: "http://127.0.0.1:8787/files/src.png" },
      isVid: false, path: "D:\\shots\\p.png", previewUrl: "https://cdn/p.png", pgIds: [],
    });

    // Run renoise on Original
    item.files[0].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(item, item.files[0]);
    t.mediaHandleToolRun({
      runId: "tr1", status: "done", ok: true, input: "D:\\shots\\p.png",
      output: "D:\\shots\\p_renoise.png", inPlace: false, scriptKey: "POSTIMGGEN_1", label: "renoise",
    });
    assert.strictEqual(item.files.length, 2);
    assert.strictEqual(item.files[1].name, "p_renoise.png");

    // Run upscale on p_renoise.png (early SSE arrival before HTTP returns)
    item.files[1].selectedScript = "POSTIMGGEN_2";
    await t.runToolScript(item, item.files[1]);
    assert.strictEqual(item.files.length, 3);
    assert.strictEqual(item.files[2].name, "p_renoise_up.png");

    // Manual compare_faces + manual AI check on p_renoise_up.png
    item.files[2].selectedScript = "POSTIMGGEN_3";
    await t.runToolScript(item, item.files[2]);
    t.mediaHandleToolRun({
      runId: "tr3", status: "done", ok: true, faceCheck: true, verdict: true,
      detail: "84.0/100 - likely same person", input: "D:\\shots\\p_renoise_up.png",
      output: null, inPlace: false, scriptKey: "POSTIMGGEN_3", label: "compare_faces",
    });
    assert.strictEqual(item.files[2].faceResult.verdict, true);
    assert.strictEqual(item.files[2].faceResult.stale, false);

    await t.runToolAiCheck(item, item.files[2]);
    assert.strictEqual(item.files[2].aiCheck.pass, true);
    assert.strictEqual(item.files[2].aiCheck.stale, false);

    // In-place edit marks BOTH aiCheck AND faceResult as stale and bumps rev
    const revBefore = item.files[2].rev;
    item.files[2].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(item, item.files[2]);
    t.mediaHandleToolRun({
      runId: "tr5", status: "done", ok: true, input: "D:\\shots\\p_renoise_up.png",
      output: "D:\\shots\\p_renoise_up.png", inPlace: true, scriptKey: "POSTIMGGEN_1", label: "renoise",
    });
    assert.strictEqual(item.files[2].rev, revBefore + 1);
    assert.strictEqual(item.files[2].aiCheck.stale, true);
    assert.strictEqual(item.files[2].faceResult.stale, true);

    // Concurrent AI check while in-place edit completes mid-flight -> returning check is marked stale!
    const slowItem = t.mediaRegister({
      job: { id: 9, model: "FLUX" }, isVid: false, path: "D:\\shots\\slow.png", pgIds: [],
    });
    const aiPromise = t.runToolAiCheck(slowItem, slowItem.files[0]);
    slowItem.files[0].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(slowItem, slowItem.files[0]);
    t.mediaHandleToolRun({
      runId: "tr" + calls.length, status: "done", ok: true, input: "D:\\shots\\slow.png",
      output: "D:\\shots\\slow.png", inPlace: true, scriptKey: "POSTIMGGEN_1", label: "renoise",
    });
    releaseAiCheck();
    await aiPromise;
    assert.strictEqual(slowItem.files[0].aiCheck.stale, true, "AI result across rev change must be marked stale");
  }

  // (c) Reconnect reconciliation: missed pgStep/pgRemoved recovery + 404 tool run cleanup + duplicate dedup
  {
    const t = loadTools(
      async () => ({ ok: true, runId: "tr-lost", label: "renoise" }),
      async url => {
        if (url.includes("/api/tools/pg-status?id=pg-drop")){
          return {
            ok: true, status: 200,
            json: async () => ({
              pg: "pg-drop", status: "done",
              steps: [
                { pg: "pg-drop", step: 1, scriptKey: "POSTVIDGEN_1", label: "run_rppg",
                  input: "D:\\out\\a.mp4", output: "D:\\out\\a_dm1.mp4", inPlace: false, chain: true },
              ],
              removed: [{ pg: "pg-drop", path: "D:\\out\\a.mp4" }],
            }),
          };
        }
        if (url.includes("/api/tools/run-status?id=tr-lost")){
          return { ok: false, status: 404, json: async () => ({ error: "unknown tool run id" }) };
        }
        return { ok: false, status: 404, json: async () => ({ error: "not found" }) };
      }
    );

    const item = t.mediaRegister({
      job: { id: 20, model: "Seedance" }, isVid: true, path: "D:\\out\\a.mp4", pgIds: ["pg-drop"],
    });
    // Start a manual tool run on an image whose status will 404 (server restart)
    const imgItem = t.mediaRegister({
      job: { id: 21, model: "FLUX" }, isVid: false, path: "D:\\out\\b.png", pgIds: [],
    });
    imgItem.files[0].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(imgItem, imgItem.files[0]);
    assert.strictEqual(imgItem.files[0].runningScripts.length, 1);

    // Poll says neither pg-drop nor tr-lost is live anymore
    t.mediaPgReconcile(new Set());
    await new Promise(r => setTimeout(r, 20));

    assert.strictEqual(item.pgIds.size, 0, "pg-drop reconciled");
    assert.strictEqual(item.files.length, 2, "missed pgStep recovered via /api/tools/pg-status");
    assert.strictEqual(item.files[0].removed, true, "missed pgRemoved recovered");
    assert.strictEqual(imgItem.files[0].runningScripts.length, 0, "404 run-status clears Running state");
    assert.match(imgItem.files[0].lastError, /unknown tool run id/i);
    assert.strictEqual(t.TOOL_RUNS_UI["tr-lost"], undefined);

    // Late duplicate SSE after terminal reconciliation is ignored, not buffered as an orphan
    t.mediaHandleToolRun({ runId: "tr-lost", status: "done", ok: true, output: "D:\\out\\b_x.png" });
    assert.strictEqual(t.TOOL_RUN_BUF["tr-lost"], undefined, "duplicate completion must not pollute buffer");
  }

  // (d) Missing file, removed file, and browser-only Source folder produce obvious errors
  {
    const t = loadTools(async (url, body) => ({ error: "File not found: " + body.path }));
    const item = t.mediaRegister({
      job: { id: 3, model: "FLUX" }, isVid: false, path: "D:\\shots\\gone.png", pgIds: [],
    });
    item.files[0].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(item, item.files[0]);
    assert.match(item.files[0].lastError, /File not found/);
    assert.strictEqual(item.files[0].missing, true);

    item.files[0].removed = true;
    item.files[0].removedReason = "removed by chain cleanup";
    await t.runToolAiCheck(item, item.files[0]);
    assert.match(item.files[0].lastError, /removed by chain cleanup/);

    const browserItem = t.mediaRegister({
      job: { id: 4, model: "FLUX" }, isVid: false, path: null, displayPath: "folder/pic.png",
      browserOnly: true, pgIds: [],
    });
    browserItem.files[0].selectedScript = "POSTIMGGEN_1";
    await t.runToolScript(browserItem, browserItem.files[0]);
    assert.match(browserItem.files[0].lastError, /Source folder/i);
    await t.runToolAiCheck(browserItem, browserItem.files[0]);
    assert.match(browserItem.files[0].lastError, /Source folder/i);
  }

  console.log("ok - Tools client: nav rename, flow tracking, reconnect recovery, stale checks, errors");
}

runAll().catch(e => { console.error(e); process.exit(1); });
