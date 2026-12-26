const test=require("node:test");
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const path=require("node:path");

function fixture(){
  const nodes={}, calls=[];
  function el(tag,text=""){
    return {tag,textContent:text,children:[],dataset:{},open:false,
      append(...items){this.children.push(...items);},
      replaceChildren(...items){this.children=items;},
      text(){return [this.textContent,...this.children.map(n=>n.text())].join(" ");},
      showModal(){this.open=true;},
      close(){this.open=false;this.onclose();},
      querySelectorAll(){return [];}};
  }
  const $=id=>nodes[id]??=el(id);
  $("connection").querySelector=()=>$("connection-label");
  const project={production_mode:"cloud",image_model:"picture",video_model:"motion",video_resolution:"480P",audio_mode:"separate"};
  const state={project_id:"example",project,current_form:true,cloud_available:true,
    form:{...project,name:"小镇",story:"夏日，河边。",seconds:12,strategy:"autonomous"},
    cloud_options:{image_model:"picture",image_yuan_per_output:0.4,
      video_models:[{id:"motion",api:"wan-video-3.0",audio_mode:"separate",resolutions:{"480P":0.5,"720P":1}}]}};
  const result={ok:true,checks:[{status:"ok",name:"鉴权",message:"模拟通过"}],
    scope:"checked-project",models:["picture","motion"],uploads:["剧本","图片"],max_repairs_per_shot:1,
    estimate:{planned:true,images:3,seconds:14,total:8.2}};
  const api=async(action,body)=>{calls.push([action,JSON.parse(JSON.stringify(body))]);return action==="cloud-check"?result:{};};
  const ctx=vm.createContext({$,el,state,api,requestBusy:false,formDirty:false,dirty:false,
    document:{querySelectorAll:()=>[]},form:()=>({...state.form,...ctx.generationForm()})});
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../manju_agent/web/generation.js"),"utf8"),ctx);
  const render=()=>ctx.renderGeneration(ctx.form());
  ctx.loadGeneration(state.form);
  render();
  return {ctx,$,state,calls,render,result};
}

test("cloud checks require explicit input, saved project, supported settings and prices",async()=>{
  const {ctx,$,state,calls,render}=fixture();
  assert.equal($("cloud-check").disabled,false);
  assert.equal($("make").disabled,true);
  assert.equal($("script-make").disabled,true);
  assert.deepEqual(calls,[]);
  for(const patch of [{strategy:"manual"},{static_only:true},{hd:true},{video_resolution:"720P"},{audio_mode:"driving"}]){
    ctx.loadGeneration({...state.form,...patch});
    Object.assign(state.form,patch);
    render();
    assert.equal($("cloud-check").disabled,true);
    await ctx.checkCloud();
    Object.assign(state.form,state.project,{strategy:"autonomous",static_only:false,hd:false});
  }
  ctx.loadGeneration(state.form);
  state.current_form=false;
  await ctx.checkCloud();
  state.current_form=true;
  state.cloud_options.image_yuan_per_output=null;
  await ctx.checkCloud();
  state.project_id="";
  state.cloud_options.image_yuan_per_output=0.4;
  await ctx.checkCloud();
  assert.deepEqual(calls,[]);
});

test("failed, incomplete or stale checks never permit production",async()=>{
  for(const patch of [{ok:false},{scope:""},{estimate:{total:null}},{checks:[{status:"error",name:"鉴权",message:"模拟拒绝"}]}]){
    const {ctx,$,result,calls}=fixture();
    Object.assign(result,patch);
    await ctx.checkCloud();
    assert.equal($("make").disabled,true);
    assert.equal($("cloud-results").open,true);
    await assert.rejects(ctx.submitAction("make",{}),/检查云端环境/);
    assert.deepEqual(calls,[["cloud-check",{project_id:"example"}]]);
  }
  const {ctx,state,calls,$}=fixture();
  const first=ctx.checkCloud(), concurrent=ctx.checkCloud();
  state.project_id="other";
  await Promise.all([first,concurrent]);
  assert.equal(calls.length,1);
  assert.equal($("make").disabled,true);
});

test("close, cancel and double click cannot authorize a paid cloud action",async()=>{
  const {ctx,$,calls}=fixture();
  await ctx.checkCloud();
  assert.equal($("make").disabled,false);
  for(const close of [()=>$("cloud-cancel").onclick(),()=>$("cloud-confirm").close()]){
    const pending=ctx.submitAction("make",{});
    assert.equal($("cloud-confirm").open,true);
    assert.match($("cloud-summary").text(),/picture.*motion.*¥8.20.*3 张.*14 秒.*剧本、图片.*1 次自动返工/);
    assert.equal(await ctx.submitAction("make",{}),false);
    close();
    assert.equal(await pending,false);
  }
  assert.equal(calls.length,1);
});

test("each paid route requires its own click, preserving the original scope",async()=>{
  const {ctx,$,state,calls}=fixture();
  state.form.strategy="casting_confirm";
  for(const action of ["make","render","plan","keyframes","regenerate","regenerate-video","regenerate-voice",
      "generate-look","resume-original","retry-plan","confirm-resume","resolve-references"]){
    await ctx.checkCloud();
    const payload={scope:"original"};
    const pending=ctx.submitAction(action,payload);
    assert.equal(calls.at(-1)[0],"cloud-check");
    $("cloud-submit").onclick();
    assert.equal(await pending,true);
    assert.deepEqual(calls.at(-1),[action,{scope:"original",cloud_scope:"checked-project"}]);
    assert.deepEqual(payload,{scope:"original"});
    assert.equal($("make").disabled,true);
  }
});

test("a price or project change during confirmation invalidates the pending action",async()=>{
  for(const change of [s=>s.cloud_options.image_yuan_per_output++,s=>s.project_id="new",s=>s.form.story+="下雨。"]){
    const {ctx,$,state,calls,render}=fixture();
    await ctx.checkCloud();
    const pending=ctx.submitAction("make",{});
    change(state);
    render();
    $("cloud-submit").onclick();
    await assert.rejects(pending,/重新检查/);
    assert.equal($("make").disabled,true);
    assert.equal(calls.length,1);
  }
});

test("a changed plan invalidates the check even with the same price and an open dialog",async()=>{
  const {ctx,$,state,calls,render}=fixture();
  state.casting_scope="first-plan";
  await ctx.checkCloud();
  const pending=ctx.submitAction("make",{});
  state.casting_scope="edited-audio-track";
  $("cloud-submit").onclick();
  await assert.rejects(pending,/重新检查/);
  render();
  assert.equal($("script-make").disabled,true);
  assert.equal($("cloud-results").hidden,true);
  await assert.rejects(ctx.submitAction("generate-look",{}),/检查云端环境/);
  assert.deepEqual(calls,[["cloud-check",{project_id:"example"}]]);
  await ctx.checkCloud();
  assert.equal($("script-make").disabled,false);
});

test("accepting human review clears cloud approval even when the plan stays identical",async()=>{
  const {ctx,$,calls,state,render}=fixture();
  state.casting_scope="same-plan";
  await ctx.checkCloud();
  const source=fs.readFileSync(path.join(__dirname,"../manju_agent/web/app.js"),"utf8");
  const start=source.indexOf("async function api("), end=source.indexOf("async function perform(",start);
  assert.ok(start>=0&&end>start);
  ctx.token="fixture";
  ctx.fetch=async url=>{
    assert.equal(url,"/api/human-review");
    return {ok:true,json:async()=>({})};
  };
  vm.runInContext(source.slice(start,end),ctx);
  await ctx.api("human-review",{decision:"pass",review_id:"mock-review"});
  render();
  assert.equal($("script-make").disabled,true);
  await assert.rejects(ctx.submitAction("make",{}),/检查云端环境/);
  assert.equal($("cloud-confirm").open,false);
  assert.equal(calls.length,1);
  for(const action of ["approve-quality","set-reference","clear-reference","approve-video",
      "approve-keyframe","approve-episode"]){
    await ctx.checkCloud();
    ctx.fetch=async url=>{assert.equal(url,"/api/"+action);return {ok:true,json:async()=>({})};};
    await ctx.api(action,{});
    render();
    assert.equal($("script-make").disabled,true);
    await assert.rejects(ctx.submitAction("make",{}),/检查云端环境/);
  }
});

test("read-only recovery and local production stay independent of cloud authorization",async()=>{
  const {ctx,state,calls}=fixture();
  for(const action of ["enhance","regenerate-upscale"])await assert.rejects(ctx.submitAction(action,{}),/高清精修/);
  for(const action of ["reconcile-job","resume-preview"])await ctx.submitAction(action,{scope:"existing"});
  state.project={production_mode:"local"};
  ctx.loadGeneration(state.project);
  await ctx.submitAction("make",{});
  assert.deepEqual(calls,[["reconcile-job",{scope:"existing"}],["resume-preview",{scope:"existing"}],["make",{}]]);
});

test("supported project profiles and their current rates unlock checks regardless of model id",async()=>{
  const {ctx,$,state,calls,render}=fixture();
  const model={id:"another",api:"other-api",audio_mode:"separate",live_blocker:"",resolutions:{"720P":0.6,"1080P":1.5}};
  state.cloud_options.video_models.push(model);
  for(const [resolution,total] of [["720P","¥7.20"],["1080P","¥18.00"]]){
    Object.assign(state.project,{video_resolution:resolution,video_model:model.id});
    Object.assign(state.form,state.project);
    ctx.loadGeneration(state.form);
    render();
    assert.equal($("cost-estimate").children[0].children[1].textContent,total);
    assert.equal($("cloud-check").disabled,false);
    assert.equal($("make").disabled,true);
    await ctx.checkCloud();
    assert.equal($("make").disabled,false);
  }
  model.resolutions["1080P"]=null;
  render();
  assert.match($("cost-estimate").text(),/单价待核对/);
  assert.equal($("make").disabled,true);
  assert.equal($("cloud-check").disabled,true);
  await ctx.checkCloud();
  assert.equal(calls.length,2);
});

test("a priced preview-only profile can be saved and estimated but cannot submit",async()=>{
  const {ctx,$,state,calls,render}=fixture();
  const model=state.cloud_options.video_models[0];
  model.live_blocker="驱动音频尚未开放，仅支持估价。";
  state.project.audio_mode=state.form.audio_mode=model.audio_mode="driving";
  ctx.loadGeneration(state.form);
  render();
  assert.equal($("cloud-note").textContent,model.live_blocker);
  assert.equal($("save-project").disabled,false);
  assert.match($("cost-estimate").text(),/仅参考.*¥6\.00/);
  state.cost_estimate={planned:true,images:4,seconds:14,total:null,reference_total:8.6};
  render();
  assert.match($("cost-estimate").text(),/仅参考.*¥8\.60.*4 张.*14 秒/);
  await ctx.checkCloud();
  await assert.rejects(ctx.submitAction("make",{}),/检查云端环境/);
  assert.deepEqual(calls,[]);
});

test("production lists only usable models for this resolution and never substitutes a blocked default",()=>{
  const {ctx,$,state,render,calls}=fixture();
  const options=state.cloud_options, menu=$("story-video-model");
  options.video_model="preview";
  options.video_resolution="720P";
  options.video_models.push(
    {id:"preview",audio_mode:"driving",resolutions:{"720P":0.6}},
    {id:"blocked",audio_mode:"separate",live_blocker:"尚未适配",resolutions:{"720P":0.5,"1080P":1}},
    {id:"alternative",audio_mode:"separate",resolutions:{"720P":0.4,"1080P":null}});
  const radios=["480P","720P","1080P"].map(value=>({value}));
  ctx.document.querySelectorAll=()=>radios;
  ctx.changedForm=render;
  ctx.loadGeneration({production_mode:"local"});
  $("story-cloud").checked=true;
  ctx.changeGeneration({id:"story-cloud"});
  assert.equal(ctx.form().video_model,"");
  assert.equal($("save-project").disabled,true);
  assert.deepEqual(menu.children.map(n=>n.value),["","motion","alternative"]);
  assert.deepEqual(radios.map(r=>r.disabled),[false,false,true]);
  ctx.changeGeneration({id:"story-video-model",value:"alternative"});
  options.video_models[0].resolutions["1080P"]=1;
  render();
  assert.equal(radios[2].disabled,false);
  ctx.changeGeneration({name:"video-resolution",value:"1080P"});
  assert.equal(ctx.form().video_model,"");
  assert.equal(ctx.form().audio_mode,"");
  assert.deepEqual(menu.children.map(n=>n.value),["","motion"]);
  options.image_yuan_per_output=null;
  render();
  assert.match(menu.text(),/无可用模型/);
  assert.deepEqual(calls,[]);
});

test("a saved unavailable model is shown only as a disabled notice, with its original quote",()=>{
  const {ctx,$,state,render,calls}=fixture();
  state.cloud_options.video_models.push({id:"legacy",audio_mode:"driving",resolutions:{"480P":0.7}});
  Object.assign(state.project,{video_model:"legacy",audio_mode:"driving"});
  Object.assign(state.form,state.project);
  state.generation_locked=true;
  ctx.loadGeneration(state.form);
  render();
  const menu=$("story-video-model");
  assert.deepEqual(menu.children.map(n=>n.value),["","motion"]);
  assert.equal(menu.children[0].disabled,true);
  assert.match(menu.children[0].textContent,/legacy.*当前不可用/);
  assert.equal(ctx.form().video_model,"legacy");
  assert.equal(ctx.form().audio_mode,"driving");
  assert.match($("cost-estimate").text(),/仅参考.*¥8\.40/);
  assert.equal($("cloud-check").disabled,true);
  assert.deepEqual(calls,[]);
});

test("the draft and retake dialog both explain the scope and limits of the episode estimate",async()=>{
  const {ctx,$,state,result,render}=fixture();
  state.cost_estimate=result.estimate;
  render();
  const explanation=/整集.*已有配音按实际时长估算.*未配音.*申请秒数/;
  assert.match($("cost-estimate").text(),explanation);
  await ctx.checkCloud();
  const pending=ctx.submitAction("regenerate-video",{shot_id:"SH4"});
  assert.match($("cloud-summary").text(),explanation);
  $("cloud-cancel").onclick();
  assert.equal(await pending,false);
});

test("unverified permission requires a fresh explicit acknowledgement in the paid dialog",async()=>{
  const {ctx,$,result,calls}=fixture();
  result.permission_unverified=true;
  result.checks.push({status:"warning",name:"模型权限",message:"暂时无法核实"});
  await ctx.checkCloud();
  assert.equal($("connection-label").textContent,"模型权限未核实");
  assert.equal($("cloud-note").dataset.ready,"false");
  for(const cancel of [true,false]){
    const pending=ctx.submitAction("make",{});
    const box=$("cloud-risk-accept");
    assert.equal($("cloud-risk").hidden,false);
    assert.equal(box.checked,false);
    assert.equal($("cloud-submit").disabled,true);
    $("cloud-submit").onclick();
    assert.equal($("cloud-confirm").open,true);
    assert.equal(calls.length,1);
    box.checked=true;
    box.onchange();
    assert.equal($("cloud-submit").disabled,false);
    $(cancel?"cloud-cancel":"cloud-submit").onclick();
    assert.equal(await pending,!cancel);
  }
  assert.deepEqual(calls.at(-1),["make",{cloud_scope:"checked-project",accept_unverified:true}]);
  delete result.permission_unverified;
  await ctx.checkCloud();
  const pending=ctx.submitAction("render",{});
  assert.equal($("cloud-risk").hidden,true);
  $("cloud-submit").onclick();
  await pending;
  assert.deepEqual(calls.at(-1),["render",{cloud_scope:"checked-project"}]);
});

test("local enhancement uses only the current delivered cloud original, without a paid action",async()=>{
  const {ctx,$,state,calls}=fixture();
  Object.assign(state,{output:"/media/original",hd_output:null,director_current:true,busy:false});
  const request={project_id:state.project_id,output:state.output};
  for(const change of [{output:""},{output:"/media/replaced"},{project_id:"other"},{busy:true},
    {hd_output:"/media/already-enhanced"},{current_form:false},{director_current:false}]){
    const original={...state};
    Object.assign(state,change);
    await assert.rejects(ctx.submitAction("enhance",request),/原版/);
    Object.assign(state,original);
  }
  await assert.rejects(ctx.submitAction("regenerate-upscale",{}),/成片页/);
  assert.deepEqual(calls,[]);
  assert.equal(await ctx.submitAction("enhance",request),true);
  assert.equal($("cloud-confirm").open,false);
  for(const action of ["make","regenerate-video","regenerate","regenerate-voice"])
    await assert.rejects(ctx.submitAction(action,{}),/检查云端环境/);
  assert.deepEqual(calls,[["enhance",request]]);
});

test("local HD options remain available on local projects and hidden in cloud mode",async()=>{
  const {ctx,$,state,calls,render}=fixture();
  assert.equal($("local-hd-option").hidden,true);
  state.project={production_mode:"local"};
  ctx.loadGeneration(state.project);
  render();
  assert.equal($("local-hd-option").hidden,false);
  await ctx.submitAction("enhance",{form:{hd:true}});
  await ctx.submitAction("regenerate-upscale",{shot_id:"s1"});
  assert.deepEqual(calls,[["enhance",{form:{hd:true}}],["regenerate-upscale",{shot_id:"s1"}]]);
});

test("cloud action emphasis follows save, check and confirmation readiness",async()=>{
  const {ctx,$,state,render,calls}=fixture();
  state.current_form=false;
  render();
  assert.equal($("save-project").hidden,false);
  assert.equal($("cloud-check").className,"secondary");
  assert.equal($("script-make").hidden,true);
  state.current_form=true;
  render();
  assert.equal($("save-project").hidden,true);
  assert.equal($("cloud-check").className,"primary");
  assert.equal($("script-make").className,"secondary");
  await ctx.checkCloud();
  assert.equal($("cloud-check").className,"secondary");
  assert.equal($("script-make").className,"primary");
  state.cloud_options.image_yuan_per_output++;
  render();
  assert.equal($("cloud-check").className,"primary");
  assert.equal($("script-make").disabled,true);
  assert.deepEqual(calls,[["cloud-check",{project_id:"example"}]]);
});

test("retake confirmations identify the actual shot and keep episode totals separate from new charges",async()=>{
  const {ctx,$,state,calls}=fixture();
  state.shots=[{shot_id:"A"},{shot_id:"B",lines:[{line_id:"D4"}]}];
  await ctx.checkCloud();
  for(const [action,payload,title] of [
    ["regenerate",{shot_id:"A"},"第 1 镜 · 重做画面"],
    ["regenerate-video",{shot_id:"B"},"第 2 镜 · 重做视频"],
    ["regenerate-video",{shot_id:"SH4"},"SH4 · 重做视频"],
    ["regenerate-voice",{line_id:"D4"},"第 2 镜 · D4 · 重做配音"]
  ]){
    const pending=ctx.submitAction(action,payload);
    assert.equal($("cloud-title").textContent,"全云端制作 · "+title);
    assert.match($("cloud-summary").text(),/整集.*¥8\.20.*本次重做的新增费用尚未估算.*上传范围.*自动返工/);
    assert.equal($("cloud-summary").text().match(/¥/g).length,1);
    $("cloud-cancel").onclick();
    assert.equal(await pending,false);
  }
  const make=ctx.submitAction("make",{});
  assert.doesNotMatch($("cloud-summary").text(),/本次重做/);
  $("cloud-cancel").onclick();
  assert.equal(await make,false);
  assert.deepEqual(calls,[["cloud-check",{project_id:"example"}]]);
});

test("estimate keeps the requested quantities visible and billing uses receipt seconds",()=>{
  const {ctx,$,state,result,render}=fixture();
  state.cost_estimate=result.estimate;
  render();
  const [heading,note,rules]=$("cost-estimate").children;
  assert.match(heading.text(),/¥8\.20/);
  assert.match(note.text(),/3 张.*14 秒/);
  assert.equal(rules.tag,"details");
  assert.match(rules.text(),/未配音.*返工.*百炼账单/);
  state.production_cost={images:0,seconds:19,total:9.5,image_cost:0,video_cost:9.5,video_yuan_per_second:0.5};
  ctx.renderProductionCost();
  assert.match($("production-cost").text(),/视频生成 · 计费时长.*19 秒.*¥0\.50.*¥9\.50/);
});

test("本地剧本的标题、正文和整数时长均有效后才允许制作或生成分镜",()=>{
  const {ctx,$,state,calls,render}=fixture();
  state.project=null;
  ctx.loadGeneration({production_mode:"local"});
  const original=state.form;
  for(const bad of [{name:" "},{story:"\n"},{seconds:0},{seconds:1.5},{seconds:601}]){
    state.form={...original,...bad};render();
    for(const id of ["script-make","plan-only","make"])assert.equal($(id).disabled,true);
  }
  for(const seconds of [1,600]){
    state.form={...original,seconds};render();
    assert.equal($("seconds-hint").hidden,true);
    for(const id of ["script-make","plan-only","make"])assert.equal($(id).disabled,false);
  }
  // Legacy saved local project with fractional target seconds remains usable without blocking buttons,
  // while switching to cloud still requires integer seconds.
  state.project={project_id:"legacy",production_mode:"local"};
  state.form={...original,production_mode:"local",seconds:1.5};
  ctx.loadGeneration(state.form);
  render();
  assert.equal($("seconds-hint").hidden,true);
  for(const id of ["script-make","plan-only","make"])assert.equal($(id).disabled,false);
  state.form={...original,production_mode:"cloud",seconds:1.5};
  ctx.loadGeneration(state.form);
  render();
  assert.equal($("seconds-hint").hidden,false);
  for(const id of ["script-make","make"])assert.equal($(id).disabled,true);
  assert.deepEqual(calls,[]);
});

test("单镜粗估使用预检申请时长，未给出报价或非视频重做时不套用视频价格",async()=>{
  const {ctx,$,state,result,calls}=fixture();
  state.shots=[{shot_id:"B",clip_duration:3.58}];
  Object.assign(result.estimate,{video_yuan_per_second:0.5,video_requests:{B:{seconds:5,video_cost:2.5}}});
  result.uploads=["剧本","配音台词","视频参考图"];
  await ctx.checkCloud();
  for(const [action,id,quoted] of [["regenerate-video","B",true],["regenerate-video","A",false],
    ["regenerate","B",false],["regenerate-voice","B",false]]){
    const pending=ctx.submitAction(action,{shot_id:id});
    const text=$("cloud-summary").text();
    assert.match(text,/剧本.*配音台词.*视频参考图.*自动返工/);
    if(quoted)assert.match(text,/本镜视频申请粗估.*5 秒 × ¥0.50.*¥2.50.*整集参考 ¥8.20/);
    else assert.match(text,/新增费用尚未估算/);
    $("cloud-close").onclick();
    assert.equal(await pending,false);
  }
  assert.equal(calls.length,1);
});

function retakeFixture(){
  const f=fixture(),{ctx,state,render}=f;
  const source=fs.readFileSync(path.join(__dirname,"../manju_agent/web/app.js"),"utf8");
  state.shots=[{shot_id:"B"}];
  const panels=[];
  Object.assign(ctx,{render,view:"film",toast(){},shot:()=>state.shots[0],showPanel:key=>panels.push(key),
    savingShot:false,clearTimeout,draftTimer:null,draftRequest:Promise.resolve(),dismissedError:"",
    perform:(action,body)=>ctx.submitAction(action,body),changeView:async next=>{ctx.view=next;}});
  vm.runInContext(source.slice(source.indexOf("function needsCloudCheck()"),source.indexOf("function updateDraftSummary")),ctx);
  vm.runInContext(source.slice(source.indexOf("async function start("),source.indexOf("function closePanel(")),ctx);
  return {...f,panels,redo:()=>ctx.start("regenerate-video",{shot_id:"B"})};
}

test("原地重做连点只预检一次，未核实权限需另勾选，确认只提交目标镜头一次",async()=>{
  const {ctx,$,result,calls,redo}=retakeFixture();
  result.permission_unverified=true;
  const first=redo();
  await redo();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ctx.view,"film");
  assert.equal($("cloud-confirm").open,true);
  $("cloud-submit").onclick();
  assert.deepEqual(calls.map(c=>c[0]),["cloud-check"]);
  $("cloud-risk-accept").checked=true;$("cloud-risk-accept").onchange();
  $("cloud-submit").onclick();
  await first;
  assert.deepEqual(calls.map(c=>c[0]),["cloud-check","regenerate-video"]);
  assert.equal(calls[1][1].shot_id,"B");
  assert.equal(calls[1][1].accept_unverified,true);
  assert.equal(calls[1][1].cloud_scope,"checked-project");
  await assert.rejects(ctx.submitAction("regenerate-video",{shot_id:"B"}),/检查云端环境/);
});

test("等待预检时切页、换项目或定妆变动会终止重做，确认中出现待核对回执也不提交",async()=>{
  for(const change of [{view:"voice"},{project_id:"other"},{casting_scope:"updated"},{next_action:"reconcile-job"}]){
    const {ctx,$,state,calls,redo}=retakeFixture();
    const action=redo();
    Object.assign(change.view?ctx:state,change);
    await action;
    assert.equal($("cloud-confirm").open,false);
    assert.deepEqual(calls.map(c=>c[0]),["cloud-check"]);
  }
  const {state,$,calls,redo}=retakeFixture();
  const action=redo();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal($("cloud-confirm").open,true);
  state.next_action="resume-original";state.receipt_scope="original-attempt";
  $("cloud-submit").onclick();
  await assert.rejects(action,/项目或配置已变更/);
  assert.deepEqual(calls.map(c=>c[0]),["cloud-check"]);
});

test("存在待核对或可恢复的原任务时，重做入口只进入任务详情",async()=>{
  for(const next_action of ["reconcile-job","resume-original"]){
    const {panels,state,calls,redo}=retakeFixture();
    state.next_action=next_action;await redo();
    assert.deepEqual(panels,["tasks"]);
    assert.deepEqual(calls,[]);
  }
});
