// node test_prompt_variables.js - Pro-only templates, controls, label help, library and dispatch.
const fs = require("fs"), assert = require("assert");
const html = fs.readFileSync(__dirname + "/index.html","utf8").replace(/\r\n/g,"\n");
// renderService now registers each job for the badges/gallery; stub those globals so the
// sliced renderService can run outside the page.
Object.assign(globalThis,{jobStart:()=>({}),jobThumb:()=>{},renderJobsUI:()=>{},svcProvider:()=>null,JOBS:[]});
const API="https://api.example", ARK="https://ark.example";
const SERVICES=eval(html.slice(html.indexOf("/* ---------- field spec"),html.indexOf("const GROUPS"))+"\nsetPromptVars({time_of_day:['morning','day','evening','night'],"
  + "location:['living room','bedroom','kitchen','bathroom','dining room','hallway','backyard','office'],"
  + "expression:['bored','annoyed','impatient','happy','distracted'],wardrobe:['suit','hoodie']});SERVICES");
const pro=SERVICES.nbpro;
assert.strictEqual(typeof pro.promptText,"function","Pro needs template substitution");
const template="At {{time_of_day}}, in the {{location}}, with a subtle {{expression}} expression. Again: {{ time_of_day }}.";
const state={prompt:template,time_of_day:"morning",location:"living room",expression:"happy"};
const expected="At morning, in the living room, with a subtle happy expression. Again: morning.";
assert.strictEqual(pro.promptText(state),expected);
assert.strictEqual(state.prompt,template,"resolving must preserve reusable template");
for (const [key,values] of Object.entries({time_of_day:["morning","day","evening","night"],
  location:["living room","bedroom","kitchen","bathroom","dining room","hallway","backyard","office"],
  expression:["bored","annoyed","impatient","happy","distracted"],wardrobe:["suit","hoodie"]})) {
  const field=pro.fields.find(f=>f[0]===key);
  assert(field && field[1]==="select" && field[3].rerender);
  assert.strictEqual(field[3].def,"Random","no default prompt -> every variable starts on Random");
  for (const value of values) {
    assert(field[3].opts.includes(value));
    assert.strictEqual(pro.promptText({prompt:`{{${key}}}`,[key]:value}),value);
  }
  for (const value of [undefined,"","Random","bogus","<script>"]) {
    assert.throws(()=>pro.promptText({prompt:`{{${key}}}`,[key]:value}), /Choose/);
    assert.strictEqual(pro.promptText({prompt:`{{${key}}}`,[key]:value},false),`{{${key}}}`);
  }
}
assert.strictEqual(pro.promptText({prompt:"A happy morning in an office"}),"A happy morning in an office");
assert.strictEqual(pro.promptText({prompt:""}),"");
const wire={...state}; pro.shape(wire);
assert.strictEqual(wire.contents[0].parts[0].text,expected);
for (const key of ["time_of_day","location","expression","wardrobe"]) assert(!(key in wire));
assert.strictEqual(wire.generationConfig.candidateCount,1);
// Every non-expand image model with a prompt carries the variables; image expand/outpaint
// models and video models must stay free of them.
const VAR_MODELS=["nb21","nb2lite","nbpro","nb","sd55pro","sd5pro","seedream5edit","flux3edit","bflkontext","qwenimg30pro","qwenimg21pro","qwenimg21turbo"];
for (const id of ["fiboexpand","fluxoutpaint","bflexpand"]) {
  assert(!VAR_MODELS.includes(id),`${id} is an expand/outpaint model and must not carry prompt variables`);
}
for (const id of VAR_MODELS) {
  const svc=SERVICES[id];
  assert(svc,`${id} missing`);
  assert.strictEqual(typeof svc.promptText,"function",`${id} must expand templates`);
  for (const key of ["time_of_day","location","expression","wardrobe"]) {
    const field=svc.fields.find(f=>f[0]===key);
    assert(field && field[1]==="select" && field[3].rerender,`${id} must gain a ${key} selector`);
  }
  assert.strictEqual(svc.promptText({prompt:"{{time_of_day}}",time_of_day:"night"}),"night");
  assert.throws(()=>svc.promptText({prompt:"{{location}}"}), /Choose/);
}
for (const [id,svc] of Object.entries(SERVICES)) if (!VAR_MODELS.includes(id)) {
  assert(!svc.promptText,`${id} must not expand templates`);
  assert(!svc.fields.some(f=>["time_of_day","location","expression","wardrobe"].includes(f[0])),`${id} must not gain selectors`);
}
// Each transport resolves the template into the prompt it actually sends and drops the
// selector keys so they do not ride into the request body.
const sdWire={...state,watermark:true}; SERVICES.sd55pro.shape(sdWire);
assert.strictEqual(sdWire.prompt,expected); assert.strictEqual(sdWire.watermark,false);
const bflWire={...state}; SERVICES.bflkontext.shape(bflWire);
assert.strictEqual(bflWire.prompt,expected);
const qwWire={...state,size:"1152x2048"}; SERVICES.qwenimg30pro.shape(qwWire);
assert.strictEqual(qwWire.input.messages[0].content[0].text,expected);
for (const wire of [sdWire,bflWire,qwWire])
  for (const key of ["time_of_day","location","expression","wardrobe"]) assert(!(key in wire));
console.log("ok - variable options, replacement, validation, template preservation, per-transport wire shape and model isolation");

// Minimal DOM runs the actual form renderer and saved-prompt handlers.
class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.value="";this.style={};this.attrs={};}
  appendChild(el){this.children.push(el);return el;}
  append(...els){els.forEach(el=>this.appendChild(el));}
  setAttribute(k,v){this.attrs[k]=v;}
  getAttribute(k){return this.attrs[k];}
  set innerHTML(text){
    this.children=[];
    if(text.includes('class="lbl"')) {const label=new Element("div");label.className="lbl";this.appendChild(label);}
    for(const m of text.matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)) {
      const opt=new Element("option");opt.value=m[1];opt.textContent=m[2];this.appendChild(opt);
    }
  }
  querySelectorAll(selector){
    const matches=el=>selector.startsWith(".") ? el.className===selector.slice(1) : selector.split(",").includes(el.tagName);
    return this.children.flatMap(el=>[...(matches(el)?[el]:[]),...el.querySelectorAll(selector)]);
  }
  querySelector(selector){return this.querySelectorAll(selector)[0];}
}
(async()=>{
  const store={};const localStorage={getItem:k=>store[k]||null,setItem:(k,v)=>store[k]=v};
  const document={createElement:tag=>new Element(tag)}, host=new Element("div");
  let title="Template";const window={prompt:()=>title};const calls=[],errors=[];
  const block=html.slice(html.indexOf("let USERCFG"),html.indexOf("/* ---------- output naming"));
  const ui=new Function("SERVICES","AREAS","document","FORM_HOST","localStorage","window","esc","local",
    "dropZone","callApi","GEMINI","outAbbr","inputName","confirm",
    'const CUR_KIND = "image", postGen = ()=>[], jobStart = ()=>({}), renderJobsUI = ()=>{}, pgApply = ()=>{}, pgSnap = ()=>({}), post = async()=>({ok:true}), pgImgEl = {querySelector:()=>null};\nlet CUR_SVC = null;\n' + block +
    "\nreturn {renderService,FORMS,pList};")(
    SERVICES,{},document,host,localStorage,window,s=>s,(...x)=>errors.push(x),()=>new Element("div"),
    async(url,body)=>{calls.push({url,body});return {ok:false,status:400,json:{error:"test response"}};},
    "https://generativelanguage.googleapis.com/v1beta",()=>"nbpro",()=>"",()=>true);
  const find=label=>host.querySelectorAll("input,select,textarea,div").find(el=>el.getAttribute("aria-label")===label);
  const button=label=>host.querySelectorAll("button").find(el=>el.textContent===label);
  const change=(label,value)=>{const el=find(label);assert(el,`missing ${label}`);el.value=value;el.onchange();};
  ui.renderService("nbpro");
  const help="Use {{time_of_day}}, {{location}}, {{expression}}, {{wardrobe}}. Use the selectors below to choose their values.";
  const hasLabelHelp=()=>host.querySelectorAll(".lbl").some(label=>label.children.some(el=>el.tagName==="small" && el.textContent===help));
  assert(hasLabelHelp(),"variable instructions belong in the left prompt label");
  assert(!find("Prompt preview"),"duplicate prompt preview must be removed");
  assert.strictEqual(host.querySelectorAll("small").filter(el=>el.textContent===help).length,1);
  let ta=find("Prompt template");assert(ta);
  ta.value=template;ta.oninput();
  assert(!find("Prompt preview"));
  // No default prompt, so every variable opens on Random.
  for (const l of ["Time of day","Location","Subtle face expression","Wardrobe"]) assert.strictEqual(find(l).value,"Random",l);
  // A missing used selection stops the actual queue handler before any provider request.
  change("Time of day","");
  await button("Queue request").onclick();
  assert.strictEqual(calls.length,0);assert(errors.some(x=>String(x).includes("Choose time of day")));
  change("Time of day","morning");change("Location","living room");change("Subtle face expression","happy");
  assert(!find("Prompt preview"));
  assert.strictEqual(find("Prompt template").value,template);
  assert(host.querySelectorAll("span").some(el=>el.textContent===expected.length+" characters"));
  button("New").onclick();
  assert.strictEqual(ui.pList("nbpro")[0].body,template,"New saves the reusable template");
  await button("Queue request").onclick();
  assert.strictEqual(calls.length,1);assert.match(calls[0].url,/gemini-3-pro-image:generateContent$/);
  assert.strictEqual(calls[0].body.contents[0].parts[0].text,expected);
  for (const key of ["time_of_day","location","expression","wardrobe"]) assert(!(key in calls[0].body));
  assert.strictEqual(ui.FORMS.nbpro.prompt,template);
  change("Time of day","night");
  assert(pro.promptText(ui.FORMS.nbpro).includes("At night,"));
  ta=find("Prompt template");ta.value="Edited: "+template;ta.oninput();title="Edited template";
  change("Aspect ratio","1:1");
  button("Update").onclick();
  assert(!button("Edit"),"the button reads Update now");
  assert.strictEqual(ui.pList("nbpro")[0].body,"Edited: "+template);
  // Update stores the tab's settings, never its media inputs or the prompt texts themselves.
  const params=ui.pList("nbpro")[0].params;
  assert.strictEqual(params.time_of_day,"night");assert.strictEqual(params.aspectRatio,"1:1");
  for (const k of ["prompt","image","images"]) assert(!(k in params),`${k} is not a setting`);
  // Load replaces whatever was set by hand with the saved settings.
  change("Time of day","morning");change("Aspect ratio","16:9");
  ta.value="discard unsaved text";ta.oninput();button("Load").onclick();
  assert.strictEqual(find("Prompt template").value,"Edited: "+template);
  assert.strictEqual(find("Time of day").value,"night");assert.strictEqual(find("Aspect ratio").value,"1:1");
  assert(pro.promptText(ui.FORMS.nbpro).includes("Edited: At night,"));
  ui.renderService("kling25tfal");
  assert(!find("Prompt preview"));assert(!find("Time of day"));assert(!hasLabelHelp());
  ui.renderService("nbpro");
  assert.strictEqual(find("Time of day").value,"night","selections survive switching models");
  button("Clear inputs").onclick();
  assert.strictEqual(find("Time of day").value,"Random","not the default prompt, so its settings are not applied on open");
  assert.strictEqual(find("Prompt template").value,"Edited: "+template,"fresh open loads saved template");
  button("Default").onclick();button("Clear inputs").onclick();
  assert.strictEqual(find("Time of day").value,"night","the default prompt's settings apply on open");
  assert.strictEqual(find("Aspect ratio").value,"1:1");
  button("Default ✓").onclick();button("Clear inputs").onclick();
  assert(!find("Prompt preview"));assert(hasLabelHelp());
  // Legacy literal prompts still save, load and queue with all selectors unset.
  ta=find("Prompt template");ta.value="Keep this literal prompt";ta.oninput();title="Literal";button("New").onclick();
  await button("Queue request").onclick();
  assert.strictEqual(calls[1].body.contents[0].parts[0].text,"Keep this literal prompt");
  button("Clear inputs").onclick();
  assert.strictEqual(find("Prompt template").value,"Keep this literal prompt");
  // Random draws a configured value per click, the same one wherever the placeholder repeats,
  // and stays selected on the form.
  ta=find("Prompt template");ta.value="{{wardrobe}}/{{wardrobe}}";ta.oninput();change("Wardrobe","Random");
  const seen=new Set();
  for (let i=0;i<60;i++){
    await button("Queue request").onclick();
    seen.add(calls.at(-1).body.contents[0].parts[0].text);
  }
  assert.deepStrictEqual([...seen].sort(),["hoodie/hoodie","suit/suit"]);
  assert.strictEqual(ui.FORMS.nbpro.wardrobe,"Random");
  // Prompt markup stays in the input and creates no extra view.
  ta=find("Prompt template");ta.value="<img src=x onerror=alert(1)> {{expression}}";ta.oninput();
  assert(find("Prompt template").value.includes("<img src=x onerror=alert(1)>"));
  assert(!find("Prompt preview"));
  console.log("ok - actual form selectors, label help without duplicate preview, count, New/Update/Load with settings, default-prompt settings, Random by default, tab retention, reset, legacy prompts and real queue validation/dispatch");
})().catch(e=>{console.error(e);process.exitCode=1;});
