const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");

function fixture(data={}){
  const nodes={};
  function el(tag,textContent=""){
    return {tag,textContent,dataset:{},children:[],firstChild:{},lastChild:{},
      append(...items){this.children.push(...items);},
      replaceChildren(...items){this.children=items;},
      closest(){return this.label??=el("label");},
      querySelectorAll(selector){
        return this.children.flatMap(c=>[...(selector===c.tag?[c]:[]),...c.querySelectorAll(selector)]);
      }};
  }
  const $=id=>nodes[id]??=el(id);
  Object.defineProperty($("end-frame-choice"),"options",{get(){return this.children;}});
  for(const [key,values] of Object.entries({
    "image-route":["text","reference"],"video-mode":["static","first_frame","first_last","ref2va"],
    "native-audio":["mute","keep","duck"]
  }))$(key).options=values.map(value=>({value}));
  const project={production_mode:"cloud",image_model:"saved-image",video_model:"saved-video"};
  const state={project,settings:{},form:{},routes:{text:{note:"本地路径"}},cloud_options:{
    image_model:"new-image",video_models:[{id:"saved-video",label:"视频模型",api:"wan-video-3.0"}]
  }};
  const ctx=vm.createContext({el,$,state,shot:()=>data,setDirty(){}});
  for(const file of ["production.js","casting.js"])
    vm.runInContext(fs.readFileSync(path.join(__dirname,"../manju_agent/web",file),"utf8"),ctx);
  ctx.fillProduction(data);
  return {ctx,$,state};
}

test("settings direct cloud users to the script without probing or calling the local doctor",async()=>{
  const {ctx,$,state}=fixture();
  const calls=[];
  Object.assign(ctx,{
    view:"settings",perform:action=>calls.push(action),toast:text=>calls.push(text),
    changeView:next=>{ctx.view=next;calls.push(next);}
  });
  $("cloud-check").focus=()=>calls.push("focus");
  for(const file of ["sections.js","recovery.js"])
    vm.runInContext(fs.readFileSync(path.join(__dirname,"../manju_agent/web",file),"utf8"),ctx);
  assert.equal(ctx.submissionLabel("v-1"),"百炼任务编号 v-1");
  await ctx.checkSettingsEnvironment();
  assert.deepEqual(calls,["script","focus"]);
  state.project={production_mode:"local"};
  assert.equal(ctx.submissionLabel("v-1"),"ComfyUI 提交编号 v-1");
  await ctx.checkSettingsEnvironment();
  assert.equal(calls.at(-1),"doctor");
  $("story-cloud").checked=true;
  $("cloud-check").disabled=true;
  await ctx.checkSettingsEnvironment();
  assert.equal(calls.at(-1),"script");
  vm.runInContext("settingsDirty=true",ctx);
  await ctx.checkSettingsEnvironment();
  assert.match(calls.at(-1),/先保存设置/);
});

test("cloud casts and shots use the saved project model, then restore local controls",()=>{
  const {ctx,$,state}=fixture();
  const lock={reference:{asset_id:"face",version:1}};
  for(const source of [null,lock])assert.match(ctx.castingRoute(source).note,/saved-image/);
  assert.match($("route-note").textContent,/saved-image/);
  assert.doesNotMatch($("route-note").textContent,/本地路径/);
  assert.doesNotMatch($("video-prompt").placeholder+$("compiled-prompt-label").textContent,/H3/);
  assert.equal($("video-mode").options[3].hidden,true);
  assert.equal($("video-mode").options[2].disabled,false);
  for(const id of ["native-audio-field","native-dialogue-field","native-audio-note","video-ref-bindings"])
    assert.equal($(id).hidden,true);
  assert.equal($("music-prompt").closest("label").hidden,true);
  state.project=null;
  ctx.fillProduction({});
  assert.match(ctx.castingRoute().note,/Z-Image/);
  assert.match(ctx.castingRoute(lock).note,/Qwen/);
  assert.match($("route-note").textContent,/本地路径/);
  assert.equal($("video-mode").options[3].disabled,false);
  assert.equal($("video-ref-bindings").hidden,false);
  assert.equal($("native-audio").options[1].disabled,false);
  assert.equal($("music-prompt").closest("label").hidden,false);
  assert.match($("compiled-prompt-label").textContent,/H3/);
});

test("historical cloud conflicts stay visible and unchanged until explicitly corrected",()=>{
  const old={video_mode:"ref2va",native_audio:"duck",allow_native_dialogue:true,soundscape:"rain",
    video_references:[{asset_id:"unavailable",version:3,purpose:"motion",target_id:"hero"}]};
  const {ctx,$}=fixture(old);
  const initial=ctx.productionFields();
  for(const key of Object.keys(old))assert.deepEqual(initial[key],old[key]);
  assert.equal($("video-mode").options[3].hidden,false);
  assert.equal($("video-mode").options[3].disabled,true);
  assert.equal($("native-audio-field").hidden,false);
  assert.equal($("native-dialogue-field").hidden,false);
  assert.equal($("soundscape").closest("label").hidden,false);
  $("video-ref-bindings").querySelectorAll("input")[0].checked=false;
  $("native-audio").value="mute";$("video-mode").value="first_frame";
  $("allow-native-dialogue").checked=false;
  ctx.updateRouteNote();
  const revised=ctx.productionFields();
  assert.equal(revised.video_references.length,0);
  assert.equal(revised.video_mode,"first_frame");
  assert.equal(revised.native_audio,"mute");
  assert.equal(revised.allow_native_dialogue,false);
  assert.equal(old.video_references.length,1);
});

test("cloud model without tail support keeps the saved selection and explains how to change it",()=>{
  const end_frame={asset_id:"tail",version:2,purpose:"end_frame",target_id:"shot_1"};
  const {ctx,$,state}=fixture({video_mode:"first_last",end_frame});
  state.cloud_options.video_models[0].api="wan-flash-2.6";
  ctx.updateRouteNote();
  assert.equal($("video-mode").options[2].hidden,false);
  assert.equal(ctx.productionFields().video_mode,"first_last");
  assert.equal(ctx.productionFields().end_frame,end_frame);
  assert.equal($("upload-end-frame").hidden,true);
  assert.equal($("end-frame-choice").closest("label").hidden,false);
  $("end-frame-choice").value="";
  assert.equal(ctx.productionFields().end_frame,null);
  assert.match($("route-note").textContent,/不支持尾帧/);
});
