const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const read=file=>fs.readFileSync(path.join(__dirname,"../manju_agent/web",file),"utf8");

function node(tag,textContent="",className=""){
  return {tag,textContent,className,children:[],dataset:{},classList:{add(){},remove(){}},
    append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;},
    setAttribute(key,value){this[key]=value;},removeAttribute(key){delete this[key];},
    querySelectorAll(query){return this.children.flatMap(item=>[...(item.tag===query?[item]:[]),...item.querySelectorAll(query)]);},
    querySelector(query){return this.querySelectorAll("button").find(item=>item.className==="gallery-image"&&(!query.includes("aria-current")||item["aria-current"]==="true"));},
    closest(){return this.parent??=node("details");},focus(){this.focused=true;},scrollIntoView(){}
  };
}
function editor(){
  const nodes={},$=id=>nodes[id]??=node(id),calls=[];
  const shots=[1,2].map(i=>({index:i,shot_id:"s"+i,action:"动作"+i,lines:[],characters:[],positive_prompt:"原提示",estimated_duration_seconds:3.578}));
  const duration=$("duration");duration.max="30";
  Object.defineProperty(duration,"validity",{get(){return {valid:Number(this.value)>=Number(this.min)&&Number(this.value)<=30};}});
  const ctx=vm.createContext({$,el:node,selected:0,view:"storyboard",inspectorKey:"",dirty:false,requestBusy:false,
    frames:[],cameras:[],state:{shots,busy:false,project_id:"p",casting_scope:"current"},
    document:{querySelector:$,querySelectorAll:()=>[]},
    api:async(...args)=>calls.push(args),perform:async(...args)=>calls.push(args),error(){},toast(){},
    stopPlayback(){},applyView(){},needsCloudCheck:()=>false,
    button:(text,onclick,cls)=>Object.assign(node("button",text,cls),{onclick})
  });
  const source=read("app.js");
  vm.runInContext(source.slice(source.indexOf("function shot()"),source.indexOf("function fitFrame()")),ctx);
  vm.runInContext(source.slice(source.indexOf("async function changeView("),source.indexOf("async function start(")),ctx);
  for(const file of ["casting.js","production.js"])vm.runInContext(read(file),ctx);
  const render=()=>{ctx.fillInspector();ctx.updateShotActions();ctx.renderGallery();};
  Object.assign(ctx,{render,refresh:async()=>render(),fillProduction(){},productionFields:()=>({}),shotCastFields:()=>({})});
  render();
  return {ctx,$,calls};
}

test("弃改还原镜头和原有精度，不发送编辑、制作或云端请求",async()=>{
  const {ctx,$,calls}=editor();
  assert.equal($("framing").children[0].textContent,"按提示词构图");
  assert.equal($("framing").value,"");
  $("action").value="换动作";$("duration").value=9;ctx.setDirty();
  assert.equal($("shot-edit-actions").hidden,false);
  ctx.render();assert.equal($("action").value,"换动作");
  ctx.discardShot();
  assert.equal($("action").value,"动作1");
  assert.equal($("duration").value,3.578);
  assert.equal($("shot-edit-actions").hidden,true);
  assert.deepEqual(calls,[]);
  await ctx.selectShot(1,false);
  assert.deepEqual(calls.map(c=>c[0]),["select-shot"]);
});

test("无效时长不触发保存或切页，恢复合法时长后只保存一次且不重写提示词",async()=>{
  const {ctx,$,calls}=editor();
  for(const bad of ["",0,0.01,30.01]){
    $("duration").value=bad;ctx.setDirty();
    assert.equal($("save-shot").disabled,true);
    assert.equal($("duration-hint").hidden,false);
    await ctx.changeView("images");
    assert.equal(ctx.view,"storyboard");
    assert.equal(await ctx.selectShot(1,false),false);
  }
  assert.deepEqual(calls,[]);
  $("duration").value=2.718;ctx.setDirty();
  await ctx.selectShot(1,false);
  assert.deepEqual(calls.map(c=>c[0]),["edit","select-shot"]);
  assert.equal(calls[0][1].shot_id,"s1");
  assert.equal(calls[0][1].duration,2.718);
  assert.equal("positive_prompt" in calls[0][1],false);
});

test("保存中不重复写入、不允许误弃改，写入期间的新输入和失败草稿都保留",async()=>{
  const {ctx,$,calls}=editor();
  let finish;
  ctx.api=action=>new Promise(resolve=>{calls.push(action);finish=resolve;});
  $("action").value="改动一";ctx.setDirty();
  const saving=ctx.selectShot(1,false);
  assert.equal(await ctx.saveShot(),false);
  ctx.discardShot();
  assert.equal($("action").value,"改动一");
  $("action").value="改动二";ctx.setDirty();
  finish();
  assert.equal(await saving,false);
  assert.deepEqual(calls,["edit"]);
  ctx.api=async()=>{throw Error("模拟失败");};
  assert.equal(await ctx.selectShot(1,false),false);
  assert.equal(ctx.selected,0);
  assert.equal($("action").value,"改动二");
  assert.equal(ctx.dirty,true);
  assert.equal($("discard-shot").disabled,false);
});

test("画面页同步时间线选中态，轮询保留滚动和网格，跨页重置镜头右栏",async()=>{
  const {ctx,$}=editor();
  const inspector=$(".inspector-body");
  inspector.scrollTop=190;
  await ctx.changeView("images");
  assert.equal(inspector.scrollTop,0);
  const [first,second]=$("keyframe-grid").querySelectorAll("button");
  assert.equal(first["aria-current"],"true");
  assert.equal(second["aria-current"],undefined);
  inspector.scrollTop=48;
  await ctx.selectShot(1,false);
  ctx.render();
  assert.equal(inspector.scrollTop,48);
  assert.equal(first["aria-current"],undefined);
  assert.equal(second["aria-current"],"true");
  await ctx.changeView("storyboard");
  assert.equal(inspector.scrollTop,0);
});

test("未选择服装候选只读，选择后确认保留角色、服装、原始版本和当前定妆范围",async()=>{
  const {ctx,calls}=editor();
  const c={character_id:"hero"}, outfit={outfit_id:"wet",description:"衬衫",state:"湿透"};
  const detail=node("div");
  ctx.renderOutfit(detail,c,outfit,null);
  assert.equal(detail.querySelectorAll("input").length,0);
  assert.equal(detail.querySelectorAll("button").length,0);
  assert.ok(detail.children.some(child=>child.className==="outfit-state"&&child.textContent.includes("湿透")));
  ctx.renderOutfit(detail,c,outfit,{kind:"outfit",asset_id:"cloth",version:2});
  detail.querySelectorAll("input")[0].value="淋湿";
  // A stale DOM button must not acquire a new project/scope through a late status poll.
  ctx.state.project_id="another";ctx.state.casting_scope="new-scope";
  await detail.querySelectorAll("button")[0].onclick();
  const [[action,data]]=calls;
  assert.equal(action,"confirm-outfit");
  assert.deepEqual({...data,reference:{...data.reference}},{project_id:"p",casting_scope:"current",character_id:"hero",kind:"outfit",
    outfit_id:"wet",state:"淋湿",reference:{asset_id:"cloth",version:2,purpose:"outfit",target_id:"wet"}});
});
