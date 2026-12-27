const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const path=require("node:path");

function fixture(){
  const nodes={};
  function el(tag,text=""){
    return {tag,textContent:text,children:[],dataset:{},
      append(...items){this.children.push(...items);},
      replaceChildren(...items){this.children=items;},
      text(){return [this.textContent,...this.children.map(n=>n.text())].join(" ");},
      querySelectorAll(){return [];}};
  }
  const $=id=>nodes[id]??=el(id);
  $("connection").querySelector=()=>$("connection-label");
  const options={image_model:"image-a",image_yuan_per_output:0.4,video_model:"video-a",video_resolution:"480P",
    video_models:[
      {id:"video-a",label:"A",audio_mode:"separate",resolutions:{"480P":0.5,"720P":null,"1080P":1.3}},
      {id:"video-b",label:"B",audio_mode:"driving",resolutions:{"720P":0.7,"1080P":1.1}}
    ]};
  const state={cloud_options:options,form:{name:"测试",story:"街上下雪了",seconds:19,static_only:false},project_id:"",comfy:"connected"};
  const ctx=vm.createContext({el,$,state,requestBusy:false,document:{querySelectorAll:()=>[]},changedForm:()=>render()});
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../manju_agent/web/generation.js"),"utf8"),ctx);
  const form=()=>({...state.form,...ctx.generationForm()});
  const render=()=>ctx.renderGeneration(form());
  const change=(id,value)=>{
    if(id==="story-local"||id==="story-cloud")$("story-cloud").checked=id==="story-cloud";
    ctx.changeGeneration({id,value,name:id==="resolution"?"video-resolution":""});
  };
  ctx.loadGeneration(state.form);
  render();
  return {ctx,$,options,state,change,form,render};
}

test("legacy forms stay local, switching loads configured defaults and excludes rates from project data",()=>{
  const {ctx,$,change,form,options}=fixture();
  assert.equal(form().production_mode,"local");
  assert.equal($("make").disabled,false);
  options.video_model="video-b";
  options.video_resolution="1080P";
  change("story-cloud");
  assert.equal(form().video_model,"video-b");
  assert.equal(form().audio_mode,"driving");
  assert.equal($("connection-label").textContent,"云端未接通");
  assert.equal($("make").disabled,true);
  assert.equal($("save-project").disabled,false);
  assert.equal(Object.hasOwn(ctx.generationForm(),"video_yuan_per_second"),false);
  change("story-local");
  assert.equal(form().image_model,"");
  assert.equal(form().audio_mode,"");
  assert.equal($("connection-label").textContent,"ComfyUI 已连接");
});

test("resolution changes clear incompatible choices and preserve an empty choice after reload",()=>{
  const {ctx,$,change,form,render}=fixture();
  change("story-cloud");
  change("resolution","720P");
  change("story-video-model","video-b");
  change("resolution","480P");
  assert.equal(form().video_model,"");
  assert.equal(form().audio_mode,"");
  assert.equal($("story-video-model").children.find(o=>o.value==="video-b").disabled,true);
  assert.equal($("save-project").disabled,true);
  ctx.loadGeneration(form());
  render();
  assert.equal($("story-video-model").value,"");
  change("resolution","720P");
  assert.equal(form().video_model,"");
  change("story-video-model","video-a");
  assert.equal($("save-project").disabled,false);
  assert.match($("cost-estimate").text(),/单价待核对/);
  assert.doesNotMatch($("cost-estimate").text(),/¥0.00/);
});

test("live estimate follows target duration, then planned request seconds, and never charges static motion as video",()=>{
  const {change,render,form,state,$}=fixture();
  change("story-cloud");
  assert.match($("cost-estimate").text(),/¥9.50/);
  state.form=form();
  state.cost_estimate={planned:false,images:null,seconds:19,total:9.5};
  render();
  assert.match($("cost-estimate").text(),/图片张数待分镜/);
  state.cost_estimate={planned:true,images:7,seconds:23,total:14.30};
  render();
  assert.match($("cost-estimate").text(),/¥14.30.*7 张.*23 秒/);
  state.cost_estimate=null;
  state.form.static_only=true;
  render();
  assert.match($("cost-estimate").text(),/待分镜/);
  assert.doesNotMatch($("cost-estimate").text(),/¥/);
});

test("catalog updates never replace a locked project's image or audio settings",()=>{
  const {change,form,state,options,render,$}=fixture();
  change("story-cloud");
  state.generation_locked=true;
  options.image_model="image-b";
  options.video_models[0].audio_mode="driving";
  render();
  assert.equal(form().image_model,"image-a");
  assert.equal(form().audio_mode,"separate");
  assert.equal($("save-project").hidden,true);
  assert.equal($("refresh-spec").hidden,true);
  assert.equal($("locked-note").hidden,false);
  assert.match($("cost-estimate").text(),/待核对规格/);
});

test("an existing cloud project changed to local must be saved separately before dispatch",()=>{
  const {change,form,state,render,$}=fixture();
  change("story-cloud");
  state.project_id="fixture";state.project=form();
  change("story-local");
  assert.equal($("make").disabled,true);
  assert.equal($("save-project").textContent,"另存为本地项目");
  assert.equal($("save-project").disabled,false);
  state.project=form();
  render();
  assert.equal($("make").disabled,false);
  assert.equal($("save-project").hidden,true);
});

test("invoice shows returned costs independently of current rates and distinguishes pending tasks from reuse",()=>{
  const {ctx,$,state,change,form}=fixture();
  change("story-cloud");
  state.project_id="fixture";state.project=form();
  const area=$("production-cost");
  ctx.renderProductionCost();
  assert.match(area.text(),/暂无本轮制作记录/);
  state.production_cost={images:1,seconds:2,total:4.1,image_cost:0.1,video_cost:4,
    image_yuan_per_output:0.1,video_yuan_per_second:2,unknown:1,repairs:1,repair_cost:0.1};
  ctx.renderProductionCost();
  assert.match(area.text(),/¥4.10.*¥0.10.*¥2.00.*1 项返工.*1 项.*待确认/);
  state.production_cost={images:0,seconds:0,total:0,image_cost:0,video_cost:0,unknown:0,repairs:0};
  ctx.renderProductionCost();
  assert.match(area.text(),/¥0.00.*无新增/);
  state.project={production_mode:"local"};
  ctx.renderProductionCost();
  assert.match(area.text(),/本次未调用云端图像或视频模型/);
  assert.doesNotMatch(area.text(),/¥/);
});

test("native voice is opt-in on Wan 3.0 and persists across a compatible resolution change",()=>{
  const {ctx,$,options,change,form}=fixture();
  options.video_model="wan3.0-video";
  Object.assign(options.video_models[0],{id:options.video_model,api:"wan-video-3.0"});
  change("story-cloud");
  assert.equal(form().audio_mode,"separate");
  assert.equal($("story-audio-mode").hidden,false);
  change("story-audio-mode","native_locked");
  assert.equal(form().audio_mode,"native_locked");
  assert.equal($("save-project").disabled,false);
  change("resolution","1080P");
  assert.equal(form().audio_mode,"native_locked");
  ctx.loadGeneration(form());
  assert.equal(form().audio_mode,"native_locked");
  change("story-video-model","video-b");
  assert.equal($("story-audio-mode").hidden,true);
  assert.equal(form().audio_mode,"driving");
  change("story-local");
  assert.equal(form().audio_mode,"");
});
