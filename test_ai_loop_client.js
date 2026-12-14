// node test_ai_loop_client.js - the AI detector loop's client state machine, driven with a
// mocked /api transport: first-passer keeps, cumulative chaining, individual mode, and the
// five-failures-keep-the-best path (whose staging folder must survive every intermediate
// cleanup, or the exhausted loop hands loop-finish a deleted file).
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html", "utf8").replace(/\r\n/g, "\n");

const block = html.slice(html.indexOf("/* ---------- AI detector loop ---------- */"),
                         html.indexOf("/* ---------- Seedream 5.5 outlier guard ---------- */"));
assert(block.includes("async function finishLoopAttempt"), "slice lost finishLoopAttempt");

const CFG = { postgenImage: [
  { key: "K1", label: "s1" }, { key: "K2", label: "s2" }, { key: "K3", label: "s3" }] };

// One mocked server. Each test scripts check() results and pgStep() outputs; every call is
// recorded so ordering (who ran on what) is asserted, not just outcomes.
function makeServer(){
  const calls = { start: [], save: [], check: [], step: [], finish: [], show: [], line: [] };
  let n = 0;
  const state = { checks: [], steps: {}, pass: null };   // per-test scripting
  const server = {
    calls,
    state,
    async post(url, body){
      if (url === "/api/loop-start"){
        n += 1;
        calls.start.push(n);
        return { staging: `S${n}` };
      }
      if (url === "/api/save"){
        calls.save.push(body);
        return { path: `S${n}/gen_${n}.png`, pg: [] };
      }
      if (url === "/api/ai-check"){
        calls.check.push(body);
        return state.checks.shift() || { pass: false, ratio: 9 };
      }
      if (url === "/api/pg-step"){
        calls.step.push(body);
        const out = state.steps[body.key] && state.steps[body.key].shift();
        if (!out) return { error: `${body.key} failed` };
        return { output: out, script: `${body.key}.bat` };
      }
      if (url === "/api/loop-finish"){
        calls.finish.push(body);
        return { path: body.keep || null };
      }
      throw new Error("unexpected " + url);
    },
  };
  return server;
}

function makeCtx(server, run, urls){
  const status = { textContent: "", className: "note" };
  const ctx = { run, attempt: 1, status, out: {}, abbr: "t", input: "in", job: {},
                onAccept: () => {}, retry: () => { ctx.attempt += 1; return ctx.drive(); }, store: null };
  ctx.drive = () => ctx.exports.finishLoopAttempt(urls, "gen", {
    run: ctx.run, attempt: ctx.attempt, status, out: ctx.out, abbr: "t", input: "in",
    job: ctx.job, onAccept: ctx.onAccept, retry: ctx.retry, store: null });
  return ctx;
}

// Eval the sliced page code once per server with that server's post mock bound in.
function load(server){
  const shown = [];
  const fn = new Function("post", "loopLine", "showResult", "renderJobsUI", "FACE_TRIES",
                          "outDir", "CFG",
    block + "\nreturn { finishLoopAttempt };")(
    server.post,
    (kind, text) => server.calls.line.push(`${kind} ${text}`),
    (out, url, id, abbr, input, opts) => { shown.push({ url, opts }); },
    () => {}, 5, () => "D:\\out", CFG);
  return { finishLoopAttempt: fn.finishLoopAttempt, shown };
}

function baseRun(chain){
  return { loop: true, loopStep: 1, best: null, chain, dir: "D:\\out",
           aiCheck: { resemble: 0.5, hiveAi: 0.5, hiveDf: 0.5 },
           loopScripts: ["K1", "K2", "K3"], onSaved: null };
}

// (a) the generated image itself passes: one check, no scripts, keeper moved out.
function checkOutPasses(){
  const server = makeServer(), mod = load(server);
  server.state.checks = [{ pass: true, ratio: 0.4 }];
  const ctx = makeCtx(server, baseRun(true), ["u1"]);
  ctx.exports = mod;
  return ctx.drive().then(() => {
    assert.strictEqual(server.calls.check.length, 1, "one check only");
    assert.strictEqual(server.calls.step.length, 0, "no script ran");
    const kept = server.calls.finish.find(f => f.keep);
    assert(kept, "a keeper was moved out");
    assert.strictEqual(kept.keep, "S1/gen_1.png");
    assert(mod.shown.length === 1 && mod.shown[0].opts.savedPath === "S1/gen_1.png",
      "the kept image is shown as saved");
  });
}

// (b) chain mode is a true chain: script 2 runs on script 1's output even though script 1's
// output failed the detectors; the first passer cancels the scripts after it.
function checkCumulativeChain(){
  const server = makeServer(), mod = load(server);
  server.state.checks = [
    { pass: false, ratio: 2.0 },                       // the generated image
    { pass: false, ratio: 1.5 },                       // K1's output - fails, but feeds K2
    { pass: true,  ratio: 0.9 },                        // K2's output - passes
  ];
  server.state.steps = { K1: ["S1/gen_1_a.png"], K2: ["S1/gen_1_a_b.png"], K3: ["S1/gen_1_c.png"] };
  const ctx = makeCtx(server, baseRun(true), ["u1"]);
  ctx.exports = mod;
  return ctx.drive().then(() => {
    const inputs = server.calls.step.map(s => s.path);
    assert.deepStrictEqual(inputs, ["S1/gen_1.png", "S1/gen_1_a.png"],
      "K2 must run on K1's output, K3 must not run at all");
    const kept = server.calls.finish.find(f => f.keep);
    assert.strictEqual(kept.keep, "S1/gen_1_a_b.png");
    assert.strictEqual(kept.staging, "S1");
  });
}

// (b2) chain mode: a script that fails stops the chain, like postprocess() outside the loop.
function checkChainStopsOnScriptFailure(){
  const server = makeServer(), mod = load(server);
  server.state.checks = [{ pass: false, ratio: 2.0 }];
  server.state.steps = { K1: [] };                       // K1 errors; K2, K3 have outputs ready
  const ctx = makeCtx(server, baseRun(true), ["u1"]);
  ctx.exports = mod;
  let retries = 0;
  ctx.retry = () => { retries += 1; return Promise.resolve(); };
  return ctx.drive().then(() => {
    assert.deepStrictEqual(server.calls.step.map(s => s.key), ["K1"], "chain stops at the failed script");
    assert(retries === 1, "iteration failed, generation retried");
    assert(!server.calls.finish.some(f => f.keep), "nothing kept");
  });
}

// (c) individual mode: every script processes the generated image itself; of the passers,
// the one with the most margin (lowest ratio) is kept.
function checkIndividualMode(){
  const server = makeServer(), mod = load(server);
  server.state.checks = [
    { pass: false, ratio: 2.0 },                       // the generated image
    { pass: true,  ratio: 0.8 },                       // K1 passes
    { pass: true,  ratio: 0.6 },                       // K2 passes with more margin
    { pass: false, ratio: 1.2 },                        // K3 fails
  ];
  server.state.steps = { K1: ["S1/gen_1_a.png"], K2: ["S1/gen_1_b.png"], K3: ["S1/gen_1_c.png"] };
  const ctx = makeCtx(server, baseRun(false), ["u1"]);
  ctx.exports = mod;
  return ctx.drive().then(() => {
    const inputs = server.calls.step.map(s => s.path);
    assert.deepStrictEqual(inputs, ["S1/gen_1.png", "S1/gen_1.png", "S1/gen_1.png"],
      "every script runs on the generated image");
    const kept = server.calls.finish.find(f => f.keep);
    assert.strictEqual(kept.keep, "S1/gen_1_b.png", "the best passer is kept");
  });
}

// (d) five iterations, nothing passes: the closest candidate (iteration 3 here) is kept,
// and its staging folder survives every intermediate cleanup - the bug this pins.
function checkExhaustedKeepsBest(){
  const server = makeServer(), mod = load(server);
  // One check per iteration, no scripts: ratios make iteration 3 the closest.
  server.state.checks = [{ ratio: 2.0 }, { ratio: 1.9 }, { ratio: 1.3 }, { ratio: 1.8 }, { ratio: 2.1 }]
    .map(r => ({ pass: false, ...r }));
  const run = Object.assign(baseRun(true), { loopScripts: [] });
  const ctx = makeCtx(server, run, ["u1"]);
  ctx.exports = mod;
  // The default retry() re-enters finishLoopAttempt on the same run, so one drive() chains
  // all five iterations before resolving.
  return ctx.drive().then(() => {
    assert.strictEqual(run.loopStep, 5, "five generations were tried");
    assert.strictEqual(server.calls.start.length, 5, "one staging folder per iteration");
    const kept = server.calls.finish.find(f => f.keep);
    assert(kept, "the closest candidate was kept");
    assert.strictEqual(kept.keep, "S3/gen_3.png", "iteration 3 had the lowest ratio");
    assert.strictEqual(kept.staging, "S3", "the keeper's own folder is the one finished");
    // Every staging folder is finished exactly once, and S3 is only finished by the keep.
    const finished = server.calls.finish.map(f => f.staging).sort();
    assert.deepStrictEqual(finished, ["S1", "S2", "S3", "S4", "S5"], finished);
    const s3deletes = server.calls.finish.filter(f => f.staging === "S3" && !f.keep);
    assert.strictEqual(s3deletes.length, 0, "the best's folder was never deleted before the keep");
    assert(mod.shown.length === 1 && mod.shown[0].opts.savedPath === "S3/gen_3.png");
    assert(server.calls.line.some(l => l.includes("keeping the closest")), "exhaustion is warned");
  });
}

// (e) the face gate still saves into staging and its rejection retries without spending a
// loop iteration.
function checkFaceGateRejection(){
  const server = makeServer();
  const run = Object.assign(baseRun(false), { faceGate: "KF", scripts: ["KF"],
                                              sourceImage: "src.png", chain: false });
  let retries = 0;
  // First save is rejected, second passes and its image then passes the detectors. The
  // override has to wrap server.post before load() binds it into the sliced page code.
  const orig = server.post;
  let saveN = 0;
  server.post = async (url, body) => {
    if (url === "/api/save"){
      server.calls.save.push(body);
      saveN += 1;
      return saveN === 1 ? { rejected: true } : { paths: [`S2/gen_2.png`], pg: [] };
    }
    return orig(url, body);
  };
  const mod = load(server);
  const ctx = makeCtx(server, run, ["u1"]);
  ctx.exports = mod;
  ctx.retry = () => { retries += 1; ctx.attempt += 1; return ctx.drive(); };
  server.state.checks = [{ pass: true, ratio: 0.4 }];
  return ctx.drive().then(() => {
    assert(retries === 1, "a rejected face check retries the generation");
    assert.strictEqual(run.loopStep, 1, "the face retry did not consume a loop iteration");
    const saved = server.calls.save.map(s => s.faceGate);
    assert.deepStrictEqual(saved, ["KF", "KF"]);
    const kept = server.calls.finish.find(f => f.keep);
    assert.strictEqual(kept.keep, "S2/gen_2.png");
  });
}

(async () => {
  await checkOutPasses();
  await checkCumulativeChain();
  await checkChainStopsOnScriptFailure();
  await checkIndividualMode();
  await checkExhaustedKeepsBest();
  await checkFaceGateRejection();
  console.log("ok - AI loop client: first-passer keep, cumulative chain, individual mode, "
    + "script-failure stop, five-failure best-kept with surviving staging, face-gate retry");
})();
